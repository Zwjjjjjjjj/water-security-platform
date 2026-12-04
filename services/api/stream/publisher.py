"""发布器 —— 流消息的唯一广播点。

【为什么必须单点广播】
如果多个地方各自推送（比如观测线程推 observation、告警线程推 alert、
tick 线程推 tick），会出现两个问题：

1. **顺序不确定** —— observation 和 alert 谁先到，取决于线程调度。
   前端要按 seq 排顺序、判断丢包，单点广播才有唯一序列。

2. **状态难推理** —— 前端收到消息后要回答「这是不是最新状态」，
   多源推送时无法回答。

【慢客户端策略 —— 显式溢出，不静默丢】
每个订阅者一个有界队列。队列满时：
- **不阻塞发布方** —— 一个卡住的客户端不能拖垮所有人
- **不静默丢弃** —— 丢弃会让客户端的 seq 出现缺口，
  客户端检测到缺口就重新拉全量。

静默丢是最坏的选择：客户端的 seq 检查**发现不了**，会拿着残缺数据继续渲染，
界面看起来正常但其实错了。显式溢出让「数据不完整」这件事**可见**。

【为什么消息在进入队列前就分配 seq】
seq 必须在**发布时**确定，而不是在取出时。
如果等到某个客户端取出时才分配 seq，那么 A 客户端看到的 seq 和
B 客户端看到的 seq 就不同 —— seq 就失去了「可用于比较」的意义。
在发布点分配，所有客户端看到的是**完全一致的序列**。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List, Optional, Set

from .protocol import (
    DEFAULT_QUEUE_SIZE,
    MsgType,
    Observation,
    QueueOverflowed,
    SeqCounter,
    StreamMessage,
)


class Subscription:
    """一个订阅者（= 一个 WebSocket 连接）。

    【为什么每客户端一个独立队列，而不是广播到一个共享队列】
    共享队列的话，慢客户端会让队列里堆积它的消息，
    快客户端也会被拖累（读的时候要跳过别人的）。
    每客户端独立队列 = 完全隔离。
    """

    __slots__ = ("id", "queue", "dataset", "created_at", "dropped", "sent")

    def __init__(self, sub_id: str, dataset: str, maxsize: int = DEFAULT_QUEUE_SIZE) -> None:
        self.id = sub_id
        self.queue: "asyncio.Queue[Optional[StreamMessage]]" = asyncio.Queue(maxsize=maxsize)
        self.dataset = dataset
        self.created_at = time.time()
        #: 因为该客户端太慢而被丢弃的消息数
        self.dropped = 0
        #: 已成功投递给该客户端的消息数
        self.sent = 0

    def stats(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "dataset": self.dataset,
            "queued": self.queue.qsize(),
            "dropped": self.dropped,
            "sent": self.sent,
            "age_s": round(time.time() - self.created_at, 1),
        }


class Publisher:
    """流消息发布器 —— 单进程内的发布订阅中心。

    【线程模型】
    - `publish()` 可从**任意线程**调用（观测线程 / tick 线程 / 告警线程）
    - 订阅者队列是 `asyncio.Queue`，**只能在 event loop 线程里 put/get**

    所以 `publish()` 需要把消息**投递到 event loop**。
    用 `loop.call_soon_threadsafe` 跨线程调度 —— 这是 asyncio 官方的跨线程做法。
    """

    def __init__(self, max_queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._lock = threading.Lock()
        self._subs: Set[Subscription] = set()
        self._seq = SeqCounter()
        self._max_queue_size = max_queue_size
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        #: 已发布的消息总数
        self._published = 0
        #: 因订阅者队列满而丢弃的消息总数
        self._overflowed = 0
        #: 按 stream_id 记录的最大 seq
        self._seq_by_stream: Dict[str, int] = {}

    # -- 生命周期 -----------------------------------------------------------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定 event loop。

        【为什么在启动时绑定一次，而不是每次 publish 都传】
        绑定后 `publish()` 从任意线程调用都能自动找到正确的 loop，
        调用方不必关心自己在哪个线程。
        """
        self._loop = loop

    # -- 订阅 ---------------------------------------------------------------

    def subscribe(self, sub_id: str, dataset: str) -> Subscription:
        """登记一个新订阅者。"""
        sub = Subscription(sub_id, dataset, self._max_queue_size)
        with self._lock:
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub_id: str) -> None:
        """移除订阅者。"""
        with self._lock:
            for sub in list(self._subs):
                if sub.id == sub_id:
                    self._subs.discard(sub)
                    # 放一个 None 作为「毒丸」，让阻塞的 send 循环退出
                    self._safe_put_nowait(sub, None)
                    break

    # -- 发布 ---------------------------------------------------------------

    def publish(
        self,
        msg_type: str,
        data: Dict[str, Any],
        stream_id: str = "default",
    ) -> StreamMessage:
        """发布一条消息（可从任意线程调用）。

        Returns:
            构造好的 StreamMessage（含 seq），便于调用方记录/打点。
        """
        seq = self._seq.next()
        msg = StreamMessage(
            type=msg_type,
            stream_id=stream_id,
            seq=seq,
            ts_ms=int(time.time() * 1000),
            data=data,
        )

        with self._lock:
            self._published += 1
            self._seq_by_stream[stream_id] = seq
            subs = list(self._subs)

        for sub in subs:
            self._safe_put_nowait(sub, msg)

        return msg

    def publish_observation(self, obs: Observation, stream_id: str = "default") -> StreamMessage:
        """发布一条观测 —— 延迟观测的入口。"""
        return self.publish(MsgType.OBSERVATION, obs.to_dict(), stream_id)

    def publish_tick(self, time_ms: int, stream_id: str = "default") -> StreamMessage:
        """发布时钟 tick —— 用于校准播放头。"""
        return self.publish(MsgType.TICK, {"time_ms": time_ms}, stream_id)

    # -- 内部 ---------------------------------------------------------------

    def _safe_put_nowait(self, sub: Subscription, msg: Optional[StreamMessage]) -> None:
        """把消息塞进订阅者队列，**绝不阻塞发布方**。

        【为什么用 `put_nowait` 而不是 `put`】
        `put` 在队列满时会挂起 —— 那意味着一个慢客户端
        会把发布线程卡住，进而卡住整个观测生产。
        绝对不能这样。

        满了怎么办：**丢最旧的一条，给新消息腾位置**。
        丢弃会让客户端的 seq 出现缺口 → 客户端检测到缺口 → 重新拉全量。
        """
        loop = self._loop
        if loop is None:
            # 还没绑定 loop（启动早期）—— 消息丢弃，但计数照记
            self._overflowed += 1
            sub.dropped += 1
            return

        def _do_put() -> None:
            try:
                sub.queue.put_nowait(msg)
                sub.sent += 1
            except asyncio.QueueFull:
                # 慢客户端 —— 丢最旧的一条，给新消息腾位置
                try:
                    sub.queue.get_nowait()
                    sub.queue.put_nowait(msg)
                    sub.sent += 1
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    sub.dropped += 1
                    self._overflowed += 1

        try:
            loop.call_soon_threadsafe(_do_put)
        except RuntimeError:
            # loop 已关闭（服务正在关闭）
            self._overflowed += 1
            sub.dropped += 1

    # -- 查询 ---------------------------------------------------------------

    def current_seq(self, stream_id: str = "default") -> int:
        """当前流的最大 seq —— 客户端重连时用它判断落后多少。"""
        with self._lock:
            return self._seq_by_stream.get(stream_id, 0)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "published": self._published,
                "overflowed": self._overflowed,
                "subscribers": len(self._subs),
                "max_queue_size": self._max_queue_size,
                "seq": self._seq.current,
                "seq_by_stream": dict(self._seq_by_stream),
                "detail": [s.stats() for s in self._subs],
            }
