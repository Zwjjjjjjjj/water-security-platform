#!/usr/bin/env python3
"""模拟 `StreamManager` 的回放循环，定位丢失告警的重复触发。

【为什么模拟而不是在线观察】
在线回放里，观测线程、tick 线程、告警线程三者交织，
同一个现象复现一次要等 2 分钟，且看不到**每次判定**的输入。

这里把 manager 的两条循环（观测生产 + tick）按同样的逻辑**单线程**跑一遍，
并记录每一次 `check_lost(current_time)` 的时间与产出。
这样重复触发的根因能一眼看到。

【模拟的保真度】
- 回放源：`ReplaySource.from_bundle`（真实数据）
- 观测发布 → `engine.observe_lost(obs)`（真实引擎）
- tick 判定 → `engine.check_lost(clock_time, registry_ends)`（真实引擎）
- 循环边界：`source.reset()` + `clock.reset(0)` + `engine.reset_replay_state()`

差别只在时间推进方式：
线上是墙钟×加速比，这里用**固定步长**模拟（更快、更可复现）。

用法：
    PYTHONPATH=. python3 scripts/sim_replay_loop.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.api.cache import build_cached  # noqa: E402
from services.api.stream.replay_source import ReplaySource  # noqa: E402

DURATION_MS = 302_000
TICK_STEP_MS = 1_000          # 每次 tick 推进的数据集时间
SPEEDUP = 10.0                # 与线上一致


class FakeStore:
    """内存存储 —— 不污染真实 alerts.json。"""

    def __init__(self):
        self.records = {}

    def get(self, alert_id):
        return self.records.get(alert_id)

    def list_alerts(self):
        return list(self.records.values())

    def upsert(self, rec, critical=False):
        self.records[rec.alert_id] = rec

    def ack(self, alert_id, acked=True):
        rec = self.records.get(alert_id)
        if rec:
            rec.acked = acked
        return rec

    def stats(self):
        return {}


def main() -> int:
    from services.api.alerts.engine import AlertEngine

    print("=" * 74)
    print("模拟回放循环 —— 定位丢失告警重复触发")
    print("=" * 74)

    bundle = build_cached("mtdsp_0305", 0)
    source = ReplaySource.from_bundle("mtdsp_0305", bundle, speedup=SPEEDUP)
    engine = AlertEngine(FakeStore(), _rules())
    engine._id_seq = 0

    registry_ends = {
        "T001": 302000, "T002": 302000, "T003": 302000, "T004": 302000,
        "T005": 77000, "U001": 302000, "U002": 302000, "U003": 302000,
    }

    clock_ms = 0
    round_no = 0
    produced_log: list[tuple[int, int, str, str, int]] = []

    while round_no < 3:
        print(f"\n--- 第 {round_no} 轮 ---")
        # 观测线程：按时间切片
        cursor = 0
        obs = source.observations
        while True:
            # tick 推进到下一个刻度
            next_tick = clock_ms + TICK_STEP_MS
            # 把 [clock_ms, next_tick) 内的观测全部喂进去
            while cursor < len(obs) and obs[cursor].time_ms <= next_tick:
                engine.observe_lost(obs[cursor])
                cursor += 1
            clock_ms = next_tick
            recs = engine.check_lost(clock_ms, registry_ends)
            for rec in recs:
                produced_log.append(
                    (round_no, clock_ms, rec.target_id, rec.alert_id, rec.last_seen_ms)
                )
                print(f"    告警 @clock={clock_ms:>7} target={rec.target_id} "
                      f"id={rec.alert_id} last_seen={rec.last_seen_ms}")
            if cursor >= len(obs):
                break

        # 循环边界：终点判定 → 重置
        recs = engine.check_lost(DURATION_MS, registry_ends)
        for rec in recs:
            produced_log.append(
                (round_no, DURATION_MS, rec.target_id, rec.alert_id, rec.last_seen_ms)
            )
            print(f"    终点判定 @clock={DURATION_MS} target={rec.target_id} "
                  f"id={rec.alert_id} last_seen={rec.last_seen_ms}")

        source.reset()
        engine.reset_replay_state()
        clock_ms = 0
        round_no += 1

    print("\n" + "=" * 74)
    print("汇总（按产生顺序）")
    print("=" * 74)
    for r, c, t, aid, ls in produced_log:
        print(f"  轮{r} clock={c:>7} {t:<6} {aid} last_seen={ls}")

    # 每轮每个目标各计一次
    per_round: dict[tuple[int, str], int] = {}
    for r, _c, t, _a, _l in produced_log:
        per_round[(r, t)] = per_round.get((r, t), 0) + 1
    dup = {k: v for k, v in per_round.items() if v > 1}
    print(f"\n每轮每目标计数: {per_round}")
    print(f"重复: {dup if dup else '无'}")
    return 1 if dup else 0


def _rules():
    from services.api.alerts.engine import AlertEngine
    return AlertEngine.load_rules(ROOT / "config" / "alert_rules.json")


if __name__ == "__main__":
    raise SystemExit(main())
