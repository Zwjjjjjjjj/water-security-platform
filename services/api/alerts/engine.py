"""规则引擎 —— 从观测流判定告警。

【三种告警场景的口径】
本模块实现两类规则：

**1. speed_exceeded（速度超阈值）**
- 首次超阈 → 触发告警（生成 `alert_id`，未确认）
- 同一次超速期间 → 只更新 `last_seen_ms`，**不新增记录**，保留已有确认状态
- 恢复正常后再次超阈 → 需冷却期已结束，才开启**新一轮**：
  生成**新** `alert_id`，置为**未确认**
  （用原去重键 `rule_id + target_id` 维护「当前告警」）

**2. target_lost（目标丢失）**
- 新观测更新目标的「最后观测时刻」
- 由**服务端回放时钟**检查超时
- 暂停时**不计时**
- 跳转或循环时**重建本轮判定状态** ——
  避免把回放时间轴的跳变误判成「目标丢失」

【为什么引擎挂在「服务端观测发布路径」上】
告警必须由**服务端**判定，而不是前端。
理由：
1. 前端可能没连上 —— 告警会漏
2. 前端各自的判定时机不同 —— 同一时刻不同浏览器可能看到不同告警
3. 告警要落盘 —— 落盘是服务端职责

【与 WS 客户端解耦】
引擎在**观测生产线程**里同步判定，
不依赖任何 WebSocket 连接。
没人连着的时候告警照样产生、照样落盘 ——
前端连上来时用 `GET /api/alerts` 拉全量。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..stream.protocol import Observation
from .store import AlertRecord, AlertStore

logger = logging.getLogger("water-security.alerts.engine")

#: 告警 ID 前缀 —— 便于肉眼识别
ALERT_ID_PREFIX = "alert"


@dataclass
class AlertRule:
    """一条告警规则 —— 从配置加载。"""

    rule_id: str
    type: str
    label: str
    threshold_mps: float = 0.0
    cooldown_ms: int = 0
    min_consecutive_samples: int = 1
    severity: str = "warning"
    description: str = ""
    sources: List[str] = field(default_factory=list)
    domains: List[str] = field(default_factory=list)
    message: str = ""
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AlertRule":
        scope = data.get("scope") or {}
        return cls(
            rule_id=data["rule_id"],
            type=data["type"],
            label=data.get("label", data["rule_id"]),
            threshold_mps=float(data.get("threshold_mps", 0.0)),
            cooldown_ms=int(data.get("cooldown_ms", 0)),
            min_consecutive_samples=int(data.get("min_consecutive_samples", 1)),
            severity=data.get("severity", "warning"),
            description=data.get("description", ""),
            sources=list(scope.get("sources") or []),
            domains=list(scope.get("domains") or []),
            message=data.get("message", ""),
            enabled=bool(data.get("enabled", True)),
        )

    def applies_to(self, obs: Observation) -> bool:
        """这条规则是否适用于该观测。"""
        if self.sources and obs.source_id not in self.sources:
            return False
        return True


@dataclass
class _TargetState:
    """一个目标在某条规则下的运行时状态。

    【为什么要单独维护运行时状态】
    持久化的 `AlertRecord` 只记录「当前告警是什么」，
    但判定需要更多：
    - `consecutive_hits` —— 连续越阈次数（过滤单点抖动）
    - `active` —— 当前是否处于「越阈中」
    - `last_trigger_ms` —— **最近一次触发**时刻（冷却期从这里算）
    - `last_seen_ms` —— 最近一次见到这个目标（目标丢失判定用）
    """

    consecutive_hits: int = 0
    #: 当前是否处于越阈状态
    active: bool = False
    #: 最近一次**触发**（开启新一轮）的时刻 —— 冷却期起点
    last_trigger_ms: Optional[int] = None
    #: 最近一次见到该目标的时刻（数据集内毫秒）
    last_seen_ms: Optional[int] = None
    #: 最近一次观测速度
    last_speed_mps: Optional[float] = None


class AlertEngine:
    """告警规则引擎。

    【线程安全】
    观测线程调用 `observe()`，HTTP 线程可能调 `ack()`。
    引擎内部状态用锁保护；存储层自己也有锁。
    """

    def __init__(self, store: AlertStore, rules: List[AlertRule]) -> None:
        self._store = store
        self._rules = [r for r in rules if r.enabled]
        self._lock = threading.RLock()
        #: 去重键 → 运行时状态。键 = (rule_id, target_id)
        self._states: Dict[Tuple[str, str], _TargetState] = {}
        #: 去重键 → 当前告警 ID（键就是上面的 tuple）
        #:
        #: 【语义】表示「**正在进行**的那一轮」。
        #: 目标恢复正常时会被清掉 —— 那一轮已经结束了。
        self._current: Dict[Tuple[str, str], str] = {}
        #: 去重键 → **最新产生**的告警 ID
        #:
        #: 【与 `_current` 的区别】
        #: `_current` 会随恢复被清空；`_latest` 只增不减。
        #: 「告警是否过期」要用 `_latest` 判定 ——
        #: 目标已恢复但还没再次超速时，最新一轮仍是旧的那条，
        #: 用户此时确认它是合理的。
        self._latest: Dict[Tuple[str, str], str] = {}
        #: 统计
        self._evaluated = 0
        self._triggered = 0
        self._suppressed = 0
        #: 告警 ID 的进程内单调序号 —— 保证 ID 全局唯一
        #:
        #: 【为什么需要】
        #: 回放循环时数据集内时刻会重复，
        #: 用 `time_ms` 拼 ID 会导致不同轮次撞号。
        self._id_seq = 0
        # 接着已载入的告警继续排号 —— 避免重启后撞上旧 ID
        self._id_seq = self._max_existing_seq(store)
        # 从已载入的告警重建「最新一轮」索引
        #:
        # 【为什么必须重建】
        # `_latest` 决定「这条告警是否过期」。
        # 不重建的话，重启后：
        #   · 旧页面确认旧告警 → `_latest` 为空 → **通过**了过期校验
        #     → 把旧告警标成已确认（其实那一轮早就结束了）
        #   · 新一轮的 trigger_count 从 1 重来，看不出「又超速了第几轮」
        self._rebuild_latest(store)

    # -- 配置 ---------------------------------------------------------------

    def _rebuild_latest(self, store: AlertStore) -> None:
        """从已载入的告警重建「每个去重键的最新一条」索引。"""
        with self._lock:
            self._latest.clear()
            for rec in store.list_alerts():
                key = (rec.rule_id, rec.target_id)
                cur = self._latest.get(key)
                if cur is None:
                    self._latest[key] = rec.alert_id
                    continue
                cur_rec = store.get(cur)
                if cur_rec is None or rec.first_trigger_ms > cur_rec.first_trigger_ms:
                    self._latest[key] = rec.alert_id

    @staticmethod
    def _max_existing_seq(store: AlertStore) -> int:
        """从已载入的告警里找出最大序号。

        【为什么需要】
        告警 ID 形如 `alert-{rule}-{target}-{seq:04d}`。
        重启后如果从 0 开始排，会撞上磁盘上已有的 ID ——
        新告警会**覆盖**旧告警，确认状态就丢了。
        所以启动时要接着已有记录往后排。
        """
        best = 0
        for rec in store.list_alerts():
            tail = rec.alert_id.rsplit("-", 1)[-1]
            if tail.isdigit():
                best = max(best, int(tail))
        return best

    @staticmethod
    def load_rules(path: Path) -> List[AlertRule]:
        """从 JSON 配置加载规则。

        【为什么配置出错就抛异常而不是静默忽略】
        规则写错了却「静默不生效」= 界面上一条告警都没有，
        看起来像「功能没实现」。
        直接抛异常 → 服务启动失败 → 立刻能看到问题。
        """
        import json

        if not path.exists():
            raise FileNotFoundError(f"告警规则配置不存在：{path}")
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        rules = [AlertRule.from_dict(item) for item in payload.get("rules", [])]
        logger.info("已载入告警规则 %d 条：%s", len(rules), path)
        return rules

    @property
    def rules(self) -> List[AlertRule]:
        return list(self._rules)

    # -- 观测入口 -----------------------------------------------------------

    def observe(self, obs: Observation) -> List[AlertRecord]:
        """处理一条观测 —— 返回**本次新产生**的告警。

        Returns:
            新产生的告警列表（空列表表示本次没触发新告警）。
            调用方负责把这些告警推送给客户端。
        """
        if obs.target_id is None:
            return []

        produced: List[AlertRecord] = []
        with self._lock:
            for rule in self._rules:
                if rule.type != "speed_exceeded":
                    continue
                if not rule.applies_to(obs):
                    continue
                rec = self._eval_speed_rule(rule, obs)
                if rec is not None:
                    produced.append(rec)
        return produced

    def _eval_speed_rule(
        self, rule: AlertRule, obs: Observation
    ) -> Optional[AlertRecord]:
        """速度超阈值规则判定。

        【判定流程】
        ```
        越阈？
        ├─ 否 → 连续计数清零；标记为「已恢复」（active=False）
        │        但**不**结束告警 —— 告警要等用户确认
        └─ 是 → 连续计数 +1
                 达到 min_consecutive_samples？
                 ├─ 否 → 不触发
                 └─ 是 → 有当前告警？
                          ├─ 有 → 同一轮超速 → 只更新 last_seen_ms
                          └─ 无 → 新触发
                                 ├─ 冷却期未过 → 抑制（不触发）
                                 └─ 冷却期已过 → 开启新一轮（新 ID，未确认）
        ```
        """
        key = (rule.rule_id, obs.target_id)
        state = self._states.setdefault(key, _TargetState())
        state.last_seen_ms = obs.time_ms

        speed = obs.speed_mps
        self._evaluated += 1

        # -- 没速度 → 无法判定，只更新最后观测时刻 --
        if speed is None:
            state.consecutive_hits = 0
            return None

        state.last_speed_mps = speed
        exceeded = speed > rule.threshold_mps

        if not exceeded:
            # 恢复正常：连续计数清零，标记为已恢复
            state.consecutive_hits = 0
            if state.active:
                state.active = False
                # 【关闭「当前这一轮」】
                # 目标已恢复正常 → 当前这一轮告警**已经结束**。
                # 必须把 `_current` 清掉，否则下次再超阈时会被当成
                # 「同一轮持续超速」而永远不触发新一轮。
                #
                # 【但告警记录本身要保留】
                # 用户可能还没确认；确认状态也要保留。
                # 这里只清「去重键 → 当前告警 ID」的映射，
                # 存储里的记录原样留着。
                key = (rule.rule_id, obs.target_id)
                self._current.pop(key, None)
            return None

        state.consecutive_hits += 1
        if state.consecutive_hits < rule.min_consecutive_samples:
            return None

        # -- 已有当前告警 → 同一轮超速，只更新 last_seen_ms --
        current_id = self._current.get(key)
        if current_id is not None:
            rec = self._store.get(current_id)
            if rec is not None:
                rec.last_seen_ms = obs.time_ms
                rec.speed_mps = speed
                # 非关键写 —— last_seen_ms 是心跳信息，可以批量刷盘
                self._store.upsert(rec, critical=False)
                state.active = True
                return None

        # -- 没有当前告警 → 新触发 --

        # 冷却期从**最近一次触发**开始计算
        if state.last_trigger_ms is not None:
            elapsed = obs.time_ms - state.last_trigger_ms
            if elapsed < rule.cooldown_ms:
                self._suppressed += 1
                logger.debug(
                    "告警被冷却期抑制：rule=%s target=%s 已过 %d ms < 冷却 %d ms",
                    rule.rule_id,
                    obs.target_id,
                    elapsed,
                    rule.cooldown_ms,
                )
                return None

        # 开启新一轮：生成新 ID、置为未确认
        alert_id = self._make_alert_id(rule.rule_id, obs.target_id, obs.time_ms)

        # trigger_count 沿用上一轮 —— 用于观察重复触发次数
        #
        # 【怎么取上一轮的次数】
        # 用 `_latest` 找到该去重键上一条告警的次数。
        # 不做全表扫描 —— 告警多了之后那是 O(n)，
        # 而观测每秒几十条，会成为热点。
        prev_count = 0
        prev_id = self._latest.get(key)
        if prev_id is not None:
            prev_rec = self._store.get(prev_id)
            if prev_rec is not None:
                prev_count = prev_rec.trigger_count

        rec = AlertRecord(
            alert_id=alert_id,
            rule_id=rule.rule_id,
            target_id=obs.target_id,
            source_id=obs.source_id,
            first_trigger_ms=obs.time_ms,
            last_seen_ms=obs.time_ms,
            speed_mps=speed,
            threshold_mps=rule.threshold_mps,
            severity=rule.severity,
            label=rule.label,
            message=self._render_message(rule, obs, speed),
            acked=False,
            trigger_count=prev_count + 1,
        )
        # 首次触发是**关键写** —— 必须先落盘成功，再推送
        self._store.upsert(rec, critical=True)
        self._current[key] = alert_id
        self._latest[key] = alert_id
        state.active = True
        state.last_trigger_ms = obs.time_ms
        self._triggered += 1
        logger.info(
            "告警触发：id=%s rule=%s target=%s speed=%.2f > %.2f",
            alert_id,
            rule.rule_id,
            obs.target_id,
            speed,
            rule.threshold_mps,
        )
        return rec

    def _make_alert_id(self, rule_id: str, target_id: str, time_ms: int) -> str:
        """生成告警 ID —— **全局唯一**。

        【为什么不能只用数据集内时刻】
        早期实现是 `alert-{rule}-{target}-{time_ms}`。
        看着唯一，实际上**回放循环时会重复**：
        每一轮回放都从 t=0 开始，同一个超速目标在**同一时刻**再次越阈
        → 生成**完全相同的 ID**。

        实测症状：8 轮回放后，告警列表里只有 1 条记录，
        但它的 `trigger_count` 涨到了 8 ——
        新一轮的告警「覆盖」了上一轮，用户看不出「又超速了一次」，
        确认状态也串了。

        【现在怎么做】
        加一个**进程内单调递增**的序号：
        `alert-{rule}-{target}-{seq}`
        序号保证进程内唯一；跨重启靠「载入时已存在的 ID 集合」继续往后排，
        所以重启后也不会撞号。
        """
        with self._lock:
            self._id_seq += 1
            seq = self._id_seq
        return f"{ALERT_ID_PREFIX}-{rule_id}-{target_id}-{seq:04d}"

    def _render_message(
        self, rule: AlertRule, obs: Observation, speed: float
    ) -> str:
        """渲染告警文案。"""
        template = rule.message or "{label}：{target_id}"
        try:
            return template.format(
                target_id=obs.target_id,
                source_id=obs.source_id,
                speed_mps=f"{speed:.2f}",
                threshold_mps=f"{rule.threshold_mps:.2f}",
                label=rule.label,
            )
        except (KeyError, IndexError, ValueError):
            # 模板写错不该让告警消失 —— 回退到默认文案
            return f"{rule.label}：{obs.target_id} 速度 {speed:.2f} 米/秒"

    # -- 确认 ---------------------------------------------------------------

    def ack(self, alert_id: str, acked: bool = True) -> Optional[AlertRecord]:
        """确认/取消确认一条告警。

        【为什么确认接口按 alert_id 校验】
        「恢复正常后再次超速」会生成新 ID。
        如果用户开着旧页面，点确认时 alert_id 是**旧轮次**的，
        而存储里当前告警已经是新轮次了 ——
        确认旧 ID 会把新一轮的告警错误地标成已确认。
        按 ID 校验 + 只接受**最新轮次**的 ID → 旧页面点确认无效，
        界面提示「该告警已过期」。

        【为什么用 `_latest` 而不是 `_current` 判定过期】
        `_current` 表示「正在进行的那一轮」，目标恢复正常时会被清掉。
        而「过期」判定要的是「这个 ID 是不是**最新**的一轮」——
        目标已恢复但还没再次超速时，最新一轮仍然是旧的那条
        （用户此时确认它是合理的）。
        所以另设 `_latest`：记录每个去重键**最后一次产生**的告警 ID，
        它只增不减。
        """
        with self._lock:
            # 【先查过期，再写盘】
            # 顺序很重要：若先写盘再判定过期，就得写一次、撤一次 ——
            # 白白多一次落盘，还会让 `acked_at_ms` 留下脏值。
            # 先判定，确认不是过期告警才落盘。
            rec = self._store.get(alert_id)
            if rec is None:
                return None

            key = (rec.rule_id, rec.target_id)
            latest_id = self._latest.get(key)
            if latest_id is not None and latest_id != alert_id:
                logger.info(
                    "拒绝确认过期告警：id=%s 最新告警=%s", alert_id, latest_id
                )
                return None

            # 通过过期校验 —— 落盘
            return self._store.ack(alert_id, acked)

    # -- 回放状态重建 -------------------------------------------------------

    def reset_replay_state(self) -> None:
        """回放跳转/循环时调用 —— 重建本轮判定状态。

        【为什么必须重建】
        回放从 t=0 重新开始（或跳到别处），数据集时间**会往回走**。
        如果不清状态：
        - `last_trigger_ms` 还留着上一轮的时间（大的）
        - 新一轮的时间比它小 → `elapsed` 变成**负数** → 永远小于冷却期
        - 结果：**这一轮再也不会触发告警**

        同理「目标丢失」判定：如果不清最后观测时刻，
        回放时间轴的跳变会被当成「目标很久没出现」→ 误报丢失。

        【为什么 `_current` 要清、`_latest` 要留】
        - `_current` 清空 → 新一轮从头判定，不会继承上一轮的「进行中」状态
        - `_latest` 保留 → 「这条告警是否过期」的判定在跨轮次后依然正确
          （旧页面上那个 ID 依然能被识别为过期）
        """
        with self._lock:
            self._states.clear()
            self._current.clear()
            logger.info(
                "回放状态已重建（最新告警 %d 条保留）", len(self._latest)
            )

    # -- 目标丢失（后续接入） -----------------------------------------------

    def update_last_seen(self, obs: Observation) -> None:
        """更新目标的最后观测时刻 —— 供 target_lost 规则使用。"""
        if obs.target_id is None:
            return
        with self._lock:
            for rule in self._rules:
                if rule.type != "target_lost":
                    continue
                key = (rule.rule_id, obs.target_id)
                state = self._states.setdefault(key, _TargetState())
                state.last_seen_ms = obs.time_ms

    def check_lost(self, current_time_ms: int) -> List[AlertRecord]:
        """检查是否有目标超时未出现 —— 供 target_lost 规则使用。

        【首批不启用】
        目标丢失的阈值语义（多长算丢失）与「回放时钟」
        的关系需要更多确认，先留接口。
        """
        return []

    # -- 统计 ---------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "rules": len(self._rules),
                "evaluated": self._evaluated,
                "triggered": self._triggered,
                "suppressed": self._suppressed,
                "tracked_targets": len(self._states),
                "current_alerts": len(self._current),
            }
