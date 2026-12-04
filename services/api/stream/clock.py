"""流时钟 —— 服务端权威的回放进度。

【D1 决策的口径】
> 后端决定回放进度，前端保留 RAF 做画面插值。
> 现有离线回放继续用前端时钟。进入流式回放后，
> 后端会话负责播放进度，前端收到观测就更新状态。

所以本模块有两层语义：

1. **回放会话（stream session）** —— 后端持有一个 `time_ms`，
   按墙钟推进，到数据集末尾停下。
   这是**权威**进度。

2. **tick** —— 每秒广播一次当前 `time_ms`，
   前端用它**校准**自己的播放头（消除累积漂移），
   但**不**用它替换本地 RAF 推进。
   前端 RAF 负责 60fps 的画面插值，tick 只负责防止长时间运行后偏移。

【为什么需要会话概念】
首版是「一条固定回放会话」（D1 明确要求）：
- 会话 id 固定（如 `replay-mtdsp_0305`）
- 多个客户端连上来，看到的是**同一条流**（同一个 seq 序列）
- `seek` 暂不实现 —— 等会话隔离规则明确后再加

【为什么不用 wall-clock 直接推导】
可以，但那样「服务端在 t=0 时刻发布什么」就依赖启动时刻，
不好复现。用显式的会话状态 + 单调时钟推进，行为可预测、可重放。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class StreamSession:
    """一条回放会话 —— 服务端持有的权威播放进度。

    【字段说明】
    - `stream_id` —— 会话标识，同时用作 WS 消息的 `stream_id`
    - `dataset` —— 数据集名
    - `duration_ms` —— 数据集总时长
    - `time_ms` —— **当前权威回放时刻**
    - `playing` —— 是否推进中
    - `speed` —— 推进倍速（首版固定 1.0）
    - `started_at` —— 会话起点对应的 monotonic 时钟（用于推进计算）
    - `offset_ms` —— 会话起点对应的数据集内时刻（首版为 0）

    【为什么用 monotonic 而不是 time.time() 算推进】
    `time.time()` 会被 NTP 校时、用户改系统时间影响，
    可能算出**负的** dt 或突然跳一大截。
    `time.monotonic()` 只增不减，是测时的正确工具。
    """

    stream_id: str
    dataset: str
    duration_ms: int
    time_ms: int = 0
    playing: bool = True
    speed: float = 1.0
    started_at: float = field(default_factory=time.monotonic)
    offset_ms: int = 0

    def advance(self, now: Optional[float] = None) -> int:
        """按墙钟推进回放时刻，返回新的 `time_ms`。

        【为什么不在 tick 里累加 dt】
        累加 dt 的做法在 tick 间隔不均匀时（系统卡顿、GC）会累积误差。
        这里的做法是**从会话起点直接推算**：
        `time_ms = offset + (now - started_at) * speed`
        无论中间错过多少个 tick，结果都准确。
        """
        if not self.playing:
            return self.time_ms
        now = time.monotonic() if now is None else now
        elapsed_ms = (now - self.started_at) * 1000.0 * self.speed
        new_time = int(self.offset_ms + elapsed_ms)
        if new_time >= self.duration_ms:
            new_time = self.duration_ms
            self.playing = False
        self.time_ms = new_time
        return self.time_ms

    def is_finished(self) -> bool:
        return self.time_ms >= self.duration_ms

    def stats(self) -> Dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "dataset": self.dataset,
            "time_ms": self.time_ms,
            "duration_ms": self.duration_ms,
            "playing": self.playing,
            "speed": self.speed,
            "finished": self.is_finished(),
        }


class StreamClock:
    """会话管理器 —— 持有当前回放会话并推进它。

    【为什么首版只有一个会话】
    D1 明确：「首版先跑一条固定回放会话，seek 留到会话隔离明确后再接」。
    所以这里不是多会话池，就是一个当前会话 + 锁。
    等要支持多会话时，把内部换成 dict 即可，接口不变。
    """

    def __init__(self, stream_id: str = "replay-mtdsp_0305", dataset: str = "mtdsp_0305",
                 duration_ms: int = 0) -> None:
        self._lock = threading.Lock()
        self._session = StreamSession(
            stream_id=stream_id,
            dataset=dataset,
            duration_ms=duration_ms,
        )

    # -- 会话 ---------------------------------------------------------------

    @property
    def session(self) -> StreamSession:
        with self._lock:
            return self._session

    @property
    def stream_id(self) -> str:
        with self._lock:
            return self._session.stream_id

    def set_duration(self, duration_ms: int) -> None:
        """设置数据集时长（bundle 组装完成后才知道）。"""
        with self._lock:
            self._session.duration_ms = duration_ms

    def set_speed(self, speed: float) -> None:
        """设置推进倍速。

        【为什么必须与观测源同速】
        时钟报出的 `time_ms` 是前端**播放头校准**的依据。
        观测源按 `speedup` 推进，时钟若还按 1× 走，
        两者会越差越远 —— tick 报「12 秒」时，
        实际推来的观测可能已经是「120 秒」的数据。
        前端按 tick 校准就会把播放头拉到错误位置。
        """
        with self._lock:
            self._session.speed = float(speed)
            # 立即重设锚点，让新速度立刻生效
            # （否则要等下一次 reset 才生效）
            self._session.advance()
            self._session.offset_ms = self._session.time_ms
            self._session.started_at = time.monotonic()

    def advance(self) -> int:
        """推进到当前墙钟对应的时刻。"""
        with self._lock:
            return self._session.advance()

    def current_time_ms(self) -> int:
        """当前权威回放时刻（不推进）。"""
        with self._lock:
            return self._session.time_ms

    def reset(self, time_ms: int = 0) -> None:
        """重置会话到指定时刻 —— 重连恢复时用。"""
        with self._lock:
            self._session.time_ms = time_ms
            self._session.offset_ms = time_ms
            self._session.started_at = time.monotonic()
            self._session.playing = time_ms < self._session.duration_ms

    def pause(self) -> None:
        with self._lock:
            self._session.advance()
            self._session.playing = False

    def resume(self) -> None:
        with self._lock:
            self._session.started_at = time.monotonic()
            self._session.offset_ms = self._session.time_ms
            self._session.playing = True

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return self._session.stats()
