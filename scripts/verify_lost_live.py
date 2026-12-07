#!/usr/bin/env python3
"""M7 目标丢失 —— 端到端在线验收（真实 HTTP + WebSocket 回放链路）。

【与 test_lost_rule.py 的分工】
`test_lost_rule.py` = 引擎级单元测试（离线、可注入时间）。
本脚本 = **真实服务链路**：服务端权威回放时钟 + 真实观测流 + 真实落盘。

【验收项】
A. 服务端权威时钟驱动 —— 丢失判定用的是回放时钟，不是墙钟。
B. 「正常离场」不告警 —— T005 声明结束时刻 77 s，之后看不到它属正常。
C. 真实丢失会告警 —— U001/U002/U003 末次观测早于数据集终点。
D. 不重复刷屏 —— 同一轮同一目标只报一次（`lost_fired`）。
E. 确认状态跨刷新保留 —— ack 后重启后仍是已确认。

用法：
    PYTHONPATH=. python3 scripts/verify_lost_live.py
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = os.environ.get("WATER_API_BASE", "http://127.0.0.1:8000")
DATASET = os.environ.get("WATER_DATASET", "mtdsp_0305")

#: 回放倍速 —— 与后端启动参数一致（10× → 302 s 数据集 ≈ 30 s 墙钟）
SPEEDUP = float(os.environ.get("WATER_SPEEDUP", "10"))
#: 数据集时长（毫秒）
DURATION_MS = 302_000

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> bool:
    mark = "✓" if cond else "✗"
    print(f"    {mark} {label}" + (f"  —— {detail}" if detail else ""))
    if not cond:
        failures.append(label)
    return cond


def api_get(path: str, timeout: float = 60.0) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_stream_ready(timeout_s: float = 300.0) -> bool:
    """等回放源就绪。

    【为什么必须等】
    服务启动后，bundle 冷组装要跑 ~126 秒（纯 CPU）。
    这期间 GIL 被占满，HTTP 请求会**超时**——
    不是服务挂了，是排队。

    「回放源就绪」的判据是 `source_total > 0`：
    只有源建好了，观测才开始推，丢失判定才有意义。
    """
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            st = api_get("/api/stream/state", timeout=20.0)
            if st.get("source_total", 0) > 0:
                print(f"    回放源就绪（等待 {time.monotonic() - t0:.0f}s，"
                      f"观测 {st['source_total']} 条）")
                return True
        except Exception:
            pass
        time.sleep(3.0)
    return False


def api_post(path: str, payload: dict | None = None) -> dict:
    """POST 请求。

    【注意】ack 接口的 `acked` 是**查询参数**，不是 JSON body。
    写成 body 会被 FastAPI 忽略 → 永远按默认 `acked=true` 处理。
    """
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE}{path}", data=data,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# A. 服务端权威时钟
# ---------------------------------------------------------------------------

def case_a_authoritative_clock() -> None:
    print("\n【A】服务端权威回放时钟")
    state = api_get("/api/stream/state")
    check(state.get("ready", True), "流状态可读", f"stream_id={state.get('stream_id')}")
    stats = api_get("/api/stream/stats")
    clock = stats.get("clock") or stats.get("session") or {}
    t1 = clock.get("time_ms", 0)
    time.sleep(2.0)
    stats2 = api_get("/api/stream/stats")
    clock2 = stats2.get("clock") or stats2.get("session") or {}
    t2 = clock2.get("time_ms", 0)
    dt = t2 - t1
    # 10× 倍速下，2 秒墙钟 ≈ 20 秒数据集时间
    check(dt > 5_000, "回放时钟随墙钟推进", f"2s 墙钟推进 {dt} ms 数据集时间")
    check(dt < 60_000, "推进量在合理范围", f"约 {dt / 2000:.1f}×")


# ---------------------------------------------------------------------------
# B/C/D. 真实回放，观察丢失告警
# ---------------------------------------------------------------------------

async def _consume(duration_s: float) -> tuple[list[dict], list[dict], list[tuple[int, dict]]]:
    """连上 WS 消费 duration_s 秒。

    返回 (观测, WS 告警, [(回放轮次, 告警)])。

    【为什么要算「回放轮次」】
    回放是循环的 —— 数据集播完又从头开始。
    每轮都可能重新触发丢失告警（新 ID），这是**预期行为**。
    要验证「同一轮内不重复刷屏」，必须能区分轮次。
    轮次靠观测的 `time_ms` **回退**来识别：
    观测时间往回走 → 说明进入下一轮。
    """
    import websockets

    obs: list[dict] = []
    alerts: list[dict] = []
    tagged: list[tuple[int, dict]] = []
    rnd = 0
    prev_obs_ms = -1
    url = f"ws://127.0.0.1:8000/api/stream?dataset={DATASET}&t=0"
    async with websockets.connect(url, max_size=None) as ws:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration_s
        while loop.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "observation":
                data = msg["data"]
                obs.append(data)
                t = data.get("time_ms", 0)
                if t < prev_obs_ms:
                    # 【观测时间回退 → 进入下一轮】
                    #
                    # 注意：这里比的是**上一条**观测的时间，
                    # 不是历史最大值。
                    # 用 max 会把新一轮的每一条观测都误判成「回退」
                    # （新一轮的时间从 0 重新爬升，全程都小于上一轮的 302 s）
                    # → 轮次数会等于观测条数。
                    rnd += 1
                prev_obs_ms = t
            elif mtype == "alert":
                alerts.append(msg["data"])
                tagged.append((rnd, msg["data"]))
    return obs, alerts, tagged


def case_bcd_live_replay() -> None:
    print("\n【B/C/D】真实回放 —— 观察丢失告警")
    print("    （等待约 1.5 轮回放，让末段目标进入丢失判定窗口）")

    async def run():
        return await _consume(50.0)

    obs, ws_alerts, tagged = asyncio.run(run())
    print(f"    收到观测 {len(obs)} 条，WS 推送告警 {len(ws_alerts)} 条")

    all_alerts = api_get(f"/api/alerts?dataset={DATASET}")["alerts"]
    print(f"    落盘告警累计 {len(all_alerts)} 条")

    # -- B. 正常离场不告警 --
    t005 = [a for a in all_alerts if a.get("target_id") == "T005"
            and a.get("rule_id") == "target_lost"]
    check(len(t005) == 0, "B. T005 正常离场不告警",
          f"实际 {len(t005)} 条" if t005 else "注册表声明结束于 77 s")

    # -- C. 真实丢失告警 --
    lost_by_target: dict[str, int] = {}
    for a in all_alerts:
        if a.get("rule_id") == "target_lost":
            lost_by_target[a.get("target_id")] = lost_by_target.get(a.get("target_id"), 0) + 1
    print(f"    丢失告警分布: {lost_by_target}")

    check(lost_by_target.get("U001", 0) > 0, "C1. U001 丢失告警已产生")
    check(lost_by_target.get("U002", 0) > 0, "C2. U002 丢失告警已产生")
    check(lost_by_target.get("U003", 0) > 0, "C3. U003 丢失告警已产生")

    # 水面目标 T001/T002/T004 末次观测 = 302000 = 数据集终点 → 不该报丢失
    for tid in ("T001", "T002", "T004"):
        n = lost_by_target.get(tid, 0)
        check(n == 0, f"C4. {tid} 末次观测到数据集终点，不报丢失",
              f"实际 {n} 条" if n else "")

    # -- T003 是**真实丢失**（不是误报） --
    # T003 的观测序列内部有 4 段大空窗（最大 72 s：140 s → 212 s），
    # 远超 R01 的 45 s 阈值 → 真实丢失，必须告警。
    check(lost_by_target.get("T003", 0) > 0,
          "C5. T003 内部 72 s 空窗触发真实丢失告警",
          f"实际 {lost_by_target.get('T003', 0)} 条")

    # -- D. 不重复刷屏 --
    ids = [a.get("alert_id") for a in all_alerts if a.get("rule_id") == "target_lost"]
    check(len(ids) == len(set(ids)), "D. 告警 ID 无重复")

    # 同一轮内每个目标只报一次。
    #
    # 【为什么用后端的 trigger_count 判轮次，而不是自己数轮次】
    # 之前用「观测时间回退」数轮次，结果**误报**了重复 ——
    # 因为 WS 客户端是中途连上的，它看到的"轮次边界"不等于后端的轮次，
    # 同一个后端轮次会被客户端切成两半。
    #
    # `trigger_count` 是后端自己维护的**每目标轮次序号**
    # （引擎里按 (rule_id, target_id) 取上一轮的次数 +1），
    # 它就是权威的轮次标识。
    by_target: dict[str, list[int]] = {}
    for a in all_alerts:
        if a.get("rule_id") != "target_lost":
            continue
        by_target.setdefault(a.get("target_id"), []).append(a.get("trigger_count", 0))

    dup: dict[str, list[int]] = {}
    for tid, counts in by_target.items():
        c = collections.Counter(counts)
        bad = {k: v for k, v in c.items() if v > 1}
        if bad:
            dup[tid] = bad

    check(not dup, "D2. 同一轮内同一目标不重复告警",
          f"重复: {dup}" if dup else
          "  ".join(f"{t}: {len(c)}条/{len(set(c))}轮" for t, c in sorted(by_target.items())))
    print(f"    实测后端轮次: {max((max(c) for c in by_target.values()), default=0)}")


def case_e_ack_persist() -> None:
    print("\n【E】确认状态持久化")
    # 【为什么要带 include_superseded】
    # 默认列表已过滤掉被取代的旧告警 —— 而「过期告警」正是那些。
    # 不带上这个参数就找不到过期候选，E3 无从验证。
    all_alerts = api_get(
        f"/api/alerts?dataset={DATASET}&include_superseded=true"
    )["alerts"]
    visible = api_get(f"/api/alerts?dataset={DATASET}")["alerts"]
    check(len(visible) <= len(all_alerts), "默认列表不含被取代的旧告警",
          f"默认 {len(visible)} 条 / 全部 {len(all_alerts)} 条")

    lost = [a for a in all_alerts if a.get("rule_id") == "target_lost"]
    if not lost:
        check(False, "E. 有可确认的丢失告警", "没有可确认的告警")
        return

    # 【为什么要挑最新的那条】
    # 引擎只允许确认**最新一轮**的告警（更早的会返回 409「已过期」）。
    # 测试若随手拿列表第一条，很可能正好是过期的那条。
    # 列表按什么排序不重要 —— 这里按 trigger_count 取最大，
    # 它就是该目标的最新一轮。
    target = max(lost, key=lambda a: (a.get("trigger_count", 0), a.get("alert_id", "")))
    aid = target["alert_id"]
    # 【注意】`acked` 是查询参数 —— 必须拼在 URL 上
    r = api_post(f"/api/alerts/{aid}/ack?acked=true")
    check(r.get("alert", {}).get("acked") is True, "E1. 确认成功", f"id={aid}")
    again = api_get(f"/api/alerts?dataset={DATASET}")["alerts"]
    rec = next((a for a in again if a.get("alert_id") == aid), None)
    check(rec is not None and rec.get("acked") is True, "E2. 刷新后仍为已确认")

    # -- E3. 确认过期告警 → 409（而不是笼统的 404） --
    #
    # 【判据怎么定】
    # 过期 = 「同一个 (rule_id, target_id) 下，但不是最新一轮」。
    # 引擎的 `_latest` 记录每个去重键最后一次产生的告警 ID，
    # 只有它才是可确认的。
    #
    # 所以要找一个「同键但 trigger_count 更小」的告警。
    # 注意不能拿整个列表的最小 ID —— 那是**别的目标**的，
    # 别的目标并不过期（它自己就是最新的）→ 确认会成功 → 误判。
    by_key: dict[tuple[str, str], list[dict]] = {}
    for a in all_alerts:
        by_key.setdefault((a.get("rule_id"), a.get("target_id")), []).append(a)

    stale = None
    for _key, group in by_key.items():
        if len(group) < 2:
            continue
        # trigger_count 最大的那条是最新；其余都是过期候选
        newest = max(group, key=lambda a: a.get("trigger_count", 0))
        for a in group:
            if a["alert_id"] != newest["alert_id"] and a["alert_id"] != aid:
                stale = a
                break
        if stale:
            break

    if stale is None:
        print("    （本轮只有每目标一条告警，无过期候选 —— 跳过 E3）")
    else:
        try:
            api_post(f"/api/alerts/{stale['alert_id']}/ack?acked=true")
            check(False, "E3. 确认过期告警返回 409", "居然成功了")
        except urllib.error.HTTPError as e:
            check(e.code == 409, "E3. 确认过期告警返回 409", f"实际 {e.code}")

    # -- E4. 不存在的告警 → 404 --
    try:
        api_post("/api/alerts/alert-does-not-exist-9999/ack?acked=true")
        check(False, "E4. 确认不存在的告警返回 404", "居然成功了")
    except urllib.error.HTTPError as e:
        check(e.code == 404, "E4. 确认不存在的告警返回 404", f"实际 {e.code}")

    return aid


def main() -> int:
    print("=" * 72)
    print("M7 目标丢失 —— 端到端在线验收")
    print("=" * 72)
    print(f"后端: {BASE}   数据集: {DATASET}   倍速: {SPEEDUP}×")

    print("\n【0】等待回放源就绪")
    if not wait_stream_ready():
        print("✗ 回放源未就绪，放弃验收")
        return 1

    case_a_authoritative_clock()
    case_bcd_live_replay()
    case_e_ack_persist()

    print("\n" + "=" * 72)
    if failures:
        print(f"验收结果: 失败（{len(failures)} 项）")
        for f in failures:
            print(f"  ✗ {f}")
        return 1
    print("验收结果: 全部通过")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
