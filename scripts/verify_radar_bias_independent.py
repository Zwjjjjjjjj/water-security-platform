#!/usr/bin/env python3
"""独立复核：radar_bias 该用 -2.4° 还是 0.0°？

【为什么要独立复核】
关联模块对雷达航迹施加了 **-2.4° 的 ENU 旋转**（`RADAR_BIAS_DEG`）。
若直接对比「模块默认值 vs 标定值」的产物，
看到的残差差异其实是**两层旋转的合成** —— 分不清是哪层在起作用，
也无法判断哪个值更接近真实。

【复核方法】
绕开 associate.py 的全部逻辑，直接读 tracks/ 下的**原始航迹 CSV**：
  1. 雷达点已含 ENU（east_m / north_m）
  2. AIS 点已含 ENU
  3. 自己做时间插值配对（同一时刻两点比距离）
  4. 施加不同 bias 后算中位残差

若残差在 -2.4° 附近最小 → 模块默认值有实测支撑，
calibration.json 的 radar=0.0 与实测矛盾，不该盲目采用。
若残差在 0.0° 附近最小 → 标定值正确，模块默认值是历史遗留。

【顺带核 optical】
光电 bias = 5.28（标定）vs 5.5（模块默认）同样核一遍。

【参考】
radar_cutdata_adapter.py 第 8 条已核验：
CDT 极坐标参考点比 AIS 极坐标参考点偏东约 159 m，
在 3.9 km 处对应约 2.4° 方位差 —— 这能解释 -2.4° 的来源。
本脚本要回答的是：残差数据本身支持哪个值。
"""

from __future__ import annotations

import csv
import math
import statistics
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
TRACKS = ROOT / "services/target_standardization/output/system/alignment/mtdsp_0305/tracks"

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
BOLD = "\033[1m"
RESET = "\033[0m"


def read_points(path: Path, sensor: Optional[str] = None) -> List[Tuple[float, float, float]]:
    """读一条航迹 → [(epoch, east, north)]。

    【必须与 associate.py 的过滤口径一致】
    雷达航迹里混着 `radar_measurement_kind == 'ais_associated'` 的**快照拷贝** ——
    那是 AIS 位置的复制，不是雷达自己的测量。
    associate.py 明确把它们剔除（`load_candidates` 里的过滤）。

    若复核时不过滤，会把 AIS 位置当成雷达测量算残差 ——
    残差会被拉到接近 0，得出「bias 无关紧要」的错误结论。
    """
    out = []
    if not path.exists():
        return out
    with path.open(encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            # 与 associate.py 一致：剔除 ais_associated 快照拷贝
            if r.get("radar_measurement_kind") == "ais_associated":
                continue
            try:
                ep = float(r["time_epoch_s"])
                e = float(r["east_m"])
                n = float(r["north_m"])
            except (KeyError, ValueError):
                continue
            out.append((ep, e, n))
    out.sort()
    return out


def rotate(e: float, n: float, deg: float) -> Tuple[float, float]:
    """ENU 平面逆时针旋转 deg 度（与 associate._rotated_points 同一变换）。"""
    a = math.radians(deg)
    ca, sa = math.cos(a), math.sin(a)
    return e * ca - n * sa, e * sa + n * ca


def interp(seq: List[Tuple[float, float, float]], ep: float) -> Optional[Tuple[float, float]]:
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


def median_residual(
    src: List[Tuple[float, float, float]],
    ref: List[Tuple[float, float, float]],
    bias_deg: float,
) -> Optional[Tuple[float, int]]:
    """src 按 bias 旋转后，与 ref 在同时刻的插值位置求距离，取中位数。"""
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
        se, sn = rotate(e, n, bias_deg)
        res.append(math.hypot(se - pos[0], sn - pos[1]))
    if not res:
        return None
    return statistics.median(res), len(res)


def sweep(name: str, src_path: Path, ref_path: Path, biases: List[float],
          module_default: float, calib_value: float) -> Optional[float]:
    src = read_points(src_path)
    ref = read_points(ref_path)
    if not src or not ref:
        print(f"\n  {YELLOW}跳过{name}（缺数据：src {len(src)} / ref {len(ref)}）{RESET}")
        return None
    print(f"\n  源 {src_path.name}（{len(src)} 点） vs 参考 {ref_path.name}（{len(ref)} 点）")
    print(f"\n  {'bias':>10} {'中位残差':>11} {'点数':>6}  备注")
    best = None
    for b in biases:
        r = median_residual(src, ref, b)
        if not r:
            continue
        mark = ""
        if abs(b - module_default) < 1e-9:
            mark += " ← 模块默认"
        if abs(b - calib_value) < 1e-9:
            mark += " ← calibration.json"
        if best is None or r[0] < best[1]:
            best = (b, r[0])
        print(f"  {b:>9.2f}° {r[0]:>10.1f}m {r[1]:>6}  {mark}")
    if best:
        print(f"\n  {GREEN}最小残差出现在 {best[0]:.2f}°（{best[1]:.1f} m）{RESET}")
    return best[0] if best else None


def main() -> int:
    print("=" * 78)
    print(f"{BOLD}独立复核：bias 该用模块默认值还是 calibration.json{RESET}")
    print("=" * 78)
    print("\n方法：绕开 associate.py，直接读 tracks/ 原始航迹 CSV，")
    print("自己做时间插值配对 + 不同 bias 的 ENU 旋转，比较中位残差。")

    ais = TRACKS / "ais/413203610.csv"

    print(f"\n{'=' * 78}")
    print("【雷达】radar:413203610 ↔ ais:413203610")
    print("=" * 78)
    rb = sweep(
        "radar",
        TRACKS / "radar/413203610.csv",
        ais,
        [-2.4, -2.2, -2.0, -1.8, -1.6, -1.4, -1.2, -1.0, -0.5, 0.0, 0.5, 1.0],
        module_default=-2.4,
        calib_value=0.0,
    )

    print(f"\n{'=' * 78}")
    print("【光电】optical:optical_det_1@TV ↔ ais:413203610")
    print("=" * 78)
    ob = sweep(
        "optical",
        TRACKS / "optical/optical_det_1@TV.csv",
        ais,
        [4.0, 4.5, 5.0, 5.2, 5.28, 5.4, 5.5, 5.6, 6.0, 6.5],
        module_default=5.5,
        calib_value=5.28,
    )

    print(f"\n{'=' * 78}")
    print(f"{BOLD}判读{RESET}")
    print("=" * 78)
    if rb is not None:
        if abs(rb + 2.4) < 0.3:
            print(f"  雷达：残差在 {rb:.2f}° 最小 —— {GREEN}接近模块默认 -2.4°{RESET}")
            print(f"        → -2.4° 有实测支撑（CDT 与 AIS 极坐标参考点偏东 ~159m，3.9km 处约 2.4°）")
            print(f"        → calibration.json 的 radar=0.0 与残差数据矛盾")
        elif abs(rb) < 0.3:
            print(f"  雷达：残差在 {rb:.2f}° 最小 —— {GREEN}接近标定值 0.0°{RESET}")
            print(f"        → calibration.json 的 radar=0.0 正确，模块默认 -2.4° 是历史遗留")
        else:
            print(f"  雷达：残差在 {rb:.2f}° 最小 —— 两者都不接近，{YELLOW}需进一步查因{RESET}")
    if ob is not None:
        if abs(ob - 5.28) < 0.3:
            print(f"\n  光电：残差在 {ob:.2f}° 最小 —— {GREEN}接近标定值 5.28°{RESET}")
        elif abs(ob - 5.5) < 0.3:
            print(f"\n  光电：残差在 {ob:.2f}° 最小 —— 接近模块默认 5.5°")
        else:
            print(f"\n  光电：残差在 {ob:.2f}° 最小 —— {YELLOW}两者都不接近，需进一步查因{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
