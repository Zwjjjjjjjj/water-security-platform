"""回放观测源 —— 把 mtdsp_0305 回放数据切成逐条观测。

【D2 决策的口径】
> 从现有 mtdsp_0305 回放数据切片。
> 首轮先用水面数据验收推送和渲染，页面标明「实时回放」。
> 真实设备接入和水下 ENU 标定可以并行推进。

所以这一轮**不接任何真实设备**。
观测源就是已缓存的 bundle —— 把 bundle 里的样本按时间顺序「喂」进缓冲，
每喂一条就发布一条。这样**数据真实、链路真实**，联调才有意义。

【为什么观测从 bundle 的 tracks 里来，而不是重新读 CSV】
bundle 已经组装好了（`build_cached`），里面有：
- `tracks[]` —— 每个目标带 `source_tracks[]`，每个 source_track 带 `samples[]`
- 样本已带 `time_ms` / `east_m` / `north_m` / `speed_mps` / `course_deg`

这就是**增量观测**的天然来源。重新读 CSV 只会重复劳动。

【观测的时间顺序】
把所有样本按 `time_ms` 排序后依次发布 —— 这样前端看到的顺序
与回放时间轴一致，符合直觉。

【为什么不是「按 wall-clock 同步回放」】
D2 说首轮「先用水面数据验收推送和渲染」。
如果按 1:1 实时回放（数据集 5 分钟要等 5 分钟），验收会非常慢。
所以首版用一个**可配置的加速比**：把数据集的 N 分钟压缩成更短的墙钟时间。
这个加速比会写进 `hello` 消息，前端能显示「实时回放 ×N」。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .protocol import Observation


@dataclass
class ReplaySource:
    """回放观测源 —— 把一份 bundle 变成可按序发布的观测流。

    【加速比的语义】
    `speedup = 1.0` 表示 1 秒墙钟 = 1 秒数据集时间。
    `speedup = 10.0` 表示数据集跑得比真实快 10 倍。

    【为什么要有 `max_observations_per_tick`】
    加速比高时，每秒要发的观测可能上千条。
    若一次性全部塞进队列，订阅者队列（256）立刻溢出。
    分批发送 + 批间 sleep 给客户端喘息时间。
    """

    dataset: str
    observations: List[Observation]
    duration_ms: int = 0
    speedup: float = 10.0
    _cursor: int = 0
    _lock: threading.Lock = threading.Lock()

    @classmethod
    def from_bundle(cls, dataset: str, bundle: Dict[str, Any], speedup: float = 10.0) -> "ReplaySource":
        """从 bundle 构造回放源。"""
        obs = _extract_observations(dataset, bundle)
        duration = int((bundle.get("scene") or {}).get("duration_ms") or 0)
        return cls(dataset=dataset, observations=obs, duration_ms=duration, speedup=speedup)

    # -- 推进 ---------------------------------------------------------------

    def due(self, up_to_time_ms: int) -> List[Observation]:
        """取出「截止到 `up_to_time_ms` 应该发布」的观测。

        【为什么按时间取而不是按条数取】
        按条数取的话，加速比一变，观测和数据集时间就对不上了。
        按时间取才是「回放语义」—— 播放头到哪，数据就跟到哪。
        """
        with self._lock:
            out: List[Observation] = []
            while self._cursor < len(self.observations):
                obs = self.observations[self._cursor]
                if obs.time_ms > up_to_time_ms:
                    break
                out.append(obs)
                self._cursor += 1
            return out

    def peek_cursor_time(self) -> Optional[int]:
        """当前游标指向的观测时间 —— 用于判断是否还有数据。"""
        with self._lock:
            if self._cursor >= len(self.observations):
                return None
            return self.observations[self._cursor].time_ms

    def reset(self) -> None:
        with self._lock:
            self._cursor = 0

    @property
    def cursor(self) -> int:
        with self._lock:
            return self._cursor

    @property
    def total(self) -> int:
        return len(self.observations)

    def stats(self) -> Dict[str, Any]:
        return {
            "dataset": self.dataset,
            "total_count": len(self.observations),
            "cursor": self._cursor,
            "remaining": len(self.observations) - self._cursor,
            "duration_ms": self.duration_ms,
            "speedup": self.speedup,
        }


# ---------------------------------------------------------------------------
# 观测抽取
# ---------------------------------------------------------------------------

def _extract_observations(dataset: str, bundle: Dict[str, Any]) -> List[Observation]:
    """从 bundle 的 tracks 里抽出逐条观测，按时间排序。

    【bundle 的 tracks 结构 —— 这是实测确认的】
    `bundle["tracks"]` 是**扁平**的：每一项代表「一个目标 × 一路传感器」，
    而不是「一个目标（含多路）」：
    ```
    {
      "global_track_id": "T001",
      "source_id":       "R01",
      "local_track_id":  "radar:413203610",
      "samples":        [ {time_ms, east_m, north_m, speed_mps, ...}, ... ]
    }
    ```
    同一个 `global_track_id` 会在数组里出现多次（每路传感器一项）。

    【为什么不能假设嵌套结构】
    早期实现按 `track["source_tracks"][]` 抽取，结果**一条观测都取不到**
    （实测 `观测=0 条`）—— 因为契约里的 `Track` 与 bundle 产物的形态不同。
    所以这里做成**两种结构都支持**，哪套有数据用哪套。

    【为什么要按 (time_ms, source_id) 排序而不是只按 time_ms】
    同一时刻有多路传感器的观测。
    排序不稳定的话，同一时刻的观测顺序会在不同次运行间变化，
    **破坏「正常客户端验证顺序一致」这条验收**。
    加 source_id 做次级键，让顺序完全确定。
    """
    rows: List[Tuple[int, str, Observation]] = []

    # --- 目标 → 关联域 的映射 ---
    #
    # 【为什么需要】
    # 目标丢失的阈值要**按域**分级 ——
    # 水面观测间隔中位 2 s，水下 0.06 s。
    # 观测里没有域，就取不对阈值。
    target_domains: Dict[str, str] = {}
    for t in bundle.get("targets") or []:
        gid = t.get("global_track_id")
        if gid:
            target_domains[gid] = t.get("domain") or "surface"

    for track in bundle.get("tracks") or []:
        target_id = track.get("global_track_id")
        source_id = track.get("source_id") or "?"
        source_track_id = track.get("local_track_id") or track.get("track_id")
        domain = target_domains.get(target_id or "", "surface")

        # 结构 A（实测的扁平形态）：一项 = 一个目标 × 一路传感器
        if track.get("samples"):
            _collect_samples(rows, dataset, target_id, source_id, source_track_id,
                             track.get("samples") or [], domain)
            continue

        # 结构 B（嵌套形态）：一项 = 一个目标，内含多路 source_tracks
        for st in track.get("source_tracks") or []:
            st_source = st.get("source_id") or source_id
            st_local = st.get("track_id") or st.get("source_track_id") or source_track_id
            _collect_samples(rows, dataset, target_id, st_source, st_local,
                             st.get("samples") or [], domain)

    rows.sort(key=lambda r: (r[0], r[1]))
    return [r[2] for r in rows]


def _collect_samples(
    rows: List[Tuple[int, str, Observation]],
    dataset: str,
    target_id: Optional[str],
    source_id: str,
    source_track_id: Optional[str],
    samples: List[Dict[str, Any]],
    domain: str = "surface",
) -> None:
    """把一组样本转成观测，追加到 rows。"""
    for s in samples:
        t = s.get("time_ms")
        if t is None:
            continue
        obs = Observation(
            obs_id=f"{source_id}:{target_id}:{t}",
            dataset=dataset,
            time_ms=int(t),
            source_id=source_id,
            target_id=target_id,
            east_m=_num(s.get("east_m")),
            north_m=_num(s.get("north_m")),
            lat=_num(s.get("lat")),
            lon=_num(s.get("lon")),
            depth_m=_num(s.get("depth_m")),
            speed_mps=_num(s.get("speed_mps")),
            course_deg=_num(s.get("course_deg")),
            source_track_id=source_track_id,
            domain=domain,
        )
        rows.append((int(t), source_id, obs))


def _num(v: Any) -> Optional[float]:
    """安全转 float —— None / 非数值 / NaN 都返回 None。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f
