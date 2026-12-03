"""bundle 缓存 —— 组装代价高，查询要快。

【为什么需要缓存】
`build_bundle()` 要读十几个 CSV、组装上万个样本点，
单次耗时在百毫秒级（实测冷启动约 1.5 s）。
前端回放时会频繁请求不同 `time_ms`，
不加缓存会打满 CPU。

【为什么不用 Redis】
阶段一单机单进程，内存 LRU 足够。
接口留好替换点 —— 后续要上多实例时，把 `BundleCache` 换成 Redis 实现即可。

【缓存键为什么只有 dataset，没有 time_ms】
这是实测发现的一个**严重浪费**：

    t=0        → bundle 6,355,695 字节
    t=45000    → bundle 6,355,699 字节
    t=302000   → bundle 6,355,700 字节

逐字段对比（`json.dumps(sort_keys=True)`），
`scene` / `devices` / `targets` / `tracks` / `fused` /
`association` / `events` / `sonar_frames` / `timeline`
**十个字段全部逐字节相同**。

原因很直接：**关联是离线批处理结论，不随回放时刻变**；
航迹、目标、事件也全是**整段数据集**的内容，不按时刻裁剪。
整个 bundle 里唯一依赖 `t` 的字段是 `meta.time_ms`
（一个整数，仅用于标记「这份数据对应哪个回放时刻」）。

于是按 `(dataset, time_ms)` 建缓存键的后果是：
前端每换一个时刻就**miss 一次**，重新组装 6.35 MB，
实测冷路径 1.5 s —— 而拿到的内容与上一份**完全一样**。

所以缓存键改成**只有 dataset**，
`meta.time_ms` 在每次响应时单独覆盖（见 `build_cached`）。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from .adapters.bundle_builder import build_bundle
from .config import registry


class BundleCache:
    """按 dataset 缓存组装好的 bundle。"""

    def __init__(self, maxsize: int = 8) -> None:
        self._data: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = maxsize
        self.hits = 0
        self.misses = 0

    def get(
        self,
        dataset: str,
        builder: Callable[[str], Dict[str, Any]],
    ) -> Dict[str, Any]:
        key = dataset
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self.hits += 1
                return self._data[key]
            self.misses += 1

        value = builder(dataset)

        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

        return value

    def invalidate(self, dataset: Optional[str] = None) -> None:
        """清缓存（数据集重算后调用）。"""
        with self._lock:
            if dataset is None:
                self._data.clear()
            else:
                for key in [k for k in self._data if k == dataset]:
                    del self._data[key]

    def stats(self) -> Dict[str, Any]:
        total = self.hits + self.misses
        return {
            "entries": len(self._data),
            "maxsize": self._maxsize,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 3) if total else 0.0,
        }


#: 全局单例
cache = BundleCache()


def build_cached(dataset: str, time_ms: int) -> Dict[str, Any]:
    """组装 bundle（带缓存）。

    【为什么要覆盖 `meta.time_ms`】
    bundle 的**内容**与回放时刻无关（见模块文档），
    唯一随时刻变的是 `meta.time_ms` —— 它告诉前端
    「这份数据对应数据集内第几毫秒」。

    所以缓存里存的是 `time_ms=0` 的版本，
    每次响应时再把 `meta.time_ms` 覆盖成请求值。
    这样既拿到了缓存（毫秒级），
    又保留了「响应自带时刻标记」的语义。

    【为什么要浅拷贝 meta】
    直接改缓存里的 dict 会污染缓存对象
    （下一次请求读到的 `meta.time_ms` 是上次的值）。
    所以先 `dict()` 复制一层再改。
    """

    def _builder(ds: str) -> Dict[str, Any]:
        return build_bundle(registry.paths(ds), 0)

    bundle = cache.get(dataset, _builder)
    meta = dict(bundle.get("meta") or {})
    meta["time_ms"] = time_ms
    out = dict(bundle)
    out["meta"] = meta
    return out
