#!/usr/bin/env python3
"""借阅台联机/重放运行器（仅本地数据）。

用法：
  python -m bin.runner stream --data DIR --block 1 [--checkpoint CP.json] [--events]
  python -m bin.runner replay --data DIR --block 8192 --checkpoint CP.json
  python -m bin.runner full   --data DIR [--checkpoint CP.json]
流数据目录内：
  NNN-envelope.xml        正常封套（按文件名排序）
  NNN-envelope.part       与同名 .xml 配对的缺尾片段（断点前字节）
重放时 .part 先送、reconnect()，再送完整 .xml；重发字节计入 repeated_bytes。
"""

import argparse
import glob
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loan_desk import Checkpoint, StreamParser, namespaces  # noqa: E402
from loan_desk.events import StreamEvent, as_dict  # noqa: E402
from loan_desk.reference import parse_envelope_file  # noqa: E402


def default_quotas() -> Dict[str, int]:
    quotas = {namespaces.ALPHA.uri: 4, namespaces.BETA.uri: 2}
    for lib in namespaces.BENCH_LIBRARIES:
        quotas[lib.uri] = 600
    return quotas


def list_jobs(data_dir: str) -> List[Tuple[str, str, str]]:
    """返回 [(envelope_id, part_path|'', full_path)]。"""
    jobs = []
    for full in sorted(glob.glob(os.path.join(data_dir, "*.xml"))):
        base = full[:-4]
        part = base + ".part"
        env_id = os.path.basename(base).split("-", 1)[-1]
        jobs.append((env_id, part if os.path.exists(part) else "", full))
    return jobs


def run_stream(data_dir: str, block: int, cp_path: str,
               collect_events: bool = False) -> dict:
    checkpoint = Checkpoint(cp_path)
    events: List[StreamEvent] = []
    first_latency: List[Optional[float]] = [None]
    start = time.perf_counter()

    def emit(ev: StreamEvent) -> None:
        if first_latency[0] is None and ev.kind == "tag-visible":
            first_latency[0] = time.perf_counter() - start
        if collect_events:
            events.append(ev)

    parser = StreamParser(default_quotas(), checkpoint, emit)

    def feed_bytes(data: bytes) -> None:
        for i in range(0, len(data), block):
            parser.feed(data[i:i + block])

    repeated_bytes = 0
    truncations = 0
    for _env_id, part, full in list_jobs(data_dir):
        if part:
            feed_bytes(open(part, "rb").read())
            parser.reconnect()
            truncations += 1
            repeated_bytes += os.path.getsize(full)
        feed_bytes(open(full, "rb").read())
    parser.close()
    checkpoint.flush()

    result = {
        "mode": "stream",
        "block": block,
        "envelopes": len(list_jobs(data_dir)),
        "truncations": truncations,
        "repeated_bytes": repeated_bytes,
        "first_tag_visible_seconds": first_latency[0],
        "elapsed_seconds": time.perf_counter() - start,
        "confirmed_records": len(checkpoint),
    }
    if collect_events:
        result["events"] = [as_dict(ev) for ev in events]
    return result


def run_replay(data_dir: str, block: int, cp_path: str) -> dict:
    """重进程重放：检查点已存在，事件与余量都不得重复。"""
    before = Checkpoint(cp_path)
    result = run_stream(data_dir, block, cp_path)
    after = Checkpoint(cp_path)
    result["mode"] = "replay"
    result["confirmed_before"] = len(before)
    result["confirmed_after"] = len(after)
    result["new_confirmations"] = len(after) - len(before)
    return result


def run_full(data_dir: str, cp_path: str, collect_events: bool = True) -> dict:
    """参照路径：逐文件完整解析（独立 ElementTree 实现）。"""
    checkpoint = Checkpoint(cp_path)
    events: List[StreamEvent] = []
    quotas = default_quotas()
    start = time.perf_counter()
    for env_id, _part, full in list_jobs(data_dir):
        parse_envelope_file(full, env_id, quotas, checkpoint, events.append)
    checkpoint.flush()
    result = {
        "mode": "full",
        "envelopes": len(list_jobs(data_dir)),
        "elapsed_seconds": time.perf_counter() - start,
        "confirmed_records": len(checkpoint),
    }
    if collect_events:
        result["events"] = [as_dict(ev) for ev in events]
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("stream", "replay", "full"))
    ap.add_argument("--data", required=True)
    ap.add_argument("--block", type=int, default=8192)
    ap.add_argument("--checkpoint", default="")
    ap.add_argument("--events", action="store_true")
    args = ap.parse_args(argv)

    if args.mode == "stream":
        result = run_stream(args.data, args.block, args.checkpoint,
                            collect_events=args.events)
    elif args.mode == "replay":
        result = run_replay(args.data, args.block, args.checkpoint)
    else:
        result = run_full(args.data, args.checkpoint, args.events)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
