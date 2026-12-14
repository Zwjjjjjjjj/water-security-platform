"""质量端点 —— 把标准化与时空对齐的既有质量报告暴露给前端 / 运维。

【为什么单独一个端点】
标准化阶段每条源数据都会产出 `quality_summary.json`
（有效 / 拒绝条数、缺失字段、问题计数），
时空对齐阶段产出 `alignment_quality.json`（配置校验、坐标校验）。
这些结果本来就算好了、只是没暴露成端点 ——
值班人员想知道「这批数据到底可不可用」只能翻文件系统。

本端点只做**读取与汇总**，不重算任何指标：
数据质量是算法层的结论，服务层不得自行判定。

【口径】
  · 缺文件 ≠ 失败：某路传感器没有产物时列在 `missing` 里，端点仍返回 200，
    前端据此显示「该源暂无数据」，而不是整块报错。
  · 数据集不存在才 404 / 无任何数据集才 503。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query

from ..config import registry

logger = logging.getLogger("water-security.quality")
router = APIRouter(tags=["quality"])

#: 后端算法产物的根（与 system.py 的健康检查同一处）
_ALIGN_ROOT = (
    registry.root / "services" / "target_standardization" / "output" / "system"
)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """读 JSON；不存在或损坏都返回 None（不抛）。"""
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("质量报告读取失败 %s：%s", path, exc)
        return None


def _source_entry(path: Path) -> Optional[Dict[str, Any]]:
    """把一路传感器的 quality_summary 压成前端要看的几个量。"""
    d = _read_json(path)
    if d is None:
        return None
    total = d.get("total_count")
    rejected = d.get("rejected_count")
    accepted = d.get("output_count")
    # 有效率：有 total 才有意义，否则给 null 而不是 1.0 这种假值
    valid_ratio = (
        round(accepted / total, 4)
        if isinstance(total, int) and total > 0 and isinstance(accepted, int)
        else None
    )
    return {
        "source_id": d.get("source_id"),
        "source_type": d.get("source_type"),
        "total": total,
        "accepted": accepted,
        "rejected": rejected,
        "valid_ratio": valid_ratio,
        "tracks": d.get("track_count"),
        "valid_for_spatial_alignment": d.get("valid_for_spatial_alignment"),
        "valid_for_time_alignment": d.get("valid_for_time_alignment"),
        "issue_counts": d.get("issue_counts") or {},
        "reject_reason_counts": d.get("reject_reason_counts") or {},
        "missing_value_counts": d.get("missing_value_counts") or {},
    }


@router.get("/quality", summary="数据质量（标准化 + 时空对齐）")
async def quality(
    dataset: Optional[str] = Query(
        default=None, description="数据集名；省略则用默认数据集"
    ),
) -> Dict[str, Any]:
    """返回某数据集的标准质量汇总。

    结构：
      · `sources`   —— 每路传感器的有效 / 拒绝 / 缺失字段
      · `alignment` —— 时空对齐的配置与坐标校验结论
      · `missing`   —— 没有质量报告的源（不是错误，只是暂无数据）
      · `totals`    —— 跨源合计，便于一眼看出整批数据的可用性
    """
    name = dataset or registry.default()
    if not name:
        raise HTTPException(
            status_code=503,
            detail="后端算法产物不可用：未发现任何已生成的数据集",
        )
    if registry.get(name) is None:
        raise HTTPException(status_code=404, detail=f"数据集不存在：{name}")

    std_dir = _ALIGN_ROOT / "standardized" / name
    sources: List[Dict[str, Any]] = []
    missing: List[str] = []
    for kind_dir in sorted(std_dir.iterdir()) if std_dir.is_dir() else []:
        if not kind_dir.is_dir():
            continue
        entry = _source_entry(kind_dir / "quality_summary.json")
        if entry is None:
            missing.append(kind_dir.name)
        else:
            sources.append(entry)

    # 对齐质量：只透出结论性字段，原始长报告不整段转发
    align_raw = _read_json(_ALIGN_ROOT / "alignment" / name / "alignment_quality.json")
    alignment: Optional[Dict[str, Any]] = None
    if align_raw is not None:
        cv = align_raw.get("config_validation") or {}
        cverify = align_raw.get("coordinate_verification") or {}
        alignment = {
            "alignment_config_id": align_raw.get("alignment_config_id"),
            "parameter_version": align_raw.get("parameter_version"),
            "usable": cv.get("usable"),
            "problems": cv.get("problems") or [],
            "site_frame": align_raw.get("site_frame"),
            "coordinate_verification": {
                "all_passed": cverify.get("all_passed"),
                "checks": [
                    {"name": c.get("name"), "passed": c.get("passed")}
                    for c in (cverify.get("checks") or [])
                ],
            },
        }
    else:
        missing.append("alignment")

    total = sum(s["total"] or 0 for s in sources)
    accepted = sum(s["accepted"] or 0 for s in sources)
    rejected = sum(s["rejected"] or 0 for s in sources)

    return {
        "dataset": name,
        "sources": sources,
        "alignment": alignment,
        "missing": missing,
        "totals": {
            "total": total,
            "accepted": accepted,
            "rejected": rejected,
            "valid_ratio": round(accepted / total, 4) if total else None,
            "source_count": len(sources),
        },
    }
