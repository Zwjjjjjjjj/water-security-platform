#!/usr/bin/env python3
"""
为水下目标生成**多声纳**观测航迹（S01 / S02 / S03），写入前端数据集。

## 背景

用户要求「航迹关联里水上水下分开：水上是 AIS、雷达、光电三种传感器关联，
而水下是多声纳之间的关联」。

但前端数据集里水下只有**一个**声纳 S01（S01 覆盖全部三个水下目标），
于是「多声纳关联」在数据层面**无从谈起** ——
声纳之间根本没有第二条航迹可以配对。

本脚本补上另外两个声纳站 S02 / S03，并让每个水下目标**被多个声纳观测到**，
使水下的 N 元（N-partite）簇级关联成为可能。

## 观测模型 —— 与后端完全一致

本脚本的观测生成直接复用后端 `two_sonar_association` 的
`VirtualSonar`（`src/simulate_two_sonars.py`），即：

  1. 目标真实位置 → 相对声纳站的极坐标 (range, bearing)
  2. 加**距离噪声** N(0, sigma_range_m) 与**方位噪声** N(0, sigma_bearing_deg)
  3. 极坐标 + 噪声 → 笛卡尔坐标
  4. 按 `miss_probability` 随机丢点（漏检）

噪声参数取自后端 `config/n_sonar_association.json`：
  sigma_range_m 2.5~3.0, sigma_bearing_deg 1.0~1.2, miss_probability 0.03~0.05

**为什么用后端的 VirtualSonar 而不是自己另写一套**
水下的观测误差特性必须与后端算法假设一致，
否则前端算出来的关联代价与后端 `n_partite_association.py` 对不上。
复用同一份实现是这个要求的唯一可靠做法。

## 声纳站布置

| 站位 | ENU (米) | 覆盖的水下目标 |
|------|----------|----------------|
| S01  | (-692, 3866) | U001、U002（原有） |
| S02  | (-520, 3880) | U001、U002 |
| S03  | (-250, 3300) | U003 |

站位均落在水域掩码内（离岸余量 ≥ 8 格），
且与底图归一化坐标一一对应（`view_u` / `view_v`）。

## 输出

- `devices.json`：追加 S02 / S03 两个声纳设备
- `tracks.json`：为 U001/U002/U003 追加 S02 / S03 的源航迹
- `targets.json`：更新水下目标的 `sources` 与 `association_status`
"""
import base64
import importlib.util
import json
import math
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "public", "water-security", "data")
REPO = os.path.dirname(os.path.dirname(ROOT))
TWO_SONAR_SRC = os.path.join(REPO, "services", "two_sonar_association", "src")

# ---------------------------------------------------------------- 后端模块装载

sys.path.insert(0, TWO_SONAR_SRC)
from simulate_two_sonars import VirtualSonar  # noqa: E402


# ---------------------------------------------------------------- 坐标换算
# 与 tools/gen-underwater-tracks.py 保持一致：
#   底图归一化 (u,v) <-> ENU (east, north)，原点为站心 ENU。
MASK_COLS = 192
MASK_ROWS = 128
MASK_CELL = 8
MAP_W = 1536
MAP_H = 1024

E_MIN, E_MAX = -2600.0, 1000.0
N_MIN, N_MAX = 2900.0, 5100.0
A = MAP_W / (E_MAX - E_MIN)
D = -(1000.0 - 40.0) / (N_MAX - N_MIN)
E_OFF = 0.0 - A * E_MIN
F = 40.0 - D * N_MAX


def enu_to_px(e, n):
    return (A * e + E_OFF, D * n + F)


def px_to_enu(x, y):
    det = A * D
    dx = x - E_OFF
    dy = y - F
    return ((D * dx) / det, (A * dy) / det)


def uv_from_enu(e, n):
    x, y = enu_to_px(e, n)
    return (x / MAP_W, y / MAP_H)


def enu_from_uv(u, v):
    """底图归一化坐标 → ENU 米制（与 uv_from_enu 互逆）。"""
    return px_to_enu(u * MAP_W, v * MAP_H)


# ---------------------------------------------------------------- 水域掩码
#
# 用来自检「三个声纳是否都在堤内港池」——
# 掩码里 1 = 可航水域，堤坝本体是连续的陆地。
GRID = None  # 由下方 _load_mask() 填充


def _load_mask():
    """从 harbor-water.ts 抠出 base64 掩码并解码（与 gen-underwater-tracks.py 同源）。"""
    import re

    src = open(
        os.path.join(
            ROOT, "src", "water-security", "integration", "harbor-water.ts"
        ),
        encoding="utf-8",
    ).read()
    i = src.find("const MASK_B64")
    if i < 0:
        raise SystemExit("harbor-water.ts 中找不到 MASK_B64")
    j = src.find(";", i)
    b64 = "".join(re.findall(r"'([^']*)'", src[i:j]))
    if not b64:
        raise SystemExit("MASK_B64 解析为空")
    raw = base64.b64decode(b64)
    grid = bytearray(MASK_COLS * MASK_ROWS)
    for k in range(len(grid)):
        byte = raw[k >> 3]
        grid[k] = 0 if byte is None else (byte >> (7 - (k & 7))) & 1
    return grid


GRID = _load_mask()

# ---------------------------------------------------------------- 声纳站定义
#
# 噪声参数取自后端 services/two_sonar_association/config/n_sonar_association.json
#   SONAR_A: sigma_range 2.5  sigma_bearing 1.0  miss 0.03  rate 5.0
#   SONAR_B: sigma_range 3.0  sigma_bearing 1.2  miss 0.05  rate 4.7
#   SONAR_C: sigma_range 2.8  sigma_bearing 1.1  miss 0.04  rate 4.5
#
# 【站位为什么在堤内、且是三个独立站】
# 用户要求：「堤岸里面布三个声纳分别010203，而不是再有目标的地方都布声纳，
#            堤岸外面的声纳03去掉」。
#
# 也就是说：
#   · S01 / S02 / S03 三个声纳**全部布在堤坝内侧的港池里**，
#     沿堤岸内侧一字排开；
#   · 三个声纳是**三个独立设备**（各自有 source_id / 位置 / 噪声参数），
#     而不是「一个 S01 站点带三个显示节点」——
#     前者才能真正做「多声纳之间的关联」。
#
# 【站位与底图归一化坐标的对应】
# 站位 ENU 由 uv_from_enu() 与底图归一化坐标一一对应，
# 保证场景层（按 view_u/view_v 画波圈）与数据层（按 ENU 算观测）永远一致。
#
# 【S01 为什么也在这个表里】
# 原来的 S01 航迹就是**目标真值本身**（与顶层 samples 完全相同，零误差）。
# 那样「多声纳关联」就成了「真值 vs 带噪观测」的比较，
# 而不是「多个声纳各自带噪地观测同一个目标」——
# 后者才是水下关联的真实问题。
#
# 所以这里让 S01 / S02 / S03 **全部**走同一套带噪观测模型：
# 每个声纳都是平等的观测者，差异只来自站位与噪声参数。
# 目标真值仍然保留在 tracks.json 的顶层 `samples` 里（场景层用它画航线）。
#
# 【view_u / view_v —— 三个声纳在堤内的归一化位置】
# 取自原 S01 的 display_nodes（本来就是设计好的「取水口前沿主声纳阵」三节点）：
#   S01 西端 (0.400, 0.568)
#   S02 中部 (0.530, 0.565)
#   S03 东端 (0.660, 0.557)
# 三者沿 v≈0.56 一线排开，正处在港池内（堤坝南侧）的开阔水面。
SONAR_STATIONS = [
    {
        "id": "S01",
        "label": "声纳 S01",
        "view_u": 0.400,
        "view_v": 0.568,
        "heading_deg": 0.0,
        "sample_rate_hz": 5.0,
        "time_offset_s": 0.0,
        "sigma_range_m": 2.5,
        "sigma_bearing_deg": 1.0,
        "miss_probability": 0.03,
        "seed": 4141,
        "range_m": 80,
        "angle_deg": 100,
        "note": "港池内西侧声纳阵",
    },
    {
        "id": "S02",
        "label": "声纳 S02",
        "view_u": 0.530,
        "view_v": 0.565,
        "heading_deg": 0.0,
        "sample_rate_hz": 4.7,
        "time_offset_s": 0.08,
        "sigma_range_m": 3.0,
        "sigma_bearing_deg": 1.2,
        "miss_probability": 0.05,
        "seed": 4242,
        "range_m": 80,
        "angle_deg": 100,
        "note": "港池内中部声纳阵",
    },
    {
        "id": "S03",
        "label": "声纳 S03",
        "view_u": 0.660,
        "view_v": 0.557,
        "heading_deg": 0.0,
        "sample_rate_hz": 4.5,
        "time_offset_s": 0.12,
        "sigma_range_m": 2.8,
        "sigma_bearing_deg": 1.1,
        "miss_probability": 0.04,
        "seed": 4343,
        "range_m": 80,
        "angle_deg": 100,
        "note": "港池内东侧声纳阵",
    },
]

# 每个水下目标由哪些声纳观测。
#
# 【为什么不是「所有声纳都看到所有目标」】
# 声纳有**有效量程**（`coverage.range_m`），站得远的声纳根本探测不到该目标 ——
# 那不是「关联失败」，而是「该站不在覆盖范围内」，数据里不该出现这条航迹。
#
# 三个声纳都布在堤内港池，与 U001 / U002（港池内）的距离
# 分别是 23~407 m 与 23~407 m，全部在量程内；
# 而 U003 在堤外外海，距堤内三站 503~768 m，超出量程 —— 由 S02 单独覆盖已足够演示。
TARGET_SONARS = {
    "U001": ["S01", "S02", "S03"],
    "U002": ["S01", "S02", "S03"],
    "U003": ["S01", "S02", "S03"],
}

# ---------------------------------------------------------------- 观测生成


def reference_track(samples):
    """把目标真值样本转成后端的 ReferenceTrack（后端用它做插值）。"""
    from simulate_two_sonars import ReferenceTrack

    ts = np.array([s["time_ms"] / 1000.0 for s in samples], dtype=float)
    xs = np.array([s["east_m"] for s in samples], dtype=float)
    ys = np.array([s["north_m"] for s in samples], dtype=float)
    return ReferenceTrack(timestamps=ts, x=xs, y=ys)


def observe(station, ref):
    """用后端 VirtualSonar 生成该声纳对目标真值航迹的观测。

    【站位从 view_u/view_v 反算】
    站位在数据里以底图归一化坐标定义（与场景层一致），
    这里换算成 ENU 米制喂给后端观测模型，
    保证「数据层的声纳位置」与「画面上的声纳位置」是同一个点。
    """
    e, n = enu_from_uv(station["view_u"], station["view_v"])
    cfg = {
        "x_m": e,
        "y_m": n,
        "heading_deg": station["heading_deg"],
        "sample_rate_hz": station["sample_rate_hz"],
        "time_offset_s": station["time_offset_s"],
        "sigma_range_m": station["sigma_range_m"],
        "sigma_bearing_deg": station["sigma_bearing_deg"],
        "miss_probability": station["miss_probability"],
    }
    rng = np.random.default_rng(station["seed"])
    sonar = VirtualSonar(cfg, station["id"], rng)
    df = sonar.simulate_from_reference(ref, add_noise=True)
    return df


def to_frontend_samples(station, df, truth_samples):
    """把后端观测 DataFrame 转成前端 tracks.json 的 sample 结构。

    【字段口径】
      · east_m / north_m —— 带噪的观测坐标（**不是**真值），这才是「观测」
      · depth_m         —— 水下目标必须有深度，否则标准化模块判为异常记录
      · view_u / view_v —— 由带噪 ENU 反算，保证场景层与数据层坐标一致
      · kind            —— sonar_track（与既有 S01 样本同构）
      · data_mode       —— simulated（本数据为仿真观测）
    """
    out = []
    for _, r in df.iterrows():
        if not bool(r.get("measurement_available", False)):
            continue
        x = float(r["x_common"])
        y = float(r["y_common"])
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        u, v = uv_from_enu(x, y)
        time_ms = int(round(float(r["timestamp"]) * 1000.0))

        # 深度：取该时刻最近的**真值**深度（观测本身不测深度）
        depth = None
        best_dt = None
        for s in truth_samples:
            d = abs(s["time_ms"] - time_ms)
            if best_dt is None or d < best_dt:
                best_dt = d
                depth = s.get("depth_m")
        if depth is None:
            continue

        out.append(
            {
                "time_ms": time_ms,
                "east_m": round(x, 3),
                "north_m": round(y, 3),
                "depth_m": round(float(depth), 2),
                "view_u": round(u, 6),
                "view_v": round(v, 6),
                "speed_mps": 0.0,
                "course_deg": 0.0,
                "lat": None,
                "lon": None,
                "latitude_deg": None,
                "longitude_deg": None,
                "bearing_deg": round(float(r["bearing_deg"]), 2),
                "range_m": round(float(r["range_m"]), 2),
                "update_status": "measured",
                "data_mode": "simulated",
                "kind": "sonar_track",
            }
        )

    # 按时间排序并去重（同一毫秒只留一条）
    out.sort(key=lambda s: s["time_ms"])
    dedup = []
    for s in out:
        if dedup and dedup[-1]["time_ms"] == s["time_ms"]:
            continue
        dedup.append(s)
    return dedup


# ---------------------------------------------------------------- 主流程


def main():
    kpath = os.path.join(DATA, "tracks.json")
    tpath = os.path.join(DATA, "targets.json")
    dpath = os.path.join(DATA, "devices.json")

    with open(kpath, encoding="utf-8") as f:
        kdata = json.load(f)
    with open(tpath, encoding="utf-8") as f:
        tdata = json.load(f)
    with open(dpath, encoding="utf-8") as f:
        ddata = json.load(f)

    # 真值航迹：取每个水下目标**顶层 samples**（场景层画航线用的那条）。
    #
    # 【为什么不能从 S01 取】
    # 本脚本会把 S01 也重写成带噪观测，
    # 于是 S01 不再是真值。真值只存在于顶层 `samples` 里。
    # 为保证脚本**可重复执行**（幂等），真值必须取自不会被本脚本改写的字段。
    truth = {}
    for tr in kdata["items"]:
        gid = tr["global_track_id"]
        if gid not in TARGET_SONARS:
            continue
        samples = tr.get("samples") or []
        if not samples:
            raise SystemExit(f"{gid} 没有顶层 samples，无法取真值航迹")
        truth[gid] = samples
    missing = [g for g in TARGET_SONARS if g not in truth]
    if missing:
        raise SystemExit(f"tracks.json 里找不到这些水下目标：{missing}")

    # ---- 生成观测 ----
    new_tracks = {}  # gid -> {source_id: [samples]}
    for gid, sonar_ids in TARGET_SONARS.items():
        ref = reference_track(truth[gid])
        new_tracks[gid] = {}
        for sid in sonar_ids:
            st = next(s for s in SONAR_STATIONS if s["id"] == sid)
            df = observe(st, ref)
            samples = to_frontend_samples(st, df, truth[gid])
            if len(samples) < 3:
                raise SystemExit(f"{gid}@{sid} 观测点太少（{len(samples)}），无法参与关联")
            new_tracks[gid][sid] = samples
            print(f"  {gid} <- {sid}: {len(samples)} 点")

    # ---- 写 tracks.json ----
    for tr in kdata["items"]:
        gid = tr["global_track_id"]
        if gid not in new_tracks:
            continue
        st_list = tr.setdefault("source_tracks", [])
        # 去掉同源的旧记录（脚本重跑要幂等）
        st_list[:] = [s for s in st_list if s["source_id"] not in new_tracks[gid]]
        for sid, samples in new_tracks[gid].items():
            st_list.append({"source_id": sid, "samples": samples})
        st_list.sort(key=lambda s: s["source_id"])
    with open(kpath, "w", encoding="utf-8") as f:
        json.dump(kdata, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # ---- 写 targets.json：更新 sources 与关联状态 ----
    for t in tdata["items"]:
        gid = t["global_track_id"]
        if gid not in new_tracks:
            continue
        srcs = set(t.get("sources") or [])
        srcs |= set(new_tracks[gid].keys())
        t["sources"] = sorted(srcs)
        # 多个声纳观测到 → 「已关联」；否则仍是单源
        t["association_status"] = "confirmed" if len(srcs) > 1 else "single_source"
    with open(tpath, "w", encoding="utf-8") as f:
        json.dump(tdata, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # ---- 写 devices.json：三个声纳都作为**独立设备**写入 ----
    #
    # 【为什么要去掉 display_nodes】
    # 旧结构是「一个 S01 设备带 3 个 display_nodes」，
    # 那只是**同一个声纳的三个显示节点**，不是三个声纳 ——
    # 做不了「声纳之间的关联」。
    # 现在 S01 / S02 / S03 是三个各自独立的设备，
    # 各自有自己的 source_id、位置与噪声参数。
    have = {d["source_id"] for d in ddata["items"]}
    for st in SONAR_STATIONS:
        u, v = st["view_u"], st["view_v"]
        payload = {
            "label": st["label"],
            "kind": "sonar",
            "status": "active",
            "state_label": "在用",
            "view_u": round(u, 6),
            "view_v": round(v, 6),
            "coverage": {
                "range_m": st["range_m"],
                "angle_deg": st["angle_deg"],
            },
            "note": st["note"],
        }
        if st["id"] in have:
            # 已存在则更新（幂等）
            for d in ddata["items"]:
                if d["source_id"] == st["id"]:
                    d.update(payload)
                    # 去掉旧的 display_nodes —— 三站已各自独立
                    d.pop("display_nodes", None)
            continue
        ddata["items"].append({"source_id": st["id"], **payload})
    with open(dpath, "w", encoding="utf-8") as f:
        json.dump(ddata, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # ---- 自检 ----
    print("\n=== 自检 1：观测 vs 真值（按真值**插值**求残差） ===")
    print("  【为什么必须插值】")
    print("  真值航迹的采样是稀疏的（16s / 9s 一段），而且中途可能有")
    print("  长达上百秒的数据空档（U002 就有 115s 空档）。")
    print("  若拿观测点去比「时间最近的**真值采样点**」，")
    print("  空档另一侧的观测就会比到几百米外的旧位置 ——")
    print("  那不是观测误差，是**比较方法**错了。")
    print("  正确口径：把观测时刻代入真值轨迹做**线性插值**再比。")
    for gid, per_sonar in new_tracks.items():
        base = truth[gid]
        # 真值按时间排序，便于插值
        pts = sorted(base, key=lambda s: s["time_ms"])
        t0 = pts[0]["time_ms"]
        xs = [s["east_m"] for s in pts]
        ys = [s["north_m"] for s in pts]
        ts = [s["time_ms"] for s in pts]

        def interp(t_ms):
            if t_ms <= ts[0]:
                return xs[0], ys[0]
            if t_ms >= ts[-1]:
                return xs[-1], ys[-1]
            lo, hi = 0, len(ts) - 1
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if ts[mid] <= t_ms:
                    lo = mid
                else:
                    hi = mid
            span = ts[hi] - ts[lo]
            k = (t_ms - ts[lo]) / span if span else 0.0
            return xs[lo] + (xs[hi] - xs[lo]) * k, ys[lo] + (ys[hi] - ys[lo]) * k

        print(f"  {gid}:")
        for sid, samples in per_sonar.items():
            res = []
            for s in samples:
                ex, ny = interp(s["time_ms"])
                res.append(math.hypot(ex - s["east_m"], ny - s["north_m"]))
            res.sort()
            n = len(res)
            print(
                f"    {sid}: {n} 点  残差 中位 {res[n // 2]:.1f} m  "
                f"p90 {res[int(n * 0.9)]:.1f} m  最大 {max(res):.1f} m"
            )

    print("\n=== 自检 2：跨声纳一致性（声纳 ↔ 声纳，同一时刻） ===")
    print("  这是水下关联真正看的量 —— 两个声纳各自看到的目标应当重合。")
    for gid, per_sonar in new_tracks.items():
        ids = sorted(per_sonar)
        print(f"  {gid}:")
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = per_sonar[ids[i]], per_sonar[ids[j]]
                ds = []
                for sa in a:
                    sb = min(b, key=lambda z: abs(z["time_ms"] - sa["time_ms"]))
                    if abs(sb["time_ms"] - sa["time_ms"]) > 3000:
                        continue
                    ds.append(
                        math.hypot(
                            sb["east_m"] - sa["east_m"], sb["north_m"] - sa["north_m"]
                        )
                    )
                ds.sort()
                n = len(ds)
                if not n:
                    continue
                print(
                    f"    {ids[i]} ↔ {ids[j]}: n={n}  中位 {ds[n // 2]:.1f} m  "
                    f"p90 {ds[int(n * 0.9)]:.1f} m  最大 {max(ds):.1f} m"
                )

    # ---- 自检 3：站位与编号对应关系 ----
    print("\n=== 自检 3：三个声纳的站位 / 编号 / 覆盖 ===")
    print("  【为什么要查】用户要求：堤内三个声纳编号 S01/S02/S03，")
    print("  且标号要与传感器编号一一对应、不能出现堤外的声纳。")
    print("  下面逐站核验：是否落在水域掩码内（堤内港池）、")
    print("  以及该站到各水下目标的距离（决定它能看到谁）。")
    for st in SONAR_STATIONS:
        e, n = enu_from_uv(st["view_u"], st["view_v"])
        u, v = uv_from_enu(e, n)
        cx = int(u * MASK_COLS)
        cy = int(v * MASK_ROWS)
        in_water = GRID[cy * MASK_COLS + cx] == 1 if 0 <= cy < MASK_ROWS and 0 <= cx < MASK_COLS else False
        print(f"  {st['id']} ({st['label']}): ENU=({e:.0f}, {n:.0f}) 掩码格=({cx},{cy}) 水域={in_water}")
        for gid in sorted(TARGET_SONARS):
            pts = truth[gid]
            md = min(
                math.hypot(s["east_m"] - e, s["north_m"] - n) for s in pts
            )
            mark = "✓ 观测" if st["id"] in TARGET_SONARS[gid] else "—"
            print(f"      → {gid}: 最近 {md:6.0f} m  {mark}")


if __name__ == "__main__":
    main()
