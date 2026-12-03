"""场景快照端点 —— 前端首屏与回放的**主入口**。

【为什么一次返回整个 bundle，而不是分多个接口取】
前端渲染一帧需要：设备 + 目标 + 源点迹 + 融合航迹 + 关联结果 + 事件。
分接口取会出现「设备到了、目标没到」的中间态，画面会闪。
一次拉齐 + SSE 推增量，是唯一能保证画面一致的做法。

【数据来源的诚实标注】
`meta.source` 字段标明这份数据是 `backend`（本次实时组装）
还是 `cache`（命中预生成缓存），前端据此显示徽标。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query

from ..cache import build_cached, cache
from ..config import registry
from ..schemas.bundle import ScenarioBundle

router = APIRouter(tags=["snapshot"])


def _resolve_dataset(dataset: Optional[str]) -> str:
    """解析数据集名；未指定则用默认。"""
    name = dataset or registry.default()
    if not name:
        raise HTTPException(
            status_code=503,
            detail="后端算法产物不可用：未发现任何已生成的数据集",
        )
    if registry.get(name) is None:
        raise HTTPException(status_code=404, detail=f"数据集不存在：{name}")
    return name


@router.get(
    "/snapshot",
    response_model=ScenarioBundle,
    response_model_exclude_none=True,
    summary="取某时刻的完整场景数据包",
)
async def get_snapshot(
    dataset: Optional[str] = Query(
        default=None, description="数据集名；省略则用默认数据集"
    ),
    t: int = Query(
        default=45000, ge=0, description="回放时刻（数据集内相对毫秒）"
    ),
) -> Dict[str, Any]:
    """返回符合契约 `scenario_bundle.schema.json` 的完整数据包。

    响应经过 Pydantic 模型校验 —— 若转换器产出不合契约的数据，
    会在服务端直接 500，而不是把坏数据发给前端。

    【为什么要 `response_model_exclude_none=True`】
    契约里 `Sample` 的字段除 `time_ms` 外**全部可选**，
    但 Pydantic 默认会把缺失字段补成 `null` 再输出。
    19,712 个样本点 × 平均 6 个恒为 null 的字段
    （`depth_m` / `cov_xx` / `cov_yy` / `cov_xy` / `course_deg` …）
    = 约 **2.8 MB** 的纯 `null`。

    去掉 null 后 JSON 从 6.34 MB 降到 **4.33 MB**（-32%），
    且**契约语义不变** —— 契约本就允许字段缺失，
    前端 `store-adapter.ts` 也会把 `undefined` 归一化成 `null`。
    """
    name = _resolve_dataset(dataset)
    bundle = build_cached(name, t)
    bundle = dict(bundle)
    bundle["meta"] = dict(bundle.get("meta") or {})
    bundle["meta"]["source"] = "cache" if cache.hits else "backend"
    return bundle


@router.get(
    "/surface/snapshot",
    response_model=ScenarioBundle,
    response_model_exclude_none=True,
    summary="水面域场景数据包",
)
async def get_surface_snapshot(
    dataset: Optional[str] = Query(default=None),
    t: int = Query(default=45000, ge=0),
) -> Dict[str, Any]:
    """水面域快照（阶段一与 `/snapshot` 等价，为后续分域做预留）。"""
    name = _resolve_dataset(dataset)
    bundle = build_cached(name, t)
    bundle = dict(bundle)
    bundle["meta"] = dict(bundle.get("meta") or {})
    bundle["meta"]["domain"] = "surface"
    return bundle


@router.get("/association", summary="仅取关联结果")
async def get_association(
    dataset: Optional[str] = Query(default=None),
    t: int = Query(default=45000, ge=0),
) -> Dict[str, Any]:
    """只返回关联域结果 —— 前端关联模块专用，避免拉全量数据。"""
    name = _resolve_dataset(dataset)
    bundle = build_cached(name, t)
    return {
        "meta": bundle.get("meta"),
        "association": bundle.get("association"),
    }


@router.get("/targets/{target_id}/track", summary="单目标全航迹")
async def get_target_track(
    target_id: str,
    dataset: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """某个目标的源点迹 + 融合航迹 + 关联候选。

    「查看轨迹」按钮用这个接口 —— 不必拉整个 bundle。
    """
    name = _resolve_dataset(dataset)
    bundle = build_cached(name, 0)

    sources = [t for t in bundle.get("tracks", []) if t.get("global_track_id") == target_id]
    fused = [f for f in bundle.get("fused", []) if f.get("global_track_id") == target_id]
    target = next(
        (t for t in bundle.get("targets", []) if t.get("global_track_id") == target_id),
        None,
    )

    if target is None and not sources:
        raise HTTPException(status_code=404, detail=f"目标不存在：{target_id}")

    assoc = bundle.get("association", {})
    candidates = [
        c
        for c in (assoc.get("surface", {}).get("candidates", []) + assoc.get("underwater", {}).get("candidates", []))
        if c.get("global_id") == target_id
        or c.get("a", {}).get("source_id") in {s.get("source_id") for s in sources}
        or c.get("b", {}).get("source_id") in {s.get("source_id") for s in sources}
    ]

    return {
        "target": target,
        "source_tracks": sources,
        "fused_tracks": fused,
        "candidates": candidates,
    }
