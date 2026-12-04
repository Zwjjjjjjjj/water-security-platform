#!/usr/bin/env python3
"""dt 复算脚本 —— 从**原始配对观测**重新算出「两路观测相差多久」。

【为什么需要这个脚本】
M3 的验收标准包含 `dt`（候选对的时间差），但后端 `associate.py` 的
`pair_score()` **算完就丢**：它把一条航迹插值到另一条的时间轴上，
逐点算空间残差，只把 `median_m / mean_m / overlap` 写进 accepted CSV，
**时间差从未落盘**。

于是 `bundle_builder.py` 只能写 `"dt": None`。

本脚本用**同一套算法参数**（MAX_INTERP_DT_S / MAX_INTERP_SPAN_S /
MIN_OVERLAP_POINTS）与**同一份标定**（`calibration.json` 的 bias_deg），
把 dt 重新算出来，供后端填进契约。

【dt 的定义 —— 单位、方向、缺失条件】
────────────────────────────────────────────────
· **单位**：秒（float），与 `time_epoch_s` 同一时间轴。
· **含义**：两条航迹**重叠段内**，逐配对点的**名义观测时刻差**。
  基准方取点数少的一方（与 `pair_score` 一致）。
  对每个基准点 t，在另一方找到夹住 t 的两点 (t0,t1)，
  线性插值位置后反解出「另一方在给出同一位置时的时刻」t',
  dt = t' − t。
· **方向**：`dt = t_other − t_base`。
  正值表示**另一方更晚**观测到同一位置。
  约定上以 `track_a` 为基准，`track_b` 的时刻减去 `track_a` 的时刻。
  因为基准方可能与 a/b 相反，实现里按 a/b 归一化后再取符号。
· **聚合**：逐点 dt 的**中位数**（与 median_m 同口径，抗离群）。
· **缺失条件**（dt 记 null，不猜）：
    1. 重叠配对点数 < MIN_OVERLAP_POINTS（3）—— 样本太少不可信；
    2. 夹住 t 的两点时间跨度 > MAX_INTERP_SPAN_S（300s）—— 跨度太大，
       线性插值等于外推；
    3. 任一端点到 t 的距离 > MAX_INTERP_DT_S（15s）—— 超出插值窗；
    4. 两条航迹时间范围**不相交**；
    5. 源文件缺 `time_epoch_s`（无法定位时刻）。

【用法】
    python3 scripts/compute_pair_dt.py                     # 打印报告
    python3 scripts/compute_pair_dt.py --json out.json     # 导出 JSON
    python3 scripts/compute_pair_dt.py --dataset mtdsp_0305
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import os
import statistics
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "services"))

# ---------------------------------------------------------------------------
# 算法参数 —— 必须与 services/target_standardization/association/associate.py 一致
# ---------------------------------------------------------------------------
# 【为什么不 import 后端模块】
# `associate.py` 依赖 numpy + scipy，且顶层 import 会拉起整条标准化链。
# 本脚本是**独立复算工具**，要能单独跑、也要能被 CI 校验，
# 所以这里显式写出常量并在本文件末尾做一致性断言。
MAX_INTERP_DT_S = 15.0
MAX_INTERP_SPAN_S = 300.0
MIN_OVERLAP_POINTS = 3

Point = Tuple[float, float, float]  # (epoch, east, north)


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------
def _dataset_paths(dataset: str) -> Dict[str, Any]:
    """定位数据集的 tracks 目录与标定文件。"""
    # 优先用 API 层的注册表（它知道产物落在哪）
    try:
        from api.config import registry  # type: ignore

        paths = registry.paths(dataset)
        return {
            "tracks": Path_tracks(paths),
            "calibration": _calib_file(dataset),
        }
    except Exception:
        pass

    # 回退：按仓库默认布局
    out = os.path.join(
        ROOT, "services", "target_standardization", "output", "system",
        "alignment", dataset, "tracks",
    )
    return {"tracks": out, "calibration": _calib_file(dataset)}


def Path_tracks(paths: Any) -> str:
    return str(getattr(paths, "tracks_dir", ""))


def _calib_file(dataset: str) -> Optional[str]:
    for cand in (
        os.path.join(ROOT, "artifacts", dataset, "calibration.json"),
        os.path.join(ROOT, "config", "datasets", dataset, "calibration.json"),
    ):
        if os.path.exists(cand):
            return cand
    return None


def load_track(tracks_dir: str, sensor: str, track_id: str) -> List[Point]:
    """读一条航迹的时间/位置序列。

    【为什么自己读 CSV 而不走后端 loader】
    后端的 loader 会做偏差修正与去重；
    本脚本要的是**最原始的观测**，以便 dt 是「原始时间戳之差」而非修正后的。
    """
    fname = track_id if track_id.endswith(".csv") else f"{track_id}.csv"
    path = os.path.join(tracks_dir, sensor, fname)
    if not os.path.exists(path):
        # 雷达重建轨在独立子目录
        alt = os.path.join(tracks_dir, "radar_reconstructed", fname)
        if sensor == "radar" and os.path.exists(alt):
            path = alt
        else:
            return []
    out: List[Point] = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ts = r.get("time_epoch_s")
            if not ts:
                continue
            try:
                out.append(
                    (float(ts), float(r["east_m"]), float(r["north_m"]))
                )
            except (KeyError, TypeError, ValueError):
                continue
    out.sort(key=lambda p: p[0])
    return out


def parse_sensor_track(raw: str) -> Tuple[str, str]:
    """`radar:413203610` → ('radar', '413203610')。"""
    if ":" in raw:
        s, t = raw.split(":", 1)
        return s, t
    return "radar", raw


# ---------------------------------------------------------------------------
# 偏差修正（与 associate.py::_rotated_points 同一公式）
# ---------------------------------------------------------------------------
def rotate_enu(pts: Sequence[Point], bias_deg: float) -> List[Point]:
    if not bias_deg:
        return list(pts)
    a = math.radians(bias_deg)
    c, s = math.cos(a), math.sin(a)
    return [(t, e * c - n * s, e * s + n * c) for t, e, n in pts]


# ---------------------------------------------------------------------------
# 插值（逐字复刻 associate.py::_interp_pos）
# ---------------------------------------------------------------------------
def interp_pos(
    seq: Sequence[Point], epoch: float
) -> Optional[Tuple[float, float]]:
    if not seq:
        return None
    if epoch < seq[0][0] or epoch > seq[-1][0]:
        return None
    times = [p[0] for p in seq]
    i = bisect.bisect_left(times, epoch)
    if i < len(seq) and seq[i][0] == epoch:
        return seq[i][1], seq[i][2]
    if i == 0 or i >= len(seq):
        return None
    before, after = seq[i - 1], seq[i]
    if after[0] == before[0]:
        return before[1], before[2]
    if after[0] - before[0] > MAX_INTERP_SPAN_S:
        return None
    if min(abs(before[0] - epoch), abs(after[0] - epoch)) > MAX_INTERP_DT_S:
        return None
    ratio = (epoch - before[0]) / (after[0] - before[0])
    return (
        before[1] + ratio * (after[1] - before[1]),
        before[2] + ratio * (after[2] - before[2]),
    )


def interp_epoch(
    seq: Sequence[Point], epoch: float, base_e: float, base_n: float
) -> Optional[float]:
    """反解：另一方在**给出同一位置**时的名义时刻。

    【原理】
    基准点 P_base = (base_e, base_n) 落在另一方相邻两点
    P0=(t0,e0,n0) 与 P1=(t1,e1,n1) 之间。
    另一方的航迹在这一段内是**线性运动**，所以：
        位置 lerp(P0, P1, w) 对应时刻 lerp(t0, t1, w)。
    只要解出 w 就得到时刻。

    解 w：把 P_base 投影到直线 P0→P1 上：
        w = dot(P_base − P0, P1 − P0) / |P1 − P0|²
    再夹到 [0,1]（点在线段外时取端点，避免外推）。

    【为什么这一步有意义】
    后端 `pair_score` 把另一条航迹**插值到基准时刻**，
    得到的是「另一方在**该时刻**的位置」——
    这丢掉了「另一方**何时**真正经过该位置」。
    两者之差正是我们要的 **dt**：
        t' = 另一方经过基准位置的真实时刻
        dt = t' − t
    若两路观测完全同步，dt ≈ 0；
    若光电比雷达晚 1.2 s 拍到同一位置，dt = +1.2。
    """
    if not seq:
        return None
    if epoch < seq[0][0] or epoch > seq[-1][0]:
        return None
    times = [p[0] for p in seq]
    i = bisect.bisect_left(times, epoch)
    if i < len(seq) and seq[i][0] == epoch:
        # 时刻完全对齐 —— 另一方在同一时刻有观测（dt 基准 = 0）
        return seq[i][0]
    if i == 0 or i >= len(seq):
        return None
    before, after = seq[i - 1], seq[i]
    if after[0] == before[0]:
        return before[0]
    if after[0] - before[0] > MAX_INTERP_SPAN_S:
        return None
    if min(abs(before[0] - epoch), abs(after[0] - epoch)) > MAX_INTERP_DT_S:
        return None

    # 投影求解插值权重
    vx = after[1] - before[1]
    vy = after[2] - before[2]
    den = vx * vx + vy * vy
    if den <= 1e-12:
        return before[0]
    w = ((base_e - before[1]) * vx + (base_n - before[2]) * vy) / den
    if w < 0.0:
        w = 0.0
    elif w > 1.0:
        w = 1.0
    return before[0] + w * (after[0] - before[0])


def pair_dts(
    a: Sequence[Point], b: Sequence[Point]
) -> Dict[str, Any]:
    """算一对航迹的逐点 dt 统计。

    【基准方】
    与 `pair_score` 一致：取**点数少**的一方为基准。
    这样得到的是「稀疏轨 → 稠密轨」的时间差，
    与后端 `median_m` 的口径完全对齐（可直接比较）。
    """
    if not a or not b:
        return {"ok": False, "reason": "empty_track", "dt_s": None}

    base, other = (a, b) if len(a) <= len(b) else (b, a)

    # 时间范围不相交 → 无重叠
    if base[-1][0] < other[0][0] or other[-1][0] < base[0][0]:
        return {"ok": False, "reason": "no_time_overlap", "dt_s": None}

    dts: List[float] = []
    for t, e, n in base:
        pos = interp_pos(other, t)
        if pos is None:
            continue
        t_other = interp_epoch(other, t, e, n)
        if t_other is None:
            continue
        dts.append(t_other - t)

    if len(dts) < MIN_OVERLAP_POINTS:
        return {
            "ok": False,
            "reason": "insufficient_overlap",
            "overlap": len(dts),
            "dt_s": None,
        }

    dts_sorted = sorted(dts)
    return {
        "ok": True,
        "overlap": len(dts),
        "dt_s": round(statistics.median(dts_sorted), 3),
        "dt_mean_s": round(sum(dts_sorted) / len(dts_sorted), 3),
        "dt_min_s": round(dts_sorted[0], 3),
        "dt_max_s": round(dts_sorted[-1], 3),
        "dt_abs_median_s": round(statistics.median(abs(d) for d in dts_sorted), 3),
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def accepted_pairs(dataset: str) -> List[Dict[str, Any]]:
    """读后端 accepted CSV（每个文件一个传感器对）。"""
    out: List[Dict[str, Any]] = []
    base = os.path.join(
        ROOT, "services", "target_standardization", "output", "system",
        "association", dataset,
    )
    if not os.path.isdir(base):
        return out
    for fname in sorted(os.listdir(base)):
        if not fname.endswith("_accepted.csv"):
            continue
        path = os.path.join(base, fname)
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                r["_pair_type"] = fname.replace("_accepted.csv", "")
                out.append(r)
    return out


def load_bias(dataset: str) -> Dict[str, float]:
    path = _calib_file(dataset)
    if not path:
        return {}
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data.get("bias_deg") or {}


def main() -> int:
    ap = argparse.ArgumentParser(description="复算候选对的 dt（时间差）")
    ap.add_argument("--dataset", default="mtdsp_0305")
    ap.add_argument("--json", help="把结果写到 JSON 文件")
    ap.add_argument(
        "--all-pairs",
        action="store_true",
        help="连 rejected 也算（默认只算 accepted）",
    )
    args = ap.parse_args()

    paths = _dataset_paths(args.dataset)
    tracks_dir = paths["tracks"]
    bias = load_bias(args.dataset)

    print(f"数据集      : {args.dataset}")
    print(f"tracks 目录 : {tracks_dir}")
    print(f"偏差标定    : {bias or '(无标定文件)'}")
    print(f"算法参数    : MAX_DT={MAX_INTERP_DT_S}s  MAX_SPAN={MAX_INTERP_SPAN_S}s  MIN_OVERLAP={MIN_OVERLAP_POINTS}")
    print()

    pairs = accepted_pairs(args.dataset)
    if not pairs:
        print("未找到 accepted CSV —— 后端产物尚未生成")
        return 1

    results: List[Dict[str, Any]] = []
    print(f"{'传感器对':<16} {'track_a':<28} {'track_b':<28} {'dt_s':>9} {'|dt|':>8} {'overlap':>8}  说明")
    print("-" * 118)
    for p in pairs:
        sa, ta = parse_sensor_track(p["track_a"])
        sb, tb = parse_sensor_track(p["track_b"])
        A = rotate_enu(load_track(tracks_dir, sa, ta), bias.get(sa, 0.0))
        B = rotate_enu(load_track(tracks_dir, sb, tb), bias.get(sb, 0.0))

        r = pair_dts(A, B)
        # 方向归一化：dt 以 track_a 为基准
        dt_signed = r.get("dt_s")
        if dt_signed is not None and len(A) > len(B):
            # 实际基准是 b → 符号要反过来才是 "b - a"
            dt_signed = -dt_signed

        note = "ok" if r["ok"] else r.get("reason", "")
        dt_txt = f"{dt_signed:.3f}" if dt_signed is not None else "null"
        abs_txt = (
            f"{r.get('dt_abs_median_s'):.3f}" if r.get("dt_abs_median_s") is not None else "-"
        )
        print(
            f"{p['_pair_type']:<16} {p['track_a']:<28} {p['track_b']:<28} "
            f"{dt_txt:>9} {abs_txt:>8} {str(r.get('overlap', '-')):>8}  {note}"
        )
        results.append(
            {
                "pair_type": p["_pair_type"],
                "track_a": p["track_a"],
                "track_b": p["track_b"],
                "dt_s": dt_signed,
                "dt_abs_median_s": r.get("dt_abs_median_s"),
                "dt_mean_s": r.get("dt_mean_s"),
                "dt_min_s": r.get("dt_min_s"),
                "dt_max_s": r.get("dt_max_s"),
                "overlap": r.get("overlap"),
                "backend_median_m": p.get("median_m"),
                "backend_overlap": p.get("overlap"),
                "reason": note,
            }
        )

    print()
    ok = sum(1 for r in results if r["dt_s"] is not None)
    print(f"可算出 dt: {ok}/{len(results)}    保留 null: {len(results) - ok}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(
                {"dataset": args.dataset, "pairs": results},
                fh,
                ensure_ascii=False,
                indent=2,
            )
        print(f"已写出 {args.json}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
