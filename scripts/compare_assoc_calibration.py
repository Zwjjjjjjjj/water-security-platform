#!/usr/bin/env python3
"""A 阶段对照：标定前（模块默认值） vs 标定后（calibration.json）。

【对照的三件事】
① 同一批候选对的空间残差 —— 逐对比较 median_m
② 关联三态变化 —— 哪些配对状态变了，为什么变（门限）
③ 时间残差 dt —— 同一候选对在标定前后是否一致

【为什么要逐对核对，而不是看中位数】
中位数会把「配对集合变了」这件事藏起来：
集合变了，中位数可能反而变小，看起来像「精度提升」。
必须逐对核对才能说清「哪些配对变了、为什么变」。

【口径】
· 基线 = services/target_standardization/output/system/association/mtdsp_0305
        （associate.py 模块默认值跑出来的正式产物）
· 对照 = /tmp/assoc_A_calib（显式传 calibration.json 的值）
· 两者用**同一批原始数据**与**同一套门限**（门限是常量，不随 bias 变）
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]

BASELINE = ROOT / "services/target_standardization/output/system/association/mtdsp_0305"
CANDIDATE = Path("/tmp/assoc_A_calib")

GATES = {
    "radar_ais": 200.0,
    "optical_ais": 300.0,
    "radar_optical": 600.0,
}
PAIR_LABELS = ("radar_ais", "optical_ais", "radar_optical")

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"


def read_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def key_of(row: Dict[str, str]) -> Tuple[str, str]:
    return (row.get("track_a", ""), row.get("track_b", ""))


def fnum(v: Optional[str]) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def load_pairs(d: Path, label: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """读某个 label 的 accepted/rejected CSV，归并成一个 dict。"""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for rec in read_csv(d / f"{label}_accepted.csv"):
        out[key_of(rec)] = {"status": "accepted", "row": rec}
    for rec in read_csv(d / f"{label}_rejected.csv"):
        k = key_of(rec)
        if k in out:
            continue
        out[k] = {"status": "rejected", "row": rec}
    return out


def main() -> int:
    print("=" * 78)
    print(f"{BOLD}A 阶段对照：标定前（模块默认值） vs 标定后（calibration.json）{RESET}")
    print("=" * 78)

    calib = json.loads((ROOT / "config/datasets/mtdsp_0305/calibration.json").read_text(encoding="utf-8"))
    base_bias = {"optical": 5.5, "radar": -2.4}   # associate.py 模块默认值
    cal_bias = calib["bias_deg"]

    print(f"\n{BOLD}参数差异{RESET}")
    print(f"  optical_bias_deg:  基线 {base_bias['optical']:+.2f}°  →  对照 {cal_bias['optical']:+.2f}°"
          f"   (Δ {cal_bias['optical'] - base_bias['optical']:+.3f}°)")
    print(f"  radar_bias_deg:    基线 {base_bias['radar']:+.2f}°  →  对照 {cal_bias['radar']:+.2f}°"
          f"   (Δ {cal_bias['radar'] - base_bias['radar']:+.3f}°)")
    print(f"  门限（两侧相同）: radar_ais {GATES['radar_ais']:.0f}m / "
          f"optical_ais {GATES['optical_ais']:.0f}m / radar_optical {GATES['radar_optical']:.0f}m")

    summary: Dict[str, Any] = {}

    for label in PAIR_LABELS:
        gate = GATES[label]
        print(f"\n{'-' * 78}")
        print(f"{BOLD}【{label}】  门限 {gate:.0f} m{RESET}")
        print(f"{'-' * 78}")

        base = load_pairs(BASELINE, label)
        cand = load_pairs(CANDIDATE, label)

        base_acc = {k for k, v in base.items() if v["status"] == "accepted"}
        cand_acc = {k for k, v in cand.items() if v["status"] == "accepted"}
        all_keys = sorted(set(base) | set(cand))

        print(f"\n  {BOLD}① 空间残差（逐对，median_m）{RESET}")
        print(f"  {'配对':<50} {'基线':>9} {'对照':>9} {'Δ':>8}  状态")
        changed_status = []
        for k in all_keys:
            b = base.get(k)
            c = cand.get(k)
            bs = b["status"] if b else "不存在"
            cs = c["status"] if c else "不存在"
            bm = fnum(b["row"].get("median_m")) if b else None
            cm = fnum(c["row"].get("median_m")) if c else None
            if bs != cs:
                changed_status.append((k, bs, cs))
            if bm is None and cm is None:
                continue
            bm_s = f"{bm:.1f}" if bm is not None else "—"
            cm_s = f"{cm:.1f}" if cm is not None else "—"
            d_s = f"{cm - bm:+.1f}" if (bm is not None and cm is not None) else "—"
            pair = f"{k[0]} ↔ {k[1]}"
            color = RED if bs != cs else ""
            reset = RESET if color else ""
            print(f"  {pair:<50} {bm_s:>9} {cm_s:>9} {d_s:>8}  {color}{bs} → {cs}{reset}")

        print(f"\n  {BOLD}② 关联三态变化{RESET}")
        if not changed_status:
            print(f"    {GREEN}无状态变化 —— accepted 集合完全一致{RESET}")
        else:
            for k, bs, cs in changed_status:
                print(f"    {RED}✗{RESET} {k[0]} ↔ {k[1]}: {bs} → {cs}")
                crow = cand.get(k, {}).get("row", {})
                brow = base.get(k, {}).get("row", {})
                cm = fnum(crow.get("median_m"))
                bm = fnum(brow.get("median_m"))
                if cm is not None:
                    if cs == "accepted":
                        print(f"        对照残差 {cm:.1f} m ≤ 门限 {gate:.0f} m → 过门限")
                    else:
                        print(f"        对照残差 {cm:.1f} m > 门限 {gate:.0f} m → 淘汰")
                if bm is not None and cm is not None:
                    print(f"        基线残差 {bm:.1f} m（距门限 {bm - gate:+.1f} m）"
                          f" → 对照 {cm:.1f} m（距门限 {cm - gate:+.1f} m）")
                if crow.get("reason"):
                    print(f"        落选原因：{crow['reason']}")

        print(f"\n  accepted 集合: 基线 {len(base_acc)} 对 → 对照 {len(cand_acc)} 对")
        removed = base_acc - cand_acc
        added = cand_acc - base_acc
        for k in sorted(removed):
            bm = fnum(base.get(k, {}).get("row", {}).get("median_m"))
            cm = fnum(cand.get(k, {}).get("row", {}).get("median_m"))
            txt = f"  基线 {bm:.1f} m → 对照 {cm:.1f} m" if (bm is not None and cm is not None) else ""
            print(f"    {RED}被淘汰{RESET} · {k[0]} ↔ {k[1]}{txt}")
        for k in sorted(added):
            bm = fnum(base.get(k, {}).get("row", {}).get("median_m"))
            cm = fnum(cand.get(k, {}).get("row", {}).get("median_m"))
            txt = f"  基线 {bm:.1f} m → 对照 {cm:.1f} m" if (bm is not None and cm is not None) else ""
            print(f"    {GREEN}被放行{RESET} · {k[0]} ↔ {k[1]}{txt}")
        if not removed and not added:
            print(f"    {DIM}（集合无增删）{RESET}")

        summary[label] = {
            "gate_m": gate,
            "base_accepted": len(base_acc),
            "cand_accepted": len(cand_acc),
            "removed": [list(k) for k in sorted(removed)],
            "added": [list(k) for k in sorted(added)],
            "changed_status": [[list(k), bs, cs] for k, bs, cs in changed_status],
        }

    # ③ dt
    print(f"\n{'-' * 78}")
    print(f"{BOLD}【③ 时间残差 dt】{RESET}")
    print(f"{'-' * 78}")
    print("  dt 由 services/api/adapters/pair_dt.py 从**原始航迹 CSV** 复算，")
    print("  与 bias（空间偏差补偿）无关 —— 同一配对的 dt 在标定前后应完全一致。")
    print("  但若 accepted 集合变了，集合的 dt 汇总统计会随之变化。")
    print()

    base_all = set()
    cand_all = set()
    for label in PAIR_LABELS:
        for k, v in load_pairs(BASELINE, label).items():
            if v["status"] == "accepted":
                base_all.add((label, k))
        for k, v in load_pairs(CANDIDATE, label).items():
            if v["status"] == "accepted":
                cand_all.add((label, k))

    print(f"  用于 dt 汇总的配对: 基线 {len(base_all)} 对 / 对照 {len(cand_all)} 对")
    for label, k in sorted(base_all - cand_all):
        print(f"    {RED}对照中不再入选（dt 会从汇总中消失）{RESET} · [{label}] {k[0]} ↔ {k[1]}")
    for label, k in sorted(cand_all - base_all):
        print(f"    {GREEN}对照中新增入选（dt 会进入汇总）{RESET} · [{label}] {k[0]} ↔ {k[1]}")

    dt_path = ROOT / "artifacts/mtdsp_0305/pair_dt.json"
    if dt_path.exists():
        dt = json.loads(dt_path.read_text(encoding="utf-8"))
        entries = dt if isinstance(dt, list) else dt.get("pairs", dt.get("items", []))
        print(f"\n  当前 pair_dt.json（基于**基线** accepted 集合）:")
        for e in entries:
            if isinstance(e, dict):
                a = e.get("track_a", "?")
                b = e.get("track_b", "?")
                v = e.get("dt_ms", e.get("dt"))
                print(f"    · {a} ↔ {b}: dt = {v} ms")
    else:
        print(f"  {YELLOW}pair_dt.json 不存在 —— 跳过明细{RESET}")

    print(f"\n{'=' * 78}")
    print(f"{BOLD}对照结论{RESET}")
    print(f"{'=' * 78}")
    any_change = False
    for label, s in summary.items():
        tag = "无变化" if not s["removed"] and not s["added"] else "有变化"
        if s["removed"] or s["added"]:
            any_change = True
        print(f"  {label:<16} accepted {s['base_accepted']} → {s['cand_accepted']}   [{tag}]")
    print()
    if any_change:
        print(f"  {YELLOW}有配对状态发生变化 —— 逐条原因见各节 ②{RESET}")
    else:
        print(f"  {GREEN}三组配对的 accepted 集合完全一致 —— 标定只改残差数值，不改入选{RESET}")

    out = Path("/tmp/assoc_A_calib/compare_result.json")
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  详细结果已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
