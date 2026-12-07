#!/usr/bin/env python3
"""目标丢失规则的单元测试 —— 不依赖后端服务，直接测引擎逻辑。

【为什么要有单元测试】
「目标丢失」是**时间驱动**的规则，
它的行为边界（暂停、倍速、循环、正常离场）很难靠端到端回放覆盖 ——
回放一次要 30 秒墙钟，而且很难精确构造「刚好在阈值边界」的场景。

单元测试可以直接构造观测序列，把边界情况精确验证。

【覆盖的场景】
1. 超过阈值 → 触发
2. 未超过阈值 → 不触发
3. 同一轮不重复触发
4. 目标重新出现 → 丢失状态清零
5. 正常离场（观测到声明结束时刻）→ 不触发
6. 意外丢失（观测早于声明结束时刻）→ 触发
7. 只对本轮观测过的目标计时
8. 按源取阈值（雷达 vs AIS）
9. 回放重置 → 状态清空、已确认记录保留
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.api.alerts.engine import AlertEngine, AlertRule  # noqa: E402
from services.api.alerts.store import AlertStore  # noqa: E402
from services.api.stream.protocol import Observation  # noqa: E402

GREEN = "\033[32m"
RED = "\033[31m"
DIM = "\033[2m"
RESET = "\033[0m"

_failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"    {GREEN}✓{RESET} {msg}")
    else:
        print(f"    {RED}✗{RESET} {msg}")
        _failures.append(msg)


def make_obs(t: int, target: str, source: str = "R01",
             domain: str = "surface") -> Observation:
    return Observation(
        obs_id=f"{source}:{target}:{t}",
        dataset="test",
        time_ms=t,
        source_id=source,
        target_id=target,
        east_m=0.0,
        north_m=0.0,
        domain=domain,
    )


def make_engine(tmpdir: str) -> AlertEngine:
    rule = AlertRule(
        rule_id="target_lost",
        type="target_lost",
        label="目标丢失",
        lost_timeout_ms=30_000,
        lost_timeout_by_source={"R01": 30_000, "A01": 150_000},
        lost_timeout_by_domain={"surface": 30_000, "underwater": 3_000},
    )
    store = AlertStore(Path(tmpdir) / "alerts.json")
    return AlertEngine(store, [rule])


def scenario_1_basic() -> None:
    print("\n【1】超过阈值触发 / 未超过不触发")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        # 20s < 30s → 不触发
        out = eng.check_lost(20_000)
        check(not out, "20 秒（< 阈值 30 秒）不触发")
        # 30s >= 30s → 触发
        out = eng.check_lost(30_000)
        check(len(out) == 1, "30 秒（= 阈值）触发")
        if out:
            check(out[0].target_id == "T001", "告警的 target_id 正确")
            check(out[0].rule_id == "target_lost", "告警的 rule_id 正确")
            check(out[0].acked is False, "新告警默认未确认")


def scenario_2_no_repeat() -> None:
    print("\n【2】同一轮不重复触发")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        out1 = eng.check_lost(30_000)
        out2 = eng.check_lost(40_000)
        out3 = eng.check_lost(300_000)
        check(len(out1) == 1, "首次触发")
        check(not out2, "同一轮第二次检查不重复触发")
        check(not out3, "同一轮很久之后也不重复触发")


def scenario_3_reappear() -> None:
    print("\n【3】目标重新出现 → 丢失状态清零，可再次触发")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        out = eng.check_lost(30_000)
        check(len(out) == 1, "第一次丢失触发")
        first_id = out[0].alert_id if out else ""
        # 目标回来了
        eng.observe_lost(make_obs(40_000, "T001"))
        out = eng.check_lost(40_000)
        check(not out, "刚回来时不再触发")
        # 又消失
        out = eng.check_lost(75_000)
        check(len(out) == 1, "再次丢失能重新触发")
        if out:
            check(out[0].alert_id != first_id, "新告警有独立 ID")


def scenario_4_normal_departure() -> None:
    print("\n【4】正常离场 vs 意外丢失")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        # T005 声明活到 77s —— 最后观测在 77s → 正常离场
        eng.observe_lost(make_obs(77_000, "T005"))
        out = eng.check_lost(200_000, {"T005": 77_000})
        check(not out, "观测到声明结束时刻 → 正常离场，不告警")

    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        # T005 声明活到 77s —— 但只在 60s 被看到 → 中途丢了
        eng.observe_lost(make_obs(60_000, "T005"))
        out = eng.check_lost(200_000, {"T005": 77_000})
        check(len(out) == 1, "未活到声明结束时刻 → 意外丢失，告警")


def scenario_5_only_observed() -> None:
    print("\n【5】只对本轮已观测过的目标计时")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        # 从没观测过任何目标
        out = eng.check_lost(1_000_000)
        check(not out, "从未观测过的目标不参与计时")

    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        out = eng.check_lost(1_000_000)
        check(len(out) == 1, "观测过的目标正常触发")


def scenario_6_per_source_threshold() -> None:
    print("\n【6】按源取阈值")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        # AIS 观测：阈值 150s
        eng.observe_lost(make_obs(0, "T002", source="A01"))
        out = eng.check_lost(50_000)
        check(not out, "AIS 目标 50 秒不触发（AIS 阈值 150 秒）")
        out = eng.check_lost(150_000)
        check(len(out) == 1, "AIS 目标 150 秒触发")

    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        # 雷达观测：阈值 30s
        eng.observe_lost(make_obs(0, "T003", source="R01"))
        out = eng.check_lost(30_000)
        check(len(out) == 1, "雷达目标 30 秒触发（雷达阈值 30 秒）")


def scenario_7_underwater_threshold() -> None:
    print("\n【7】水下用更短的阈值")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "U001", source="S01", domain="underwater"))
        out = eng.check_lost(2_000)
        check(not out, "水下目标 2 秒不触发（水下阈值 3 秒）")
        out = eng.check_lost(3_000)
        check(len(out) == 1, "水下目标 3 秒触发")


def scenario_8_reset() -> None:
    print("\n【8】回放重置只影响运行状态，已确认记录保留")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        out = eng.check_lost(30_000)
        check(len(out) == 1, "触发一条")
        alert_id = out[0].alert_id
        # 确认它
        eng.ack(alert_id, True)
        check(eng._store.get(alert_id).acked is True, "确认成功")

        # 回放重置
        eng.reset_replay_state()

        # 运行状态清了
        check(len(eng._states) == 0, "运行状态已清空")
        check(not eng._current, "当前告警索引已清空")
        # 但持久化记录还在，且确认状态保留
        rec = eng._store.get(alert_id)
        check(rec is not None, "已确认的告警记录仍然持久化")
        check(rec.acked is True, "确认状态保留")
        # 最新告警索引保留（过期判定需要）
        check(eng._latest.get(("target_lost", "T001")) == alert_id,
              "最新告警索引保留（过期判定依赖它）")

        # 新一轮重新观测能再次触发
        eng.observe_lost(make_obs(0, "T001"))
        out = eng.check_lost(30_000)
        check(len(out) == 1, "新一轮能重新触发")
        if out:
            check(out[0].alert_id != alert_id, "新一轮是新 ID（不撞号）")
            check(out[0].trigger_count == 2, "trigger_count 递增为 2")


def scenario_9_backward_time() -> None:
    print("\n【9】回放时间往回走时不误报")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(100_000, "T001"))
        # 回放跳回 t=0 —— 当前时刻比最后观测还早
        out = eng.check_lost(0)
        check(not out, "当前时刻早于最后观测 → 差值为负 → 不触发")
        eng.reset_replay_state()
        # 重置后基线没了，但也不应误报
        out = eng.check_lost(0)
        check(not out, "重置后不误报")


def scenario_10_clock_anchor() -> None:
    """回放时钟锚点 —— 冷组装耗时不能让时钟凭空领先。"""
    print("\n【10】回放时钟锚点（冷组装后仍从 0 开始）")
    from services.api.stream.clock import StreamClock

    # 模拟真实场景：
    #   服务启动时创建时钟 → 冷组装 125 秒 → 才调用 set_speed
    c = StreamClock(duration_ms=0)
    c.set_duration(302_000)
    # 假装过了很久（这里用真实 sleep 会让测试变慢，
    # 所以直接改 started_at 来模拟「时间过去了」）
    c.session.started_at -= 125.0
    c.set_speed(10.0)

    check(c.current_time_ms() == 0,
          f"冷组装后时钟归零（实际 {c.current_time_ms()}，应为 0）")
    check(c.session.playing is True, "归零后处于播放状态")

    # 推进一点，时钟应按倍速走
    c.session.started_at -= 1.0
    c.advance()
    check(9_000 <= c.current_time_ms() <= 11_000,
          f"1 秒墙钟 × 10 倍速 ≈ 10 秒（实际 {c.current_time_ms()} ms）")


def scenario_11_pause_no_countdown() -> None:
    """暂停时计时停止。"""
    print("\n【11】暂停期间不计时")
    with tempfile.TemporaryDirectory() as td:
        eng = make_engine(td)
        eng.observe_lost(make_obs(0, "T001"))
        # 暂停 → 回放时刻不推进
        out = eng.check_lost(0)
        check(not out, "暂停（时刻不推进）不触发")
        # 恢复 → 继续计时
        out = eng.check_lost(30_000)
        check(len(out) == 1, "恢复后按数据时间累计并触发")


def main() -> int:
    print("=" * 62)
    print("  目标丢失规则单元测试")
    print("=" * 62)

    scenario_1_basic()
    scenario_2_no_repeat()
    scenario_3_reappear()
    scenario_4_normal_departure()
    scenario_5_only_observed()
    scenario_6_per_source_threshold()
    scenario_7_underwater_threshold()
    scenario_8_reset()
    scenario_9_backward_time()
    scenario_10_clock_anchor()
    scenario_11_pause_no_countdown()

    print()
    print("=" * 62)
    if _failures:
        print(f"  {RED}{len(_failures)} 项未通过{RESET}")
        for f in _failures:
            print(f"    {DIM}· {f}{RESET}")
        print("=" * 62)
        return 1
    print(f"  {GREEN}全部通过{RESET}")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
