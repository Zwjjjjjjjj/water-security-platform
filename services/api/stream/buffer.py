"""观测环形缓冲 —— M5 的存储层。

【为什么用环形缓冲而不是 deque + 手动 pop】
手动 pop 要自己判断容量和淘汰顺序，边界情况（正好在容量边界时又来一条）
容易写错。`deque(maxlen=N)` 在超限时**自动丢最旧的**，
这正是流式场景要的语义 —— 内存有界，保留最新的。

【为什么要统计 dropped】
缓冲溢出意味着**有观测没被看到**。
如果不计数，运维看到「界面上的目标有点少」却查不出原因。
`dropped` 计数器是这个系统里最重要的一个健康指标。

【线程安全】
写入方是观测生产线程（可能多个），读取方是 WS 端点的后台线程。
用一把粗粒度锁保护整个结构 —— 临界区极短（append 是 O(1)），
不需要更复杂的无锁结构。
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any, Deque, Dict, Iterable, List, Optional

from .protocol import DEFAULT_BUFFER_SIZE, Observation


class ObservationBuffer:
    """有界观测缓冲。

    【容量怎么定】
    默认 2000 条。按水面回放的数据密度，一条目标每个采样点算一条观测，
    2000 条大约覆盖「几十个目标 × 几十秒」的窗口。
    足够 WS 慢客户端补数据，又不会吃掉太多内存
    （一条观测约 200 字节 → 2000 条约 400 KB）。
    """

    def __init__(self, maxlen: int = DEFAULT_BUFFER_SIZE) -> None:
        self._buf: Deque[Observation] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._maxlen = maxlen
        #: 因为缓冲满而被丢弃的观测总数
        self._dropped = 0
        #: 总写入数
        self._written = 0
        #: 按 source_id 统计的丢弃数 —— 定位是哪路传感器在刷屏
        self._dropped_by_source: Dict[str, int] = {}

    # -- 写入 ---------------------------------------------------------------

    def append(self, obs: Observation) -> bool:
        """写入一条观测。

        Returns:
            True = 写入成功；False = 缓冲已满，这条被丢弃（最旧的腾出了位置）。
        """
        with self._lock:
            was_full = len(self._buf) == self._maxlen
            self._buf.append(obs)
            self._written += 1
            if was_full:
                # deque 满了会自动丢最旧的一条 —— 那一条现在"丢失"了
                self._dropped += 1
                self._dropped_by_source[obs.source_id] = (
                    self._dropped_by_source.get(obs.source_id, 0) + 1
                )
            return not was_full

    def extend(self, observations: Iterable[Observation]) -> int:
        """批量写入，返回实际写入数。"""
        count = 0
        for obs in observations:
            self.append(obs)
            count += 1
        return count

    # -- 读取 ---------------------------------------------------------------

    def snapshot(self) -> List[Observation]:
        """取当前全部观测（按写入顺序）。

        【为什么返回副本而不是内部 deque】
        返回内部对象的话，调用方遍历期间另一线程可能 append，
        `deque` 迭代中改长度会抛 `RuntimeError`。
        拷贝一份（`list()`）虽然多一次拷贝，但换来了迭代稳定性。
        """
        with self._lock:
            return list(self._buf)

    def since(self, obs_id: Optional[str] = None, after_seq: int = -1) -> List[Observation]:
        """取某条观测之后的观测。

        【两个参数的关系】
        - `after_seq` 按写入序号切（高效，但要维护序号）
        - `obs_id` 按观测 id 切（语义清晰，用于「我要 obs_id 之后的数据」）

        首版两者都用不上（首版是全量拉取），但接口先留好 ——
        重连恢复时「补齐缺口」需要它们。
        """
        with self._lock:
            items = list(self._buf)
        if obs_id is None:
            return items
        idx = -1
        for i, o in enumerate(items):
            if o.obs_id == obs_id:
                idx = i
                break
        return items[idx + 1 :] if idx >= 0 else items

    def get(self, obs_id: str) -> Optional[Observation]:
        """按 id 取单条观测。"""
        with self._lock:
            for o in self._buf:
                if o.obs_id == obs_id:
                    return o
        return None

    def __len__(self) -> int:
        with self._lock:
            return len(self._buf)

    # -- 统计 ---------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        """健康统计 —— 供 `/api/health` 暴露。"""
        with self._lock:
            return {
                "size": len(self._buf),
                "maxlen": self._maxlen,
                "written": self._written,
                "dropped": self._dropped,
                "dropped_by_source": dict(self._dropped_by_source),
                "fill_ratio": round(len(self._buf) / self._maxlen, 3)
                if self._maxlen
                else 0.0,
            }

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
