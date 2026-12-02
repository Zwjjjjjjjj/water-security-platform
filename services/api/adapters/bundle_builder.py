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

from .assoc_rules import get_rules
from .bias import get_calibration, rotate_enu
from .coordinates import enu_to_uv
from .id_map import IdMap, build_id_map, build_primary_ownership
from .underwater_assoc import (
    load_config as load_underwater_assoc_config,
)
from .underwater_assoc import (
    run_underwater_association,
)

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

    @property
    def config_dataset_dir(self) -> Path:
        """版本化数据集配置目录（设备/目标/事件注册表、标定）。"""
        return self.root / "config" / "datasets" / self.name

    @property
    def config_registry(self) -> Path:
        """版本化注册表真值路径。"""
        return self.config_dataset_dir / "registry.json"

    @property
    def config_calibration(self) -> Path:
        """版本化标定真值路径。"""
        return self.config_dataset_dir / "calibration.json"


#: 数据集时基（后端 epoch 秒 → 前端相对毫秒）
#:
#: 【这个常量从哪来】
#: `scene.json` 的 `coordinate_note` 写明：
#:   「相对时基 t0=2025-03-05 10:35:38(local)」
#: 即 epoch 1741170938.0。
#:
#: 阶段二起，优先从 `config/datasets/{dataset}/calibration.json` 的
#: `time_base_epoch_s` 读取；这里保留为最后的兜底。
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


#: 契约 `Sample` 允许的字段（用于裁剪演示数据的冗余键）
_SAMPLE_KEYS = frozenset(
    {
        "time_ms",
        "east_m",
        "north_m",
        "depth_m",
        "view_u",
        "view_v",
        "speed_mps",
        "course_deg",
        "lat",
        "lon",
        "bearing_deg",
        "range_m",
        "update_status",
    }
)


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
    # 时基优先取落盘标定文件（阶段二），回退到内置表
    calib = get_calibration(paths.name)
    t0 = calib.time_base_epoch_s or T0_EPOCH.get(paths.name, 0.0)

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

    【三态映射规则 —— 配置化，见 `config/assoc_state_rules.json`】

    | 前端 state  | 后端判定                                       | 语义               |
    |-------------|------------------------------------------------|--------------------|
    | confirmed   | 在 `*_accepted.csv` 中                          | Hungarian 指派成功 |
    | pending     | rejected 且 reason=`not_selected_by_hungarian`  | 过门限未被选中，需确认 |
    | unlinked    | rejected 且 reason 为其它值                    | 明确不通过         |

    规则**不再写死在这里**，而是由 `adapters/assoc_rules.py` 读配置后判定：
    产品口径变了只需要改 JSON，不用改代码、更不用重新部署算法层。

    后端 `associate.py:435` 已有 `not_selected_by_hungarian` 这个 reason 分支
    —— 三态的数据基础一直存在，缺的只是可配置的分流。
    """
    rules = get_rules()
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
                    "state": rules.state_for_accepted(),
                    "reject_reason": None,
                    "confidence": r.get("confidence"),
                    "overlap": _opt_int(r.get("overlap")),
                    "course_diff_deg": _opt_float(r.get("course_diff_deg")),
                    "speed_diff_mps": _opt_float(r.get("speed_diff_mps")),
                }
            )
        for r in _read_csv(paths.assoc_dir / rej_name):
            reason = (r.get("reason") or "").strip()
            pairs.append(
                {
                    "a": r.get("track_a", ""),
                    "b": r.get("track_b", ""),
                    "dist": _opt_float(r.get("median_m")),
                    "cost": None,
                    "state": rules.state_for_rejected(reason),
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


def load_registry(paths: DatasetPaths) -> Dict[str, Any]:
    """读**后端持有的**展示层注册表（设备 / 目标 / 事件 / 时间轴）。

    【阶段二的变化】
    设备编号（R01/A01/E01）、目标编号（T001/U001）、设备标签与覆盖范围
    都是**展示层概念**，后端算法产物里没有 —— 但它们也不该由前端持有：
    前端一旦自己维护一份，就会出现「两边编号对不上」的经典问题。

    现在它们的唯一真值在后端：
      · `config/datasets/{dataset}/registry.json` —— 版本化真值（入库）
      · `artifacts/{dataset}/registry.json`      —— 运行时副本

    前端 `public/water-security/data/*.json` 里的同名文件保留下来，
    但**仅作为 `VITE_USE_API=0` 的离线降级数据**，不再是数据源。

    【为什么还留一层前端静态数据】
    离线演示（无后端）仍要能跑。降级路径与 API 路径结构完全一致，
    所以前端适配层可以只处理一种结构。
    """
    for candidate in (
        paths.artifacts / "registry.json",
        paths.config_registry,
    ):
        if not candidate.exists():
            continue
        try:
            return json.loads(candidate.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
    return {}


def load_underwater_demo(paths: DatasetPaths) -> Dict[str, Any]:
    """读水下域的**演示数据**（合成航迹 + 声纳图像帧）。

    【为什么水下数据也归后端管】
    水下域（`sonar_pipeline`）的坐标系尚未解出
    （`glf_sensor.enu_valid=False`），后端算法**没有**产出真实水下航迹。
    但界面上的水下目标（U001/U002/U003）与三个声纳站（S01/S02/S03）
    必须存在，否则「水下监视」页是空的。

    这些数据是**合成的**，但既然它已经是界面的事实，
    就应该和水面数据一样由后端持有 —— 否则又出现「两边各有一份」的问题。
    数据集标记为 `data_mode: simulated`，前端据此标注「仿真演示数据」。

    【明确标注，不伪装成实测】
    `underwater_demo.json` 里的 `note` 字段写明了它的性质，
    契约里对应目标的 `note` 字段也会带上同样的说明。
    """
    for candidate in (
        paths.artifacts / "underwater_demo.json",
        paths.config_dataset_dir / "underwater_demo.json",
    ):
        if not candidate.exists():
            continue
        try:
            return json.loads(candidate.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
    return {}


def load_frontend_meta(paths: DatasetPaths) -> Dict[str, Any]:
    """读展示层元数据 —— 优先后端注册表，回退前端静态数据。

    【回退的意义】
    后端注册表缺失（首次部署、配置文件未提交）时，
    从前端 `public/water-security/data/` 读旧数据，
    保证服务仍然能起来 —— 而不是整站 503。

    回退路径会在 `meta.source` 上体现出来吗？不会 ——
    `meta.source` 描述的是「bundle 是缓存还是实时组装」，
    注册表来源是另一回事，记在 `scene.coordinate_frame_id` 旁边的
    `registry_source` 字段里。
    """
    registry_data = load_registry(paths)
    if registry_data:
        meta = registry_data.get("meta") or {}
        devices = (registry_data.get("devices") or {}).get("items", [])
        targets = (registry_data.get("targets") or {}).get("items", [])
        events = (registry_data.get("events") or {}).get("items", [])
        timeline = registry_data.get("timeline") or {}
        fingerprints = (registry_data.get("track_fingerprints") or {}).get("items", [])
        return {
            "scene": meta,
            "devices": devices,
            "targets": targets,
            "events": events,
            "timeline": timeline,
            "tracks": [],
            "fingerprints": fingerprints,
            "registry_source": "backend-registry",
        }

    def _read(name: str) -> Dict[str, Any]:
        p = paths.frontend_data / name
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    fe_tracks = _read("tracks.json").get("items", [])
    fingerprints = []
    for tr in fe_tracks:
        for st in tr.get("source_tracks", []) or []:
            times = sorted(
                {
                    int(s["time_ms"])
                    for s in st.get("samples") or []
                    if s.get("time_ms") is not None
                }
            )
            if times:
                fingerprints.append(
                    {
                        "global_track_id": tr["global_track_id"],
                        "source_id": st["source_id"],
                        "time_ms": times,
                    }
                )

    return {
        "scene": _read("scene.json"),
        "devices": _read("devices.json").get("items", []),
        "targets": _read("targets.json").get("items", []),
        "events": _read("events.json").get("items", []),
        "timeline": _read("timeline.json"),
        "tracks": fe_tracks,
        "fingerprints": fingerprints,
        "registry_source": "frontend-fallback",
    }


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------


def build_fused_tracks(tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """多源点迹 → 融合航迹。

    【口径 —— 三条规则】
    1. **同一时刻只留一条**：按 `time_ms` 分桶，桶内多源观测合并成一条。
       这样融合航迹不会像旧前端数据那样出现「同一时刻两个点」。
    2. **位置按距离加权**：越靠近站心的观测相对误差越小，权重越高
       （权重 ∝ 1/(1+d)，d 为距站心距离）。
    3. **航向按矢量平均**：`atan2(Σsinθ, Σcosθ)`，
       避免 359° 与 1° 被平均成 180°。

    【深度取均值】
    水下目标的深度是主要观测量，各声纳观测的深度差异很小（量测误差量级），
    取均值即可。

    【不做什么】
    这里**不做滤波、不做卡尔曼平滑** —— 那是算法层的事。
    本函数只是把已关联的多源观测按统一规则汇总，
    保证前端拿到的融合航迹口径明确、可复现。
    """
    by_target: Dict[str, List[Dict[str, Any]]] = {}
    for tr in tracks:
        gid = tr.get("global_track_id")
        if not gid:
            continue
        by_target.setdefault(gid, []).append(tr)

    out: List[Dict[str, Any]] = []
    for gid, src_tracks in sorted(by_target.items()):
        # 时间 → 该时刻的所有源观测
        buckets: Dict[int, List[Dict[str, Any]]] = {}
        for tr in src_tracks:
            for s in tr.get("samples") or []:
                buckets.setdefault(int(s["time_ms"]), []).append(s)

        merged: List[Dict[str, Any]] = []
        for ms in sorted(buckets):
            group = buckets[ms]
            east = north = 0.0
            wsum = 0.0
            courses: List[float] = []
            depths: List[float] = []
            speeds: List[float] = []
            lats: List[float] = []
            lons: List[float] = []
            for s in group:
                e = s.get("east_m")
                n = s.get("north_m")
                if e is None or n is None:
                    continue
                d = math.hypot(float(e), float(n))
                w = 1.0 / (1.0 + d / 1000.0)
                east += float(e) * w
                north += float(n) * w
                wsum += w
                c = s.get("course_deg")
                if c is not None and math.isfinite(float(c)):
                    courses.append(float(c))
                dp = s.get("depth_m")
                if dp is not None and math.isfinite(float(dp)):
                    depths.append(float(dp))
                sp = s.get("speed_mps")
                if sp is not None and math.isfinite(float(sp)):
                    speeds.append(float(sp))
                la = s.get("lat")
                lo = s.get("lon")
                if la is not None and math.isfinite(float(la)):
                    lats.append(float(la))
                if lo is not None and math.isfinite(float(lo)):
                    lons.append(float(lo))

            if wsum <= 0:
                continue

            point: Dict[str, Any] = {"time_ms": ms}
            point["east_m"] = round(east / wsum, 3)
            point["north_m"] = round(north / wsum, 3)
            u, v = enu_to_uv(point["east_m"], point["north_m"])
            point["view_u"] = round(u, 6)
            point["view_v"] = round(v, 6)
            if courses:
                sx = sum(math.sin(math.radians(c)) for c in courses)
                sy = sum(math.cos(math.radians(c)) for c in courses)
                point["course_deg"] = round(
                    (math.degrees(math.atan2(sx, sy)) + 360) % 360, 3
                )
            if depths:
                point["depth_m"] = round(sum(depths) / len(depths), 3)
            if speeds:
                point["speed_mps"] = round(sum(speeds) / len(speeds), 3)
            if lats:
                point["lat"] = round(sum(lats) / len(lats), 7)
            if lons:
                point["lon"] = round(sum(lons) / len(lons), 7)
            merged.append(point)

        if not merged:
            continue

        src_ids = sorted({tr.get("source_id", "") for tr in src_tracks})
        out.append(
            {
                "global_track_id": gid,
                "domain": "underwater" if gid.startswith("U") else "surface",
                "samples": merged,
                "n_sources": len(src_ids),
                "sources": src_ids,
                "fusion_mode": "N_MEASURED",
                "confidence": None,
            }
        )

    return out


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
    underwater = load_underwater_demo(paths)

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
            fingerprints=meta_info.get("fingerprints"),
        )
        try:
            idmap.save(paths.id_map_path)
        except OSError:
            pass  # 缓存写失败不影响主流程

    calib = get_calibration(paths.name)

    # --- 水下 N 元关联（阶段二）---
    #
    # 【为什么在这里跑】
    # 水下关联是**算法**，必须在后端跑 —— 前端拿到的必须是结论，
    # 而不是原始点迹让前端自己配。
    #
    # 【耗时】
    # N 元簇搜索要遍历三声纳两两代价，约 15~20 s。
    # 所以它**不随 `time_ms` 变**（关联是离线批处理结论），
    # 由 bundle 缓存兜住 —— 同一个数据集的多次查询只跑一次。
    uw_res = run_underwater_association(
        underwater,
        load_underwater_assoc_config(paths.config_dataset_dir / "underwater_assoc.json"),
    )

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

    # --- 水下域（演示数据） ---
    #
    # 【为什么水下单独处理】
    # 水下目标（U001/U002/U003）由三个声纳站（S01/S02/S03）观测，
    # 数据来自 `underwater_demo.json`（合成，坐标系未解出，后端算法未接入）。
    # 它们的源点迹结构与水面**完全一致**（global_track_id + source_id + samples），
    # 所以直接并入 `tracks` —— 前端适配层无需区分水面/水下。
    under_targets = (underwater.get("tracks") or {}).get("items", []) or []
    for tr in under_targets:
        gid = tr.get("global_track_id")
        if not gid:
            continue
        for st in tr.get("source_tracks") or []:
            src = st.get("source_id")
            if not src:
                continue
            samples = [
                {k: v for k, v in s.items() if k in _SAMPLE_KEYS}
                for s in (st.get("samples") or [])
            ]
            if not samples:
                continue
            tracks.append(
                {
                    "global_track_id": gid,
                    "source_id": src,
                    "local_track_id": f"{src}:{gid}",
                    "samples": samples,
                }
            )

    # --- 融合航迹 ---
    #
    # 【为什么要后端算融合航迹】
    # 契约里 `fused[]` 就是「多源融合后的统一航迹」。
    # 前端旧数据里，每个目标的 `samples` 字段是各源点迹的**拼接**，
    # 而且是早期导出留下的产物 —— 含重复时刻的雷达 AIS 快照拷贝、
    # 航向与源点迹不一致等问题。
    #
    # 融合航迹由后端统一产出，口径明确：
    #   · 同一时刻的多源观测取**按距离加权**的均值（近的源更可信）；
    #   · 航向按**矢量平均**（避免 359°/1° 平均成 180°）；
    #   · 同一时刻只保留一条记录。
    fused = build_fused_tracks(tracks)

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
    #
    # 【水下关联状态 —— 阶段二起由后端算法给出】
    #
    # 之前这里一律标 `single_source` + 「未接后端算法」，
    # 因为那时后端确实没跑水下关联。
    # 现在后端跑 N 元簇关联（`adapters/underwater_assoc.py`），
    # 结论由**算法**决定，而不是回读真值。
    #
    # 【关键：簇的成员是匿名化后的局部航迹】
    # 算法不知道 `U001` 这个编号，只能证明「S01 的第 2 条航迹、
    # S02 的第 3 条航迹、S03 的第 3 条航迹是同一个目标」。
    # 界面上要显示的是**真值编号**（人能读懂），
    # 所以这里把簇映射回真值，并保留 `cluster_truth` 供核对。
    uw_cluster_by_truth: Dict[str, Dict[str, Any]] = {}
    for cl, truth_map in zip(uw_res.clusters, uw_res.cluster_truth):
        truths = set(v for v in truth_map.values() if v)
        if len(truths) == 1:
            uw_cluster_by_truth[next(iter(truths))] = cl

    for t in targets_list:
        gid = t["global_track_id"]
        domain = t.get("domain", "surface")
        srcs = sorted(idmap.global_to_sources.get(gid, []))
        if not srcs:
            srcs = sorted(t.get("sources", []))

        if domain == "underwater":
            cl = uw_cluster_by_truth.get(gid)
            if cl:
                assoc_state = cl["state"]
                # 簇成员对应的声纳就是该目标实际被观测到的源
                srcs = sorted({m["source_id"] for m in cl["members"]})
                note = "水下多声纳 N 元关联（后端算法结论，簇代价 %.4f）" % cl["mean_cost"]
            else:
                assoc_state = "single_source"
                srcs = []
                note = "水下域未找到覆盖本目标的多声纳簇"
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
    rules = get_rules()

    # --- 声纳图像帧（目标识别模块输入） ---
    sonar_frames: List[Dict[str, Any]] = []
    for f in (underwater.get("sonar_frames") or {}).get("frames", []) or []:
        sonar_frames.append(
            {
                "frame_id": f.get("frame_id"),
                "time_ms": f.get("time_ms"),
                "image_url": f.get("image_url"),
                "width_px": f.get("width_px"),
                "height_px": f.get("height_px"),
                "data_mode": f.get("data_mode") or "synthetic",
                "is_real_sonar": bool(f.get("is_real_sonar", False)),
                "detections": f.get("detections") or [],
            }
        )

    # --- 演示脚本时间轴 ---
    timeline_raw = meta_info.get("timeline") or {}
    timeline: Optional[Dict[str, Any]] = None
    if timeline_raw:
        timeline = {
            "initial_state": timeline_raw.get("initial_state") or {},
            "keyframes": timeline_raw.get("keyframes") or [],
            "note": timeline_raw.get("note"),
        }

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
            "viewport": scene_meta.get("viewport"),
        },
        "devices": devices_out,
        "targets": targets,
        "tracks": tracks,
        "fused": fused,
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
                    "state_rules_version": rules.version,
                    "calibration_source": calib.source,
                    "registry_source": meta_info.get("registry_source", "unknown"),
                },
            },
            "underwater": {
                "has_data": bool(uw_res.clusters),
                "candidates": [],
                "clusters": uw_res.clusters,
                "counts": uw_res.counts,
                "unlinked": uw_res.unlinked,
                "gates": uw_res.gates,
            },
        },
        "events": events,
        "sonar_frames": sonar_frames,
        "timeline": timeline,
    }
