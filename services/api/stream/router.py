"""WebSocket 端点 —— M8：把后端流推到前端。

【D1 决策的口径】
> 后端决定回放进度，前端保留 RAF 做画面插值。
> 首版先跑一条固定回放会话，seek 留到会话隔离明确后再接。

所以本端点：
- 接受 `dataset` 与 `t` 参数，但**t 只用于初始状态**，不做 seek
- 服务端通过 tick 广播权威进度
- `seek` 消息**显式回错误**，而不是静默忽略

【为什么先回错误而不是不实现】
静默忽略是最糟的：前端发了 seek，界面不动，
用户以为是 bug 或者是自己操作错了。
显式回 `error` 消息，前端可以提示「当前版本不支持跳转」。

【为什么握手后先发 hello】
客户端一连上就需要知道：
- stream_id —— 这条流的标识
- 当前 seq —— 判断自己是否落后
- duration_ms / dataset —— 渲染上下文
- speedup —— 界面上显示「实时回放 ×10」

这些放在 `hello` 里，比让前端另外发一次 HTTP 请求要快。

【为什么每个连接都要独立订阅】
发布器是全局的，但队列必须独立 —— 慢客户端不能拖累快客户端。
详见 `publisher.py` 的说明。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from ..config import registry
from ..stream import stream_manager
from ..stream.protocol import MsgType

logger = logging.getLogger("water-security.stream.router")
router = APIRouter(tags=["stream"])


def _resolve_dataset(dataset: Optional[str]) -> Optional[str]:
    """解析数据集名。"""
    if not dataset:
        return registry.default()
    return dataset if registry.get(dataset) is not None else None


@router.websocket("/stream")
async def stream_endpoint(
    websocket: WebSocket,
    dataset: Optional[str] = Query(default=None),
    t: int = Query(default=0, ge=0),
) -> None:
    """流式回放 WebSocket。

    【消息信封】
    所有服务端消息统一为：
    ```
    { "type": ..., "stream_id": ..., "seq": N, "ts_ms": ..., "data": {...} }
    ```
    `seq` 在流内严格递增 —— 客户端据此检测丢包。

    【丢包处理】
    客户端收到 `seq` 不是 `last_seq + 1` 时，说明中间有消息丢失
    （慢客户端队列溢出 / 网络抖动 / 服务重启）。
    此时客户端应**重新拉取当前状态**（`GET /api/snapshot`），
    而不是拿残缺数据继续渲染。
    """
    await websocket.accept()

    name = _resolve_dataset(dataset)
    if not name:
        await websocket.send_json(
            {
                "type": MsgType.ERROR,
                "stream_id": "unknown",
                "seq": 0,
                "ts_ms": int(time.time() * 1000),
                "data": {"message": f"数据集不存在：{dataset}"},
            }
        )
        await websocket.close(code=4404)
        return

    stream_id = stream_manager.clock.stream_id
    sub_id = f"ws-{id(websocket):x}-{int(time.time() * 1000)}"
    sub = stream_manager.publisher.subscribe(sub_id, name)

    # -- 握手握手：先发 hello，客户端据此判断是否落后 --
    try:
        await websocket.send_json(
            {
                "type": MsgType.HELLO,
                "stream_id": stream_id,
                "seq": stream_manager.publisher.current_seq(stream_id),
                "ts_ms": int(time.time() * 1000),
                "data": {
                    "dataset": name,
                    "stream_id": stream_id,
                    "duration_ms": stream_manager.clock.session.duration_ms,
                    "time_ms": stream_manager.clock.current_time_ms(),
                    "seq": stream_manager.publisher.current_seq(stream_id),
                    "subscribers": stream_manager.publisher.subscriber_count(),
                    "mode": "realtime_replay",
                    "mode_label": "实时回放",
                },
            }
        )
    except Exception as exc:
        logger.warning("hello 发送失败：%s", exc)
        stream_manager.publisher.unsubscribe(sub_id)
        await websocket.close(code=1011)
        return

    # -- 收发两个方向 --
    async def send_loop() -> None:
        """从订阅队列取消息并发送。"""
        while True:
            msg = await sub.queue.get()
            if msg is None:
                break  # 毒丸 —— 服务端要求关闭
            await websocket.send_json(msg.to_dict())

    async def recv_loop() -> None:
        """接收客户端消息（ping / seek / ack_alert）。"""
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            mtype = msg.get("type")

            if mtype == "ping":
                await websocket.send_json(
                    {
                        "type": MsgType.PONG,
                        "stream_id": stream_id,
                        "seq": stream_manager.publisher.current_seq(stream_id),
                        "ts_ms": int(time.time() * 1000),
                        "data": {},
                    }
                )
            elif mtype == "seek":
                # D1：首版不支持 seek —— 显式回错误，不静默忽略
                await websocket.send_json(
                    {
                        "type": MsgType.ERROR,
                        "stream_id": stream_id,
                        "seq": stream_manager.publisher.current_seq(stream_id),
                        "ts_ms": int(time.time() * 1000),
                        "data": {
                            "message": "当前版本为固定回放会话，暂不支持跳转",
                            "code": "seek_not_supported",
                        },
                    }
                )
            elif mtype == "ack_alert":
                # M7 阶段接入 —— 现在只记录，不落盘
                logger.info("收到 ack_alert（当前未落盘）：%s", msg.get("event_id"))

    send_task = asyncio.create_task(send_loop())
    recv_task = asyncio.create_task(recv_loop())

    try:
        done, pending = await asyncio.wait(
            {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # pragma: no cover
        logger.warning("WS 异常：%s", exc)
    finally:
        stream_manager.publisher.unsubscribe(sub_id)
        logger.info(
            "WS 断开：sub=%s 投递=%d 丢弃=%d",
            sub_id,
            sub.sent,
            sub.dropped,
        )


@router.get("/stream/state", summary="流状态（重连恢复用）")
async def stream_state() -> Dict[str, Any]:
    """返回当前流状态。

    【为什么需要它】
    WS 重连后，客户端可能漏掉了一段消息。
    它可以先 GET 这个接口拿到权威状态（含当前 seq），
    再决定是补拉还是接受缺口。
    """
    return stream_manager.current_state()


@router.get("/stream/stats", summary="流运行统计")
async def stream_stats() -> Dict[str, Any]:
    """返回流运行的详细统计 —— 用于验收与问题定位。

    包含：缓冲水位、发布器计数、每订阅者的丢弃数、发布延迟分位数。
    """
    return stream_manager.stats()
