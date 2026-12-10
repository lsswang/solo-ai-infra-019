#!/usr/bin/env python3
"""性能基准：1.8 万标签、20 馆、长文字 ≤4096 B、每流断三回。

约束（题目）：
  * 块大小 1 B 与 8192 B 各跑三个回合，单轮交接 ≤ 23 s；
  * RSS 沿本进程采样，峰值 ≤ 100 MiB。
输出：首次标签可见时间、合法恢复的重复读取字节、各轮耗时、RSS 峰值。
"""

import argparse
import json
import os
import random
import sys
import tempfile
import threading
import time
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loan_desk import Checkpoint, StreamParser, namespaces  # noqa: E402
from loan_desk.datagen import BenchmarkSpec, choose_cuts  # noqa: E402


def rss_bytes() -> int:
    """本进程当前 RSS（Linux /proc，本地采样，无第三方依赖）。"""
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    try:
        import resource
        # ru_maxrss 在 Linux 上单位为 KiB
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except (ImportError, AttributeError):
        return 0


class RssSampler:
    """后台线程定时采样本进程 RSS，热路径零开销。"""

    def __init__(self, interval: float = 0.05):
        self.peak = rss_bytes()
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            current = rss_bytes()
            if current > self.peak:
                self.peak = current

    def sample(self) -> None:
        """兼容旧接口：立即采一次。"""
        current = rss_bytes()
        if current > self.peak:
            self.peak = current

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)
        self.sample()


def build_jobs(spec: BenchmarkSpec, rng: random.Random
               ) -> List[Tuple[str, bytes, List[int]]]:
    """返回 [(envelope_id, blob, cuts)]；选 3 个封套各断 3 回。"""
    envelopes = spec.build_envelopes()
    jobs = []
    cut_targets = set(rng.sample(range(len(envelopes)), 3))
    for idx, (env_id, blob) in enumerate(envelopes):
        cuts = choose_cuts(blob, rng, 3) if idx in cut_targets else []
        jobs.append((env_id, blob, cuts))
    return jobs


def run_round(jobs, block: int, quotas: Dict[str, int],
              cp_path: str, sampler: RssSampler) -> dict:
    checkpoint = Checkpoint(cp_path)
    first_latency: List = [None]
    repeated_bytes = 0
    truncations = 0
    start = time.perf_counter()

    def emit(ev) -> None:
        if first_latency[0] is None and ev.kind == "tag-visible":
            first_latency[0] = time.perf_counter() - start

    parser = StreamParser(quotas, checkpoint, emit)

    def feed(data: bytes) -> None:
        for i in range(0, len(data), block):
            parser.feed(data[i:i + block])

    for _env_id, blob, cuts in jobs:
        if cuts:
            # 每次断开：先送缺尾片段，reconnect 后再从封套头重发
            for cut in cuts:
                feed(blob[:cut])
                parser.reconnect()
                truncations += 1
                feed(blob)
                repeated_bytes += len(blob)  # 合法恢复的重发字节
        else:
            feed(blob)
    parser.close()
    sampler.stop()
    checkpoint.flush()

    return {
        "block_bytes": block,
        "elapsed_seconds": time.perf_counter() - start,
        "first_tag_visible_seconds": first_latency[0],
        "truncations": truncations,
        "repeated_bytes": repeated_bytes,
        "confirmed_records": len(checkpoint),
        "rss_peak_bytes": sampler.peak,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    rng = random.Random(args.seed)
    spec = BenchmarkSpec(seed=args.seed)
    jobs = build_jobs(spec, rng)
    total_bytes = sum(len(blob) for _id, blob, _c in jobs)
    start_tags = sum(
        blob.count(b"<") - blob.count(b"</")
        for _id, blob, _c in jobs)

    report = {
        "libraries": len(spec.libraries),
        "start_tags": start_tags,
        "envelopes": len(jobs),
        "total_bytes": total_bytes,
        "max_title_bytes": spec.max_title_bytes,
        "rounds": [],
    }

    with tempfile.TemporaryDirectory() as tmp:
        for block in (1, 8192):
            for rnd in range(args.rounds):
                # 每回合独立余量与检查点，保证三回合条件一致
                quotas = dict(spec.quotas)
                cp_path = os.path.join(tmp, f"cp-{block}-{rnd}.json")
                sampler = RssSampler()
                result = run_round(jobs, block, quotas, cp_path, sampler)
                result["round_index"] = rnd + 1
                report["rounds"].append(result)

    rss_peak = max(r["rss_peak_bytes"] for r in report["rounds"])
    report["rss_peak_bytes"] = rss_peak
    report["rss_peak_mib"] = round(rss_peak / (1024 ** 2), 2)
    report["all_within_23s"] = all(
        r["elapsed_seconds"] <= 23.0 for r in report["rounds"])
    report["rss_within_100mib"] = rss_peak <= 100 * 1024 ** 2

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0 if (report["all_within_23s"]
                 and report["rss_within_100mib"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
