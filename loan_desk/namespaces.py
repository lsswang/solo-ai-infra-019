"""图书联盟登记馆名册。

身份以命名空间 URI 为准，前缀只是简称：
  * 不同前缀绑定同一 URI -> 同一馆；
  * 同一前缀在子段重新声明 -> 按 URI 改指他馆；
  * 默认命名空间（无前缀）切换同理。
"""

from dataclasses import dataclass
from typing import Dict, Optional


@dataclass(frozen=True)
class Library:
    uri: str
    name: str


# 功能测试中的两个馆
ALPHA = Library("urn:loan:alpha", "甲馆")
BETA = Library("urn:loan:beta", "乙馆")

# 基准中的 20 个馆
BENCH_LIBRARIES = [
    Library(f"urn:loan:lib{idx:02d}", f"联盟第{idx:02d}馆") for idx in range(20)
]

_REGISTRY: Dict[str, Library] = {lib.uri: lib for lib in (ALPHA, BETA, *BENCH_LIBRARIES)}


def lookup(uri: Optional[str]) -> Optional[Library]:
    if uri is None:
        return None
    return _REGISTRY.get(uri)


def is_known(uri: Optional[str]) -> bool:
    return uri is not None and uri in _REGISTRY


# 借阅命名空间下的本地名
ENVELOPE_LOCAL = "envelope"
RECORD_LOCAL = "record"
TITLE_LOCAL = "title"

ENVELOPE_TAG = "envelope"  # 无命名空间的顶层封套壳
ATTR_ENVELOPE_ID = "id"
ATTR_RECORD_ID = "id"
ATTR_KIND = "kind"
KIND_RESERVE = "reserve"
KIND_PREVIEW = "preview"
