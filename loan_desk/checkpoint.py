"""已确认身份的持久化检查点。

缺尾恢复 / 重进程重放时，已确认（留书或合法拒收）的记录不再重复：
不重复事件、不重复扣减余量。预览不构成留书，也不进入确认集合。
状态以 UTF-8 JSON 落本机磁盘，仅本地数据。
"""

import json
import os
from typing import Dict, Iterable, Optional, Set, Tuple


class Checkpoint:
    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._confirmed: Set[Tuple[str, str]] = set()  # (owner_uri, record_id)
        self._envelopes: Set[str] = set()
        self._by_record: Dict[str, Tuple[str, str]] = {}
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
            for owner, rid in blob.get("confirmed", []):
                key = (owner, rid)
                self._confirmed.add(key)
                self._by_record[rid] = key
            self._envelopes.update(blob.get("envelopes", []))

    def is_confirmed(self, owner_uri: str, record_id: str) -> bool:
        return (owner_uri, record_id) in self._confirmed

    def replay_owner(self, record_id: str) -> Optional[str]:
        """重放时记录自身不携带旧归属，用检查点还原真实归属。"""
        key = self._by_record.get(record_id)
        return key[0] if key else None

    def confirm(self, owner_uri: str, record_id: str) -> None:
        self._confirmed.add((owner_uri, record_id))
        self._by_record[record_id] = (owner_uri, record_id)

    def envelope_done(self, envelope_id: str) -> bool:
        return envelope_id in self._envelopes

    def mark_envelope(self, envelope_id: str) -> None:
        self._envelopes.add(envelope_id)

    def flush(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        blob = {
            "confirmed": sorted(self._confirmed),
            "envelopes": sorted(self._envelopes),
        }
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(blob, fh, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    def __len__(self) -> int:
        return len(self._confirmed)
