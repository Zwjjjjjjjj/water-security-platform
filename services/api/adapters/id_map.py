"""ID 映射 —— 后端 ID ↔ 前端 ID。

【为什么需要】
后端与前端的 ID 体系完全不同：

  · 水面航迹   后端 `radar:413203610` / `optical:413203610@Inf` / `radar_reconstructed:R21`
              前端 `R01` / `A01` / `E01`（设备编号）
  · 水下簇     后端 `cluster_id=0` / `SONAR_A_T1`
              前端 `U001` / `S01`
  · 全局目标   后端 `G001` / MMSI
              前端 `T001` / `U001`

映射错位的后果：界面串轨、点错源 —— 属于**静默错误**，
不会报错，只会让用户看到错的画面。所以这个模块必须有单测覆盖。

【设计：自动生成，不手工维护】
映射表由「后端 track_id 前缀 → 设备类型 → devices.json 中该 kind 的设备」
推导，落盘到 `artifacts/{dataset}/id_map.json` 缓存。

【当前实现说明】
阶段一先用「按类型顺序分配」的方式生成映射（与前端 tracks.json 的
source_tracks 实际归属对齐），阶段二接入真实的关联结果表
（`local_to_global.csv`）后，改为按 MMSI / 关联簇精确映射。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

# 后端 track_id 前缀 → 前端设备 kind
PREFIX_TO_KIND: Dict[str, str] = {
    "radar": "radar",
    "ais": "ais",
    "optical": "eo",
    "sonar": "sonar",
}


@dataclass
class IdMap:
    """一个数据集的 ID 映射表。"""

    dataset: str
    #: 后端 track_id → 前端 source_id（R01/A01/E01/S01）
    track_to_source: Dict[str, str] = field(default_factory=dict)
    #: 后端 track_id → 前端 global_track_id（T001/U001）
    track_to_global: Dict[str, str] = field(default_factory=dict)
    #: 后端 cluster_id → 前端 global_track_id
    cluster_to_global: Dict[str, str] = field(default_factory=dict)
    #: 后端声纳名 → 前端 source_id
    sonar_to_source: Dict[str, str] = field(default_factory=dict)
    #: 全局目标 → 其包含的源
    global_to_sources: Dict[str, List[str]] = field(default_factory=dict)

    def source_of(self, track_id: str) -> Optional[str]:
        return self.track_to_source.get(track_id)

    def global_of(self, track_id: str) -> Optional[str]:
        return self.track_to_global.get(track_id)

    # ---- 序列化 ----

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset": self.dataset,
            "track_to_source": dict(self.track_to_source),
            "track_to_global": dict(self.track_to_global),
            "cluster_to_global": dict(self.cluster_to_global),
            "sonar_to_source": dict(self.sonar_to_source),
            "global_to_sources": {k: list(v) for k, v in self.global_to_sources.items()},
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls, path: Path) -> "IdMap":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            dataset=data.get("dataset", "unknown"),
            track_to_source=dict(data.get("track_to_source") or {}),
            track_to_global=dict(data.get("track_to_global") or {}),
            cluster_to_global=dict(data.get("cluster_to_global") or {}),
            sonar_to_source=dict(data.get("sonar_to_source") or {}),
            global_to_sources={
                k: list(v) for k, v in (data.get("global_to_sources") or {}).items()
            },
        )

    def covers(self, track_ids: List[str]) -> bool:
        """缓存是否覆盖了给定的后端航迹集合。

        【为什么需要这个检查】
        映射表是**缓存**。若后端产物变了（多了一条轨 / 少了一条轨），
        旧缓存就会把新航迹漏掉 —— 那条轨既没有 source_id 也没有 global_id，
        于是它在 bundle 里**静默消失**。

        这种错误最难查：接口不报错、页面不报错，只是「某个目标不见了」。
        所以每次组装前都校验一次缓存覆盖度，不够就重建。
        """
        cached = set(self.track_to_source.keys())
        wanted = set(track_ids)
        return wanted.issubset(cached)


def build_primary_ownership(
    primary: Dict[str, Any],
    mmsi_to_global: Dict[str, str],
) -> Dict[str, str]:
    """从 `primary_targets.json` 推出 `{后端track_id: 前端global_id}`。

    这是**最权威**的归属来源 —— 后端关联阶段自己算出来的。

    规则：以主目标 MMSI 为中心。
      · `ais:<mmsi>` → 该 mmsi 对应的全局目标
      · 在 `distances_m` 里与 `ais:<主MMSI>` 成对的另一条 → 同一全局目标
      · `main_radar_full` / `main_fragments` → 主目标
    """
    out: Dict[str, str] = {}
    if not primary:
        return out

    distances = primary.get("distances_m") or {}
    main_mmsi = primary.get("main_target_mmsi")
    main_global = mmsi_to_global.get(main_mmsi)
    if not main_global:
        return out

    for tid in primary.get("main_radar_full", []) or []:
        out[tid] = main_global
    for tid in primary.get("main_fragments", []) or []:
        out[tid] = main_global

    for _pair_key, rows in distances.items():
        for row in rows or []:
            if len(row) < 2:
                continue
            a, b = row[0], row[1]
            a_mmsi = a.split(":", 1)[-1].split("@")[0] if a.startswith("ais:") else ""
            b_mmsi = b.split(":", 1)[-1].split("@")[0] if b.startswith("ais:") else ""
            if a_mmsi == main_mmsi:
                out[b] = main_global
            elif b_mmsi == main_mmsi:
                out[a] = main_global

    for mmsi, gid in mmsi_to_global.items():
        out[f"ais:{mmsi}"] = gid

    return out


def build_id_map(
    dataset: str,
    backend_track_ids: List[str],
    devices: Dict[str, Dict[str, Any]],
    targets: List[Dict[str, Any]],
    backend_tracks_by_id: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    frontend_tracks: Optional[List[Dict[str, Any]]] = None,
    primary: Optional[Dict[str, Any]] = None,
    fingerprints: Optional[List[Dict[str, Any]]] = None,
) -> IdMap:
    """构建 ID 映射表。

    归属判定顺序
    -----------
    1. **后端 primary_targets.json**（最可靠）
       后端自己算出的「航迹 ↔ 全局目标」对应，直接采信。
    2. **点集匹配**（定 source_id）
       后端航迹的样本时间戳集合**包含**前端某目标的某源的全部样本时间戳
       → 归属之。前端是抽稀子集、后端是全量，故用「前端 ⊆ 后端」判定。
       这能区分「同一设备的多条轨」—— 光电有 `413203610@Inf` /
       `413203610@TV` / `optical_det_1@TV` 等多条，而 source_id
       （R01/A01/E01）是展示层概念，后端不知道 —— 只能靠点集匹配对上。
    3. **按 MMSI 精确匹配**（兜底）
    4. **按类型顺序分配**（最后兜底）

    【阶段二：指纹从后端注册表读】
    指纹数据（哪个目标的哪个源有哪些时刻）原先在前端 `tracks.json` 里，
    阶段二起由 `config/datasets/{dataset}/registry.json` 的
    `track_fingerprints` 持有 —— 后端不再依赖前端数据目录。
    `fingerprints` 参数优先；未提供时才回退读 `frontend_tracks`。
    """
    idmap = IdMap(dataset=dataset)

    by_kind: Dict[str, List[str]] = {}
    for sid, d in sorted(devices.items()):
        by_kind.setdefault(d.get("kind", "unknown"), []).append(sid)

    mmsi_to_global = {
        t.get("mmsi"): t["global_track_id"]
        for t in targets
        if t.get("mmsi")
    }

    primary_owner = build_primary_ownership(primary or {}, mmsi_to_global)

    # --- 指纹 ---
    fe_time_sets: Dict[Tuple[str, str], frozenset] = {}
    if fingerprints:
        for fp in fingerprints:
            gid = fp.get("global_track_id")
            sid = fp.get("source_id")
            times = frozenset(fp.get("time_ms") or [])
            if gid and sid and times:
                fe_time_sets[(gid, sid)] = times
    else:
        for t in frontend_tracks or []:
            gid = t.get("global_track_id")
            for st in t.get("source_tracks", []) or []:
                sid = st.get("source_id")
                times = frozenset(
                    s.get("time_ms")
                    for s in (st.get("samples") or [])
                    if s.get("time_ms") is not None
                )
                if times:
                    fe_time_sets[(gid, sid)] = times

    matched_by_pointset: Dict[str, Tuple[str, str]] = {}
    if backend_tracks_by_id and fe_time_sets:
        for tid, samples in backend_tracks_by_id.items():
            if not samples:
                continue
            times = frozenset(s["time_ms"] for s in samples)
            if not times:
                continue
            best: Optional[Tuple[str, str]] = None
            best_len = 0
            for (gid, sid), fe_times in fe_time_sets.items():
                if len(fe_times) < 3:
                    continue
                if fe_times.issubset(times) and len(fe_times) > best_len:
                    best = (gid, sid)
                    best_len = len(fe_times)
            if best:
                matched_by_pointset[tid] = best

    used_by_kind: Dict[str, int] = {}
    global_sources: Dict[str, List[str]] = {}

    for tid in backend_track_ids:
        prefix = tid.split(":", 1)[0]
        kind = PREFIX_TO_KIND.get(prefix)
        if kind is None:
            continue

        pt = matched_by_pointset.get(tid)
        if pt:
            src = pt[1]
        else:
            cands = by_kind.get(kind, [])
            if not cands:
                continue
            idx = used_by_kind.get(kind, 0)
            src = cands[idx] if idx < len(cands) else cands[-1]
            used_by_kind[kind] = idx + 1
        idmap.track_to_source[tid] = src

        gid: Optional[str] = None
        if tid in primary_owner:
            gid = primary_owner[tid]
        elif pt:
            gid = pt[0]
        else:
            suffix = tid.split(":", 1)[-1].split("@")[0]
            if suffix.isdigit() and suffix in mmsi_to_global:
                gid = mmsi_to_global[suffix]
        if gid:
            idmap.track_to_global[tid] = gid
            global_sources.setdefault(gid, [])
            if src not in global_sources[gid]:
                global_sources[gid].append(src)

    idmap.global_to_sources = {k: sorted(v) for k, v in global_sources.items()}
    return idmap
