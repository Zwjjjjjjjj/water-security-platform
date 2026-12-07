#!/usr/bin/env python3
"""M7 告警取代（supersede）策略 —— 单元测试。

【要验证的行为】
1. 同键新告警产生 → 旧的未确认告警被标记 superseded
2. 已确认的告警**不**被标记（用户处理过的历史不该被改写）
3. 已 superseded 的不会被重复标记（省掉无谓写盘）
4. 列表默认过滤掉 superseded（待办列表不被历史淹没）
5. `_prune_locked` 会清理过多的 superseded，但保留最近的
6. superseded 记录仍然可查（信息不丢）

用法：
    PYTHONPATH=. python3 scripts/test_supersede.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.api.alerts.engine import AlertEngine  # noqa: E402
from services.api.alerts.store import (  # noqa: E402
    MAX_SUPERSEDED_RECORDS,
    AlertRecord,
    AlertStore,
)
from services.api.stream.protocol import Observation  # noqa: E402

passed = 0
failed: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"    ✓ {label}" + (f"  —— {detail}" if detail else ""))
    else:
        failed.append(label)
        print(f"    ✗ {label}" + (f"  —— {detail}" if detail else ""))


def make_store(tmp: Path) -> AlertStore:
    return AlertStore(tmp / "alerts.json")


def rec(alert_id: str, rule: str, target: str, ts: int, **kw) -> AlertRecord:
    return AlertRecord(
        alert_id=alert_id,
        rule_id=rule,
        target_id=target,
        first_trigger_ms=ts,
        last_seen_ms=ts,
        **kw,
    )


def main() -> int:
    print("=" * 70)
    print("M7 告警取代策略 —— 单元测试")
    print("=" * 70)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # ------------------------------------------------------------------
        print("\n【1】新告警取代同键的旧未确认告警")
        store = make_store(tmp)
        store.upsert(rec("old-1", "target_lost", "U001", 1000))
        store.upsert(rec("old-2", "target_lost", "U001", 2000))
        store.upsert(rec("new-1", "target_lost", "U001", 3000))
        n = store.supersede_others("target_lost", "U001", "new-1")
        check(n == 2, "两条旧告警被标记", f"实际 {n}")
        check(store.get("old-1").superseded is True, "old-1 已标记")
        check(store.get("old-2").superseded is True, "old-2 已标记")
        check(store.get("new-1").superseded is False, "新告警自身未标记")
        check(store.get("old-1").superseded_by == "new-1", "记录了取代者 ID")

        # ------------------------------------------------------------------
        print("\n【2】已确认的告警不被改写")
        store2 = make_store(tmp / "b")
        store2.upsert(rec("acked-1", "target_lost", "U002", 1000, acked=True))
        store2.upsert(rec("new-2", "target_lost", "U002", 2000))
        n = store2.supersede_others("target_lost", "U002", "new-2")
        check(n == 0, "已确认告警不被标记", f"实际 {n}")
        check(store2.get("acked-1").superseded is False, "已确认记录状态不变")

        # ------------------------------------------------------------------
        print("\n【3】已 superseded 的不重复标记")
        store3 = make_store(tmp / "c")
        store3.upsert(rec("s-1", "target_lost", "U003", 1000))
        store3.supersede_others("target_lost", "U003", "s-2")
        before = store3.get("s-1").superseded_by
        n = store3.supersede_others("target_lost", "U003", "s-3")
        check(n == 0, "已取代的不再被标记", f"实际 {n}")
        check(store3.get("s-1").superseded_by == before, "superseded_by 未被覆盖")

        # ------------------------------------------------------------------
        print("\n【4】不同去重键互不影响")
        store4 = make_store(tmp / "d")
        store4.upsert(rec("x-1", "target_lost", "U004", 1000))
        store4.upsert(rec("y-1", "speed_exceeded", "U004", 1000))
        store4.supersede_others("target_lost", "U004", "x-2")
        check(store4.get("y-1").superseded is False, "另一条规则的告警不受影响")

        # ------------------------------------------------------------------
        print("\n【5】列表过滤 superseded")
        store5 = make_store(tmp / "e")
        store5.upsert(rec("live-1", "target_lost", "U005", 1000))
        store5.upsert(rec("dead-1", "target_lost", "U005", 500))
        store5.supersede_others("target_lost", "U005", "live-1")
        visible = [r for r in store5.list_alerts() if not r.superseded]
        check(len(visible) == 1, "过滤后只剩当前有效的一条", f"实际 {len(visible)}")
        check(visible[0].alert_id == "live-1", "剩下的是最新那条")

        # ------------------------------------------------------------------
        print("\n【6】_prune_locked 清理过多 superseded，保留最近的")
        store6 = make_store(tmp / "f")
        keep_n = MAX_SUPERSEDED_RECORDS
        for i in range(keep_n + 20):
            store6.upsert(rec(f"old-{i}", "target_lost", "U006", 1000 + i))
        # 全部标记为 superseded（被同一条取代）
        store6.supersede_others("target_lost", "U006", "newest")
        superseded = [r for r in store6.list_alerts() if r.superseded]
        check(len(superseded) == keep_n + 20, "标记后数量正确", f"实际 {len(superseded)}")

        store6._prune_locked()
        superseded2 = [r for r in store6.list_alerts() if r.superseded]
        check(len(superseded2) == keep_n,
              "清理后保留到上限", f"实际 {len(superseded2)}，上限 {keep_n}")
        # 保留的应该是最近的那批
        newest_kept = max(int(r.alert_id.split("-")[1]) for r in superseded2)
        check(newest_kept == keep_n + 19, "保留的是最近的", f"最新序号 {newest_kept}")

        # ------------------------------------------------------------------
        print("\n【7】未确认告警仍不被清理（待办不能丢）")
        store7 = make_store(tmp / "g")
        for i in range(300):
            store7.upsert(rec(f"todo-{i}", "target_lost", f"T{i:03d}", 1000 + i))
        store7._prune_locked()
        alive = [r for r in store7.list_alerts() if not r.acked and not r.superseded]
        check(len(alive) == 300, "300 条未确认待办全部保留", f"实际 {len(alive)}")

        # ------------------------------------------------------------------
        print("\n【8】引擎产生新告警时自动取代旧告警")
        store8 = make_store(tmp / "h")
        engine = AlertEngine(store8, AlertEngine.load_rules(ROOT / "config" / "alert_rules.json"))
        engine._id_seq = 0

        def speed_obs(t: int, spd: float = 7.0) -> Observation:
            return Observation(
                obs_id=f"A01:T002:{t}", dataset="mtdsp_0305", time_ms=t,
                source_id="A01", target_id="T002", domain="surface", speed_mps=spd,
            )

        # 第一轮超速
        got1 = engine.observe(speed_obs(1000))
        check(len(got1) == 1, "第 1 轮触发", f"实际 {len(got1)} 条")
        r1 = got1[0]
        # 恢复正常（速度降到阈值以下）→ 关闭当前轮
        engine.observe(speed_obs(2000, spd=1.0))
        # 第二轮超速 → 新 ID
        got2 = engine.observe(speed_obs(100000))
        check(len(got2) == 1, "第 2 轮触发", f"实际 {len(got2)} 条")
        r2 = got2[0]
        check(r2.alert_id != r1.alert_id, "第 2 轮是新 ID")
        check(store8.get(r1.alert_id).superseded is True,
              "第 1 轮已被第 2 轮取代")
        check(store8.get(r2.alert_id).superseded is False, "第 2 轮是当前有效告警")
        check(store8.get(r1.alert_id).trigger_count == 1, "第 1 轮轮次号为 1")
        check(store8.get(r2.alert_id).trigger_count == 2, "第 2 轮轮次号为 2")

        # ------------------------------------------------------------------
        print("\n【9】取代关系可反查（供 WS 推送使用）")
        found = store8.find_superseded_by(r2.alert_id)
        check(len(found) == 1 and found[0].alert_id == r1.alert_id,
              "能反查到被取代的记录", f"实际 {len(found)} 条")

    print("\n" + "=" * 70)
    if failed:
        print(f"结果：失败（{len(failed)} 项）")
        for f in failed:
            print(f"  ✗ {f}")
        return 1
    print(f"结果：全部通过（{passed} 项）")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
