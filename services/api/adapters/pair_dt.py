"""dt（候选对时间差）复算 —— 后端侧。

【为什么要这个模块】
M3 的验收包含 `dt`（两路观测相差多久），但后端 `associate.py` 的
`pair_score()` **算完就丢**：它把一条航迹插值到另一条的时间轴上，
逐点算空间残差，只把 `median_m / mean_m / overlap` 写进 accepted CSV，
**时间差从未落盘**。于是 `bundle_builder` 只能写 `"dt": None`。

本模块用**同一套算法参数**（`MAX_INTERP_DT_S` / `MAX_INTERP_SPAN_S` /
`MIN_OVERLAP_POINTS`）与**同一份标定**（`calibration.json` 的 `bias_deg`），
把 dt 重新算出来。

【dt 的定义 —— 单位 / 方向 / 缺失条件】
────────────────────────────────────────────────
· **单位**：秒（float），与 `time_epoch_s` 同一时间轴。
· **含义**：两条航迹**重叠段内**，逐配对点的名义观测时刻差。
  基准方取点数少的一方（与 `pair_score` 一致）。
  对每个基准点 P_base，在另一方找到夹住该时刻的两点 P0/P1，
  把 P_base 投影到直线 P0→P1 上求插值权重 w，
  得另一方经过同一位置的时刻 t' = lerp(t0, t1, w)，
  则 dt = t' − t_base。
· **方向**：`dt = t_other − t_base`。
  正值表示**另一方更晚**观测到同一位置。
  契约里以 `track_a` 为基准，故当基准方实际是 b 时符号要翻转。
· **聚合**：逐点 dt 的**中位数**（与 `median_m` 同口径，抗离群）。
· **缺失条件**（记 null，不猜）：
    1. 重叠配对点数 < MIN_OVERLAP_POINTS（3）—— 样本太少不可信；
    2. 夹住 t 的两点时间跨度 > MAX_INTERP_SPAN_S（300s）—— 跨度太大，
       线性插值等于外推；
    3. 任一端点到 t 的距离 > MAX_INTERP_DT_S（15s）—— 超出插值窗；
    4. 两条航迹时间范围**不相交**；
    5. 源文件缺 `time_epoch_s`（无法定位时刻）。

【验证】
`scripts/compute_pair_dt.py` 是本模块的独立复算工具，
二者共用同一套公式与参数常量，可用 `--json` 导出比对。
"""

from __future__ import annotations

import bisect
import csv
import math
import os
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .bias import get_calibration, rotate_enu

# ---------------------------------------------------------------------------
# 算法参数 —— 必须与 services/target_standardization/association/associate.py 一致
# ---------------------------------------------------------------------------
# 【为什么不 import 后端模块】
# `associate.py` 依赖 numpy + scipy，import 会拉起整条标准化链。
# API 服务必须能独立启动，所以这里显式写出常量。
MAX_INTERP_DT_S = 15.0
MAX_INTERP_SPAN_S = 300.0
MIN_OVERLAP_POINTS = 3

Point = Tuple[float, float, float]  # (epoch, east, north)


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------
def _load_raw_track(tracks_dir: str, sensor: str, track_id: str) -> List[Point]:
    """读一条**原始**航迹的时间/位置序列。

    【为什么要自己读 CSV 而不走 `load_backend_tracks`】
    后端 loader 会做偏差修正与去重；
    本模块要的是「最原始的观测」，以便 dt 是原始时间戳之差。
    偏差修正在下面单独施加，口径与 `associate.py` 一致。
    """
    fname = track_id if track_id.endswith(".csv") else f"{track_id}.csv"
    path = os.path.join(tracks_dir, sensor, fname)
    if not os.path.exists(path):
        # 雷达重建轨在独立子目录（radar_reconstructed/R21.csv）
        alt = os.path.join(tracks_dir, "radar_reconstructed", fname)
        if sensor == "radar" and os.path.exists(alt):
            path = alt
        else:
            return []
    out: List[Point] = []
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                ts = r.get("time_epoch_s")
                if not ts:
                    continue
                try:
                    out.append((float(ts), float(r["east_m"]), float(r["north_m"])))
                except (KeyError, TypeError, ValueError):
                    continue
    except OSError:
        return []
    out.sort(key=lambda p: p[0])
    return out


def _parse_sensor_track(raw: str) -> Tuple[str, str]:
    """`radar:413203610` → ('radar', '413203610')。"""
    if ":" in raw:
        s, t = raw.split(":", 1)
        return s, t
    return "radar", raw


# ---------------------------------------------------------------------------
# 插值（逐字复刻 associate.py::_interp_pos）
# ---------------------------------------------------------------------------
def _interp_pos(seq: Sequence[Point], epoch: float) -> Optional[Tuple[float, float]]:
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


def _interp_epoch(
    seq: Sequence[Point], epoch: float, base_e: float, base_n: float
) -> Optional[float]:
    """反解另一方**经过基准位置**时的名义时刻。

    基准点 P_base 落在另一方相邻两点 P0/P1 之间；
    另一方在该段内线性运动，故
        位置 lerp(P0,P1,w) ↔ 时刻 lerp(t0,t1,w)
    把 P_base 投影到直线 P0→P1 求 w：
        w = dot(P_base − P0, P1 − P0) / |P1 − P0|²
    夹到 [0,1] 避免外推。
    """
    if not seq:
        return None
    if epoch < seq[0][0] or epoch > seq[-1][0]:
        return None
    times = [p[0] for p in seq]
    i = bisect.bisect_left(times, epoch)
    if i < len(seq) and seq[i][0] == epoch:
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

    vx = after[1] - before[1]
    vy = after[2] - before[2]
    den = vx * vx + vy * vy
    if den <= 1e-12:
        return before[0]
    w = ((base_e - before[1]) * vx + (base_n - before[2]) * vy) / den
    w = 0.0 if w < 0.0 else (1.0 if w > 1.0 else w)
    return before[0] + w * (after[0] - before[0])


# ---------------------------------------------------------------------------
# 核心：算一对航迹的 dt
# ---------------------------------------------------------------------------
def pair_dt(
    a: Sequence[Point], b: Sequence[Point]
) -> Dict[str, Any]:
    """算一对航迹的逐点 dt 统计。

    【基准方】
    与 `pair_score` 一致：取**点数少**的一方为基准。
    这样 dt 与后端 `median_m` 的口径完全对齐（可直接比较）。
    """
    if not a or not b:
        return {"ok": False, "reason": "empty_track", "dt_s": None}

    base, other = (a, b) if len(a) <= len(b) else (b, a)

    if base[-1][0] < other[0][0] or other[-1][0] < base[0][0]:
        return {"ok": False, "reason": "no_time_overlap", "dt_s": None}

    dts: List[float] = []
    for t, e, n in base:
        if _interp_pos(other, t) is None:
            continue
        t_other = _interp_epoch(other, t, e, n)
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

    s = sorted(dts)
    return {
        "ok": True,
        "overlap": len(dts),
        "dt_s": round(statistics.median(s), 3),
        "dt_mean_s": round(sum(s) / len(s), 3),
        "dt_min_s": round(s[0], 3),
        "dt_max_s": round(s[-1], 3),
        "dt_abs_median_s": round(statistics.median(abs(d) for d in s), 3),
    }


# ---------------------------------------------------------------------------
# 对外：批量算候选对的 dt
# ---------------------------------------------------------------------------
def compute_pair_dts(
    tracks_dir: str,
    dataset: str,
    pairs: Sequence[Dict[str, Any]],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """为一批候选对算 dt，返回 `{(track_a, track_b): 结果}`。

    【为什么按需算而不是全量预生成】
    候选对数量不大（十几个），但每对都要读两个 CSV。
    航迹文件本身会被后端 loader 缓存，
    这里单独读一遍是**一次性**开销（bundle 有缓存兜住）。
    """
    calib = get_calibration(dataset)
    cache: Dict[Tuple[str, str], List[Point]] = {}

    def get(sensor: str, tid: str) -> List[Point]:
        key = (sensor, tid)
        if key not in cache:
            raw = _load_raw_track(tracks_dir, sensor, tid)
            bias = calib.bias_for(sensor)
            cache[key] = (
                [(t, *rotate_enu(e, n, bias)) for t, e, n in raw]
                if bias
                else raw
            )
        return cache[key]

    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for p in pairs:
        ta, tb = str(p.get("a") or ""), str(p.get("b") or "")
        if not ta or not tb:
            continue
        sa, na = _parse_sensor_track(ta)
        sb, nb = _parse_sensor_track(tb)
        A = get(sa, na)
        B = get(sb, nb)
        if not A or not B:
            out[(ta, tb)] = {"ok": False, "reason": "empty_track", "dt_s": None}
            continue

        r = pair_dt(A, B)
        # 方向归一化：契约里 dt 以 track_a 为基准。
        # 若实际基准是 b（点数更少），符号要翻转才是 "b − a"。
        if r.get("dt_s") is not None and len(A) > len(B):
            r["dt_s"] = -r["dt_s"]
            r["dt_mean_s"] = -r["dt_mean_s"]
            r["dt_min_s"], r["dt_max_s"] = -r["dt_max_s"], -r["dt_min_s"]
        out[(ta, tb)] = r
    return out
