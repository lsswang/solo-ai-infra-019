"""借阅台：按登记馆余量决定留书 / 拒收，预览不留书。"""

from typing import Callable, Dict, List, Optional

from . import namespaces
from .checkpoint import Checkpoint
from .events import (
    EnvelopeComplete,
    EnvelopeTruncated,
    Held,
    OwnerResolved,
    PreviewObserved,
    Rejected,
    StreamEvent,
    TagVisible,
)

QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
UNKNOWN_LIBRARY = "UNKNOWN_LIBRARY"

Emit = Callable[[StreamEvent], None]


class LoanDesk:
    """单个封套的状态机，支持嵌套 record（同前缀子段改指他馆）。"""

    def __init__(self, envelope_id: Optional[str], base_offset: int,
                 quotas: Dict[str, int], checkpoint: Checkpoint, emit: Emit):
        self.envelope_id = envelope_id
        self.base_offset = base_offset          # 封套 '<' 在全局流中的绝对偏移
        self.quotas = quotas                    # 各馆余量（本进程内可变）
        self.checkpoint = checkpoint
        self.emit = emit

        # 元素栈: (uri, local)
        self._stack: List[tuple] = []
        # 记录栈（嵌套时外层记录挂起，内层先结算）
        self._records: List[dict] = []
        self._counts = {"records": 0, "held": 0, "rejected": 0, "previews": 0}
        # 封套级幂等：整个封套已确认后重放，不重复任何业务事件/扣减
        self._envelope_seen = (
                envelope_id is not None
                and checkpoint.envelope_done(envelope_id))

    # ---- 标签可见 -------------------------------------------------------
    def start_element(self, uri: Optional[str], local: str, qname: str,
                      prefix_used: Optional[str], raw_tag: str,
                      rel_offset: int, attrs: Dict[str, str]) -> None:
        offset = self.base_offset + rel_offset
        self.emit(TagVisible(offset, self.envelope_id, qname, local, uri,
                             prefix_used, raw_tag))
        self._stack.append((uri, local))

        if local == namespaces.RECORD_LOCAL and uri is not None:
            self._begin_record(uri, prefix_used, offset, attrs)

    def end_element(self, local: str, uri: Optional[str],
                    end_rel_offset: int) -> None:
        self._stack.pop()
        if not self._records:
            return
        current = self._records[-1]
        if local == namespaces.TITLE_LOCAL and uri == current["uri"]:
            current["title"] = "".join(current["title_parts"])
            current["title_parts"] = []
        elif local == namespaces.RECORD_LOCAL and uri == current["uri"]:
            self._finish_record(self._records.pop())

    def characters(self, text: str) -> None:
        if self._records and self._in_current_title():
            self._records[-1]["title_parts"].append(text)

    def _in_current_title(self) -> bool:
        current = self._records[-1]
        for uri, local in reversed(self._stack):
            if local == namespaces.RECORD_LOCAL:
                return False
            if local == namespaces.TITLE_LOCAL and uri == current["uri"]:
                return True
        return False

    # ---- 记录与归属 -----------------------------------------------------
    def _begin_record(self, uri: str, prefix_used: Optional[str],
                      offset: int, attrs: Dict[str, str]) -> None:
        self._counts["records"] += 1
        self._records.append({
            "id": attrs.get(namespaces.ATTR_RECORD_ID),
            "uri": uri,
            "prefix": prefix_used,
            "kind": attrs.get(namespaces.ATTR_KIND, namespaces.KIND_RESERVE),
            "title": "",
            "title_parts": [],
            "offset": offset,
        })
        lib = namespaces.lookup(uri)
        if lib is not None and not self._envelope_seen:
            self.emit(OwnerResolved(offset, self.envelope_id,
                                    self._records[-1]["id"], lib.uri,
                                    lib.name, prefix_used))

    def _finish_record(self, rec: dict) -> None:
        owner_uri = rec["uri"]
        record_id = rec["id"]
        title = rec["title"]
        offset = rec["offset"]

        # 封套已确认后的整封套重放：标签仍可见，但不重复业务事件/扣减
        if self._envelope_seen:
            return

        if not namespaces.is_known(owner_uri):
            self._counts["rejected"] += 1
            self.emit(Rejected(offset, self.envelope_id, record_id, owner_uri,
                               UNKNOWN_LIBRARY,
                               f"命名空间 {owner_uri} 不在联盟名册内", title))
            return

        # 重放：检查点已确认的身份不重复留书、不重复扣余量
        if self.checkpoint.is_confirmed(owner_uri, record_id):
            return

        if rec["kind"] == namespaces.KIND_PREVIEW:
            self._counts["previews"] += 1
            self.emit(PreviewObserved(offset, self.envelope_id, record_id,
                                      owner_uri, title))
            return

        remaining = self.quotas.get(owner_uri, 0)
        if remaining <= 0:
            self._counts["rejected"] += 1
            self.emit(Rejected(offset, self.envelope_id, record_id, owner_uri,
                               QUOTA_EXHAUSTED,
                               f"登记馆 {owner_uri} 余量为 0", title))
            self.checkpoint.confirm(owner_uri, record_id)
            return

        self.quotas[owner_uri] = remaining - 1
        self._counts["held"] += 1
        self.emit(Held(offset, self.envelope_id, record_id, owner_uri, title,
                       remaining - 1))
        self.checkpoint.confirm(owner_uri, record_id)

    # ---- 封套收尾 -------------------------------------------------------
    def complete(self, end_rel_exclusive: int) -> Optional[EnvelopeComplete]:
        if self._envelope_seen:
            # 已确认封套的重放：不重复完成事件，仅交还解析器
            return None
        ev = EnvelopeComplete(
            self.base_offset, self.envelope_id,
            self.base_offset + end_rel_exclusive,
            self._counts["records"], self._counts["held"],
            self._counts["rejected"], self._counts["previews"],
        )
        if self.envelope_id is not None:
            self.checkpoint.mark_envelope(self.envelope_id)
        self.emit(ev)
        return ev

    def truncate(self, parsed_rel_bytes: int) -> EnvelopeTruncated:
        ev = EnvelopeTruncated(self.base_offset, self.envelope_id,
                               parsed_rel_bytes, self._counts["records"])
        self.emit(ev)
        return ev

    @property
    def counts(self) -> dict:
        return dict(self._counts)
