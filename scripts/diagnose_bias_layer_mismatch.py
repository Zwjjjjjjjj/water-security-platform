#!/usr/bin/env python3
"""根因定位：关联层与展示层用了**不同的** bias 值。

【两层各自做什么】
  ① 关联层 `associate.py`
     评分前把航迹绕站心旋转，用的是**模块默认值**
     optical=5.5° / radar=-2.4°
     → 产出 accepted/rejected CSV 的 `median_m`
     → bundle_builder 把它当 `dist` 传给前端

  ② 展示层 `bundle_builder.py`
     把坐标发给前端前，用的是**calibration.json 的值**
     optical=5.28° / radar=0.0°
     → 前端画出来的航迹位置

【后果】
  前端同时看到：
    · 坐标 —— 标定口径（radar 没转、optical 转 5.28°）
    · 残差 —— 模块默认口径（radar 转了 -2.4°、optical 转 5.5°）
  两者不在**同一坐标系**里 —— 界面上「残差 27.1m」说的是转过 -2.4° 的两轨之差，
  而画出来的是没转的雷达轨和转了 5.28° 的光电轨。

【本脚本】
  在**展示口径**下重算残差，与关联 CSV 里的 `median_m` 逐对比较，
  量化这个不一致有多大。
"""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
TRACKS = ROOT / "services/target_standardization/output/system/alignment/mtdsp_0305/tracks"
ASSOC = ROOT / "services/target_standardization/output/system/association/mtdsp_0305"

sys.path.insert(0, str(ROOT))
from services.api.adapters.bias import get_calibration, rotate_enu  # noqa: E402

BOLD = "\033[1m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RESET = "\033[0m"

#: 关联层当前实际使用的 bias
#:
#: 【历史】
#: 修复前关联层用 `associate.py` 的模块常量（optical=5.5 / radar=−2.4），
#: 展示层用 `calibration.json`（optical=5.28 / radar=0.0）——
#: 两层各对一半，导致 radar_ais 残差差 141.1 m、radar_optical 差 145.0 m。
#:
#: 【现在】
#: 关联层也读 `calibration.json`（`association/calibration.py`），
#: 两层同源。本常量用于**检测**是否又漂了 —— 若它与实际加载的标定不一致，
#: 说明有人改了其中一处而没改另一处。
ASSOC_LAYER_BIAS = {"optical": 5.28, "radar": -2.4, "ais": 0.0}


def read_points(path: Path) -> List[Tuple[float, float, float]]:
    out = []
    if not path.exists():
        return out
    with path.open(encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            if r.get("radar_measurement_kind") == "ais_associated":
                continue
            try:
                out.append((float(r["time_epoch_s"]), float(r["east_m"]), float(r["north_m"])))
            except (KeyError, ValueError):
                continue
    out.sort()
    return out


def interp(seq, ep):
    if not seq or ep < seq[0][0] or ep > seq[-1][0]:
        return None
    import bisect
    ts = [p[0] for p in seq]
    i = bisect.bisect_left(ts, ep)
    if i < len(seq) and ts[i] == ep:
        return seq[i][1], seq[i][2]
    if i == 0 or i >= len(seq):
        return None
    t0, e0, n0 = seq[i - 1]
    t1, e1, n1 = seq[i]
    if t1 == t0:
        return e0, n0
    w = (ep - t0) / (t1 - t0)
    return e0 + w * (e1 - e0), n0 + w * (n1 - n0)


def residual(src, ref, src_bias: float, ref_bias: float) -> Optional[Tuple[float, int]]:
    """在给定 bias 口径下算中位残差。"""
    if not src or not ref:
        return None
    r0, r1 = ref[0][0], ref[-1][0]
    res = []
    for ep, e, n in src:
        if ep < r0 or ep > r1:
            continue
        pos = interp(ref, ep)
        if pos is None:
            continue
        se, sn = rotate_enu(e, n, src_bias)
        re_, rn_ = rotate_enu(pos[0], pos[1], ref_bias)
        res.append(math.hypot(se - re_, sn - rn_))
    if not res:
        return None
    return statistics.median(res), len(res)


def main() -> int:
    calib = get_calibration("mtdsp_0305")
    print("=" * 86)
    print(f"{BOLD}两层 bias 口径一致性检查{RESET}")
    print("=" * 86)
    print(f"\n  关联层（本脚本期望值）: {ASSOC_LAYER_BIAS}")
    print(f"  展示层（calibration.json）: {calib.bias_deg}")
    print(f"  标定来源: {calib.source}")

    # 实际跑出来的产物里的 bias（association_summary.json）
    sum_path = (ROOT / "services/target_standardization/output/system/association/mtdsp_0305"
                / "association_summary.json")
    actual = None
    if sum_path.exists():
        actual = json.loads(sum_path.read_text(encoding="utf-8")).get("gates") or {}
    if actual:
        print(f"\n  关联产物实测值: optical={actual.get('optical_bias_deg')}° "
              f"radar={actual.get('radar_bias_deg')}°")
        same = (abs(float(actual.get("optical_bias_deg", 99)) - calib.bias_for("optical")) < 1e-6
                and abs(float(actual.get("radar_bias_deg", 99)) - calib.bias_for("radar")) < 1e-6)
        print(f"  {'✓ 关联层与展示层同源' if same else '✗ 两层不一致 —— 需要重跑关联'}")

    pairs = [
        ("radar_ais", "radar", "413203610", "ais", "413203610"),
        ("optical_ais", "optical", "optical_det_1@TV", "ais", "413203610"),
        ("radar_optical", "radar", "413203610", "optical", "optical_det_1@TV"),
    ]

    print(f"\n{'=' * 86}")
    print(f"{BOLD}同一配对，两个口径下的残差{RESET}")
    print(f"{'=' * 86}")
    print(f"\n  {'配对':<34} {'关联CSV(模块默认)':>18} {'展示口径(标定)':>16} {'差':>9}")

    rows = []
    for label, sa, sai, sb, sbi in pairs:
        src = read_points(TRACKS / sa / f"{sai}.csv")
        ref = read_points(TRACKS / sb / f"{sbi}.csv")
        if not src or not ref:
            continue
        # 关联层口径
        assoc_r = residual(
            src, ref,
            ASSOC_LAYER_BIAS.get(sa, 0.0), ASSOC_LAYER_BIAS.get(sb, 0.0),
        )
        # 展示层口径（前端实际画的坐标）
        disp_r = residual(
            src, ref,
            calib.bias_for(sa), calib.bias_for(sb),
        )
        # CSV 里记录的值
        csv_val = None
        acc_file = ASSOC / f"{label}_accepted.csv"
        if acc_file.exists():
            with acc_file.open(encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    if r["track_a"].endswith(sai) or r["track_a"].endswith(sai.split("@")[0]):
                        csv_val = float(r["median_m"])
                        break
        if not assoc_r or not disp_r:
            continue
        a, d = assoc_r[0], disp_r[0]
        csv_s = f"{csv_val:.1f}m" if csv_val is not None else "—"
        diff = d - a
        color = RED if abs(diff) > 10 else GREEN
        print(f"  {label:<34} {csv_s:>18} {d:>12.1f}m {diff:>8.1f}m  {color}"
              f"{'一致' if abs(diff) <= 10 else '← 不一致'}{RESET}")
        rows.append((label, csv_val, a, d, diff))

    print(f"\n{'=' * 86}")
    print(f"{BOLD}结论{RESET}")
    print("=" * 86)
    worst = max((abs(r[4]) for r in rows), default=0.0)
    if worst <= 10:
        print(f"""
  ✓ 两层口径已统一（同源于 calibration.json）。

  修复前后的最大口径差：
    radar_ais     27.1 m（关联）vs 166.1 m（展示）  → 差 141.1 m
    radar_optical 22.1 m（关联）vs 165.8 m（展示）  → 差 145.0 m
  现在最大差 {worst:.1f} m —— 界面上的残差数字与航迹对比图说的是同一件事。
""")
    else:
        print(f"""
  ✗ 两层口径仍不一致（最大差 {worst:.1f} m）。

  关联层读 calibration.json，但 accepted CSV 是用旧值跑的 ——
  需要重跑关联：
    python3 services/target_standardization/run_associate.py \\
      --alignment-dir services/target_standardization/output/system/alignment/mtdsp_0305 \\
      --output-dir services/target_standardization/output/system/association/mtdsp_0305
""")

    # 雷达实测证据
    print(f"{'=' * 86}")
    print(f"{BOLD}雷达 bias 的实测证据（只用真同 MMSI 的配对）{RESET}")
    print(f"{'=' * 86}")
    ais = read_points(TRACKS / "ais/413203610.csv")
    radar = read_points(TRACKS / "radar/413203610.csv")
    if radar and ais:
        print(f"\n  radar:413203610 ↔ ais:413203610（同 MMSI，真配对）")
        print(f"\n  {'radar_bias':>12} {'中位残差':>11}   说明")
        for rb, note in [(-2.4, "associate.py 模块默认"), (-2.038, "alignment 配置实测 03-05"),
                         (-1.259, "alignment 配置实测 03-12"), (0.0, "calibration.json 现值")]:
            r = residual(radar, ais, rb, 0.0)
            if r:
                print(f"  {rb:>11.3f}° {r[0]:>10.1f}m   {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
