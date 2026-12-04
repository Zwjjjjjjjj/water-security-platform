"""系统类端点 —— 健康检查与数据集注册表。

**健康检查不是装饰** —— 它是「后端是否可用」的唯一权威判定，
前端据此决定显示「后端实时」还是「算法服务不可用」。
"""

from __future__ import annotations

import platform
import sys
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, HTTPException

from ..cache import cache
from ..config import registry
from ..stream import stream_manager

router = APIRouter(tags=["system"])


@router.get("/health", summary="健康检查")
async def health() -> Dict[str, Any]:
    """服务健康状态。

    字段说明：
      · `status` —— `ok` 表示算法服务可用；前端据此决定是否降级
      · `datasets` —— 可用数据集数量
      · `backend_productions` —— 各后端算法产物是否就位
    """
    datasets = registry.list()
    default_ds = registry.default()

    align_root = (
        registry.root
        / "services"
        / "target_standardization"
        / "output"
        / "system"
        / "alignment"
    )
    backend_ready = align_root.exists() and any(align_root.iterdir())

    return {
        "status": "ok" if backend_ready else "degraded",
        "service": "water-security-api",
        "version": "0.1.0",
        "time": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "platform": platform.system(),
        "datasets": len(datasets),
        "default_dataset": default_ds,
        "backend_productions": {
            "target_standardization": backend_ready,
            "sonar_pipeline": False,
        },
        "cache": cache.stats(),
        "stream": stream_manager.current_state(),
        "notes": [
            "阶段一：仅水面域接后端算法",
            "水下域暂用前端合成数据（界面标注「水下为仿真演示数据」）",
            "流式回放已启用（M5/M8）：实时回放模式，后端权威时钟",
        ],
    }


@router.get("/datasets", summary="数据集注册表")
async def list_datasets() -> Dict[str, Any]:
    """列出所有可用数据集。

    前端据此渲染数据集选择器，并显示每个数据集的验证状态与备注。
    """
    items = registry.list()
    return {
        "items": [d.to_dict() for d in items],
        "default": registry.default(),
        "count": len(items),
    }


@router.get("/datasets/{name}", summary="数据集详情")
async def get_dataset(name: str) -> Dict[str, Any]:
    """单个数据集的详情。"""
    info = registry.get(name)
    if info is None:
        raise HTTPException(status_code=404, detail=f"数据集不存在：{name}")
    return info.to_dict()
