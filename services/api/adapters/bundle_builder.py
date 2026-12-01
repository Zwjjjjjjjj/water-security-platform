"""后端产物 → 契约 bundle 的组装器。

【这是整个整合方案的核心转换层】

输入：后端 `target_standardization` / `sonar_pipeline` 的落盘产物
输出：符合 `contracts/scenario_bundle.schema.json` 的 `ScenarioBundle`

【三条铁律 —— 每条都对应一个曾经踩过的坑】

1. **偏差修正必须复用后端逻辑**（`adapters/bias.py`）
   光电不修正 → 与 AIS 残差从 14.9 m 涨到 351 m → 关联崩掉。
   雷达误修正 → 引入 188 m 误差 → 雷达-AIS 从 confirmed 滑到 unlinked。

2. **坐标反算必须用前端同一套公式**（`adapters/coordinates.py`）
   场景层按 uv 画图、数据层按 ENU 算观测，两套公式不一致就错位几十像素。

3. **统计口径必须与前端一致**
   前端 `pipeline.ts` 的 `total` 是「同名源跨目标点数之和」
   （R01 被 T001~T005 共用 → 123+8+35+107+9 = 282），
   而后端 `track_index.csv` 的 `point_count` 是**按航迹**统计的。
   直接用后端数字会与前端对不上。
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .bias import get_calibration, rotate_enu
from .coordinates import enu_to_uv
from .id_map import IdMap, build_id_map, build_primary_ownership

# ---------------------------------------------------------------------------
# 路径约定
# ---------------------------------------------------------------------------


@dataclass
class DatasetPaths:
    """一个数据集涉及的所有路径。"""

    root: Path
    name: str

    @property
    def backend_root(self) -> Path:
        return self.root / "services" / "target_standardization" / "output" / "system"

    @property
    def align_dir(self) -> Path:
        return self.backend_root / "alignment" / self.name

    @property
    def assoc_dir(self) -> Path:
        return self.backend_root / "association" / self.name

    @property
    def tracks_dir(self) -> Path:
        return self.align_dir / "tracks"

    @property
    def frontend_data(self) -> Path:
        return (
            self.root
            / "apps"
            / "es-big-screen"
            / "public"
            / "water-security"
            / "data"
        )

    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts" / self.name

    @property
    def id_map_path(self) -> Path:
        return self.artifacts / "id_map.json"


#: 数据集时基（后端 epoch 秒 → 前端相对毫秒）
#:
#: 【这个常量从哪来】
#: `scene.json` 的 `coordinate_note` 写明：
#:   「相对时基 t0=2025-03-05 10:35:38(local)」
#: 即 epoch 1741170938.0。
#: 阶段二应改为从 `alignment_quality.json` 的 `site_frame` / 数据集元数据读取。
T0_EPOCH = {
    "mtdsp_0305": 1741170938.0,
}


def _opt_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _opt_int(v: Any) -> Optional[int]:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _read_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


# ---------------------------------------------------------------------------
# 读取后端产物
# ---------------------------------------------------------------------------


def load_backend_tracks(paths: DatasetPaths) -> Dict[str, List[Dict[str, Any]]]:
    """读后端对齐产物 → `{track_id: [sample...]}`。

    【为什么过滤 `radar_measurement_kind == 'ais_associated'`】
    雷达 AT 快照是 AIS 关联目标的**拷贝**，不是独立测量点。
    若不剔除，同一个目标会出现两条完全重合的轨，
    标准化模块的「输入记录数」会翻倍，关联时也会重复配对。
    """
    out: Dict[str, List[Dict[str, Any]]] = {}
    t0 = T0_EPOCH.get(paths.name, 0.0)

    for sensor in ("radar", "ais", "optical", "sonar"):
        d = paths.tracks_dir / sensor
        if not d.exists():
            continue
        for csv_path in sorted(d.glob("*.csv")):
            for r in _read_csv(csv_path):
                if r.get("radar_measurement_kind") == "ais_associated":
                    continue
                tid = r.get("track_id", "")
                try:
                    east = float(r["east_m"])
                    north = float(r["north_m"])
                    t_ms = round((float(r["time_epoch_s"]) - t0) * 1000)
                except (KeyError, TypeError, ValueError):
                    continue
                # 早于 t0 的记录在回放区间外，剔除
                if t_ms < 0:
                    continue
                out.setdefault(tid, []).append(
                    {
                        "time_ms": t_ms,
                        "east_m": east,
                        "north_m": north,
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


def load_association(paths: DatasetPaths) -> List[Dict[str, Any]]:
    """读后端关联产物 → 候选对列表（含三态）。

    【三态映射规则 —— 必须由算法负责人确认】

    | 前端 state  | 后端判定                                   | 语义                   |
    |-------------|--------------------------------------------|------------------------|
    | confirmed   | 在 `*_accepted.csv` 中                      | Hungarian 指派成功     |
    | pending     | rejected 且 reason=`not_selected_by_hungarian` | 过门限未被选中，需确认 |
    | unlinked    | rejected 且 reason 为其它值                | 明确不通过             |

    好消息：后端 `associate.py:435` 已有 `not_selected_by_hungarian`
    这个 reason 分支 —— 三态的数据基础已经存在，只是要分流。

    ⚠️ 规则做成可配置（`config/assoc_state_rules.json`），确认后再固化。
    """
    pairs: List[Dict[str, Any]] = []
    pair_files = {
        "radar_ais": ("radar_ais_accepted.csv", "radar_ais_rejected.csv"),
        "optical_ais": ("optical_ais_accepted.csv", "optical_ais_rejected.csv"),
        "radar_optical": ("radar_optical_accepted.csv", "radar_optical_rejected.csv"),
    }

    for _domain, (acc_name, rej_name) in pair_files.items():
        for r in _read_csv(paths.assoc_dir / acc_name):
            pairs.append(
                {
                    "a": r.get("track_a", ""),
                    "b": r.get("track_b", ""),
                    "dist": _opt_float(r.get("median_m")),
                    "cost": None,
                    "state": "confirmed",
                    "reject_reason": None,
                    "confidence": r.get("confidence"),
                    "overlap": _opt_int(r.get("overlap")),
                    "course_diff_deg": _opt_float(r.get("course_diff_deg")),
                    "speed_diff_mps": _opt_float(r.get("speed_diff_mps")),
                }
            )
        for r in _read_csv(paths.assoc_dir / rej_name):
            reason = (r.get("reason") or "").strip()
            state = "pending" if reason == "not_selected_by_hungarian" else "unlinked"
            pairs.append(
                {
                    "a": r.get("track_a", ""),
                    "b": r.get("track_b", ""),
                    "dist": _opt_float(r.get("median_m")),
                    "cost": None,
                    "state": state,
                    "reject_reason": reason or None,
                    "confidence": None,
                    "overlap": _opt_int(r.get("overlap")),
                    "course_diff_deg": None,
                    "speed_diff_mps": None,
                }
            )

    return pairs


def load_primary_targets(paths: DatasetPaths) -> Dict[str, Any]:
    """读后端 `primary_targets.json` —— **权威归属表**。

    【为什么这是最可靠的归属依据】
    `primary_targets.json` 是后端关联阶段的产物，直接给出
    「哪条源航迹 ↔ 哪个全局目标」的对应：

        distances_m.radar_ais      [["radar:413203610", "ais:413203610", 27.1, ...]]
        distances_m.optical_ais    [["optical:413203610@Inf", "ais:413203610", 14.9, ...]]
        distances_m.radar_optical_main [...]

    前端 tracks.json 是**抽稀+筛选后**的子集 —— 它只有 T001 一条 E01 轨，
    用它做点集匹配会漏掉其余轨的归属。

    【归属规则】
    以主目标 MMSI 为中心：所有与 `ais:<主MMSI>` 关联成功的航迹
    都属于主目标（global T001）。
    """
    p = paths.assoc_dir / "primary_targets.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def load_frontend_meta(paths: DatasetPaths) -> Dict[str, Any]:
    """读前端的设备/目标/事件元数据。

    【为什么后端要读前端的元数据】
    设备编号（R01/A01/E01）、目标编号（T001/U001）、设备标签与覆盖范围
    都是**展示层概念**，后端产物里没有。
    阶段二应把这些移到后端的设备注册表；当前先从前端数据目录读，
    保证契约组装器与前端现有数据一致。
    """
    def _read(name: str) -> Dict[str, Any]:
        p = paths.frontend_data / name
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    return {
        "scene": _read("scene.json"),
        "devices": _read("devices.json").get("items", []),
        "targets": _read("targets.json").get("items", []),
        "events": _read("events.json").get("items", []),
        "tracks": _read("tracks.json").get("items", []),
    }


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------


def dedupe_source_tracks(tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一 (目标, 源) 只保留**最长**的那条轨。

    【为什么必须去重】
    后端产物比前端**全** —— 光电同一个目标会有多条轨：
        optical:413203610@Inf   （主目标，46 点）
        optical:413203610@TV   （画面内检测，46 点）
        optical:optical_det_1@TV （45 点）
    前端 tracks.json 只保留了其中一条。

    若不去重，前端会画出**三条几乎重合**的光电航迹 ——
    画面上表现为「一条粗线 + 两条细线」，视觉上像是数据出错。

    【保留规则】
    同一 (global_track_id, source_id) 下保留样本最多的那条。
    样本数相同则保留 local_track_id 字典序靠前的（结果稳定、可复现）。
    """
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tr in tracks:
        key = (tr.get("global_track_id", ""), tr.get("source_id", ""))
        cur = best.get(key)
        if cur is None:
            best[key] = tr
            continue
        cur_n = len(cur.get("samples") or [])
        new_n = len(tr.get("samples") or [])
        if new_n > cur_n:
            best[key] = tr
        elif new_n == cur_n and (
            tr.get("local_track_id", "") < cur.get("local_track_id", "")
        ):
            best[key] = tr

    return list(best.values())


def build_bundle(paths: DatasetPaths, time_ms: int = 45000) -> Dict[str, Any]:
    """后端产物 → 契约 bundle（dict）。

    输出的结构与 `contracts/scenario_bundle.schema.json` 完全一致。
    """
    meta_info = load_frontend_meta(paths)
    backend_tracks = load_backend_tracks(paths)
    pairs = load_association(paths)
    primary = load_primary_targets(paths)

    devices_list = meta_info["devices"]
    devices = {d["source_id"]: d for d in devices_list}
    targets_list = meta_info["targets"]

    # --- ID 映射（优先读缓存）---
    if paths.id_map_path.exists():
        idmap = IdMap.load(paths.id_map_path)
    else:
        idmap = build_id_map(
            dataset=paths.name,
            backend_track_ids=sorted(backend_tracks.keys()),
            devices=devices,
            targets=targets_list,
            backend_tracks_by_id=backend_tracks,
            frontend_tracks=meta_info["tracks"],
            primary=primary,
        )
        try:
            idmap.save(paths.id_map_path)
        except OSError:
            pass  # 缓存写失败不影响主流程

    calib = get_calibration(paths.name)

    # --- tracks ---
    tracks: List[Dict[str, Any]] = []
    for tid, samples in sorted(backend_tracks.items()):
        src = idmap.source_of(tid)
        if not src:
            continue
        gid = idmap.global_of(tid) or tid
        # 【未归属的碎片航迹不输出】
        # 后端有大量雷达碎片（radar:900002 / 900003 / 900004 …），
        # 它们是 CDT 跨帧重建的中间产物，没有对应的全局目标。
        # 前端此前也没显示它们（tracks.json 里没有）。
        # 若输出，界面会出现一堆无主的航迹点 —— 属于噪声。
        if gid == tid and not gid.startswith(("T", "U")):
            continue
        sensor = samples[0].get("_sensor", "") if samples else ""
        bias = calib.bias_for(sensor)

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

    tracks = dedupe_source_tracks(tracks)

    # --- association ---
    candidates: List[Dict[str, Any]] = []
    for p in pairs:
        a_src = idmap.source_of(p["a"])
        b_src = idmap.source_of(p["b"])
        if not a_src or not b_src:
            continue
        candidates.append(
            {
                "a": {
                    "source_id": a_src,
                    "kind": devices.get(a_src, {}).get("kind", "radar"),
                    "track_id": p["a"],
                },
                "b": {
                    "source_id": b_src,
                    "kind": devices.get(b_src, {}).get("kind", "radar"),
                    "track_id": p["b"],
                },
                "dist": p["dist"],
                "dt": None,
                "cost": p["cost"],
                "state": p["state"],
                "global_id": idmap.global_of(p["a"]),
                "domain": "surface",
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
    targets: List[Dict[str, Any]] = []
    for t in targets_list:
        gid = t["global_track_id"]
        domain = t.get("domain", "surface")
        srcs = sorted(idmap.global_to_sources.get(gid, []))
        if not srcs:
            srcs = sorted(t.get("sources", []))

        # 【重要：水下目标本轮不接后端】
        # 水下域用 sonar_pipeline 产物，但坐标系未解出
        # （glf_sensor.enu_valid=False），所以阶段一**不接**水下算法。
        # 此时若沿用前端 targets.json 里的 sources（S01/S02/S03）
        # 会让界面显示「水下目标已 confirmed」—— 那是**假的**，
        # 因为后端根本没跑水下关联。
        # 正确做法：标为 single_source + note，等阶段二接上再改。
        if domain == "underwater":
            assoc_state = "single_source"
            srcs = []
            note = "水下域暂用前端合成数据，未接后端算法"
        else:
            assoc_state = "confirmed" if len(srcs) > 1 else "single_source"
            note = None

        item: Dict[str, Any] = {
            "global_track_id": gid,
            "domain": domain,
            "name": t.get("name"),
            "target_type": t.get("target_type"),
            "mmsi": t.get("mmsi"),
            "sources": srcs,
            "assoc_state": assoc_state,
            "active_from_ms": t.get("active_from_ms"),
            "active_until_ms": t.get("active_until_ms"),
            "sprite": t.get("sprite"),
            "sprite_width_design_px": t.get("sprite_width_design_px"),
            "data_mode": t.get("data_mode"),
        }
        if note:
            item["note"] = note
        targets.append(item)

    # --- devices ---
    devices_out: List[Dict[str, Any]] = []
    for sid, d in sorted(devices.items()):
        item: Dict[str, Any] = {
            "source_id": sid,
            "kind": d.get("kind", "radar"),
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

    # --- events ---
    events: List[Dict[str, Any]] = [
        {
            "event_id": e.get("event_id", ""),
            "time_ms": e.get("time_ms", 0),
            "level": e.get("level", "info"),
            "category": "system",
            "title": e.get("title", ""),
            "description": e.get("description"),
            "target_id": e.get("target_id"),
            "domain": "surface",
            "data_mode": e.get("data_mode"),
            "acknowledged": False,
        }
        for e in meta_info["events"]
    ]

    scene_meta = meta_info["scene"]
    origin = scene_meta.get("origin", {}) or {}

    return {
        "meta": {
            "dataset": paths.name,
            "domain": "surface",
            "time_ms": time_ms,
            "duration_ms": scene_meta.get("duration_ms", 302000),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "pipeline_version": "target_standardization@1.0",
            "source": "backend",
            "stale": False,
        },
        "scene": {
            "session_id": scene_meta.get("session_id"),
            "origin": {
                "lat": origin.get("lat", 37.53297),
                "lon": origin.get("lon", 121.4199),
                "height_m": origin.get("height_m", 0.0),
            },
            "duration_ms": scene_meta.get("duration_ms", 302000),
            "data_mode": scene_meta.get("data_mode", "field"),
            "coordinate_frame_id": scene_meta.get("coordinate_frame_id"),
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
                    "optical_bias_deg": calib.bias_for("optical"),
                    "radar_bias_deg": calib.bias_for("radar"),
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
        "events": events,
    }
