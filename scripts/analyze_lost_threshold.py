#!/usr/bin/env python3
"""目标丢失阈值分析 —— 统计同一目标相邻有效观测的间隔。

【为什么要有这个脚本】
M7 的「目标丢失」规则需要一个**有依据的阈值**。
拍脑袋定 30 s 的话，第一个跑起来就会误报 ——
水面目标的正常观测间隔本身就可能到 20~70 s。

【口径】
「相邻有效观测」= 同一 target_id 的**连续两条**观测之间的时间差。
按数据来源分别统计，因为水面（水上）与水下（水下）的
更新频率差了两个数量级：
  · 水面 R01 雷达：秒级
  · 水面 A01 AIS：十几秒到上百秒
  · 水下 S01/S02/S03：亚秒级

【输出】
每个 (目标, 源) 的间隔分布，以及按源的汇总。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pct(sorted_vals: List[float], p: float) -> float:
    """取百分位（不依赖 numpy）。"""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * p))
    return sorted_vals[idx]


def main() -> int:
    ap = argparse.ArgumentParser(description="目标丢失阈值分析")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--dataset", default="mtdsp_0305")
    ap.add_argument("--threshold", type=float, default=30.0, help="候选阈值（秒）")
    args = ap.parse_args()

    url = f"{args.base_url}/api/snapshot?dataset={args.dataset}&t=0"
    with urllib.request.urlopen(url, timeout=240) as resp:
        bundle = json.loads(resp.read().decode("utf-8"))

    # --- 按 (target_id, source_id) 收集观测时刻 ---
    #
    # 【为什么按源分开统计】
    # 同一个目标可能被雷达和 AIS 同时观测，
    # 两者的采样率完全不同。
    # 混在一起算「相邻观测间隔」，得到的是**源之间的**间隔，
    # 而「这个目标还有多久没被看到」应该看**最新那次观测**
    # 距现在多久 —— 也就是合并所有源后的间隔。
    # 所以两套都要统计：
    #   · 按源 —— 用来定各源的「正常更新频率」
    #   · 合并 —— 用来定「目标丢失」的判定基准
    per_source: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    per_target: Dict[str, List[int]] = defaultdict(list)
    target_domain: Dict[str, str] = {}

    for tr in bundle.get("tracks") or []:
        gid = tr["global_track_id"]
        sid = tr["source_id"]
        for s in tr.get("samples") or []:
            t = s.get("time_ms")
            if t is None:
                continue
            per_source[(gid, sid)].append(t)
            per_target[gid].append(t)

    for t in bundle.get("targets") or []:
        target_domain[t["global_track_id"]] = t.get("domain", "surface")

    print("=" * 78)
    print("  目标观测间隔分析")
    print("=" * 78)
    print(f"  数据集：{args.dataset}")
    print(f"  候选阈值：{args.threshold:.0f} s")
    print()

    # --- 按源统计 ---
    print("【按源】相邻观测间隔（秒）")
    print(f"  {'目标':<8}{'源':<6}{'域':<12}{'样本':>7}{'中位':>8}{'P90':>8}{'P99':>8}{'最大':>9}")
    print("  " + "-" * 74)

    by_source_agg: Dict[str, List[float]] = defaultdict(list)
    for (gid, sid), times in sorted(per_source.items()):
        times.sort()
        gaps = [(times[i + 1] - times[i]) / 1000.0 for i in range(len(times) - 1)]
        if not gaps:
            continue
        by_source_agg[sid].extend(gaps)
        g = sorted(gaps)
        print(
            f"  {gid:<8}{sid:<6}{target_domain.get(gid, '?'):<12}"
            f"{len(times):>7}{statistics.median(g):>8.2f}{pct(g, 0.90):>8.2f}"
            f"{pct(g, 0.99):>8.2f}{max(g):>9.2f}"
        )

    print()
    print("【按源汇总】")
    print(f"  {'源':<8}{'间隔数':>8}{'中位':>8}{'P90':>8}{'P99':>8}{'最大':>9}")
    print("  " + "-" * 48)
    for sid, gaps in sorted(by_source_agg.items()):
        g = sorted(gaps)
        print(
            f"  {sid:<8}{len(g):>8}{statistics.median(g):>8.2f}"
            f"{pct(g, 0.90):>8.2f}{pct(g, 0.99):>8.2f}{max(g):>9.2f}"
        )

    # --- 合并统计 ---
    print()
    print("【按目标合并所有源】相邻观测间隔（秒）")
    print(f"  {'目标':<8}{'域':<12}{'样本':>7}{'中位':>8}{'P90':>8}{'最大':>9}{'>阈值间隔数':>12}")
    print("  " + "-" * 62)
    all_gaps: List[float] = []
    for gid, times in sorted(per_target.items()):
        times.sort()
        # 去重 —— 同一时刻多条源同时观测不该算成「间隔 0」
        uniq = sorted(set(times))
        gaps = [(uniq[i + 1] - uniq[i]) / 1000.0 for i in range(len(uniq) - 1)]
        if not gaps:
            continue
        all_gaps.extend(gaps)
        g = sorted(gaps)
        over = sum(1 for x in gaps if x > args.threshold)
        print(
            f"  {gid:<8}{target_domain.get(gid, '?'):<12}{len(uniq):>7}"
            f"{statistics.median(g):>8.2f}{pct(g, 0.90):>8.2f}{max(g):>9.2f}{over:>12}"
        )

    if all_gaps:
        g = sorted(all_gaps)
        print()
        print(f"  全体：n={len(g)} 中位={statistics.median(g):.2f}s "
              f"P90={pct(g,0.9):.2f}s P99={pct(g,0.99):.2f}s 最大={max(g):.2f}s")
        over = sum(1 for x in g if x > args.threshold)
        print(f"  超过 {args.threshold:.0f}s 的间隔：{over} / {len(g)} "
              f"({over * 100.0 / len(g):.1f}%)")

    # --- 结论建议 ---
    print()
    print("=" * 78)
    print("  阈值建议")
    print("=" * 78)
    surface_gaps: List[float] = []
    underwater_gaps: List[float] = []
    for gid, times in per_target.items():
        uniq = sorted(set(times))
        gaps = [(uniq[i + 1] - uniq[i]) / 1000.0 for i in range(len(uniq) - 1)]
        if target_domain.get(gid) == "underwater":
            underwater_gaps.extend(gaps)
        else:
            surface_gaps.extend(gaps)

    for name, gaps in (("水面", surface_gaps), ("水下", underwater_gaps)):
        if not gaps:
            continue
        g = sorted(gaps)
        p99 = pct(g, 0.99)
        print(f"  {name}：中位 {statistics.median(g):.2f}s  P99 {p99:.2f}s  最大 {max(g):.2f}s")
        print(f"        建议阈值 = P99 × 1.5 ≈ {p99 * 1.5:.0f}s（留 50% 余量，避免误报）")

    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
