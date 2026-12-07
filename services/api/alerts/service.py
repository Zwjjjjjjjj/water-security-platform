"""告警服务 —— 装配存储、引擎与规则配置。

【为什么需要一个 service 层】
存储和引擎各自独立，但它们共享「当前数据集」这个概念：
- 存储路径依赖数据集（`artifacts/{dataset}/alerts.json`）
- 规则配置可能限定数据集

把这层装配收敛到一处，避免各处散落「怎么拿到 store / engine」的逻辑。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import registry
from .engine import (
    AckResult,
    AlertAckError,
    AlertEngine,
    AlertNotFound,
    AlertRule,
    AlertStale,
)
from .store import AlertRecord, AlertStore

logger = logging.getLogger("water-security.alerts.service")

#: 仓库根目录（services/api/alerts/service.py → 上溯三级）
ROOT = Path(__file__).resolve().parents[3]


class AlertService:
    """告警服务 —— 单例。

    【生命周期】
    启动时（`ensure_ready`）按当前数据集建存储 + 载规则。
    数据集切换时重建。

    【为什么延迟初始化】
    服务启动时可能还没确定用哪个数据集
    （前端会带 `dataset` 参数连过来）。
    延迟到第一次用到时再建。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._store: Optional[AlertStore] = None
        self._engine: Optional[AlertEngine] = None
        self._dataset: Optional[str] = None
        self._rules_path = ROOT / "config" / "alert_rules.json"
        #: 告警文件路径覆盖（测试隔离用）
        #:
        #: 【为什么需要】
        #: 验收脚本要跑一个**独立的后端实例**。
        #: 若它和开发中的服务共用同一个 `alerts.json`，
        #: 两边会互相写 —— 实测出现过「验收实例读到了开发实例写的 26 条历史告警」，
        #: 断言全乱。
        #:
        #: 用环境变量 `WATER_ALERTS_PATH` 指向一个临时文件即可隔离。
        self._path_override = os.environ.get("WATER_ALERTS_PATH") or None

    # -- 生命周期 -----------------------------------------------------------

    def ensure_ready(self, dataset: Optional[str] = None) -> "AlertService":
        """确保服务已就绪 —— 数据集变了就重建。"""
        name = dataset or registry.default()
        if not name:
            raise RuntimeError("没有可用数据集，告警服务无法初始化")

        with self._lock:
            if self._store is not None and self._dataset == name:
                return self

            paths = registry.paths(name)
            if self._path_override:
                store = AlertStore(Path(self._path_override))
            else:
                store = AlertStore(paths.artifacts / "alerts.json")

            try:
                rules = AlertEngine.load_rules(self._rules_path)
            except Exception as exc:
                # 规则加载失败不该让整个服务起不来 ——
                # 但必须**显式告警**，否则「一条告警都没有」会被误读成「没超速」
                logger.error("告警规则加载失败（告警功能将不可用）：%s", exc)
                rules = []

            self._store = store
            self._engine = AlertEngine(store, rules)
            self._dataset = name
            logger.info(
                "告警服务就绪：dataset=%s 规则=%d 条 存储=%s",
                name,
                len(rules),
                store.path,
            )
            return self

    # -- 访问 ---------------------------------------------------------------

    @property
    def store(self) -> AlertStore:
        self.ensure_ready()
        assert self._store is not None
        return self._store

    @property
    def engine(self) -> AlertEngine:
        self.ensure_ready()
        assert self._engine is not None
        return self._engine

    @property
    def dataset(self) -> Optional[str]:
        return self._dataset

    # -- 操作 ---------------------------------------------------------------

    def list_alerts(self) -> List[AlertRecord]:
        return self.store.list_alerts()

    def ack(self, alert_id: str, acked: bool = True) -> Optional[AlertRecord]:
        """确认告警 —— 失败时返回 None。"""
        try:
            return self.engine.ack_detailed(alert_id, acked).record
        except AlertAckError:
            return None

    def ack_detailed(self, alert_id: str, acked: bool = True) -> AckResult:
        """确认告警 —— 失败时抛出具体异常（区分「不存在」与「已过期」）。"""
        return self.engine.ack_detailed(alert_id, acked)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            if self._store is None:
                return {"ready": False}
            return {
                "ready": True,
                "dataset": self._dataset,
                "store": self._store.stats(),
                "engine": self._engine.stats() if self._engine else {},
            }

    def flush(self) -> bool:
        """把待写数据落盘 —— 停机时调用。"""
        with self._lock:
            if self._store is None:
                return False
            return self._store.flush()


#: 全局单例
alert_service = AlertService()
