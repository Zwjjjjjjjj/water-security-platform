"""告警存储 —— 告警记录与确认状态同文件、同一次写入。

【为什么告警和确认状态必须存在同一个文件里】
如果分开放：
- `alerts.json` 存告警本体（动态产生）
- `acked.json` 存确认映射（人工操作产生）

那么**重启后**这两份数据会对不上：
动态告警消失（因为没落盘或过期清理），而确认映射还在；
或者反过来，告警还在但确认状态丢了。
前端一刷新就出现「告警回来了但又要重新确认」或者「显示已确认但根本没这条告警」。

【同文件同一次写入 → 天然一致】
告警记录 + 确认状态是**同一条记录的两个字段**：
```json
{
  "alert_id": "...",
  "rule_id": "speed_exceeded",
  "target_id": "T002",
  "acked": true,
  "acked_at_ms": 1741171000000
}
```
一次 `json.dump` 写出去，两者要么都成功要么都失败 —— 不存在中间态。

【并发写：串行化 + 原子替换】
两个写者会同时来：
1. 规则引擎更新 `last_seen_ms`
2. 确认接口写 `acked=true`

如果各写各的，后写的会把先写的覆盖掉。
所以：
- **串行化**：单把 `threading.Lock` 保护「读-改-写」整个临界区
- **原子替换**：写临时文件 → `os.replace()`
  `os.replace` 在同一文件系统内是**原子**的：
  要么看到旧文件，要么看到新文件，**绝不会看到写了一半的文件**。
  这很重要 —— 服务在写入途中崩溃时，文件不能是半截的 JSON。

【写频控制】
`last_seen_ms` 每秒可能被更新几十次。全部落盘既没必要也很浪费。
所以区分两类写入：
- **关键写**（立即落盘）：首次触发、确认/取消确认 —— 这些是**状态变化**
- **批量写**（延迟落盘）：`last_seen_ms` 更新 —— 这是**心跳信息**
关键写会顺带把待写的批量数据一起落盘，不丢。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("water-security.alerts.store")

#: 落盘格式版本
STORE_VERSION = "1.0"

#: 批量写的最小间隔（秒）—— 限制 `last_seen_ms` 的落盘频率
BATCH_WRITE_INTERVAL_S = 2.0

#: 保留的告警记录上限
#:
#: 【为什么需要上限】
#: 回放是**循环**的 —— 每播完一轮（302 s ÷ 加速比）就会重新触发一轮告警。
#: 不做清理的话：
#: - 告警列表无限增长 → 前端每次拉全量越来越慢
#: - `alerts.json` 无限增长 → 每次落盘都越来越慢
#:
#: 实测：加速比 10 时约 30 s 一轮，跑 10 分钟就是 20 条，
#: 跑一小时就是 120 条 —— 单看不多，但这是**无上限**的。
#:
#: 【为什么保留 200 条】
#: 足够覆盖「用户离线一段时间后回来还能看到历史」的需求，
#: 又不会让文件和接口变得笨重。
#: 未确认的告警**永远保留** —— 那是还没处理的事，不能被清掉。
MAX_RECORDS = 200

#: 被取代（superseded）的告警保留上限
#:
#: 【为什么也要有上限】
#: superseded 记录虽然冗余，但保留一小批能让人看出
#: 「这个目标在最近几轮里反复出问题」——
#: 比如 T003 连丢 20 轮，光看最新一条只知道「现在还丢着」，
#: 看最近 10 条 superseded 才知道「一直丢」。
#:
#: 超过这个数就砍最老的 —— 它们的信息已被最新一轮完全继承。
MAX_SUPERSEDED_RECORDS = 50


@dataclass
class AlertRecord:
    """一条告警记录。

    【字段设计说明】
    - `alert_id` —— **每一轮**告警有独立 ID
      「恢复正常后再次超速」会生成新 ID，
      这样旧页面上「待确认」的那条不会被误认为已确认。

    - `rule_id` + `target_id` —— **去重键**
      同一目标在同一条规则下，任何时刻只维护**一条当前告警**。
      持续超速只更新 `last_seen_ms`，不新增记录。

    - `acked` —— 确认状态。与告警本体存在同一条记录里
      （见模块开头「为什么必须同一个文件」的说明）。
    """

    alert_id: str
    rule_id: str
    target_id: str
    source_id: str = ""
    #: 首次触发时刻（数据集内毫秒）
    first_trigger_ms: int = 0
    #: 最近一次命中时刻（数据集内毫秒）
    last_seen_ms: int = 0
    #: 最近一次触发时的速度（米/秒）—— 用于界面显示
    speed_mps: Optional[float] = None
    #: 触发时的阈值（米/秒）
    threshold_mps: Optional[float] = None
    severity: str = "warning"
    label: str = ""
    message: str = ""
    #: 是否已确认
    acked: bool = False
    #: 确认时刻（epoch 毫秒）
    acked_at_ms: Optional[int] = None
    #: 触发次数（每次「恢复后再超速」+1）—— 用于观察重复触发
    trigger_count: int = 1
    #: 是否已被**新一轮**同类告警取代
    #:
    #: 【为什么需要这个字段】
    #: 回放是循环的 —— 每 30 秒一轮，每轮同一个目标都会重新触发。
    #: 若旧轮次的未确认告警一直保留，告警列表里同一个目标会堆几十条，
    #: 用户的待办被历史淹没（实测 1420 条里绝大部分是这样的僵尸记录）。
    #:
    #: 【为什么不用「直接删掉」】
    #: 删掉就丢失了「这个目标已经连续丢了 20 轮」这个信息。
    #: 标记为 superseded 后：
    #: - 前端默认**不显示**它（只有最新一条在待办列表里）
    #: - 但历史统计仍能看到它
    #: - `trigger_count` 也保留了轮次信息
    superseded: bool = False
    #: 被哪条告警取代（新版 alert_id）
    superseded_by: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AlertRecord":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


class AlertStore:
    """告警持久化存储 —— 单数据集单文件。

    【线程模型】
    所有写操作都在 `_lock` 保护下完成 —— **串行化**。
    读操作也走锁，因为读的也是同一份内存副本
    （内存副本是唯一真相源，文件只是它的持久化镜像）。

    【为什么维护内存副本而不是每次读文件】
    规则引擎每秒要处理几十次命中判定，
    每次都去读盘 + 反序列化 JSON 太慢也太浪费。
    内存里放一份，读判零成本；写时才落盘。
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        #: 内存副本 —— 唯一真相源
        self._alerts: Dict[str, AlertRecord] = {}
        #: 待批量落盘的脏标记
        self._dirty = False
        #: 上次落盘时刻
        self._last_write = 0.0
        #: 统计
        self._write_count = 0
        self._load()

    # -- 路径 ---------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    # -- 载入 ---------------------------------------------------------------

    def _load(self) -> None:
        """从磁盘载入 —— 启动时调用。

        【容错】
        文件损坏时**不能**让服务起不来。
        告警数据丢了顶多少几个告警，但服务不可用是致命的。
        所以：记录警告 → 备份坏文件 → 从空状态开始。
        """
        if not self._path.exists():
            logger.info("告警文件不存在（首次运行）：%s", self._path)
            return
        try:
            with self._path.open("r", encoding="utf-8") as f:
                payload = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("告警文件损坏，改为空状态：%s（%s）", self._path, exc)
            try:
                backup = self._path.with_suffix(f".corrupt-{int(time.time())}.json")
                os.replace(self._path, backup)
                logger.warning("损坏文件已备份至：%s", backup)
            except OSError:
                pass
            return

        items = payload.get("alerts") or []
        for item in items:
            try:
                rec = AlertRecord.from_dict(item)
                self._alerts[rec.alert_id] = rec
            except (TypeError, ValueError) as exc:
                logger.warning("跳过无法解析的告警记录：%s", exc)
        logger.info("已载入告警 %d 条：%s", len(self._alerts), self._path)

    # -- 查询 ---------------------------------------------------------------

    def list_alerts(self) -> List[AlertRecord]:
        """当前告警列表 —— 按首次触发时刻倒序。"""
        with self._lock:
            return sorted(
                self._alerts.values(),
                key=lambda r: (r.first_trigger_ms, r.alert_id),
                reverse=True,
            )

    def get(self, alert_id: str) -> Optional[AlertRecord]:
        with self._lock:
            return self._alerts.get(alert_id)

    def find_by_key(self, rule_id: str, target_id: str) -> Optional[AlertRecord]:
        """按去重键找**最新**一条告警。

        【为什么要取最新而不是第一条】
        「恢复正常后再次超速」会产生多条记录（不同 alert_id）。
        同一个去重键下有**多条**历史告警 ——
        `dict` 的遍历顺序是插入序，第一条往往是**最旧**的。
        调用方想知道「当前这一轮是哪条」，必须取最新的。
        """
        with self._lock:
            best: Optional[AlertRecord] = None
            for rec in self._alerts.values():
                if rec.rule_id != rule_id or rec.target_id != target_id:
                    continue
                if best is None or rec.first_trigger_ms > best.first_trigger_ms:
                    best = rec
            return best

    # -- 写入 ---------------------------------------------------------------

    def supersede_others(self, rule_id: str, target_id: str, new_alert_id: str) -> int:
        """把同一去重键下的**其他**未确认告警标记为「已被取代」。

        【为什么需要】
        回放每 30 秒一轮，每轮同一个目标都会重新触发一条告警。
        若旧轮次的告警一直留着，告警列表里同一个目标会堆几十条 ——
        用户的待办被历史淹没（实测 1420 条里绝大多数是这样的僵尸记录）。

        【标记而不是删除】
        删除会丢掉「这个目标连续丢了 20 轮」这个信息。
        标记后：
        - 前端默认不显示 superseded 的（只有最新一条在待办里）
        - 历史统计仍能看到
        - `trigger_count` 保留了轮次信息

        【为什么不碰已确认的】
        已确认的告警是「用户处理过的历史」，不该被新一轮改写状态。

        【为什么不动 superseded 的 superseded】
        一条已经 superseded 的记录，再被标记一次没有意义 ——
        它已经是历史了。跳过它能省掉大量无谓写盘。

        Returns:
            被标记的记录数。
        """
        with self._lock:
            changed = 0
            for rec in self._alerts.values():
                if rec.rule_id != rule_id or rec.target_id != target_id:
                    continue
                if rec.alert_id == new_alert_id:
                    continue
                if rec.acked or rec.superseded:
                    continue
                rec.superseded = True
                rec.superseded_by = new_alert_id
                self._dirty = True
                changed += 1
            if changed:
                logger.debug(
                    "已取代 %d 条旧告警：rule=%s target=%s 新=%s",
                    changed,
                    rule_id,
                    target_id,
                    new_alert_id,
                )
            return changed

    def find_superseded_by(self, new_alert_id: str) -> List[AlertRecord]:
        """找出被 `new_alert_id` 取代的记录。

        【为什么需要】
        WS 推送新告警时，客户端需要知道**哪些旧告警不再有效**，
        才能把它们从待办列表里移除。
        光推新告警，客户端只能自己按 (rule, target) 去猜该删谁 ——
        而它可能同时显示着别处的旧记录，猜错就误删。

        Returns:
            被该新告警取代的记录列表（通常 0~1 条）。
        """
        with self._lock:
            return [
                r for r in self._alerts.values() if r.superseded_by == new_alert_id
            ]

    def upsert(self, rec: AlertRecord, critical: bool = True) -> bool:
        """写入/更新一条告警。

        Args:
            rec: 告警记录
            critical: True = 关键写（立即落盘）；False = 批量写（延迟）

        Returns:
            是否真的改了内容（False 表示内容没变，不必落盘）
        """
        with self._lock:
            existing = self._alerts.get(rec.alert_id)
            if existing is None:
                self._alerts[rec.alert_id] = rec
                self._dirty = True
                self._prune_locked()
                if critical:
                    self._flush_locked()
                return True

            # 只更新会变的字段 —— 避免无意义的磁盘写
            changed = False
            for field_name in (
                "last_seen_ms",
                "speed_mps",
                "acked",
                "acked_at_ms",
                "message",
                "source_id",
                "trigger_count",
            ):
                new_val = getattr(rec, field_name)
                if getattr(existing, field_name) != new_val:
                    setattr(existing, field_name, new_val)
                    changed = True

            if not changed:
                return False

            self._dirty = True
            if critical:
                self._flush_locked()
            return True

    def ack(self, alert_id: str, acked: bool = True) -> Optional[AlertRecord]:
        """确认/取消确认一条告警。

        【为什么确认也走 `upsert` 同一把锁】
        确认请求（HTTP 线程）与规则引擎更新（观测线程）会并发。
        两者若各写各的，后写的覆盖先写的。
        共用一把锁 + 同一个 `_flush_locked` → 串行化，杜绝互相覆盖。
        """
        with self._lock:
            rec = self._alerts.get(alert_id)
            if rec is None:
                return None
            if rec.acked == acked:
                return rec  # 幂等 —— 已经是目标状态
            rec.acked = acked
            rec.acked_at_ms = int(time.time() * 1000) if acked else None
            self._dirty = True
            # 确认是**关键写** —— 必须立即落盘
            self._flush_locked()
            return rec

    def _prune_locked(self) -> int:
        """清理过老的告警 —— **调用方必须已持锁**。

        【保留什么】
        - **未确认且未被取代的**：永远保留。那是还没人处理的事，
          清掉就等于「悄悄把用户的待办扔了」。
        - **已确认的**：只保留最近 `MAX_RECORDS` 条。
          它们是历史记录，有参考价值，但不该无限堆积。
        - **已被取代的（superseded）**：按 `MAX_SUPERSEDED_RECORDS` 保留一批。

        【为什么 superseded 可以被清理，而未确认不能】
        superseded 的含义是「同类告警已经产生了更新的一轮」。
        它的**信息已被新记录继承**（新记录的 trigger_count 更大），
        所以旧记录只是冗余快照，丢掉不丢信息。
        而未确认的告警是**用户唯一的待办线索** —— 丢了就真丢了。

        【按什么排序】
        用 `last_seen_ms`（最近一次命中）而不是 `first_trigger_ms`。
        因为一条刚被确认的旧告警，其 `first_trigger_ms` 可能很久以前，
        按它排会把它当老记录清掉 —— 而用户刚刚才处理过它。

        【上限算的是「已确认」的数量】
        未确认的告警是用户的待办，不占配额。
        若按总数算，会出现「未确认很多时，已确认的刚写进去就被清掉」——
        用户刚处理完、想留个记录，结果立刻没了。
        """
        unacked = [
            r for r in self._alerts.values() if not r.acked and not r.superseded
        ]
        acked = [r for r in self._alerts.values() if r.acked]
        superseded = [r for r in self._alerts.values() if r.superseded and not r.acked]

        # -- superseded：按数量上限清理 --
        removed_superseded = 0
        if len(superseded) > MAX_SUPERSEDED_RECORDS:
            superseded.sort(key=lambda r: (r.last_seen_ms, r.alert_id), reverse=True)
            keep_superseded = superseded[:MAX_SUPERSEDED_RECORDS]
            removed_superseded = len(superseded) - len(keep_superseded)
            superseded_ids = {r.alert_id for r in keep_superseded}
        else:
            superseded_ids = {r.alert_id for r in superseded}

        # -- acked：按数量上限清理 --
        removed_acked = 0
        keep_acked_ids: set[str] = set()
        if len(acked) > MAX_RECORDS:
            acked.sort(key=lambda r: (r.last_seen_ms, r.alert_id), reverse=True)
            keep_acked_ids = {r.alert_id for r in acked[:MAX_RECORDS]}
            removed_acked = len(acked) - len(keep_acked_ids)

        removed = removed_superseded + removed_acked
        if removed <= 0:
            return 0

        keep_ids = (
            {r.alert_id for r in unacked}
            | keep_acked_ids
            | superseded_ids
        )
        for alert_id in list(self._alerts.keys()):
            if alert_id not in keep_ids:
                del self._alerts[alert_id]
        logger.info(
            "已清理告警 %d 条（已确认 %d / 已被取代 %d，保留 %d 条）",
            removed,
            removed_acked,
            removed_superseded,
            len(self._alerts),
        )
        return removed

    def maybe_flush(self) -> bool:
        """按节流间隔落盘 —— 用于 `last_seen_ms` 这类批量更新。"""
        with self._lock:
            if not self._dirty:
                return False
            now = time.monotonic()
            if now - self._last_write < BATCH_WRITE_INTERVAL_S:
                return False
            self._flush_locked()
            return True

    def flush(self) -> bool:
        """无条件落盘 —— 停机时调用。"""
        with self._lock:
            return self._flush_locked()

    # -- 落盘 ---------------------------------------------------------------

    def _flush_locked(self) -> bool:
        """把内存副本写到磁盘 —— **调用方必须已持锁**。

        【原子替换】
        写临时文件 → `os.replace()`。
        `os.replace` 在同一文件系统内是原子的：
        读方要么看到旧内容，要么看到新内容，不会看到半截 JSON。
        这对「服务写到一半崩溃」的场景是刚性需求。
        """
        if not self._dirty:
            return False

        payload = {
            "version": STORE_VERSION,
            "updated_at_ms": int(time.time() * 1000),
            "alerts": [rec.to_dict() for rec in self.list_alerts()],
        }

        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[str] = None
        try:
            # 临时文件必须与目标**同一目录**（同一文件系统），
            # 否则 os.replace 会跨设备失败。
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self._path.parent),
                prefix=".alerts-",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())

            os.replace(tmp_path, self._path)
            tmp_path = None
        except OSError as exc:
            logger.error("告警落盘失败：%s（%s）", self._path, exc)
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False

        self._dirty = False
        self._last_write = time.monotonic()
        self._write_count += 1
        return True

    # -- 统计 ---------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            acked = sum(1 for r in self._alerts.values() if r.acked)
            return {
                "path": str(self._path),
                "total": len(self._alerts),
                "acked": acked,
                "unacked": len(self._alerts) - acked,
                "writes": self._write_count,
                "dirty": self._dirty,
            }
