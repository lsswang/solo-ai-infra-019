"""参照实现：把每个封套当作完整 XML 文件独立完整解析。

与增量路径（Expat 事件驱动）刻意使用不同 API（xml.etree.ElementTree 的
iterparse 树遍历），两条路径的业务判定结果必须一一对应。仅用于本地校验，
不参与联机路径，因此不受联机 RSS 预算约束。
"""

from typing import Callable, Dict, List, Optional

import xml.etree.ElementTree as ET

from . import namespaces
from .checkpoint import Checkpoint
from .desk import QUOTA_EXHAUSTED, UNKNOWN_LIBRARY
from .events import (
    EnvelopeComplete,
    Held,
    OwnerResolved,
    PreviewObserved,
    Rejected,
    TagVisible,
)

Emit = Callable


def parse_envelope_file(path: str, envelope_id: Optional[str],
                        quotas: Dict[str, int],
                        checkpoint: Checkpoint,
                        emit: Emit,
                        base_offset: int = 0) -> Dict[str, int]:
    """完整解析单个封套文件，事件直接送入与流式路径相同的 emit。"""
    counts = {"records": 0, "held": 0, "rejected": 0, "previews": 0}
    for _event, elem in ET.iterparse(path, events=("start", "end")):
        tag = elem.tag
        if not isinstance(tag, str) or tag.startswith("?"):
            continue
        uri, local = _split(tag)

        if _event == "start":
            # ElementTree 不暴露 prefix：从原始标签名无法直接得到，
            # 参照路径只校验业务结果，qname 用 local 名即可
            qname = local
            emit(TagVisible(base_offset, envelope_id, qname, local, uri,
                            None, f"<{qname}>"))
            if local == namespaces.RECORD_LOCAL and uri:
                counts["records"] += 1
                lib = namespaces.lookup(uri)
                if lib is not None:
                    emit(OwnerResolved(base_offset, envelope_id,
                                       elem.get(namespaces.ATTR_RECORD_ID),
                                       lib.uri, lib.name, None))
            continue

        if local != namespaces.RECORD_LOCAL or not uri:
            continue

        record_id = elem.get(namespaces.ATTR_RECORD_ID)
        kind = elem.get(namespaces.ATTR_KIND, namespaces.KIND_RESERVE)
        title = _title_text(elem, uri)

        if not namespaces.is_known(uri):
            counts["rejected"] += 1
            emit(Rejected(base_offset, envelope_id, record_id, uri,
                          UNKNOWN_LIBRARY,
                          f"命名空间 {uri} 不在联盟名册内", title))
            elem.clear()
            continue
        if checkpoint.is_confirmed(uri, record_id):
            elem.clear()
            continue
        if kind == namespaces.KIND_PREVIEW:
            counts["previews"] += 1
            emit(PreviewObserved(base_offset, envelope_id, record_id,
                                 uri, title))
            elem.clear()
            continue

        remaining = quotas.get(uri, 0)
        if remaining <= 0:
            counts["rejected"] += 1
            emit(Rejected(base_offset, envelope_id, record_id, uri,
                          QUOTA_EXHAUSTED, f"登记馆 {uri} 余量为 0", title))
            checkpoint.confirm(uri, record_id)
            elem.clear()
            continue

        quotas[uri] = remaining - 1
        counts["held"] += 1
        emit(Held(base_offset, envelope_id, record_id, uri, title,
                  remaining - 1))
        checkpoint.confirm(uri, record_id)
        elem.clear()

    emit(EnvelopeComplete(base_offset, envelope_id, base_offset,
                          counts["records"], counts["held"],
                          counts["rejected"], counts["previews"]))
    if envelope_id is not None:
        checkpoint.mark_envelope(envelope_id)
    return counts


def _split(clark_tag: str) -> tuple:
    if clark_tag.startswith("{"):
        uri, local = clark_tag[1:].split("}", 1)
        return uri, local
    return None, clark_tag


def _title_text(record: ET.Element, record_uri: str) -> str:
    for child in record:
        uri, local = _split(child.tag if isinstance(child.tag, str) else "")
        if local == namespaces.TITLE_LOCAL and uri == record_uri:
            return "".join(child.itertext())
    return ""
