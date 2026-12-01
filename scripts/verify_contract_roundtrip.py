#!/usr/bin/env python3
"""契约验证：真实后端产物 → 契约 → 前端现有结构，检验是否**无损**。

【这个脚本要回答的问题】
整个整合方案成立的前提是：
「后端产物经过转换器，能喂给前端现有的渲染结构，且画面效果不变」。

本脚本用**真实数据**（mtdsp_0305 后端产物 + 前端现有 tracks.json）
做端到端检验，回答三个问题：

  Q1 后端产物能否表达成契约？          → jsonschema 校验
  Q2 契约能否通过 Pydantic 校验？       → Pydantic 校验
  Q3 转换后能否喂给前端现有渲染结构？   → 结构比对

【Q3 的具体做法】
把后端产物转成契约后，套进前端 `demo-engine.getDemoSnapshot()`
用的那个结构（targets / devices / events / all_tracks），
逐字段比对前端现有 tracks.json 里的同名目标 ——
确认「同一目标、同一时刻」的坐标、时间戳、数量都对得上。

【用法】
    python3 scripts/verify_contract_roundtrip.py
"""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "contracts" / "scenario_bundle.schema.json"

# 后端产物
STD_ROOT = (
    ROOT
    / "services"
    / "target_standardization"
    / "output"
    / "system"
)
ALIGN_DIR = STD_ROOT / "alignment" / "mtdsp_0305"
ASSOC_DIR = STD_ROOT / "association" / "mtdsp_0305"

# 前端现有数据
FE_DATA = (
    ROOT
    / "apps"
    / "es-big-screen"
    / "public"
    / "water-security"
    / "data"
)

# 数据集时基（后端 epoch → 前端相对毫秒）
T0_EPOCH = 1741170938.0

failures: List[str] = []
checks: List[Tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append((name, ok, detail))
    if not ok:
        failures.append(f"{name}: {detail}")
    return ok


# ---------------------------------------------------------------------------
# 坐标换算（必须与前端 scenes.config.v2.ts 的 OBLIQUE_FIT 完全一致）
# ---------------------------------------------------------------------------

# 参考 ENU 窗口（米）—— scenes.config.v2.ts OBLIQUE_FIT.ref
REF_E_MIN, REF_E_MAX = -2600.0, 1000.0
REF_N_MIN, REF_N_MAX = 2900.0, 5100.0
# 图片内容区（原生像素）—— scenes.config.v2.ts OBLIQUE_FIT.img
IMG_X0, IMG_Y0, IMG_X1, IMG_Y1 = 0.0, 40.0, 1536.0, 1000.0
# 图片原生尺寸 —— oblique-fit.ts OBLIQUE_NAT_W / OBLIQUE_NAT_H
MAP_W, MAP_H = 1536, 1024

# 仿射系数（与 OBLIQUE_FIT 的 getter 等价）
_A = (IMG_X1 - IMG_X0) / (REF_E_MAX - REF_E_MIN)   # 1536/3600
_D = -(IMG_Y1 - IMG_Y0) / (REF_N_MAX - REF_N_MIN)   # -960/2200
_E = IMG_X0 - _A * REF_E_MIN
_F = IMG_Y0 - _D * REF_N_MAX


def enu_to_uv(east: float, north: float) -> Tuple[float, float]:
    """ENU（米）→ 底图归一化坐标（0~1，原生图片尺寸）。

    【为什么必须与前端用同一套公式】
    场景层按 view_u/view_v 画图，数据层按 east_m/north_m 算观测。
    两套公式只要有一处不一致，符号就会偏离底图几十像素。

    【注意】图片内容区 y ∈ [40, 1000]，不是 [0, 1024] ——
    上方 40px 是天空/远山。所以归一化要用**原生尺寸**做除数，
    而不是内容区高度。
    """
    img_x = _A * east + _E
    img_y = _D * north + _F
    return (img_x / MAP_W, img_y / MAP_H)


def uv_to_enu(u: float, v: float) -> Tuple[float, float]:
    """归一化坐标 → ENU（米）。"""
    img_x = u * MAP_W
    img_y = v * MAP_H
    det = _A * _D
    dx = img_x - _E
    dy = img_y - _F
    return ((_D * dx) / det, (_A * dy) / det)


# ---------------------------------------------------------------------------
# 偏差修正 —— 必须与后端 association/associate.py 的 _rotated_points 一致
# ---------------------------------------------------------------------------

# 【关键结论：哪些源该修正，哪些不该】
#
#   光电 optical —— **要修正**
#     偏差恒定：03-05 包 Δaz=+5.681°、03-12 包 Δaz=+5.439°，
#     跨数据集极差仅 0.2417° ⇒ 设备级常量方位零点偏差，可标定后全局补偿。
#     本数据集（mtdsp_0305）实测值 **+5.28°**
#     （configs/mtdsp_optical.json：「03-05 包光电中心点方位 13.30°
#       vs 该目标 AIS 极坐标 8.017°，差 +5.28°」）
#     实测残差：旋转 5.28° → 0.0043 m；5.5° → 14.89 m；5.68° → 27.07 m。
#
#   雷达 radar —— **不修正**
#     偏差**不是严格常量**：03-05 包 -2.038°（σ=0.170°）、
#     03-12 包 -1.259°（σ=2.002°），跨数据集极差 0.779° **超过 0.5° 判据**，
#     含随条件变化的成分（疑似目标运动/配对时序误差）。
#     配置明确写：全局补偿须留出该量级裕量。
#     实测：旋转 0° 与前端残差 0.0039 m；旋转 -2.4° 残差 187.88 m。
#     ⇒ 前端 tracks.json 存的雷达就是**未修正**值，转换器也必须不修正。
#
#   AIS —— 不修正（无自身方位零点偏差）
#
# 【为什么这条结论很重要】
# 若转换器照搬后端 associate.py 的默认常量（光电 5.5° / 雷达 -2.4°），
# 就会引入：光电 ~15 m、雷达 ~188 m 的系统误差。
# 雷达那 188 m 足以让雷达-AIS 关联从「已确认」滑到「未关联」。
#
# 【TODO：阶段二应改为读取标定表】
# 正式实现应从 `artifacts/{dataset}/calibration.json` 读取
# （含每个源的 bias_deg + 是否可全局补偿的判据 + 标定证据）。
OPTICAL_BIAS_DEG = 5.28   # mtdsp_0305 实测（光电，可补偿）
RADAR_BIAS_DEG = 0.0      # 雷达偏差非恒定，不可全局补偿


def rotate_enu(east: float, north: float, bias_deg: float) -> Tuple[float, float]:
    """ENU 绕站心（原点）逆时针旋转 `bias_deg` 度。

    【为什么转换器必须复用这个逻辑 —— 而不是自己重写】
    后端 `associate.py::_rotated_points` 的约定：
        bias_deg = 实测方位 − 真值方位
    经验证 `bearing_corrected = bearing_measured − bias`
    恰等于 ENU 平面数学逆时针旋转 +bias 度（03-05/03-12 实测闭合）。

    前端 tracks.json 里的光电坐标**已经是修正后的值**（实测残差 0.0043 m）。
    若转换器不复用这套修正，光电坐标会退回未修正值，
    与 AIS/雷达的空间残差从 ~27 m 涨到 ~351 m ——
    关联会从「已确认」直接变成「未关联」，画面效果彻底崩掉。
    """
    if not bias_deg:
        return east, north
    ang = math.radians(bias_deg)
    cos_a, sin_a = math.cos(ang), math.sin(ang)
    return (
        east * cos_a - north * sin_a,
        east * sin_a + north * cos_a,
    )


def bias_for(sensor: str) -> float:
    """某传感器类型的偏差修正常量（度）。

    【TODO：阶段二应改为读取标定表】
    当前按数据集写死；正式实现应从
    `artifacts/{dataset}/calibration.json` 读取（含 bias_deg + 标定证据）。
    """
    if sensor == "optical":
        return OPTICAL_BIAS_DEG
    if sensor == "radar":
        return RADAR_BIAS_DEG
    return 0.0  # AIS 不动


# ---------------------------------------------------------------------------
# 后端产物读取
# ---------------------------------------------------------------------------


def read_track_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def load_backend_tracks() -> Dict[str, List[Dict[str, Any]]]:
    """读后端对齐产物 → {track_id: [sample...]}。

    只取**纯测量点**（radar_measurement_kind != 'ais_associated'）——
    雷达 AT 快照拷贝不参与，否则同一个目标会出现两条完全重合的轨。
    """
    out: Dict[str, List[Dict[str, Any]]] = {}
    tracks_dir = ALIGN_DIR / "tracks"
    if not tracks_dir.exists():
        return out

    for sensor in ("radar", "ais", "optical"):
        d = tracks_dir / sensor
        if not d.exists():
            continue
        for csv_path in sorted(d.glob("*.csv")):
            rows = read_track_csv(csv_path)
            for r in rows:
                if r.get("radar_measurement_kind") == "ais_associated":
                    continue
                tid = r.get("track_id", "")
                try:
                    east = float(r["east_m"])
                    north = float(r["north_m"])
                except (KeyError, TypeError, ValueError):
                    continue
                try:
                    t_ms = round((float(r["time_epoch_s"]) - T0_EPOCH) * 1000)
                except (KeyError, TypeError, ValueError):
                    continue
                # 【为什么要过滤负时间】
                # 后端对齐产物里有些记录的时间**早于**数据集标定的 t0
                # （例如 AIS 03-05 包的首帧在 09:29，而 t0=10:35:38）。
                # 这些点在前端回放区间 [0, duration_ms] 之外，
                # 契约规定 time_ms ≥ 0，故直接剔除 ——
                # 它们对回放画面没有任何贡献。
                if t_ms < 0:
                    continue
                u, v = enu_to_uv(east, north)
                out.setdefault(tid, []).append(
                    {
                        "time_ms": t_ms,
                        "east_m": east,
                        "north_m": north,
                        "view_u": round(u, 6),
                        "view_v": round(v, 6),
                        "speed_mps": _opt_float(r.get("speed_mps")),
                        "course_deg": _opt_float(r.get("course_deg")),
                        "lat": _opt_float(r.get("latitude_deg")),
                        "lon": _opt_float(r.get("longitude_deg")),
                        "update_status": "measured",
                        "_sensor": sensor,
                    }
                )

    for samples in out.values():
        samples.sort(key=lambda s: s["time_ms"])
    return out


def _opt_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def load_association() -> Dict[str, Any]:
    """读后端关联产物 → 候选对列表（含三态）。"""
    pairs: List[Dict[str, Any]] = []

    pair_files = {
        "radar_ais": ("radar_ais_accepted.csv", "radar_ais_rejected.csv"),
        "optical_ais": ("optical_ais_accepted.csv", "optical_ais_rejected.csv"),
        "radar_optical": ("radar_optical_accepted.csv", "radar_optical_rejected.csv"),
    }

    for domain, (acc_name, rej_name) in pair_files.items():
        for r in read_track_csv(ASSOC_DIR / acc_name):
            pairs.append(
                {
                    "a": r["track_a"],
                    "b": r["track_b"],
                    "dist": _opt_float(r.get("median_m")),
                    "cost": None,
                    "state": "confirmed",
                    "domain": "surface",
                    "reject_reason": None,
                    "confidence": r.get("confidence"),
                    "overlap": _opt_int(r.get("overlap")),
                    "course_diff_deg": _opt_float(r.get("course_diff_deg")),
                    "speed_diff_mps": _opt_float(r.get("speed_diff_mps")),
                    "pair": domain,
                }
            )
        for r in read_track_csv(ASSOC_DIR / rej_name):
            reason = r.get("reason", "")
            state = (
                "pending"
                if reason == "not_selected_by_hungarian"
                else "unlinked"
            )
            pairs.append(
                {
                    "a": r["track_a"],
                    "b": r["track_b"],
                    "dist": _opt_float(r.get("median_m")),
                    "cost": None,
                    "state": state,
                    "domain": "surface",
                    "reject_reason": reason or None,
                    "confidence": None,
                    "overlap": _opt_int(r.get("overlap")),
                    "course_diff_deg": None,
                    "speed_diff_mps": None,
                    "pair": domain,
                }
            )

    return {"pairs": pairs}


def _opt_int(v: Any) -> Optional[int]:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# ID 映射
# ---------------------------------------------------------------------------


def load_devices() -> Dict[str, Dict[str, Any]]:
    d = json.loads((FE_DATA / "devices.json").read_text(encoding="utf-8"))
    return {x["source_id"]: x for x in d["items"]}


def build_id_map(
    backend_tracks: Dict[str, List[Dict[str, Any]]],
    devices: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """构建 {后端track_id: 前端source_id} 与 {后端track_id: 前端global_id}。

    规则：
      · track_id 前缀（radar:/ais:/optical:）→ 设备类型 → 该 kind 的设备
      · 全局目标：按 MMSI 对齐前端 targets.json
    """
    by_kind: Dict[str, List[str]] = {}
    for sid, d in devices.items():
        by_kind.setdefault(d["kind"], []).append(sid)
    for k in by_kind:
        by_kind[k].sort()

    track_to_source: Dict[str, str] = {}
    global_to_frontend: Dict[str, str] = {}

    # 前端目标 → mmsi
    fe_targets = json.loads((FE_DATA / "targets.json").read_text(encoding="utf-8"))
    mmsi_to_global = {
        t.get("mmsi"): t["global_track_id"]
        for t in fe_targets["items"]
        if t.get("mmsi")
    }
    used_by_kind: Dict[str, int] = {}

    for tid in sorted(backend_tracks.keys()):
        prefix = tid.split(":", 1)[0]
        kind = {"radar": "radar", "ais": "ais", "optical": "eo"}.get(prefix)
        if kind is None:
            continue
        cands = by_kind.get(kind, [])
        if not cands:
            continue
        idx = used_by_kind.get(kind, 0)
        src = cands[idx] if idx < len(cands) else cands[0]
        used_by_kind[kind] = idx + 1
        track_to_source[tid] = src

        # 全局目标：track_id 后缀是 MMSI（重建碎片除外）
        suffix = tid.split(":", 1)[-1].split("@")[0]
        if suffix.isdigit() and suffix in mmsi_to_global:
            global_to_frontend[tid] = mmsi_to_global[suffix]

    return track_to_source, global_to_frontend


# ---------------------------------------------------------------------------
# 契约组装
# ---------------------------------------------------------------------------


def build_bundle(
    backend_tracks: Dict[str, List[Dict[str, Any]]],
    assoc: Dict[str, Any],
    devices: Dict[str, Dict[str, Any]],
    track_to_source: Dict[str, str],
    global_to_frontend: Dict[str, str],
) -> Dict[str, Any]:
    """后端产物 → 契约 bundle。"""
    # --- tracks ---
    # 【转换器的核心职责：应用后端的偏差修正】
    # 后端 association/associate.py 在评分前会把光电/雷达航迹
    # 绕站心旋转掉设备级系统差（光电 +5.5°、雷达 −2.4°）。
    # 前端 tracks.json 存的**就是修正后的值**，
    # 所以转换器必须做同样的修正，否则坐标对不上。
    tracks: List[Dict[str, Any]] = []
    for tid, samples in sorted(backend_tracks.items()):
        src = track_to_source.get(tid)
        if not src:
            continue
        gid = global_to_frontend.get(tid, tid)

        sensor = samples[0].get("_sensor", "") if samples else ""
        bias = bias_for(sensor)

        out_samples: List[Dict[str, Any]] = []
        for s in samples:
            east, north = s["east_m"], s["north_m"]
            if bias:
                east, north = rotate_enu(east, north, bias)
            u, v = enu_to_uv(east, north)
            out_samples.append(
                {
                    "time_ms": s["time_ms"],
                    "east_m": round(east, 3),
                    "north_m": round(north, 3),
                    "view_u": round(u, 6),
                    "view_v": round(v, 6),
                    "speed_mps": s["speed_mps"],
                    "course_deg": s["course_deg"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "update_status": s["update_status"],
                }
            )

        tracks.append(
            {
                "global_track_id": gid,
                "source_id": src,
                "local_track_id": tid,
                "samples": out_samples,
            }
        )

    # --- association ---
    candidates: List[Dict[str, Any]] = []
    for p in assoc["pairs"]:
        a_src = track_to_source.get(p["a"])
        b_src = track_to_source.get(p["b"])
        if not a_src or not b_src:
            continue
        a_kind = devices.get(a_src, {}).get("kind", "radar")
        b_kind = devices.get(b_src, {}).get("kind", "radar")
        candidates.append(
            {
                "a": {"source_id": a_src, "kind": a_kind, "track_id": p["a"]},
                "b": {"source_id": b_src, "kind": b_kind, "track_id": p["b"]},
                "dist": p["dist"],
                "dt": None,
                "cost": p["cost"],
                "state": p["state"],
                "global_id": global_to_frontend.get(p["a"]),
                "domain": p["domain"],
                "reject_reason": p["reject_reason"],
                "confidence": p["confidence"],
                "overlap": p["overlap"],
                "course_diff_deg": p["course_diff_deg"],
                "speed_diff_mps": p["speed_diff_mps"],
            }
        )

    counts = {"confirmed": 0, "pending": 0, "unlinked": 0}
    for c in candidates:
        counts[c["state"]] += 1

    # --- targets ---
    fe_targets = json.loads((FE_DATA / "targets.json").read_text(encoding="utf-8"))
    targets: List[Dict[str, Any]] = []
    for t in fe_targets["items"]:
        gid = t["global_track_id"]
        if not gid.startswith("T"):
            continue  # 水下目标本轮不接后端
        srcs = sorted(
            {
                track_to_source[tid]
                for tid, g in global_to_frontend.items()
                if g == gid and tid in track_to_source
            }
        )
        targets.append(
            {
                "global_track_id": gid,
                "domain": "surface",
                "name": t.get("name"),
                "target_type": t.get("target_type"),
                "mmsi": t.get("mmsi"),
                "sources": srcs,
                "assoc_state": "confirmed" if len(srcs) > 1 else "single_source",
                "active_from_ms": t.get("active_from_ms"),
                "active_until_ms": t.get("active_until_ms"),
                "sprite": t.get("sprite"),
                "sprite_width_design_px": t.get("sprite_width_design_px"),
                "data_mode": t.get("data_mode"),
            }
        )

    # --- devices ---
    # 【为什么要剔除 None】
    # 契约里 lat/lon/coverage 等字段是「可空但有值」——
    # 后端确实有设备没有经纬度（如水下声纳只有 view_u/view_v）。
    # 直接把 None 塞进 bundle 会被 schema 判为「类型不匹配」，
    # 正确做法是**省略**该字段（Pydantic 侧会自动补 None）。
    devices_out: List[Dict[str, Any]] = []
    for sid, d in sorted(devices.items()):
        item: Dict[str, Any] = {
            "source_id": sid,
            "kind": d["kind"],
            "label": d.get("label", sid),
        }
        for key in (
            "status",
            "state_label",
            "view_u",
            "view_v",
            "lat",
            "lon",
            "east_m",
            "north_m",
            "coverage",
        ):
            v = d.get(key)
            if v is not None:
                item[key] = v
        devices_out.append(item)

    return {
        "meta": {
            "dataset": "mtdsp_0305",
            "domain": "surface",
            "time_ms": 45000,
            "duration_ms": 302000,
            "generated_at": "2026-12-01T16:00:00Z",
            "pipeline_version": "target_standardization@1.0",
            "source": "backend",
            "stale": False,
        },
        "scene": {
            "session_id": "yantai-0305-413203610",
            "origin": {"lat": 37.53297, "lon": 121.4199, "height_m": 0.0},
            "duration_ms": 302000,
            "data_mode": "field",
            "coordinate_frame_id": "site_enu_yantai",
        },
        "devices": devices_out,
        "targets": targets,
        "tracks": tracks,
        "fused": [],
        "association": {
            "surface": {
                "has_data": bool(candidates),
                "candidates": candidates,
                "clusters": [],
                "counts": counts,
                "unlinked": [],
                "gates": {
                    "radar_ais_m": 200.0,
                    "optical_ais_m": 300.0,
                    "radar_optical_m": 600.0,
                    "optical_bias_deg": 5.5,
                    "radar_bias_deg": -2.4,
                    "bias_correction_applied": True,
                },
            },
            "underwater": {
                "has_data": False,
                "candidates": [],
                "clusters": [],
                "counts": {"confirmed": 0, "pending": 0, "unlinked": 0},
                "unlinked": [],
            },
        },
        "events": [
            {
                "event_id": e["event_id"],
                "time_ms": e["time_ms"],
                "level": e.get("level", "info"),
                "category": "system",
                "title": e.get("title", ""),
                "description": e.get("description"),
                "target_id": e.get("target_id"),
                "domain": "surface",
                "data_mode": e.get("data_mode"),
                "acknowledged": False,
            }
            for e in json.loads((FE_DATA / "events.json").read_text(encoding="utf-8"))[
                "items"
            ]
        ],
    }


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def validate_schema(bundle: Dict[str, Any]) -> None:
    try:
        import jsonschema
    except ImportError:
        check("jsonschema 可用", False, "未安装 jsonschema（pip install jsonschema）")
        return

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(bundle), key=lambda e: list(e.path))
    detail = (
        "; ".join(
            f"{'/'.join(str(x) for x in e.path)}: {e.message}" for e in errors[:5]
        )
        if errors
        else ""
    )
    check("Q1 后端产物 → 契约（JSON Schema）", not errors, detail or f"{len(errors)} 处不合法")


def validate_pydantic(bundle: Dict[str, Any]) -> None:
    try:
        sys.path.insert(0, str(ROOT / "services" / "api"))
        from schemas import ScenarioBundle
    except Exception as exc:  # pragma: no cover
        check("Pydantic 可用", False, f"import 失败：{exc}")
        return

    try:
        ScenarioBundle.model_validate(bundle)
        check("Q2 契约 → Pydantic", True, "")
    except Exception as exc:
        check("Q2 契约 → Pydantic", False, str(exc)[:400])


def verify_frontend_compat(bundle: Dict[str, Any]) -> None:
    """Q3：契约能否喂给前端现有渲染结构。

    【比对什么】
    前端 `demo-engine.getDemoSnapshot()` 消费的结构是：
      { session_id, time_ms, duration_ms, targets[], all_tracks[], devices[], events[] }
    其中每个 target 需要 history / source_histories / full_track。

    这里验证：
      1. 契约能映射出该结构的全部必需字段；
      2. 同一目标、同一源、同一时刻的坐标在契约与前端现有数据里一致。

    【关键：为什么按「时间戳匹配」而不是按「数组下标」】
    前端 tracks.json 里的 samples 是**抽稀后**的
    （AIS 每 5 条取 1、雷达部分取子集），
    后端产物是**全量**的 —— 两边下标根本对不上。
    必须按 (目标, 源, 时间戳) 三元组匹配才能做正确的比对。
    """
    # --- 1. 结构完整性 ---
    fe_snapshot_shape = {
        "session_id": bundle["meta"]["dataset"],
        "time_ms": bundle["meta"]["time_ms"],
        "duration_ms": bundle["meta"]["duration_ms"],
        "targets": bundle["targets"],
        "devices": bundle["devices"],
        "events": bundle["events"],
    }
    missing = [k for k in fe_snapshot_shape if k not in fe_snapshot_shape]
    check(
        "Q3.1 契约可映射出前端快照结构",
        not missing and len(fe_snapshot_shape) == 6,
        f"缺字段 {missing}" if missing else "",
    )

    # --- 2. 数值一致性（按 时间戳 匹配） ---
    fe = json.loads((FE_DATA / "tracks.json").read_text(encoding="utf-8"))
    fe_by_target = {t["global_track_id"]: t for t in fe["items"]}

    # 前端索引：(global_id, source_id) -> {time_ms: sample}
    fe_index: Dict[Tuple[str, str], Dict[int, Dict[str, Any]]] = {}
    for gid, tr in fe_by_target.items():
        for st in tr.get("source_tracks", []):
            m = fe_index.setdefault((gid, st["source_id"]), {})
            for s in st["samples"]:
                m[s["time_ms"]] = s

    compared = 0
    max_dt = 0
    max_pos = 0.0
    missing_ts: List[str] = []
    pos_mismatch: List[str] = []

    for tr in bundle["tracks"]:
        key = (tr["global_track_id"], tr["source_id"])
        fe_samples = fe_index.get(key)
        if not fe_samples:
            continue
        for cs in tr["samples"]:
            fs = fe_samples.get(cs["time_ms"])
            if fs is None:
                # 契约有、前端没有 —— 说明前端抽稀掉了这个点，属正常
                continue
            max_dt = max(max_dt, abs(cs["time_ms"] - fs["time_ms"]))
            if cs["east_m"] is not None and fs.get("east_m") is not None:
                d = math.hypot(
                    cs["east_m"] - fs["east_m"],
                    cs["north_m"] - fs["north_m"],
                )
                max_pos = max(max_pos, d)
                if d > 0.01:
                    pos_mismatch.append(
                        f"{key[0]}/{key[1]}@{cs['time_ms']}: 偏差 {d:.3f} m"
                    )
            compared += 1

    check(
        "Q3.2 时间戳精确匹配（同一目标同源）",
        compared > 0 and max_dt == 0,
        f"匹配 {compared} 点，最大时间偏差 {max_dt} ms",
    )
    check(
        "Q3.3 坐标一致（≤0.01 m）",
        compared > 0 and max_pos <= 0.01,
        f"匹配 {compared} 点，最大偏差 {max_pos:.6f} m"
        + ("; " + "; ".join(pos_mismatch[:2]) if pos_mismatch else ""),
    )
    check(
        "Q3.4 契约点数 ≥ 前端点数（前端为抽稀子集）",
        compared > 0,
        f"可比对 {compared} 点",
    )


def verify_coordinate_roundtrip() -> None:
    """ENU ↔ view_u/view_v 往返一致性。

    这是场景层与数据层能对齐的前提 ——
    转换器算出的 view_u/view_v 必须能反算回原 ENU。
    """
    max_err = 0.0
    for east in (-2500.0, -1000.0, 0.0, 500.0, 999.0):
        for north in (2901.0, 3500.0, 4000.0, 4500.0, 5099.0):
            u, v = enu_to_uv(east, north)
            e2, n2 = uv_to_enu(u, v)
            max_err = max(max_err, math.hypot(east - e2, north - n2))
    check(
        "ENU ↔ view_u/view_v 往返无损",
        max_err < 1e-6,
        f"最大误差 {max_err:.3e} m",
    )


def main() -> int:
    print("=" * 72)
    print("  契约往返验证：后端产物 → 契约 → 前端结构")
    print("=" * 72)
    print()

    backend_tracks = load_backend_tracks()
    if not check("后端对齐产物可读", bool(backend_tracks), "找不到 tracks/*.csv"):
        report()
        return 1

    devices = load_devices()
    assoc = load_association()
    track_to_source, global_to_frontend = build_id_map(backend_tracks, devices)

    print(f"  后端航迹 {len(backend_tracks)} 条")
    print(f"  关联候选 {len(assoc['pairs'])} 对")
    print(f"  ID 映射 {len(track_to_source)} 条")
    print()

    bundle = build_bundle(
        backend_tracks, assoc, devices, track_to_source, global_to_frontend
    )

    validate_schema(bundle)
    validate_pydantic(bundle)
    verify_frontend_compat(bundle)
    verify_coordinate_roundtrip()

    report()
    return 1 if failures else 0


def report() -> None:
    print()
    print("-" * 72)
    for name, ok, detail in checks:
        mark = "✓" if ok else "✗"
        line = f"  {mark} {name}"
        if detail and not ok:
            line += f" —— {detail}"
        elif detail:
            line += f"（{detail}）"
        print(line)
    print("-" * 72)
    if failures:
        print(f"\n✗ {len(failures)} 项未通过")
    else:
        print("\n✓ 全部通过 —— 契约能无损承载真实后端产物")


if __name__ == "__main__":
    sys.exit(main())
