#!/usr/bin/env python3
"""独立复核：雷达偏差到底是「旋转」还是「平移」？

【问题背景】
radar_cutdata_adapter.py 第 8 条已核验：
  CDT 极坐标参考点比 AIS 极坐标参考点偏东约 159 m（固定差异，不是随机误差）。
  在 3.9 km 处，159 m 横向差 ≈ 2.4° 方位差 —— 与实测吻合。

【关键推论】
**平移 ≠ 旋转。**
  · 平移 159 m：近距目标方位误差大、远距小，且随方位角变号
    （北向簇负、南向簇正 —— 正是第 8 条实测到的现象）
  · 旋转 -2.4°：所有距离、所有方位角的误差都固定

所以：
  · 用**旋转** -2.4° 去修一个**平移**问题 → 只在某个距离/方位上凑巧对
  · 主目标（3.9km、正北）恰好对 → 残差 25m
  · 其它方位/距离的航迹（重建碎片）→ 旋转修不对，残差暴涨

【三种模型对照】
  M1 旋转 -2.4°      —— associate.py 的模块默认
  M2 旋转  0.0°      —— calibration.json 的标定值
  M3 平移 东 -159m   —— 第 8 条实测的**根因模型**

若 M3 让**所有**雷达航迹的残差都降到最小 → 根因是平移，
旋转只是治标 —— 此时 calibration.json 的 radar=0.0 是对的
（不需要旋转），但需要配套的**平移补偿**，否则雷达残差整体偏大。

【输出】
逐航迹给出三种模型的残差，并统计「哪种模型全局最优」。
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
CFG = ROOT / "services/target_standardization/configs/alignment/alignment_site_yantai_optical.json"

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
BOLD = "\033[1m"
RESET = "\033[0m"


def read_points(path: Path) -> List[Tuple[float, float, float]]:
    """读航迹 → [(epoch, east, north)]，剔除 ais_associated 快照拷贝（与 associate.py 一致）。"""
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


def rotate(e: float, n: float, deg: float) -> Tuple[float, float]:
    a = math.radians(deg)
    ca, sa = math.cos(a), math.sin(a)
    return e * ca - n * sa, e * sa + n * ca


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


def residual(src, ref, rot_deg: float, shift_e: float = 0.0) -> Optional[Tuple[float, int]]:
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
        se, sn = rotate(e, n, rot_deg)
        res.append(math.hypot(se + shift_e - pos[0], sn - pos[1]))
    if not res:
        return None
    return statistics.median(res), len(res)


def main() -> int:
    print("=" * 84)
    print(f"{BOLD}独立复核：雷达偏差是「旋转」还是「平移」？{RESET}")
    print("=" * 84)

    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    print(f"\nENU 原点: {cfg['site_frame']['origin_latitude_deg']}, "
          f"{cfg['site_frame']['origin_longitude_deg']}")
    print(f"  说明: {cfg['site_frame']['description']}")
    rs = cfg.get("radar_station", {})
    print(f"radar_station: lon={rs.get('station_longitude_deg')} "
          f"offset_e={rs.get('reference_point_offset_east_m')} "
          f"offset_n={rs.get('reference_point_offset_north_m')}")

    ais = read_points(TRACKS / "ais/413203610.csv")
    print(f"\nAIS 参考航迹: ais:413203610（{len(ais)} 点）")

    # 找所有雷达航迹
    radar_tracks: List[Tuple[str, List[Tuple[float, float, float]]]] = []
    for f in sorted((TRACKS / "radar").glob("*.csv")):
        pts = read_points(f)
        if len(pts) >= 5:
            radar_tracks.append((f"radar:{f.stem}", pts))
    for f in sorted((TRACKS / "radar_reconstructed").glob("*.csv")):
        pts = read_points(f)
        if len(pts) >= 5:
            radar_tracks.append((f"radar_reconstructed:{f.stem}", pts))

    # M3 的平移量：扫描
    print(f"\n{'-' * 84}")
    print("【步骤 1】扫描平移量（东向），看每条雷达航迹的残差")
    print(f"{'-' * 84}")
    shifts = [-220, -200, -180, -159, -140, -120, -100, -80, -60, -40, -20, 0, 20, 40]
    # 只用与 AIS 时间重叠的航迹统计
    usable = [(tid, pts) for tid, pts in radar_tracks
              if pts and ais and pts[0][0] <= ais[-1][0] and pts[-1][0] >= ais[0][0]]
    print(f"  与 AIS 时间重叠的雷达航迹: {len(usable)}/{len(radar_tracks)}")
    print(f"\n  {'东向平移':>9} " + " ".join(f"{t.split(':')[-1]:>8}" for t, _ in usable) + f" {'中位':>9}")
    best_overall = None
    for sh in shifts:
        vals = []
        for tid, pts in usable:
            r = residual(pts, ais, 0.0, sh)
            vals.append(r[0] if r else None)
        good = [v for v in vals if v is not None]
        med = statistics.median(good) if good else float("nan")
        cells = " ".join(f"{v:>8.1f}" if v is not None else f"{'—':>8}" for v in vals)
        mark = ""
        if sh == -159:
            mark = "  ← 第 8 条实测值"
        if best_overall is None or med < best_overall[1]:
            best_overall = (sh, med)
        print(f"  {sh:>8}m {cells} {med:>8.1f}m{mark}")
    print(f"\n  {GREEN}全局最优平移: {best_overall[0]:+d} m（中位残差 {best_overall[1]:.1f} m）{RESET}")

    print(f"\n{'-' * 84}")
    print("【步骤 2】三种模型逐航迹对照（与 AIS 主目标比）")
    print(f"{'-' * 84}")
    print(f"  {'航迹':<26} {'M1 旋转-2.4°':>14} {'M2 旋转0°':>12} "
          f"{'M3 平移' + str(best_overall[0]) + 'm':>16}")

    models = [
        ("M1 旋转 -2.4°", lambda pts: residual(pts, ais, -2.4, 0.0)),
        ("M2 旋转 0.0°", lambda pts: residual(pts, ais, 0.0, 0.0)),
        (f"M3 平移 {best_overall[0]:+d}m", lambda pts: residual(pts, ais, 0.0, best_overall[0])),
    ]
    wins = [0, 0, 0]
    for tid, pts in usable:
        cells = []
        vals = []
        for _, fn in models:
            r = fn(pts)
            v = r[0] if r else None
            vals.append(v)
            cells.append(f"{v:>12.1f}m" if v is not None else f"{'—':>12}m")
        good = [(i, v) for i, v in enumerate(vals) if v is not None]
        if good:
            bi = min(good, key=lambda x: x[1])[0]
            wins[bi] += 1
        print(f"  {tid:<26} {cells[0]:>14} {cells[1]:>12} {cells[2]:>16}")

    print(f"\n  逐航迹最优次数: " + " / ".join(f"{m[0]}={w}" for m, w in zip(models, wins)))

    print(f"\n{'=' * 84}")
    print(f"{BOLD}判读{RESET}")
    print("=" * 84)
    print(f"""
  平移模型（东向 {best_overall[0]:+d} m）能**同时**修好所有雷达航迹的话，
  说明第 8 条的「159 m 坐标基准差异」才是根因，
  而 -2.4° 旋转只是对主目标（3.9km 正北）凑巧有效的**治标**。

  这对第 8 项的意义：
    · calibration.json 的 radar=0.0（不旋转）在**旋转维度**上是对的
    · 但还需要在**平移维度**上补偿，否则雷达残差整体偏大
    · 只做 A（把 -2.4° 换成 0.0°）会把 radar_optical 的入选集砍掉一半 ——
      这正是 A 阶段对照观察到的现象，且原因不是「标定值错了」，
      而是「用旋转去修平移问题，换一个角度就不对」。

  推荐：B 阶段不是「让入口读 calibration.json」这么简单，
  而是要把 radar 的**平移补偿**也纳入标定口径。
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
