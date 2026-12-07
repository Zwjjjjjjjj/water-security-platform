"""告警 HTTP 接口 —— M7。

【三个接口】
- `GET  /api/alerts`          列出当前告警（前端刷新/重连恢复用）
- `POST /api/alerts/{id}/ack` 确认/取消确认
- `GET  /api/alerts/stats`    运行统计

【为什么确认要走 HTTP 而不是 WS】
确认是「客户端 → 服务端」的方向，需要**返回值**：
- 成功 → 返回更新后的告警
- 告警不存在 → 404
- 告警已过期（不是当前轮次）→ 409

WS 是单向推送通道，拿不到这些语义。

【为什么用 WS 广播确认结果】
多个客户端可能同时开着界面。
A 确认了告警，B 的界面也该立刻更新 —— 所以服务端在 HTTP 写成功后，
再通过 WS 广播一条 `alert_ack`，让其他客户端同步。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query

from ..stream import stream_manager
from ..stream.protocol import MsgType
from .engine import AlertNotFound, AlertStale
from .service import alert_service

logger = logging.getLogger("water-security.alerts.router")
router = APIRouter(prefix="/alerts", tags=["alerts"])


@router.get("", summary="告警列表")
async def list_alerts(
    dataset: Optional[str] = Query(default=None),
    unacked_only: bool = Query(default=False),
    include_superseded: bool = Query(
        default=False,
        description="是否包含已被新一轮取代的旧告警（默认不含）",
    ),
) -> Dict[str, Any]:
    """列出当前告警。

    【为什么要这个接口】
    前端刷新页面后，WS 连接是新的 —— 不会收到「历史上的告警」。
    必须靠这个接口拉全量，才能恢复界面上的告警列表
    （含已确认状态）。

    【为什么默认隐藏 superseded】
    回放循环每 30 秒一轮，每轮同一目标都会产生一条新告警。
    若把旧轮次的一并返回，前端列表里同一个目标会有几十条 ——
    等于没有列表。
    默认只返回「当前有效」的告警（未被取代的），
    历史需要时用 `include_superseded=true` 显式取。
    """
    service = alert_service.ensure_ready(dataset)
    records = service.list_alerts()
    if not include_superseded:
        records = [r for r in records if not r.superseded]
    if unacked_only:
        records = [r for r in records if not r.acked]
    return {
        "dataset": service.dataset,
        "count": len(records),
        "alerts": [r.to_dict() for r in records],
    }


@router.post("/{alert_id}/ack", summary="确认告警")
async def ack_alert(
    alert_id: str,
    acked: bool = Query(default=True, description="true=确认，false=取消确认"),
    broadcast: bool = Query(default=True, description="是否通过 WS 广播给其他客户端"),
) -> Dict[str, Any]:
    """确认（或取消确认）一条告警。

    【为什么要区分 404 与 409】
    - 404 —— ID 不存在（客户端传错了）
    - 409 —— ID 存在，但**已不是最新一轮**（回放循环后产生了新告警）

    两种情况对用户来说完全不一样：
    409 时告警就在列表里，只是过期了 —— 前端应提示「该告警已过期」并刷新；
    404 时是纯粹的数据错误。

    【为什么落盘成功后才广播】
    如果先广播后落盘，而落盘失败了 —— 其他客户端显示「已确认」，
    但重启后这条告警又变回未确认。
    界面和实际状态对不上。
    所以顺序是：**先写成功 → 再广播**。
    """
    service = alert_service.ensure_ready()
    try:
        result = service.ack_detailed(alert_id, acked)
    except AlertNotFound:
        raise HTTPException(status_code=404, detail=f"告警不存在：{alert_id}")
    except AlertStale as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "该告警已过期，请刷新列表",
                "alert_id": alert_id,
                "latest_alert_id": exc.latest_id,
            },
        )

    record = result.record

    if broadcast:
        try:
            stream_manager.publisher.publish(
                MsgType.ALERT_ACK,
                record.to_dict(),
                stream_manager.clock.stream_id,
            )
        except Exception as exc:  # pragma: no cover
            # 广播失败不影响确认结果 —— 确认已经落盘了
            logger.warning("告警确认广播失败（已忽略）：%s", exc)

    return {
        "ok": True,
        "alert": record.to_dict(),
    }


@router.get("/stats", summary="告警运行统计")
async def alert_stats() -> Dict[str, Any]:
    """告警模块的运行统计 —— 用于验收与排查。"""
    return alert_service.stats()
