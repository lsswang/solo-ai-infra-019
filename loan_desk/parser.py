"""增量 XML 流解析器。

设计要点：
* 每个 ``<envelope>`` 是一个自包含的良构 XML 文档，交给一个独立的 Expat
  增量解析器；封套之间由本解析器做轻量字节扫描，扫描状态跨块保留，
  因此 1 字节块下封套头、跨段标签与命名声明仍能正确识别。
* 起始标签在其结束符 ``>`` 抵达的当次 feed 即触发 TagVisible，无需等待
  封套尾部；1 字节块或跨段标签同理（Expat 缓存半段标签，到 ``>`` 才回调）。
* 只把 Expat 未见过的新字节喂入，并按返回后的 ``CurrentByteIndex`` 推进
  “已确认消费”游标；Expat 为等待更多字节而挂起的半段标签不会重复喂入。
* 缺尾断开时 ``reconnect()`` 丢弃半截封套状态；对端从该封套头部重发，
  重发字节由调用方计入“重复读取字节”，已确认身份经 Checkpoint 不重复。
* 全程流式：扫描缓冲与滚动尾窗均有界，RSS 与输入规模解耦。

偏移模型：所有标记为封套内相对偏移；绝对偏移 = 封套基址 + 相对偏移。
"""

from typing import Callable, Dict, List, Optional, Tuple

import xml.parsers.expat as expat_mod

from . import namespaces
from .checkpoint import Checkpoint
from .desk import LoanDesk
from .events import ParseRefused, StreamEvent

Emit = Callable[[StreamEvent], None]
NS_SEP = "|"
_TAIL_WINDOW = 64 * 1024


class _EnvelopeEnd(Exception):
    """内部哨兵：封套闭标签处理完毕，用于从 pyexpat 回调中受控退出。"""


class StreamParser:
    def __init__(self, quotas: Dict[str, int], checkpoint: Checkpoint,
                 emit: Emit):
        self.quotas = quotas
        self.checkpoint = checkpoint
        self.emit = emit

        self._next_abs = 0                    # 下一个到达字节的绝对偏移
        self._buf = bytearray()               # 扫描/喂入缓冲（游标式消费）
        self._buf_pos = 0                     # 缓冲内下一个待处理字节
        self._buf_base = 0                    # _buf[0] 的绝对偏移
        self._in_markup = False               # 扫描层标签内状态（快速跳过文本）
        self._confirmed_rel = 0               # Expat 已确认消费的封套内偏移
        self._fed_rel = 0                     # 已喂给 Expat 的封套内偏移
        self._tag_open_rel: Optional[int] = None
        self._tag_close_rel: Optional[int] = None
        self._env_close_ends: List[int] = []   # 封套闭标签 '>' 后偏移队列
        self._tag_spans: List[tuple] = []     # 起始标签 (起, 止) 待回调匹配
        self._parser: Optional[expat_mod.xmlparser] = None
        self._desk: Optional[LoanDesk] = None
        self._envelope_base = 0
        # 合并后的滚动尾窗（单块 bytearray），定位标签原文用；按长度有界
        self._tail = bytearray()
        self._tail_base_rel = 0          # _tail[0] 的封套内相对偏移
        self._ns_live: List[Tuple[Optional[str], str]] = []
        self._pending_decls: List[Tuple[Optional[str], str]] = []
        self._element_depths: List[int] = []

    # ---- 公共入口 -------------------------------------------------------
    @property
    def absolute_offset(self) -> int:
        return self._next_abs

    def feed(self, chunk: bytes) -> None:
        """喂入一段连续字节。可在任意边界断开，包括标签内部。"""
        if not chunk:
            return
        self._next_abs += len(chunk)
        self._buf.extend(chunk)
        # _pump 内部循环可在同一缓冲内跨多个封套接力
        self._pump()
        # 批量回收：仅当已处理前缀积累到阈值时才搬动缓冲
        if self._buf_pos >= 65536:
            del self._buf[:self._buf_pos]
            self._buf_pos = 0

    def reconnect(self) -> None:
        """封套中途断开：标记缺尾，丢弃 Expat 半截状态，等待封套头重发。"""
        if self._parser is not None and self._desk is not None:
            self._desk.truncate(self._parser.CurrentByteIndex)
        self._drop_parser()
        self._buf.clear()
        self._buf_pos = 0
        self._buf_base = self._next_abs

    def close(self) -> None:
        """流结束：冲刷挂起的闭标签；仍无法闭合的封套按缺尾处理。"""
        if self._parser is None:
            return
        parser = self._parser
        try:
            parser.Parse(b"", True)
        except _EnvelopeEnd:
            self._finish_envelope()
            self._compact()
            return
        except expat_mod.ExpatError:
            pass
        if self._parser is not None:
            self.reconnect()

    # ---- 缓冲管理 -------------------------------------------------------
    def _pending(self) -> bytes:
        return bytes(self._buf[self._buf_pos:])

    def _advance(self, n: int) -> None:
        """推进缓冲游标（O(1)），实际内存在 _compact 中批量回收。"""
        self._buf_pos += n
        self._buf_base += n

    def _compact(self) -> None:
        """批量回收已处理前缀（buf_base 已由 _advance 维护，这里只搬内存）。"""
        if self._buf_pos == 0:
            return
        del self._buf[:self._buf_pos]
        self._buf_pos = 0

    # ---- 缓冲泵 ---------------------------------------------------------
    def _pump(self) -> None:
        while self._buf_pos < len(self._buf):
            if self._parser is None:
                pending = self._pending()
                lt = pending.find(b"<")
                if lt < 0:
                    self._advance(len(pending))
                    return
                if pending.startswith(b"<?", lt) or \
                        pending.startswith(b"<!--", lt):
                    is_pi = pending[lt:lt + 2] == b"<?"
                    end_token = b"?>" if is_pi else b"-->"
                    close = pending.find(end_token, lt + 2)
                    if close < 0:
                        return
                    self._advance(close + len(end_token))
                    continue
                head = self._match_envelope_head(pending, lt)
                if head == 0:
                    self._advance(lt + 1)
                    continue
                if head < 0:
                    self._advance(lt)
                    return
                self._advance(lt)
                self._start_envelope()
            if not self._drive():
                return

    def _match_envelope_head(self, pending: bytes, lt: int) -> int:
        """1=完整封套头；0=明确不是；-1=数据不足，需等待更多字节。"""
        marker = b"<envelope"
        tail = pending[lt:]
        n = min(len(marker), len(tail))
        if tail[:n] != marker[:n]:
            return 0
        if len(tail) < len(marker):
            return -1
        nxt = lt + len(marker)
        if nxt >= len(pending):
            return -1
        if pending[nxt:nxt + 1] in (b" ", b">", b"\t", b"\n", b"\r"):
            return 1
        return 0

    # ---- 封套与 Expat 驱动 ---------------------------------------------
    def _start_envelope(self) -> None:
        parser = expat_mod.ParserCreate(namespace_separator=NS_SEP)
        parser.StartNamespaceDeclHandler = self._on_start_ns
        parser.StartElementHandler = self._on_start_elem
        parser.EndElementHandler = self._on_end_elem
        parser.CharacterDataHandler = self._on_chars
        self._parser = parser
        self._desk = None
        self._envelope_base = self._buf_base
        self._confirmed_rel = 0
        self._fed_rel = 0
        self._tag_open_rel = None
        self._tag_close_rel = None
        self._tag_spans = []
        self._env_close_ends = []
        self._tail.clear()
        self._tail_base_rel = 0
        self._ns_live = []
        self._pending_decls = []
        self._element_depths = []

    def _drop_parser(self) -> None:
        self._parser = None
        self._desk = None
        self._tail.clear()
        self._tail_base_rel = 0
        self._ns_live = []
        self._pending_decls = []
        self._element_depths = []
        self._tag_spans = []
        self._env_close_ends = []

    def _append_tail(self, data: bytes) -> None:
        if not data:
            return
        self._tail.extend(data)
        overflow = len(self._tail) - _TAIL_WINDOW
        if overflow > 0:
            del self._tail[:overflow]
            self._tail_base_rel += overflow

    def _drive(self) -> bool:
        """只把 Expat 未见过的新字节喂入，再按已确认位置推进游标。"""
        parser = self._parser
        assert parser is not None
        buf = self._buf
        pos = self._buf_pos
        feed_base = self._buf_base - self._envelope_base
        new_start = self._fed_rel - feed_base
        fresh = bytes(buf[pos + new_start:])
        if not fresh:
            return False
        self._fed_rel += len(fresh)
        self._append_tail(fresh)
        self._scan_tag_markers(fresh, feed_base + new_start)
        try:
            parser.Parse(fresh, False)
        except _EnvelopeEnd:
            self._finish_envelope()
            return True
        except expat_mod.ExpatError as exc:
            rel = parser.CurrentByteIndex
            self.emit(ParseRefused(
                self._envelope_base,
                self._desk.envelope_id if self._desk else None,
                "XML_ERROR", expat_mod.ErrorString(exc.code),
                self._envelope_base + rel,
            ))
            self._advance(max(rel - feed_base + 1, 1))
            self._drop_parser()
            return True

        confirmed_rel = parser.CurrentByteIndex
        newly_confirmed = confirmed_rel - self._confirmed_rel
        self._confirmed_rel = confirmed_rel
        self._advance(newly_confirmed)
        return self._buf_pos >= len(self._buf)

    def _finish_envelope(self) -> None:
        """封套闭标签已处理：按驱动层记录的 '>' 位置收尾并交还扫描器。"""
        end_rel = (self._env_close_ends.pop(0)
                   if self._env_close_ends else self._tag_close_rel)
        if end_rel is None and self._parser is not None:
            end_rel = self._parser.CurrentByteIndex
        if end_rel is None:
            end_rel = self._fed_rel
        feed_base_rel = self._buf_base - self._envelope_base
        self._confirmed_rel = end_rel
        self._fed_rel = end_rel
        self._advance(end_rel - feed_base_rel)
        self._drop_parser()

    def _scan_tag_markers(self, fresh: bytes, fresh_base_rel: int) -> None:
        """记录标签边界（封套内相对偏移，跨块保留）。

        用 bytes.find 批量定位 '<' / '>'，避免逐字节 Python 循环。
        """
        open_rel = self._tag_open_rel
        n = len(fresh)
        cursor = 0
        while cursor < n:
            if open_rel is None:
                lt = fresh.find(b"<", cursor)
                if lt < 0:
                    break
                open_rel = fresh_base_rel + lt
                cursor = lt + 1
            gt = fresh.find(b">", cursor)
            if gt < 0:
                break
            close_rel = fresh_base_rel + gt
            self._tag_close_rel = close_rel + 1
            tag = self._slice_fed(open_rel, close_rel + 1)
            if b"</envelope" in tag:
                # 入队而非覆盖：同一缓冲可能含多个封套
                self._env_close_ends.append(close_rel + 1)
            stripped = tag.lstrip()
            if (not stripped.startswith(b"</")
                    and not stripped.startswith(b"<?")
                    and not stripped.startswith(b"<!--")):
                self._tag_spans.append((open_rel, close_rel + 1))
            open_rel = None
            cursor = gt + 1
        self._tag_open_rel = open_rel

    def _slice_fed(self, start_rel: int, end_rel: int) -> bytes:
        """从滚动尾窗取 [start_rel, end_rel)，单次切片，O(标签长度)。"""
        lo = start_rel - self._tail_base_rel
        hi = end_rel - self._tail_base_rel
        if lo < 0:
            lo = 0
        if hi > len(self._tail):
            hi = len(self._tail)
        return bytes(self._tail[lo:hi])

    # ---- Expat 回调 -----------------------------------------------------
    def _on_start_ns(self, prefix: Optional[str], uri: str) -> None:
        self._pending_decls.append((prefix, uri))

    def _on_start_elem(self, name: str, attrs: Dict[str, str]) -> None:
        parser = self._parser
        assert parser is not None
        if NS_SEP in name:
            uri, local = name.split(NS_SEP, 1)
        else:
            uri, local = None, name

        if self._tag_spans:
            rel_start, rel_end = self._tag_spans.pop(0)
        else:
            rel_start = (self._tag_open_rel if self._tag_open_rel is not None
                         else parser.CurrentByteIndex)
            rel_end = None
        prefix_used = self._lookup_prefix(uri) if uri else None
        qname = local if prefix_used is None else f"{prefix_used}:{local}"
        raw_tag = self._raw_tag_text(rel_start, rel_end)

        if local == namespaces.ENVELOPE_LOCAL and uri is None:
            self._desk = LoanDesk(
                attrs.get(namespaces.ATTR_ENVELOPE_ID),
                self._envelope_base, self.quotas, self.checkpoint, self.emit,
            )

        if self._desk is not None:
            self._desk.start_element(uri, local, qname, prefix_used, raw_tag,
                                     rel_start, attrs)

        self._element_depths.append(len(self._ns_live))
        self._ns_live.extend(self._pending_decls)
        self._pending_decls = []

    def _on_end_elem(self, name: str) -> None:
        parser = self._parser
        assert parser is not None
        if NS_SEP in name:
            uri, local = name.split(NS_SEP, 1)
        else:
            uri, local = None, name

        if self._element_depths:
            depth = self._element_depths.pop()
            while len(self._ns_live) > depth:
                self._ns_live.pop()

        if local == namespaces.ENVELOPE_LOCAL and uri is None:
            if self._desk is not None:
                end_rel = (self._env_close_ends[0]
                           if self._env_close_ends
                           else parser.CurrentByteIndex)
                self._desk.complete(end_rel)
            raise _EnvelopeEnd()
        if self._desk is not None:
            self._desk.end_element(local, uri, parser.CurrentByteIndex)

    def _on_chars(self, text: str) -> None:
        if self._desk is not None:
            self._desk.characters(text)

    # ---- 原文辅助 -------------------------------------------------------
    def _raw_tag_text(self, rel_start: int,
                      rel_end: Optional[int] = None) -> str:
        """从滚动尾窗取出标签原文（'<', 到 '>'）。"""
        lo = rel_start - self._tail_base_rel
        if lo < 0:
            return ""
        if rel_end is None:
            gt = self._tail.find(b">", lo)
            hi = gt + 1 if gt >= 0 else len(self._tail)
        else:
            hi = rel_end - self._tail_base_rel
        return bytes(self._tail[lo:hi]).decode("utf-8", "replace")

    def _lookup_prefix(self, uri: Optional[str]) -> Optional[str]:
        for prefix, bound in reversed(self._ns_live + self._pending_decls):
            if bound == uri:
                return prefix
        return None
