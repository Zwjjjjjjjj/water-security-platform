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


# ---------------------------------------------------------------------------
# 确认异常
# ---------------------------------------------------------------------------

class AlertAckError(Exception):
    """确认告警失败的基类。"""


class AlertNotFound(AlertAckError):
    """告警 ID 不存在。"""

    def __init__(self, alert_id: str) -> None:
        super().__init__(f"告警不存在：{alert_id}")
        self.alert_id = alert_id


class AlertStale(AlertAckError):
    """告警存在，但已不是最新一轮 —— 确认它会误标新一轮。"""

    def __init__(self, alert_id: str, latest_id: Optional[str] = None) -> None:
        super().__init__(f"告警已过期：{alert_id}（当前最新：{latest_id}）")
        self.alert_id = alert_id
        self.latest_id = latest_id


@dataclass
class AckResult:
    """确认结果 —— 成功时携带更新后的记录。"""

    record: AlertRecord
    #: 若失败，这里是「当前最新的告警 ID」—— 供前端提示
    stale_id: Optional[str] = None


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

    # -- target_lost 专用 ---------------------------------------------------
    #: 丢失判定阈值（毫秒）—— 通用兜底值
    lost_timeout_ms: int = 30_000
    #: 按感知源分别配置的阈值（毫秒）
    lost_timeout_by_source: Dict[str, int] = field(default_factory=dict)
    #: 按关联域分别配置的阈值（毫秒）
    lost_timeout_by_domain: Dict[str, int] = field(default_factory=dict)
    #: 正常离场判定：注册表里 `active_until_ms` 小于等于本值的目标
    #: 视为「正常结束」，不触发丢失告警。
    #:
    #: 【为什么要这个】
    #: T005 只活到 77 s —— 之后回放里再也看不到它。
    #: 那不是「丢了」，那是「走了」。
    #: 区别在于：注册表**声明**了它的结束时刻，
    #: 而「丢失」指的是**声明之外**的意外中断。
    #: 所以判定是：目标观测到的最后时刻 >= 注册表声明的结束时刻
    #: → 正常离场；否则 → 意外丢失。
    respect_registered_end: bool = True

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
            lost_timeout_ms=int(data.get("lost_timeout_ms", 30_000)),
            lost_timeout_by_source={
                k: int(v) for k, v in (data.get("lost_timeout_by_source") or {}).items()
            },
            lost_timeout_by_domain={
                k: int(v) for k, v in (data.get("lost_timeout_by_domain") or {}).items()
            },
            respect_registered_end=bool(data.get("respect_registered_end", True)),
        )

    def applies_to(self, obs: Observation) -> bool:
        """这条规则是否适用于该观测。"""
        if self.sources and obs.source_id not in self.sources:
            return False
        return True

    def timeout_for(self, source_id: str, domain: str) -> int:
        """取该观测适用的丢失阈值（毫秒）。

        【优先级：源 > 域 > 通用】
        源是最精确的口径 —— 同一个域里，雷达和 AIS 的
        更新频率可能差一个数量级（AIS 中位 17 s vs 雷达中位 3 s）。
        所以先按源找，找不到再按域，最后用通用值。

        【为什么要分级】
        实测数据（mtdsp_0305）：
            R01 雷达    间隔 P99 = 27 s  → 阈值 45 s
            A01 AIS     间隔 P99 = 112 s → 阈值 150 s
            E01 光电    间隔 P99 = 7 s   → 阈值 15 s
            S01/S02/S03 间隔 P99 = 0.45 s → 阈值 3 s
        统一阈值无论怎么定都不行：
            30 s → 雷达正常空洞（27 s）逼近阈值，水下（0.2 s）永不触发
            150 s → 水下要等 150 秒才可能触发，实际上等于关掉
        """
        if source_id:
            v = self.lost_timeout_by_source.get(source_id)
            if v is not None:
                return v
        if domain:
            v = self.lost_timeout_by_domain.get(domain)
            if v is not None:
                return v
        return self.lost_timeout_ms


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
    # -- target_lost 专用 ---------------------------------------------------
    #: 该目标**适用**的丢失阈值（毫秒）
    #:
    #: 【为什么要按目标存，而不是每次现算】
    #: 阈值取决于「这个目标最后一次是被哪个源看到的」——
    #: T002 最后一次被 AIS 看到（AIS 间隔本来就大，阈值 150 s），
    #: 中途被雷达看到一次就换成 45 s 的话，
    #: 「丢失」的判定标准会在目标存活期间**反复横跳**。
    #: 记下来，取「最后一次观测所属源」的阈值，才稳定。
    lost_timeout_ms: Optional[int] = None
    #: 最后一次有效观测所属的感知源
    last_source_id: str = ""
    #: 该目标的关联域（surface / underwater）
    domain: str = ""
    #: 该目标的注册表声明结束时刻（数据集内毫秒）
    #:
    #: 【为什么存这个】
    #: 用来区分「正常离场」与「意外丢失」：
    #: 观测到的最后时刻 >= 注册表声明的结束时刻 → 正常离场，不告警。
    registered_end_ms: Optional[int] = None
    #: 本轮是否已经为该目标触发过丢失告警
    lost_fired: bool = False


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
        # 【把同键的旧轮次告警标记为「已被取代」】
        # 回放每轮都会为同一目标产生一条新告警，
        # 不处理的话待办列表会被历史淹没（实测 1420 条里绝大多数是僵尸）。
        # 详见 `AlertStore.supersede_others` 的说明。
        #
        # 【顺序：先取代，再落盘】
        # 若先落盘（critical=True 会立刻写文件）再标记，
        # 标记只进内存、还没落盘 —— 此时进程崩溃，
        # 磁盘上就是「旧告警未被取代 + 新告警已存在」的不一致状态。
        # 先标记再落盘，两者一起进同一次原子写。
        self._store.supersede_others(rule.rule_id, obs.target_id, alert_id)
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

        【返回值语义】
        - `AlertRecord` —— 确认成功
        - `None` —— 失败（告警不存在，或告警已过期）

        【为什么不区分「不存在」和「已过期」】
        这两种情况对**调用方**的处置是一样的：都不能确认。
        但 HTTP 层需要区分（404 vs 409），
        所以这里另外提供 `ack_detailed()`，用异常类型表达原因。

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
        try:
            return self.ack_detailed(alert_id, acked).record
        except AlertAckError:
            return None

    def ack_detailed(self, alert_id: str, acked: bool = True) -> "AckResult":
        """确认告警 —— 带明确的失败原因。

        【为什么要单独的「详细」版本】
        HTTP 层要把「告警不存在」和「告警已过期」区分开：
        - 不存在 → 404（客户端传错了 ID）
        - 已过期 → 409（ID 存在，但已不是最新一轮）

        两者都返回 404 的话，前端无法给出正确提示 ——
        用户看到「告警不存在」，但实际上这条告警就在列表里，
        只是他已经过期了。
        """
        with self._lock:
            # 【先查过期，再写盘】
            # 顺序很重要：若先写盘再判定过期，就得写一次、撤一次 ——
            # 白白多一次落盘，还会让 `acked_at_ms` 留下脏值。
            # 先判定，确认不是过期告警才落盘。
            rec = self._store.get(alert_id)
            if rec is None:
                raise AlertNotFound(alert_id)

            key = (rec.rule_id, rec.target_id)
            latest_id = self._latest.get(key)
            if latest_id is not None and latest_id != alert_id:
                logger.info(
                    "拒绝确认过期告警：id=%s 最新告警=%s", alert_id, latest_id
                )
                raise AlertStale(alert_id, latest_id)

            # 通过过期校验 —— 落盘
            updated = self._store.ack(alert_id, acked)
            if updated is None:  # pragma: no cover
                raise AlertNotFound(alert_id)
            return AckResult(record=updated, stale_id=None)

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

    # -- 目标丢失 -----------------------------------------------------------

    def observe_lost(self, obs: Observation) -> None:
        """记录一次有效观测 —— 供 target_lost 规则更新「最后观测时刻」。

        【为什么不用 obs.time_ms 单独算】
        「最后有效观测时刻」是**本轮回放**里的最后一个观测时刻。
        回放跳转/循环时它必须跟着重置，
        否则上一轮的时间戳会留在状态里 ——
        新的回放时刻比它小 → 差值为负 → 永远判定为「没丢失」，
        或者更糟：算出一个巨大的正差值 → **立刻误报丢失**。
        """
        if obs.target_id is None:
            return
        with self._lock:
            for rule in self._rules:
                if rule.type != "target_lost":
                    continue
                if not rule.applies_to(obs):
                    continue
                key = (rule.rule_id, obs.target_id)
                state = self._states.setdefault(key, _TargetState())
                # 只前进，不后退 ——
                # 回放循环时旧观测可能乱序到达，
                # 用 max 保证「最后观测时刻」单调不减。
                if state.last_seen_ms is None or obs.time_ms > state.last_seen_ms:
                    state.last_seen_ms = obs.time_ms
                    state.last_source_id = obs.source_id or ""
                    state.lost_timeout_ms = rule.timeout_for(
                        obs.source_id or "", obs.domain or ""
                    )
                    state.domain = obs.domain or ""
                    # 【重新见到目标 → 丢失状态清零】
                    # 目标回来了，之前那轮「丢失」就结束了。
                    # 不清的话，同一目标在本轮内第二次丢失时
                    # 会被当成「同一轮持续丢失」，永远不重新告警。
                    state.lost_fired = False

    def check_lost(
        self,
        current_time_ms: int,
        registry_ends: Optional[Dict[str, int]] = None,
    ) -> List[AlertRecord]:
        """检查是否有目标超时未出现 —— 目标丢失判定。

        【判定式】
            当前回放时刻 - 最后有效观测时刻 >= 阈值

        【为什么用「服务端权威回放时钟」】
        1. 前端各自的播放头不同（RAF 推进 + tick 校准），
           不同浏览器看到的「当前时刻」有差异；
        2. 前端可能没连上 —— 那就没人判定了；
        3. 告警要落盘 —— 落盘是服务端职责。
        所以判定必须在服务端、用服务端的回放时钟。

        【暂停期间不计时】
        暂停时回放时刻**不推进**（`StreamSession.advance` 在
        `playing=False` 时直接返回当前值），
        所以 `current_time_ms` 不变 → 差值不变 → 不会误报。
        这不是靠额外判断实现的，而是**时钟语义自带**。

        【倍速按数据时间累计】
        回放时刻本身就是**数据集内时刻**，
        10 倍速播放时它推进得更快 ——
        「距上次观测 30 秒数据集时间」这个语义在倍速下依然成立。
        阈值比较的是**数据集时间**，与墙钟无关。

        【只对本轮已观测过的目标计时】
        只有 `last_seen_ms is not None` 的目标才参与判定。
        没观测过的目标没有基线 —— 若给它计时，
        会把「从未出现」误判成「丢失了 30 秒」。

        【触发时刻用「精确到点」而不是「检查到点」】
        这是本方法最容易被忽略、但直接影响告警可信度的细节。

        判定发生在 `current_time_ms` 时刻，而目标**实际**丢���的时刻是
        `last_seen_ms + timeout_ms`。两者可能差很远：

            判定点   12.0s   ← 检查恰好在这一刻发生
            实际丢失  3.0s   ← 末次观测 0s + 阈值 3s
            差       9.0s   ← 告警晚了 9 秒才被发现

        若直接用 `current_time_ms` 当触发时刻：
        - 告警列表显示「12 秒未观测」，而阈值是 3 秒 —— 用户会以为阈值配错了
        - 「首次触发时刻」失真，历史统计没法用
        - 丢失 3 秒和丢失 12 秒在列表里看起来一样

        所以这里用 `last_seen_ms + timeout_ms` 作为**触发时刻**，
        `current_time_ms` 只用来判断「是否已经超过阈值」。
        这样：
        - 触发时刻永远精确（= 阈值满足的那一刻）
        - 文案里的「已 N 秒未被观测」反映真实丢失时长
        - 检测延迟只影响**何时**用户看到，不影响**告的是什么**

        Args:
            current_time_ms: 服务端权威回放时刻（数据集内毫秒）
            registry_ends: target_id → 注册表声明的结束时刻
                （用于区分「正常离场」与「意外丢失」）

        Returns:
            本次新产生的告警列表。
        """
        produced: List[AlertRecord] = []
        registry_ends = registry_ends or {}

        with self._lock:
            for rule in self._rules:
                if rule.type != "target_lost":
                    continue

                for (rule_id, target_id), state in list(self._states.items()):
                    if rule_id != rule.rule_id:
                        continue
                    if state.last_seen_ms is None:
                        # 【没观测过 → 不计时】
                        continue
                    if state.lost_fired:
                        # 本轮已经报过 —— 同一轮不重复报
                        continue

                    timeout_ms = state.lost_timeout_ms
                    if timeout_ms is None:
                        timeout_ms = rule.timeout_for(
                            state.last_source_id, state.domain
                        )

                    elapsed = current_time_ms - state.last_seen_ms
                    if elapsed < timeout_ms:
                        continue

                    # --- 正常离场 vs 意外丢失 ---
                    #
                    # 【为什么要区分】
                    # T005 只活到 77 s —— 注册表明确声明了它的结束时刻。
                    # 之后回放里看不到它，那是**正常结束**，不是「丢了」。
                    # 如果不区分，规则会在每次回放到 77 s 之后报一条
                    # 「目标丢失 T005」—— 而它本来就该走了。
                    #
                    # 判据：目标**观测到的最后时刻** >= 注册表声明的结束时刻
                    # → 说明它活到了声明的尽头 → 正常离场。
                    declared_end = registry_ends.get(target_id)
                    if (
                        rule.respect_registered_end
                        and declared_end is not None
                        and state.last_seen_ms >= declared_end
                    ):
                        state.lost_fired = True
                        logger.debug(
                            "目标正常离场，不触发丢失告警：rule=%s target=%s "
                            "最后观测=%d 声明结束=%d",
                            rule_id,
                            target_id,
                            state.last_seen_ms,
                            declared_end,
                        )
                        continue

                    rec = self._make_lost_record(
                        rule, target_id, state, current_time_ms, elapsed, timeout_ms
                    )
                    produced.append(rec)
                    state.lost_fired = True

        return produced
    def _make_lost_record(
        self,
        rule: AlertRule,
        target_id: str,
        state: _TargetState,
        current_time_ms: int,
        elapsed_ms: int,
        timeout_ms: int,
    ) -> AlertRecord:
        """构造一条目标丢失告警记录。

        【为什么复用 `_make_alert_id`】
        告警 ID 的唯一性要求与速度规则完全一致 ——
        回放循环时同一目标会在**同一时刻**再次丢失，
        若 ID 只用 `time_ms`，不同轮次会撞号
        （实测症状：告警列表只剩 1 条，但 trigger_count 涨到 8）。

        【触发时刻用「精确到点」】
        `first_trigger_ms` 记的是**目标真正丢失的那一刻**，
        即 `last_seen_ms + timeout_ms` ——
        而不是「判定恰好跑到的时刻」。

        两者可能相差好几秒（判定间隔 = tick 间隔 × 加速比，
        加速比 10 时可达 10 秒）。用判定时刻的话：
        - 列表里「已 12 秒未观测（阈值 3 秒）」，用户会以为阈值配错
        - 丢失 3 秒与丢失 12 秒的记录看起来一样，统计失真

        文案里的「已 N 秒未观测」同样用这个精确值 ——
        N 应该等于阈值（正常情况），
        而不是「检测晚了多少秒」。

        Args:
            current_time_ms: 判定发生的回放时刻（仅用于生成 ID 与调试）
            elapsed_ms: 判定时刻算出的差值（**不用于展示**）
            timeout_ms: 该目标适用的阈值
        """
        # 【精确触发时刻】—— 末次观测 + 阈值
        last_seen = state.last_seen_ms or 0
        trigger_ms = last_seen + timeout_ms

        alert_id = self._make_alert_id(rule.rule_id, target_id, trigger_ms)

        prev_count = 0
        prev_id = self._latest.get((rule.rule_id, target_id))
        if prev_id is not None:
            prev_rec = self._store.get(prev_id)
            if prev_rec is not None:
                prev_count = prev_rec.trigger_count

        # 【展示用的「已未观测」时长】
        # 用精确触发时刻算，而不是判定时刻的 elapsed。
        # 正常情况下等于 timeout_ms —— 这才是「真实丢了多久」。
        display_elapsed = trigger_ms - last_seen

        message = rule.message or (
            "目标 {target_id} 已 {elapsed_s} 秒未被观测到（阈值 {timeout_s} 秒）"
        )
        try:
            message = message.format(
                target_id=target_id,
                source_id=state.last_source_id,
                elapsed_s=f"{display_elapsed / 1000.0:.1f}",
                timeout_s=f"{timeout_ms / 1000.0:.1f}",
                label=rule.label,
            )
        except (KeyError, IndexError, ValueError):
            message = (
                f"{rule.label}：{target_id} 已 "
                f"{display_elapsed / 1000.0:.1f} 秒未被观测到"
            )

        rec = AlertRecord(
            alert_id=alert_id,
            rule_id=rule.rule_id,
            target_id=target_id,
            source_id=state.last_source_id,
            first_trigger_ms=trigger_ms,
            last_seen_ms=last_seen,
            severity=rule.severity,
            label=rule.label,
            message=message,
            acked=False,
            trigger_count=prev_count + 1,
        )
        # 【把同键的旧轮次告警标记为「已被取代」】
        # 与速度规则同一个理由 —— 回放每轮都会为同一目标产生新告警。
        #
        # 【顺序：先取代，再落盘】—— 见速度规则里的说明。
        self._store.supersede_others(rule.rule_id, target_id, alert_id)
        # 首次触发是关键写 —— 必须先落盘成功，再推送
        self._store.upsert(rec, critical=True)
        key = (rule.rule_id, target_id)
        self._current[key] = alert_id
        self._latest[key] = alert_id
        self._triggered += 1
        logger.info(
            "告警触发（目标丢失）：id=%s target=%s 末次观测=%d 触发时刻=%d "
            "已 %d ms 未观测（阈值 %d ms，末次源=%s）检测延迟=%d ms",
            alert_id,
            target_id,
            last_seen,
            trigger_ms,
            display_elapsed,
            timeout_ms,
            state.last_source_id,
            max(0, current_time_ms - trigger_ms),
        )
        return rec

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
