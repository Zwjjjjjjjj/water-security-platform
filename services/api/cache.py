"""bundle 缓存 —— 组装代价高，查询要快。

【为什么需要缓存】
`build_bundle()` 要读十几个 CSV、组装上万个样本点，
单次耗时在百毫秒级。前端回放时会频繁请求不同 `time_ms`，
不加缓存会打满 CPU。

【为什么不用 Redis】
阶段一单机单进程，内存 LRU 足够。
接口留好替换点 —— 后续要上多实例时，把 `BundleCache` 换成 Redis 实现即可。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from .adapters.bundle_builder import build_bundle
from .config import registry


class BundleCache:
    """按 (dataset, time_ms) 缓存组装好的 bundle。"""

    def __init__(self, maxsize: int = 32) -> None:
        self._data: "OrderedDict[Tuple[str, int], Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = maxsize
        self.hits = 0
        self.misses = 0

    def get(
        self,
        dataset: str,
        time_ms: int,
        builder: Callable[[str, int], Dict[str, Any]],
    ) -> Dict[str, Any]:
        key = (dataset, time_ms)
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self.hits += 1
                return self._data[key]
            self.misses += 1

        value = builder(dataset, time_ms)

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
                for key in [k for k in self._data if k[0] == dataset]:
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
    """组装 bundle（带缓存）。"""

    def _builder(ds: str, t: int) -> Dict[str, Any]:
        return build_bundle(registry.paths(ds), t)

    return cache.get(dataset, time_ms, _builder)
