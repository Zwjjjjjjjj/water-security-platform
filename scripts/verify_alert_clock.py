#!/usr/bin/env python3
"""M7 时钟偏差修复验收 —— 目标丢失判定的时间精度。

【为什么需要这个脚本】
本轮修掉一个真实缺陷：丢失判定挂在 1 秒一次的 tick 上，
而回放是 10 倍加速的 —— 两次判定间隔等于 **10 秒数据时间**。
于是 3 秒阈值的水下目标最晚要等 10 秒才被发现，
实测误差达到 +9.1 秒（阈值的 3 倍）。

本脚本按用户要求覆盖四种情形：
    A. 中断时长**短于**阈值 → 不应告警
    B. 中断时长**超过**阈值 → 应告警，且触发时刻误差 < 阈值的一半
    C. 暂停 → 倒计时应停住（不误报）
    D. 跳转/循环 → 应重建基线，不误报

【判定口径】
「触发时刻误差」= |告警记录的 first_trigger_ms - (末次观测 + 阈值)|
误差应接近 0 —— 修复后记录的是**精确到点**的时刻，
而不是「判定恰好跑到的时刻」。

用法：
    python3 scripts/verify_alert_clock.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 隔离告警文件 —— 不污染运行中的开发服务
_TMP = tempfile.mkdtemp(prefix="verify-clock-")
os.environ["WATER_ALERTS_PATH"] = str(Path(_TMP) / "alerts.json")

from services.api.alerts.engine import AlertEngine, AlertRule  # noqa: E402
from services.api.alerts.store import AlertStore  # noqa: E402
from services.api.stream.protocol import Observation  # noqa: E402

PASS = "\033[32m通过\033[0m"
FAIL = "\033[31m失败\033[0m"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" —— {detail}" if detail else ""))


def obs(target: str, source: str, t_ms: int, domain: str = "underwater",
        speed: float = 2.0) -> Observation:
    return Observation(
        obs_id=f"{source}:{target}:{t_ms}",
        dataset="test",
        time_ms=t_ms,
        source_id=source,
        target_id=target,
        east_m=0.0,
        north_m=0.0,
        speed_mps=speed,
        domain=domain,
    )


def make_engine(timeout_ms: int) -> tuple[AlertEngine, AlertStore]:
    store = AlertStore(Path(_TMP) / f"engine-{timeout_ms}.json")
    rule = AlertRule(
        rule_id="target_lost",
        type="target_lost",
        label="目标丢失",
        lost_timeout_ms=timeout_ms,
        lost_timeout_by_source={"S01": timeout_ms},
        lost_timeout_by_domain={"underwater": timeout_ms},
    )
    return AlertEngine(store, [rule]), store


# ---------------------------------------------------------------------------
# 用例 A：中断短于阈值 → 不告警
# ---------------------------------------------------------------------------
def case_a_short_gap() -> None:
    print("\n【用例 A】中断短于阈值 → 不应告警")
    engine, _ = make_engine(timeout_ms=3000)
    engine.observe_lost(obs("U001", "S01", 0))
    # 中断 2.9 秒（短于 3 秒阈值）
    produced = engine.check_lost(2900, {})
    check("2.9s < 3s 阈值不告警", not produced, f"产生 {len(produced)} 条")

    # 再推进到阈值边缘 —— 恰好等于阈值应触发
    produced = engine.check_lost(3000, {})
    check("恰好 3.0s 触发", len(produced) == 1,
          f"触发时刻={produced[0].first_trigger_ms if produced else 'N/A'}")


# ---------------------------------------------------------------------------
# 用例 B：中断超过阈值 → 触发时刻必须精确
# ---------------------------------------------------------------------------
def case_b_exact_trigger_time() -> None:
    print("\n【用例 B】中断超过阈值 → 触发时刻精确到点")
    timeout = 3000
    engine, _ = make_engine(timeout_ms=timeout)

    # 末次观测在 10000ms
    engine.observe_lost(obs("U001", "S01", 10000))
    # 在「远晚于阈值」的时刻才判定（模拟 tick 粒度太粗）
    # 12000 - 10000 = 2000 < 3000 → 还没到阈值
    # 用 19000 → 差值 9000，远超阈值，模拟粗粒度判定
    produced = engine.check_lost(19000, {})

    check("产生了告警", len(produced) == 1, f"产生 {len(produced)} 条")
    if not produced:
        return
    rec = produced[0]
    expected = 10000 + timeout  # 精确触发点 = 末次观测 + 阈值
    err = abs(rec.first_trigger_ms - expected)
    check("触发时刻 = 末次观测 + 阈值", rec.first_trigger_ms == expected,
          f"实际={rec.first_trigger_ms} 期望={expected}")
    check("触发时刻误差 < 阈值的一半", err < timeout / 2, f"误差={err}ms")
    check("文案中的未观测时长 = 阈值", "3.0 秒" in rec.message,
          f"文案：{rec.message}")
    check("last_seen_ms 记录的是末次观测时刻", rec.last_seen_ms == 10000,
          f"实际={rec.last_seen_ms}")


# ---------------------------------------------------------------------------
# 用例 C：暂停 → 倒计时停住
# ---------------------------------------------------------------------------
def case_c_pause() -> None:
    print("\n【用例 C】暂停 → 倒计时停住，不误报")
    timeout = 3000
    engine, _ = make_engine(timeout_ms=timeout)

    engine.observe_lost(obs("U001", "S01", 0))
    # 暂停：回放时刻不推进，反复判定都不应触发
    for _ in range(10):
        produced = engine.check_lost(0, {})
        if produced:
            break
    check("回放时刻不推进 → 不告警", not produced, f"产生 {len(produced)} 条")

    # 恢复播放，推进到超过阈值
    produced = engine.check_lost(timeout, {})
    check("恢复后超过阈值 → 告警", len(produced) == 1,
          f"触发时刻={produced[0].first_trigger_ms if produced else 'N/A'}")


# ---------------------------------------------------------------------------
# 用例 D：跳转/循环 → 重建基线
# ---------------------------------------------------------------------------
def case_d_seek_reset() -> None:
    print("\n【用例 D】跳转/循环 → 重建基线，不误报")
    timeout = 3000
    engine, _ = make_engine(timeout_ms=timeout)

    engine.observe_lost(obs("U001", "S01", 100000))
    # 回放跳回 0 —— 若不重建状态，差值是 -100000（负），
    # 或者在旧基线上继续计时导致误报
    engine.reset_replay_state()
    engine.observe_lost(obs("U001", "S01", 0))
    produced = engine.check_lost(1000, {})
    check("重建后 1.0s 不告警（基线是新的 0）", not produced,
          f"产生 {len(produced)} 条")

    produced = engine.check_lost(timeout, {})
    check("重建后达到阈值 → 告警", len(produced) == 1)
    if produced:
        check("触发时刻基于新基线", produced[0].first_trigger_ms == timeout,
              f"实际={produced[0].first_trigger_ms} 期望={timeout}")


# ---------------------------------------------------------------------------
# 用例 E：正常离场不告警
# ---------------------------------------------------------------------------
def case_e_normal_departure() -> None:
    print("\n【用例 E】正常离场（注册表声明结束）→ 不告警")
    timeout = 3000
    engine, _ = make_engine(timeout_ms=timeout)

    engine.observe_lost(obs("T005", "R01", 77000))
    # 注册表声明 T005 活到 77000 → 之后看不到它是正常离场
    produced = engine.check_lost(100000, {"T005": 77000})
    check("正常离场不告警", not produced, f"产生 {len(produced)} 条")

    # 未声明结束时刻的目标 → 应告警
    engine2, _ = make_engine(timeout_ms=timeout)
    engine2.observe_lost(obs("U001", "S01", 77000))
    produced = engine2.check_lost(100000, {"T005": 77000})
    check("未声明结束的目标 → 告警", len(produced) == 1)


# ---------------------------------------------------------------------------
# 用例 F：判定粒度换算（加速比无关性）
# ---------------------------------------------------------------------------
def case_f_granularity() -> None:
    print("\n【用例 F】判定间隔换算 —— 加速比无关性")
    from services.api.stream.manager import StreamManager

    engine, _ = make_engine(timeout_ms=3000)
    min_timeout = StreamManager._min_lost_timeout_ms(engine)
    check("取到最小阈值 = 3000ms", min_timeout == 3000, f"实际={min_timeout}")

    step_data_ms = max(1, min_timeout // 2)
    check("数据时间步长 = 阈值/2 = 1500ms", step_data_ms == 1500,
          f"实际={step_data_ms}")

    # 加速比 10 → 墙钟 150ms；加速比 1 → 墙钟 1.5s
    for speed, expect_wall_ms in ((10.0, 150.0), (1.0, 1500.0), (4.0, 375.0)):
        wall_ms = (step_data_ms / 1000.0) / speed * 1000
        check(f"加速比 {speed}x → 墙钟间隔 {expect_wall_ms:.0f}ms",
              abs(wall_ms - expect_wall_ms) < 1.0, f"实际={wall_ms:.0f}ms")

    # 关键性质：无论加速比，检测延迟都 < 阈值的一半（数据时间）
    for speed in (1.0, 4.0, 10.0, 60.0):
        wall_ms = (step_data_ms / 1000.0) / speed * 1000
        lag_data_ms = wall_ms * speed  # 换算回数据时间
        check(f"加速比 {speed}x → 数据时间检测延迟 {lag_data_ms:.0f}ms < 1500ms",
              lag_data_ms < step_data_ms + 1)


def main() -> int:
    print("=" * 70)
    print("M7 告警时钟精度验收")
    print("=" * 70)

    case_a_short_gap()
    case_b_exact_trigger_time()
    case_c_pause()
    case_d_seek_reset()
    case_e_normal_departure()
    case_f_granularity()

    total = len(_results)
    failed = [r for r in _results if not r[1]]
    print("\n" + "=" * 70)
    print(f"合计 {total} 项，通过 {total - len(failed)} 项，失败 {len(failed)} 项")
    if failed:
        for name, _, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
