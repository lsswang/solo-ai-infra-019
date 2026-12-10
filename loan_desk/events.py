"""借阅台输出事件。

四类业务输出对应题目中的：
  TagVisible        标签可见（起始标签的结束符 '>' 抵达即可见，不必等封套结束）
  OwnerResolved     确切归属（按命名空间 URI 识别登记馆，而非前缀）
  Rejected          合法拒收（余量为零等业务原因；ParseRefused 为 XML 层拒收）
  EnvelopeComplete  完整封套结束位置（含截断恢复后的 EnvelopeTruncated）
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class StreamEvent:
    # 该事件对应标签结束符在完整字节流中的绝对偏移（'<' 的位置）
    offset: int
    envelope_id: Optional[str]


@dataclass(frozen=True)
class TagVisible(StreamEvent):
    """起始标签在其 '>' 抵达时立即可见。local 为去前缀的本地名。"""

    qname: str
    local: str
    uri: Optional[str]
    prefix_used: Optional[str]
    # 标签文本本身（含 '<' 与 '>'），用于断言跨段标签可见
    raw_tag: str
    kind: str = field(default="tag-visible", compare=False)


@dataclass(frozen=True)
class OwnerResolved(StreamEvent):
    """登记馆由命名空间 URI 唯一确认；同一 URI 的不同前缀归一为同一馆。"""

    record_id: str
    owner_uri: str
    owner_name: str
    prefix_used: Optional[str]
    kind: str = field(default="owner-resolved", compare=False)


@dataclass(frozen=True)
class Held(StreamEvent):
    """合法留书：归属已确认且该馆余量充足，余量被扣减一次。"""

    record_id: str
    owner_uri: str
    title: str
    remaining: int
    kind: str = field(default="held", compare=False)


@dataclass(frozen=True)
class PreviewObserved(StreamEvent):
    """书目预览：完整解析、可查询，但从不视作留书，不扣余量。"""

    record_id: str
    owner_uri: str
    title: str
    kind: str = field(default="preview", compare=False)


@dataclass(frozen=True)
class Rejected(StreamEvent):
    """业务层合法拒收，带可机读原因码，且不影响其他馆的余量。"""

    record_id: Optional[str]
    owner_uri: Optional[str]
    reason: str
    detail: str
    title: Optional[str] = None
    kind: str = field(default="rejected", compare=False)


@dataclass(frozen=True)
class EnvelopeComplete(StreamEvent):
    """完整封套：给出结束标签 '>' 的绝对偏移（封套尾部抵达位置）。"""

    end_offset: int  # 闭标签 '>' 的下一字节偏移（即结束位置，exclusive）
    records: int
    held: int
    rejected: int
    previews: int
    kind: str = field(default="envelope-complete", compare=False)


@dataclass(frozen=True)
class EnvelopeTruncated(StreamEvent):
    """缺尾恢复：当前封套未闭合即断开，已确认身份仍保留，待重放。"""

    parsed_bytes: int
    records: int
    kind: str = field(default="envelope-truncated", compare=False)


@dataclass(frozen=True)
class ParseRefused(StreamEvent):
    """XML 层合法拒收（如未知实体、结构错误、未知登记馆命名空间）。"""

    reason: str
    detail: str
    fatal_offset: int
    kind: str = field(default="parse-refused", compare=False)


def as_dict(ev: StreamEvent) -> Dict[str, Any]:
    d = dict(ev.__dict__)
    d["kind"] = ev.kind
    return d
