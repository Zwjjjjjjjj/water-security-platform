"""流式包 —— M5/M8 共用的数据结构与常量。

【为什么单独一个模块】
`buffer.py` / `publisher.py` / `clock.py` / `router` 之间要传递观测，
如果各自定义一份结构，很容易出现「一处改了另一处没改」的错位。
这里定一份**唯一权威**的结构，谁都从这里取。

【为什么流消息要带 stream_id 和 seq】
1. `stream_id` —— 标识「哪一条流」。同一个数据集可能被多个会话同时订阅
   （演示时开两个浏览器看同一份数据），也可能是不同数据集。
   没有 stream_id，前端收到消息后**无法判断它属于哪条流**。

2. `seq` —— 标识「这条流里的第几条」。
   用途是**检测丢包**：客户端记住收到的最大 seq，
   如果下一条不是 `last_seq + 1`，说明中间有消息丢了
   （队列溢出、服务重启、网络抖动）。
   检测到缺口就**重新拉取当前状态**（`GET /api/snapshot` + `GET /api/alerts`），
   而不是拿残缺的数据继续渲染 —— 那会画出「看起来正常但其实错」的画面。
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 环形缓冲默认容量 —— 能存多少条观测
DEFAULT_BUFFER_SIZE = 2000

#: 每个订阅者队列默认容量
DEFAULT_QUEUE_SIZE = 256

#: tick 周期（毫秒）—— 1 秒一次，用于校准播放头
TICK_INTERVAL_MS = 1000

#: 消息类型
class MsgType:
    """WS 消息类型常量。

    【为什么用类而不是裸字符串】
    这些字符串会同时出现在后端发送处和前端接收处。
    裸字符串拼错一个字符不会报错，只会让消息**静默不被处理**。
    集中定义 + 前后端共用同一份字面量，能把这类静默失败变成可见的。
    """

    HELLO = "hello"
    TICK = "tick"
    OBSERVATION = "observation"
    FUSED_TRACK = "fused_track"
    ALERT = "alert"
    ALERT_ACK = "alert_ack"
    PONG = "pong"
    ERROR = "error"


# ---------------------------------------------------------------------------
# 观测
# ---------------------------------------------------------------------------

@dataclass
class Observation:
    """单条观测 —— 一个传感器在某一时刻对某个目标的一次测量。

    【为什么单独定义，不直接用契约里的 Sample】
    契约里的 `Sample` 是**回放 bundle 内部**的结构，
    字段是为「整段数据一次性传输」设计的。
    实时推送需要的是**增量、紧凑、可比较**的结构 ——
    体积要小（每秒可能推几百条），字段名要短。
    """

    obs_id: str
    dataset: str
    time_ms: int
    source_id: str
    target_id: Optional[str] = None
    east_m: Optional[float] = None
    north_m: Optional[float] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    depth_m: Optional[float] = None
    speed_mps: Optional[float] = None
    course_deg: Optional[float] = None
    source_track_id: Optional[str] = None
    #: 关联域 —— surface / underwater
    #:
    #: 【为什么加这个字段】
    #: 目标丢失的阈值要**按域**分级 ——
    #: 水面观测间隔中位 2 s，水下 0.06 s，差了一个数量级。
    #: 只有知道观测属于哪个域，才能取对阈值。
    domain: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """转成 WS 消息体。

        【为什么剔除 None 字段】
        一条观测大约 12 个字段，其中一半可能是 None。
        剔除后体积减半多，而 WS 走的是 JSON 文本 —— 每一个字节都要过网络。
        """
        out: Dict[str, Any] = {
            "obs_id": self.obs_id,
            "time_ms": self.time_ms,
            "source_id": self.source_id,
        }
        for key in (
            "target_id",
            "east_m",
            "north_m",
            "lat",
            "lon",
            "depth_m",
            "speed_mps",
            "course_deg",
            "source_track_id",
        ):
            val = getattr(self, key)
            if val is not None:
                out[key] = val
        return out


# ---------------------------------------------------------------------------
# 流式消息
# ---------------------------------------------------------------------------

@dataclass
class StreamMessage:
    """服务端 → 客户端的流消息。

    【为什么统一成一个信封】
    各种消息（tick / observation / alert）的载荷结构完全不同，
    但**传输层的元信息**是共有的：`stream_id`、`seq`、`ts_ms`。
    统一成信封后，客户端只需要一个「拆信封」的入口，
    就能统一处理**丢包检测**（seq 连续性）和**时间戳**（到达延迟测量）。
    """

    type: str
    stream_id: str
    seq: int
    ts_ms: int
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type,
            "stream_id": self.stream_id,
            "seq": self.seq,
            "ts_ms": self.ts_ms,
            "data": self.data,
        }


# ---------------------------------------------------------------------------
# 序号生成
# ---------------------------------------------------------------------------

class SeqCounter:
    """流内递增序号 —— 线程安全。

    【为什么需要加锁】
    发布器可能被多个线程调用（观测线程、tick 线程、告警线程）。
    `itertools.count` 的 `next()` 虽然在 CPython 里是原子的，
    但**依赖实现细节**，不该当作契约来用。
    显式加锁，多花几十纳秒，换来「序号绝不重复」的保证。
    """

    def __init__(self, start: int = 1) -> None:
        self._lock = threading.Lock()
        self._counter = itertools.count(start)

    def next(self) -> int:
        with self._lock:
            return next(self._counter)

    @property
    def current(self) -> int:
        """当前已分配的最大序号。"""
        with self._lock:
            return next(self._counter) - 1


# ---------------------------------------------------------------------------
# 队列溢出异常
# ---------------------------------------------------------------------------

class QueueOverflowed(Exception):
    """订阅者队列溢出 —— 该客户端太慢，应当重新拉取状态。

    【为什么不静默丢最旧】
    静默丢会让客户端**以为**数据是连续的（seq 检查不出来），
    于是画面上少了一条航迹却没有任何提示 —— 属于「看起来正常但其实错」。
    显式抛异常 → 客户端知道要重新拉全量。
    """
