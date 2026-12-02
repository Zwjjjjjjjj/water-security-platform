"""水下域 N 元关联（多声纳 → 簇）—— 后端算法适配层。

【为什么水下必须后端算】
水面是**异构三源**（AIS / 雷达 / 光电），量纲与误差特性不同，
用「两两配对 + 全局编号」表达最贴切；
水下是**同构多声纳**（S01/S02/S03），测的都是「距离 + 方位」，
关联结论的语义是「**这几个声纳共同指向了同一个水下目标**」——
必须表达成**簇**（N 元组），而不是两两连线。

后端 `services/two_sonar_association` 提供了现成的 N 元簇算法：
  · `NWayAligner`        —— N 个声纳对齐到公共时间轴
  · `NPartiteAssociator` —— 以锚点声纳为起点做 N 元簇搜索

【关键：局部航迹号必须先匿名化】
算法在**不知道真值**的前提下工作。若直接拿 `U001` 这种真值编号当局部航迹号，
算法就等于「作弊」—— 它只是把同名轨迹配到一起，
并没有真正验证「能否从观测中重新发现关联」。

所以这里先给每个声纳的每条局部航迹分配**与真值无关**的编号
（`S01_L01` / `S02_L03` …），再让算法自己找簇。
找到之后再把簇映射回真值编号 —— 只有这样，
「水下多声纳关联已确认」才是**算法结论**而不是「回读答案」。

【坐标与单位】
  · 时间：契约用 `time_ms`，算法用秒 → 这里统一转秒。
  · 位置：声纳观测已解算到统一 ENU（米），与水面同坐标系。
  · 协方差：`Pxx/Pyy` 取观测定位方差量级（默认 25 m²，即 σ=5 m）。
    合成声纳的实测残差中位数约 8~15 m，σ=5 m 与之相符；
    取 1.0 会让马氏距离分量恒为 1.0（代价被完全吃掉）。
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: 仓库根目录
ROOT = Path(__file__).resolve().parents[3]

#: N 元关联引擎源码目录
TWO_SONAR_SRC = ROOT / "services" / "two_sonar_association" / "src"

#: N 元关联配置文件
N_SONAR_CONFIG = ROOT / "services" / "two_sonar_association" / "config" / "n_sonar_association.json"

#: 观测定位方差（m²）—— σ=5 m，与合成声纳实测残差量级一致
DEFAULT_POSITION_VAR_M2 = 25.0

#: 匿名化随机种子 —— 固定，保证每次构建 bundle 的局部编号一致（可复现）
ANONYMIZATION_SEED = 42

#: 簇状态判定门限（与前端 `ASSOC_CONFIRM_COST = 0.35` 对齐）
CLUSTER_CONFIRM_COST = 0.35

#: 簇「待确认」门限 —— 低于此值算未关联
CLUSTER_PENDING_COST = 0.60


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass
class UnderwaterAssocConfig:
    """水下 N 元关联的参数。"""

    max_time_gap_s: float = 0.30
    position_gate_m: float = 60.0
    velocity_gate_mps: float = 15.0
    heading_gate_deg: float = 60.0
    mahalanobis_gate_threshold: float = 9.21
    min_temporal_overlap_ratio: float = 0.30
    min_gate_pass_ratio: float = 0.30
    position_threshold_m: float = 30.0
    velocity_threshold_mps: float = 10.0
    heading_threshold_deg: float = 45.0
    mahalanobis_threshold: float = 5.0
    association_threshold: float = 0.60
    anchor_sensor_id: str = "S01"
    pair_gate_soft_factor: float = 1.2
    cluster_min_pair_pass_ratio: float = 0.70
    max_clique_candidates: int = 256
    position_var_m2: float = DEFAULT_POSITION_VAR_M2
    #: 簇状态判定门限（与前端 `ASSOC_CONFIRM_COST = 0.35` 对齐）
    confirm_cost: float = CLUSTER_CONFIRM_COST
    #: 簇「待确认」上界 —— 超过即算未关联
    pending_cost: float = CLUSTER_PENDING_COST

    def to_assoc_cfg(self) -> Dict[str, Any]:
        """转成 `TrackAssociation` 认识的形状。"""
        return {
            "max_time_gap_s": self.max_time_gap_s,
            "position_gate_m": self.position_gate_m,
            "velocity_gate_mps": self.velocity_gate_mps,
            "heading_gate_deg": self.heading_gate_deg,
            "mahalanobis_gate_threshold": self.mahalanobis_gate_threshold,
            "min_temporal_overlap_ratio": self.min_temporal_overlap_ratio,
            "min_gate_pass_ratio": self.min_gate_pass_ratio,
            "cost_weights": {"wp": 0.35, "wv": 0.25, "wh": 0.15, "wm": 0.15, "wt": 0.10},
            "cost_normalization": {
                "position_threshold_m": self.position_threshold_m,
                "velocity_threshold_mps": self.velocity_threshold_mps,
                "heading_threshold_deg": self.heading_threshold_deg,
                "mahalanobis_threshold": self.mahalanobis_threshold,
            },
            "association_threshold": self.association_threshold,
        }

    def to_nway_cfg(self) -> Dict[str, Any]:
        return {
            "anchor_sensor_id": self.anchor_sensor_id,
            "pair_gate_soft_factor": self.pair_gate_soft_factor,
            "cluster_min_pair_pass_ratio": self.cluster_min_pair_pass_ratio,
            "max_clique_candidates": self.max_clique_candidates,
        }


@dataclass
class UnderwaterAssocResult:
    """水下 N 元关联的结果。"""

    clusters: List[Dict[str, Any]] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=lambda: {"confirmed": 0, "pending": 0, "unlinked": 0})
    unlinked: List[Dict[str, Any]] = field(default_factory=list)
    gates: Dict[str, Any] = field(default_factory=dict)
    #: 簇 → 真值目标号的映射（用于核对算法是否找对了）
    cluster_truth: List[Dict[str, str]] = field(default_factory=list)
    source: str = "not-run"


# ---------------------------------------------------------------------------
# 匿名化
# ---------------------------------------------------------------------------


def anonymize_local_tracks(
    underwater: Dict[str, Any],
    seed: int = ANONYMIZATION_SEED,
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, str]]:
    """给每个声纳的局部航迹分配与真值无关的编号。

    【为什么必须做】
    算法输入的 `track_id` 应当是「该声纳自己看到的第几条航迹」，
    而不是「它其实是哪个真值目标」。否则算法只需把同名轨迹配对即可，
    根本不构成「从观测中发现关联」的验证。

    @return (source_id -> {真值编号: 局部编号}, 局部编号 -> 真值编号)
    """
    rng = random.Random(seed)
    per_source: Dict[str, Dict[str, str]] = {}
    truth_of_local: Dict[str, str] = {}

    items = (underwater.get("tracks") or {}).get("items") or []
    for item in items:
        gid = item.get("global_track_id")
        if not gid:
            continue
        for st in item.get("source_tracks") or []:
            src = st.get("source_id")
            if not src:
                continue
            per_source.setdefault(src, {})
            # 记录该声纳观测到的真值目标（编号本身此刻还没分配）
            per_source[src][gid] = ""

    # 每个声纳内部打乱真值顺序后再编号 —— 保证局部号与真值无关
    for src, mapping in per_source.items():
        gids = sorted(mapping.keys())
        shuffled = gids[:]
        rng.shuffle(shuffled)
        for idx, gid in enumerate(shuffled):
            local_id = f"{src}_L{idx + 1:02d}"
            mapping[gid] = local_id
            truth_of_local[local_id] = gid

    return per_source, truth_of_local


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _build_sensor_frames(
    underwater: Dict[str, Any],
    per_source: Dict[str, Dict[str, str]],
    cfg: UnderwaterAssocConfig,
):
    """把水下点迹整理成算法要的 DataFrame。"""
    import pandas as pd

    items = (underwater.get("tracks") or {}).get("items") or []
    rows_by_sensor: Dict[str, List[Tuple]] = {}

    for item in items:
        gid = item.get("global_track_id")
        if not gid:
            continue
        for st in item.get("source_tracks") or []:
            src = st.get("source_id")
            local_id = (per_source.get(src) or {}).get(gid)
            if not src or not local_id:
                continue
            bucket = rows_by_sensor.setdefault(src, [])
            for s in st.get("samples") or []:
                e = s.get("east_m")
                n = s.get("north_m")
                if e is None or n is None:
                    continue
                sp = float(s.get("speed_mps") or 0.0)
                co = math.radians(float(s.get("course_deg") or 0.0))
                bucket.append(
                    (
                        float(s["time_ms"]) / 1000.0,  # 契约 ms → 算法秒
                        local_id,
                        float(e),
                        float(n),
                        sp * math.sin(co),  # 东向速度分量
                        sp * math.cos(co),  # 北向速度分量
                    )
                )

    frames: Dict[str, Any] = {}
    for src, rows in rows_by_sensor.items():
        if not rows:
            continue
        df = pd.DataFrame(rows, columns=["timestamp", "track_id", "x", "y", "vx", "vy"])
        df["Pxx"] = cfg.position_var_m2
        df["Pyy"] = cfg.position_var_m2
        df["measurement_available"] = True
        frames[src] = df[
            [
                "timestamp",
                "track_id",
                "x",
                "y",
                "vx",
                "vy",
                "Pxx",
                "Pyy",
                "measurement_available",
            ]
        ]
    return frames


_ASSOC_CACHE: Dict[str, "UnderwaterAssocResult"] = {}

#: 已缓存结果的最大条数
_ASSOC_CACHE_MAX = 8


def _data_digest(underwater: Dict[str, Any], cfg: UnderwaterAssocConfig) -> str:
    """算数据指纹 —— 用它做缓存键。"""
    import hashlib

    h = hashlib.sha1()
    h.update(
        json.dumps(
            {
                "cfg": {
                    "max_time_gap_s": cfg.max_time_gap_s,
                    "position_gate_m": cfg.position_gate_m,
                    "velocity_gate_mps": cfg.velocity_gate_mps,
                    "heading_gate_deg": cfg.heading_gate_deg,
                    "position_var_m2": cfg.position_var_m2,
                    "confirm_cost": cfg.confirm_cost,
                    "pending_cost": cfg.pending_cost,
                    "anchor_sensor_id": cfg.anchor_sensor_id,
                },
                "counts": {
                    sid: sum(
                        len(st.get("samples") or [])
                        for item in (underwater.get("tracks") or {}).get("items") or []
                        for st in item.get("source_tracks") or []
                        if st.get("source_id") == sid
                    )
                    for sid in sorted(
                        {
                            st.get("source_id")
                            for item in (underwater.get("tracks") or {}).get("items") or []
                            for st in item.get("source_tracks") or []
                            if st.get("source_id")
                        }
                    )
                },
            },
            sort_keys=True,
        ).encode("utf-8")
    )
    return h.hexdigest()


def run_underwater_association(
    underwater: Dict[str, Any],
    cfg: Optional[UnderwaterAssocConfig] = None,
) -> UnderwaterAssocResult:
    """跑水下 N 元关联，返回契约里的 `association.underwater` 结构。

    【为什么带缓存】
    N 元簇搜索要遍历三声纳两两代价，约 15~20 s。
    关联是**离线批处理结论**（不随回放时刻变），
    所以按「数据指纹 + 参数」缓存 —— 前端回放时反复请求不同 `time_ms`
    也不会重算。

    【失败不静默】
    若 N 元引擎不可用（依赖缺失 / 数据为空），返回 `source="unavailable"`，
    `has_data=False`，簇为空 —— 前端会明确看到「水下无关联结果」，
    而不是显示一个假的「已确认」。
    """
    cfg = cfg or UnderwaterAssocConfig()

    key = _data_digest(underwater, cfg)
    cached = _ASSOC_CACHE.get(key)
    if cached is not None:
        return cached

    result = _run_underwater_association_uncached(underwater, cfg)

    _ASSOC_CACHE[key] = result
    while len(_ASSOC_CACHE) > _ASSOC_CACHE_MAX:
        _ASSOC_CACHE.pop(next(iter(_ASSOC_CACHE)))
    return result


def _run_underwater_association_uncached(
    underwater: Dict[str, Any],
    cfg: UnderwaterAssocConfig,
) -> UnderwaterAssocResult:
    items = (underwater.get("tracks") or {}).get("items") or []
    if not items:
        return UnderwaterAssocResult(source="no-data")

    try:
        import sys

        if str(TWO_SONAR_SRC) not in sys.path:
            sys.path.insert(0, str(TWO_SONAR_SRC))
        from n_way_align import NWayAligner
        from n_partite_association import NPartiteAssociator
    except Exception as exc:  # pragma: no cover - 依赖缺失时的兜底
        return UnderwaterAssocResult(source=f"engine-unavailable: {exc}")

    per_source, truth_of_local = anonymize_local_tracks(underwater)
    frames = _build_sensor_frames(underwater, per_source, cfg)
    sensors = sorted(frames)
    if len(sensors) < 2:
        return UnderwaterAssocResult(source="not-enough-sensors")

    anchor = cfg.anchor_sensor_id if cfg.anchor_sensor_id in sensors else sensors[0]
    try:
        aligner = NWayAligner(max_time_gap_s=cfg.max_time_gap_s, anchor_sensor=anchor)
        aligned = aligner.align(frames, anchor_sensor=anchor)
        if aligned.empty:
            return UnderwaterAssocResult(source="empty-alignment")

        associator = NPartiteAssociator(cfg.to_assoc_cfg(), cfg.to_nway_cfg())
        raw_clusters = associator.find_clusters(aligned, sensors=sensors)
    except Exception as exc:  # pragma: no cover - 算法异常时的兜底
        return UnderwaterAssocResult(source=f"engine-error: {exc}")

    # ---- 簇 → 契约结构 ----
    clusters: List[Dict[str, Any]] = []
    cluster_truth: List[Dict[str, str]] = []
    counts = {"confirmed": 0, "pending": 0, "unlinked": 0}

    # 簇内每个声纳各一条航迹 → 声纳编号 → 参与的簇
    used_local: set = set()

    for idx, c in enumerate(raw_clusters):
        members = []
        truth_map: Dict[str, str] = {}
        for sensor_id, local_id in sorted(c.members.items()):
            members.append({"source_id": sensor_id, "track_id": local_id})
            truth_map[sensor_id] = truth_of_local.get(local_id, "")
            used_local.add(local_id)

        pair_costs = [
            {"a": a, "b": b, "cost": float(cost)}
            for (a, b), cost in sorted(c.pair_costs.items())
        ]
        mean_cost = float(c.mean_cost)
        pass_ratio = float(c.pair_pass_ratio)

        # 簇内的真值目标号集合 —— 正常情况下只有一个
        # （簇语义就是「几个声纳观测同一个目标」）
        truths = {v for v in truth_map.values() if v}

        if mean_cost < cfg.confirm_cost:
            state = "confirmed"
        elif mean_cost < cfg.pending_cost:
            state = "pending"
        else:
            state = "unlinked"
        counts[state] += 1

        clusters.append(
            {
                "global_id": f"UW{idx + 1:03d}",
                # 展示用编号 —— 与 targets[].global_track_id 对齐，
                # 让界面上「簇」与「全局目标列」能一一对上。
                "display_id": next(iter(truths)) if len(truths) == 1 else f"UW{idx + 1:03d}",
                "members": members,
                "pair_costs": pair_costs,
                "mean_cost": round(mean_cost, 6),
                "pass_ratio": round(pass_ratio, 4),
                "gate_pass": bool(c.gate_pass),
                "state": state,
            }
        )
        cluster_truth.append(truth_map)

    # ---- 未参与任何簇的局部航迹 ----
    unlinked: List[Dict[str, Any]] = []
    for src in sensors:
        local_ids = sorted(set(frames[src]["track_id"].astype(str)))
        for local_id in local_ids:
            if local_id in used_local:
                continue
            unlinked.append({"source_id": src, "kind": "sonar", "label": src, "count": 1})

    gates = {
        "max_time_gap_s": cfg.max_time_gap_s,
        "position_gate_m": cfg.position_gate_m,
        "velocity_gate_mps": cfg.velocity_gate_mps,
        "heading_gate_deg": cfg.heading_gate_deg,
        "anchor_sensor_id": anchor,
        "cluster_confirm_cost": cfg.confirm_cost,
        "cluster_pending_cost": cfg.pending_cost,
        "position_var_m2": cfg.position_var_m2,
        "anonymized_local_ids": True,
        "engine": "two_sonar_association.NPartiteAssociator",
    }

    return UnderwaterAssocResult(
        clusters=clusters,
        counts=counts,
        unlinked=unlinked,
        gates=gates,
        cluster_truth=cluster_truth,
        source="n-partite",
    )


def load_config(config_path: Optional[Path] = None) -> UnderwaterAssocConfig:
    """读水下 N 元关联参数。

    【优先级】
      1. 数据集目录下的 `underwater_assoc.json`（本数据集专用，坐标单位为米）
      2. `services/two_sonar_association/config/n_sonar_association.json`
         （DFKI **像素域**仿真参数 —— 门限单位不适用于本数据集，仅作兜底）
      3. 内置默认值

    【为什么不共用一份配置】
    `n_sonar_association.json` 是给「像素坐标仿真」用的：
    位置门限 30 **像素**（约 0.45 m）、时间窗 0.15 s。
    本数据集的声纳观测已解算到统一 ENU（**米**），
    实测跨站残差中位数 8~17 m —— 直接套用会把所有配对都判成不通过。
    所以数据集自带的配置把门限放到 60 m，量纲对得上。
    """
    cfg = UnderwaterAssocConfig()

    candidates = [
        config_path,
        ROOT / "config" / "datasets" / "mtdsp_0305" / "underwater_assoc.json",
    ]
    for path in candidates:
        if path is None or not Path(path).exists():
            continue
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        _apply_assoc_config(cfg, data)
        return cfg

    if N_SONAR_CONFIG.exists():
        try:
            data = json.loads(N_SONAR_CONFIG.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return cfg
        _apply_assoc_config(cfg, data)
    return cfg


def _apply_assoc_config(cfg: UnderwaterAssocConfig, data: Dict[str, Any]) -> None:
    """把一份配置 JSON 套到 `cfg` 上（缺项保留默认）。"""
    assoc = data.get("association") or {}
    norms = assoc.get("cost_normalization") or {}
    nway = data.get("n_way_association") or {}

    # 【两套布局兼容】
    # 数据集自有配置是**扁平**的；`n_sonar_association.json` 是**嵌套**的。
    flat = data.get("association") is None
    if flat:
        assoc = data
        norms = data
        nway = data

    cfg.max_time_gap_s = float(assoc.get("max_time_gap_s", cfg.max_time_gap_s))
    cfg.position_gate_m = float(assoc.get("position_gate_m", cfg.position_gate_m))
    cfg.velocity_gate_mps = float(assoc.get("velocity_gate_mps", cfg.velocity_gate_mps))
    cfg.heading_gate_deg = float(assoc.get("heading_gate_deg", cfg.heading_gate_deg))
    cfg.mahalanobis_gate_threshold = float(
        assoc.get("mahalanobis_gate_threshold", cfg.mahalanobis_gate_threshold)
    )
    cfg.min_temporal_overlap_ratio = float(
        assoc.get("min_temporal_overlap_ratio", cfg.min_temporal_overlap_ratio)
    )
    cfg.min_gate_pass_ratio = float(assoc.get("min_gate_pass_ratio", cfg.min_gate_pass_ratio))
    cfg.association_threshold = float(assoc.get("association_threshold", cfg.association_threshold))
    cfg.position_threshold_m = float(norms.get("position_threshold_m", cfg.position_threshold_m))
    cfg.velocity_threshold_mps = float(
        norms.get("velocity_threshold_mps", cfg.velocity_threshold_mps)
    )
    cfg.heading_threshold_deg = float(norms.get("heading_threshold_deg", cfg.heading_threshold_deg))
    cfg.mahalanobis_threshold = float(norms.get("mahalanobis_threshold", cfg.mahalanobis_threshold))
    cfg.anchor_sensor_id = str(nway.get("anchor_sensor_id", cfg.anchor_sensor_id))
    cfg.pair_gate_soft_factor = float(
        nway.get("pair_gate_soft_factor", cfg.pair_gate_soft_factor)
    )
    cfg.cluster_min_pair_pass_ratio = float(
        nway.get("cluster_min_pair_pass_ratio", cfg.cluster_min_pair_pass_ratio)
    )
    cfg.max_clique_candidates = int(nway.get("max_clique_candidates", cfg.max_clique_candidates))
    cfg.position_var_m2 = float(data.get("position_var_m2", cfg.position_var_m2))
    cfg.confirm_cost = float(data.get("cluster_confirm_cost", cfg.confirm_cost))
    cfg.pending_cost = float(data.get("cluster_pending_cost", cfg.pending_cost))
