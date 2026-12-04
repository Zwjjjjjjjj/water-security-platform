"""流式回放模块 —— M5/M8 的实现。

模块边界：
- `protocol.py`   —— 数据结构与常量（唯一权威定义）
- `buffer.py`     —— 有界环形缓冲
- `publisher.py`  —— 单点发布订阅（含慢客户端隔离）
- `clock.py`      —— 服务端权威回放进度
- `replay_source.py` —— 从 bundle 切出逐条观测
- `manager.py`    —— 把上面几个串成流水线（单例在这里）
- `router.py`     —— WebSocket 端点（M8）

【为什么单例叫 `stream_manager` 而不是 `manager`】
本包内有个**子模块**也叫 `manager`。
若在 `__init__.py` 里写 `from .manager import manager`，
Python 会把 `stream.manager` 绑定到**那个实例**上，
子模块名被遮蔽 —— 之后 `from services.api.stream import manager`
拿到的是实例而不是模块，`manager.manager` 会直接 `AttributeError`。
改名 `stream_manager` 从根上避开这个坑。
"""

from .buffer import ObservationBuffer
from .clock import StreamClock, StreamSession
from .manager import StreamManager, stream_manager
from .protocol import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_QUEUE_SIZE,
    TICK_INTERVAL_MS,
    MsgType,
    Observation,
    StreamMessage,
)
from .publisher import Publisher, Subscription
from .replay_source import ReplaySource

__all__ = [
    "DEFAULT_BUFFER_SIZE",
    "DEFAULT_QUEUE_SIZE",
    "TICK_INTERVAL_MS",
    "MsgType",
    "Observation",
    "ObservationBuffer",
    "Publisher",
    "ReplaySource",
    "StreamClock",
    "StreamManager",
    "StreamMessage",
    "StreamSession",
    "Subscription",
    "stream_manager",
]
