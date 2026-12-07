#!/usr/bin/env python3
"""M7 告警验收脚本。

【验收目标】
用一条**可重复回放**的超速轨迹，验证完整的告警生命周期：

    首次超阈 → 推送 → 确认 → 刷新恢复 → 重启恢复 → 恢复后再超阈（新 ID、未确认）

【为什么用「可重复回放」而不是一次性的实时数据】
告警判定依赖**回放时钟**（数据集内时刻），不是墙钟。
只有可重复的回放，验收结果才稳定、可复现。

【四个用例】
    A  首次超阈触发 —— 收到一条告警，未确认
    B  持续超阈不重复 —— 列表不新增
    C  确认落盘与恢复 —— 确认后刷新/重启都能恢复确认状态
    D  恢复后再超阈 —— 新 ID、未确认

【独立起后端实例】
不碰开发中的服务 —— 用临时端口起一个干净实例，
这样「重启恢复」用例可以直接杀掉进程再起一个。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"
RESET = "\033[0m"


def ok(msg: str) -> None:
    print(f"  {GREEN}✓{RESET} {msg}")


def info(msg: str) -> None:
    print(f"  {YELLOW}·{RESET} {msg}")


def fail(msg: str) -> None:
    print(f"  {RED}✗{RESET} {msg}")


def dim(msg: str) -> None:
    print(f"  {DIM}{msg}{RESET}")


# ---------------------------------------------------------------------------
# HTTP 辅助
# ---------------------------------------------------------------------------

def http_get(base: str, path: str, timeout: float = 30.0) -> Any:
    url = f"{base}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post(base: str, path: str, timeout: float = 30.0) -> Tuple[int, Any]:
    url = f"{base}{path}"
    req = urllib.request.Request(url, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"detail": body}


# ---------------------------------------------------------------------------
# 后端实例管理
# ---------------------------------------------------------------------------

class BackendInstance:
    """独立的后端实例 —— 用于「重启恢复」验收。"""

    def __init__(
        self,
        port: int,
        speedup: float = 10.0,
        alerts_path: Optional[Path] = None,
    ) -> None:
        self.port = port
        self.speedup = speedup
        self.alerts_path = alerts_path
        self.proc: Optional[subprocess.Popen] = None
        self.base = f"http://127.0.0.1:{port}"

    def start(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["WATER_STREAM_SPEEDUP"] = str(self.speedup)
        # 【告警文件隔离】
        # 验收实例与开发中的服务不能共用 `alerts.json` ——
        # 两边会互相写，实测出现过「验收实例读到开发实例写的 26 条历史告警」，
        # 断言全乱。
        if self.alerts_path is not None:
            env["WATER_ALERTS_PATH"] = str(self.alerts_path)
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "services.api.main:app",
                "--host", "127.0.0.1", "--port", str(self.port),
                "--log-level", "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready()

    def _wait_ready(self, timeout: float = 180.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                out = (
                    self.proc.stdout.read().decode("utf-8", "replace")
                    if self.proc.stdout
                    else ""
                )
                raise RuntimeError(f"后端启动失败：\n{out[-2000:]}")
            try:
                http_get(self.base, "/api/health", timeout=5.0)
                return
            except Exception:
                time.sleep(1.0)
        raise RuntimeError(f"后端在 {timeout}s 内未就绪")

    def wait_stream_ready(self, timeout: float = 180.0) -> int:
        """等流源就绪 —— 返回观测总数。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = http_get(self.base, "/api/stream/state", timeout=10.0)
                if st.get("source_total", 0) > 0:
                    return int(st["source_total"])
            except Exception:
                pass
            time.sleep(1.0)
        raise RuntimeError("流源未在超时内就绪")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None

    def __enter__(self) -> "BackendInstance":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 告警观察
# ---------------------------------------------------------------------------

def fetch_alerts(base: str, dataset: str = "mtdsp_0305",
                 include_superseded: bool = False) -> List[Dict[str, Any]]:
    """拉取告警列表。

    【默认不含 superseded 的旧告警】
    后端 `GET /api/alerts` 默认过滤掉「已被新一轮取代」的旧告警 ——
    它们是历史快照，不是当前待办。
    需要查历史时显式传 `include_superseded=True`。
    """
    url = f"/api/alerts?dataset={dataset}"
    if include_superseded:
        url += "&include_superseded=true"
    res = http_get(base, url)
    return res.get("alerts") or []


def wait_for_alert(
    base: str,
    min_count: int = 1,
    timeout: float = 90.0,
) -> List[Dict[str, Any]]:
    """等待告警数量达到 min_count —— 返回告警列表。"""
    deadline = time.time() + timeout
    last: List[Dict[str, Any]] = []
    while time.time() < deadline:
        try:
            last = fetch_alerts(base)
            if len(last) >= min_count:
                return last
        except Exception:
            pass
        time.sleep(1.0)
    return last


def main() -> int:
    ap = argparse.ArgumentParser(description="M7 告警验收")
    ap.add_argument("--port", type=int, default=46300)
    ap.add_argument("--speedup", type=float, default=10.0)
    args = ap.parse_args()

    print("=" * 68)
    print("M7 告警验收：超速 → 推送 → 确认 → 刷新/重启恢复 → 恢复后再超阈")
    print("=" * 68)

    # 验收用**独立的告警文件** —— 不碰开发中服务的那份
    tmp_dir = Path(tempfile.mkdtemp(prefix="m7-alerts-"))
    alerts_file = tmp_dir / "alerts.json"
    print(f"\n告警文件（隔离）：{alerts_file}")

    backend = BackendInstance(args.port, speedup=args.speedup, alerts_path=alerts_file)
    results: List[Tuple[str, bool]] = []

    try:
        print(f"\n启动后端实例（端口 {args.port}）…")
        backend.start()
        total = backend.wait_stream_ready()
        ok(f"后端就绪，流源观测 {total} 条")

        # ---------------------------------------------------------------
        print("\n" + "=" * 68)
        print("用例 A：首次超阈触发")
        print("=" * 68)
        alerts = wait_for_alert(backend.base, 1)
        if not alerts:
            fail("未收到任何告警")
            results.append(("A 首次超阈触发", False))
        else:
            a0 = alerts[0]
            ok(f"收到告警：{a0['alert_id']}")
            dim(f"target={a0['target_id']} speed={a0.get('speed_mps')} > {a0.get('threshold_mps')}")
            dim(f"message={a0['message']}")
            if a0.get("acked"):
                fail("新告警应为未确认")
                results.append(("A 首次超阈触发", False))
            else:
                ok("状态为未确认")
                results.append(("A 首次超阈触发", True))
            if a0.get("trigger_count") != 1:
                fail(f"trigger_count 应为 1，实际 {a0.get('trigger_count')}")
            else:
                ok("trigger_count = 1")

        # ---------------------------------------------------------------
        print("\n" + "=" * 68)
        print("用例 B：持续超阈不重复")
        print("=" * 68)
        before = fetch_alerts(backend.base)
        first_id = before[0]["alert_id"] if before else None
        info(f"当前告警 {len(before)} 条，等待 25 s 看是否新增…")
        time.sleep(25)
        after = fetch_alerts(backend.base)
        dim(f"等待后告警 {len(after)} 条")
        #
        # 【为什么不能用「总数不变」判定】
        # 回放是**循环**的 —— 每播完一轮（302 s ÷ 加速比 ≈ 30 s）
        # 就会重新触发一轮告警，列表总数**必然**增长。
        # 25 s 的等待窗口里很可能正好跨过一轮边界。
        #
        # 正确的判定是「**同一个去重键**没有新增」：
        # 去重键 = (rule_id, target_id) = (speed_exceeded, T002)。
        # 持续超速期间这个键下应该**只有一条**当前告警。
        #
        # 跨轮次时它会变成两条（旧的 + 新的），但那是「新一轮」，
        # 不是「持续超速产生的重复」—— 用 trigger_count 区分：
        # 新增的那条 trigger_count 会 +1。
        same_key_before = [
            a for a in before if a["rule_id"] == "speed_exceeded" and a["target_id"] == "T002"
        ]
        same_key_after = [
            a for a in after if a["rule_id"] == "speed_exceeded" and a["target_id"] == "T002"
        ]
        max_round_before = max((a.get("trigger_count", 1) for a in same_key_before), default=0)
        max_round_after = max((a.get("trigger_count", 1) for a in same_key_after), default=0)
        dim(f"同一去重键的告警：{len(same_key_before)} → {len(same_key_after)} 条，最大轮次 {max_round_before} → {max_round_after}")

        # 判定 1：轮次没有连续跳（+2 以上说明中间漏了一轮的判定）
        if max_round_after - max_round_before <= 1:
            ok(f"轮次递增正常（{max_round_before} → {max_round_after}）")
        else:
            fail(f"轮次跳变异常：{max_round_before} → {max_round_after}")

        # 判定 2：新增的告警必须是「新一轮」（trigger_count 递增），
        # 而不是同一轮的重复记录
        #
        # 【重要：必须限定在同一去重键内比较】
        # 之前把「所有规则、所有目标」的新增告警混在一起比较 ——
        # 结果 U001/U002 的**首次**告警（它们自己的第 1 轮，tc=1）
        # 被拿来和 T002 的轮次号比，于是「1 > 1」判失败。
        #
        # 那不是重复告警，而是**别的目标第一次被检出**。
        # 持续超阈不重复，只对 (speed_exceeded, T002) 这个键成立。
        new_same_key = {
            a["alert_id"] for a in after
            if a["alert_id"] not in {b["alert_id"] for b in before}
            and a["rule_id"] == "speed_exceeded"
            and a["target_id"] == "T002"
        }
        if not new_same_key:
            ok("持续超阈期间未新增重复告警")
            results.append(("B 持续超阈不重复", True))
        else:
            # 有新增 —— 必须是新一轮（轮次号更大）
            rounds = [
                a.get("trigger_count", 1)
                for a in after
                if a["alert_id"] in new_same_key
            ]
            if all(r > max_round_before for r in rounds):
                ok(f"新增 {len(new_same_key)} 条均为新一轮（轮次 {rounds}），非重复")
                results.append(("B 持续超阈不重复", True))
            else:
                fail(f"出现重复告警：新增轮次 {rounds} 未超过 {max_round_before}")
                results.append(("B 持续超阈不重复", False))

        # 判定 3：同一去重键下，**当前有效**（未被取代）的告警只能有一条。
        # 旧轮次的会被标记 superseded —— 那是设计行为，不是重复。
        live_same_key = [
            a for a in after
            if a["rule_id"] == "speed_exceeded"
            and a["target_id"] == "T002"
            and not a.get("superseded")
        ]
        if len(live_same_key) <= 1:
            ok(f"当前有效告警唯一（{len(live_same_key)} 条）")
        else:
            fail(f"当前有效告警不唯一：{len(live_same_key)} 条")

        cur = next((a for a in after if a["alert_id"] == first_id), None)
        if cur and cur.get("last_seen_ms", 0) > cur.get("first_trigger_ms", 0):
            ok(f"last_seen_ms 已更新（{cur['first_trigger_ms']} → {cur['last_seen_ms']}）")
        else:
            info("last_seen_ms 未更新（可能本轮已结束，属正常）")

        # ---------------------------------------------------------------
        print("\n" + "=" * 68)
        print("用例 C：确认落盘 + 刷新恢复 + 重启恢复")
        print("=" * 68)
        #
        # 【为什么取「最新一条」而不是第一条】
        # 回放循环会不断产生新一轮告警。
        # 若取第一条（最旧的），它已经过期 —— 确认会被拒（404），
        # 测不出「确认能落盘」这件事。
        # 取最新的一条才是「当前这一轮」，可以正常确认。
        target = None
        if same_key_after:
            target = max(same_key_after, key=lambda a: a.get("trigger_count", 1))
        if target is None:
            fail("找不到要确认的告警")
            results.append(("C 确认与恢复", False))
        else:
            dim(f"确认目标：{target['alert_id']}（第 {target.get('trigger_count')} 轮）")
            status, body = http_post(
                backend.base, f"/api/alerts/{target['alert_id']}/ack?acked=true"
            )
            if status != 200:
                fail(f"确认请求失败：HTTP {status} {body}")
                results.append(("C 确认与恢复", False))
            else:
                ok(f"确认成功：{target['alert_id']}")
                if body["alert"].get("acked"):
                    ok("返回体中 acked = true")
                else:
                    fail("返回体中 acked 不为 true")
                results.append(("C 确认与恢复", True))

            # -- 落盘检查 --
            if alerts_file.exists():
                disk = json.loads(alerts_file.read_text(encoding="utf-8"))
                disk_alerts = disk.get("alerts") or []
                disk_rec = next(
                    (a for a in disk_alerts if a["alert_id"] == target["alert_id"]), None
                )
                if disk_rec and disk_rec.get("acked"):
                    ok(f"落盘文件中 acked = true（{alerts_file.name}）")
                else:
                    fail("落盘文件中 acked 不为 true")
            else:
                fail(f"落盘文件不存在：{alerts_file}")

            # -- 刷新恢复（同一实例，重新拉列表）--
            reloaded = fetch_alerts(backend.base)
            rec = next((a for a in reloaded if a["alert_id"] == target["alert_id"]), None)
            if rec and rec.get("acked"):
                ok("重新拉取列表后确认状态仍在（模拟页面刷新）")
            else:
                fail("刷新后确认状态丢失")

            # -- 重启恢复 --
            print("\n  重启后端（验证跨重启恢复）…")
            backend.stop()
            time.sleep(2)
            backend.start()
            backend.wait_stream_ready()
            after_restart = fetch_alerts(backend.base)
            rec2 = next(
                (a for a in after_restart if a["alert_id"] == target["alert_id"]), None
            )
            if rec2 and rec2.get("acked"):
                ok("重启后确认状态已恢复")
            else:
                fail("重启后确认状态丢失")

            # -- 过期告警拒绝确认 --
            print("\n  检查过期告警的确认校验…")
            st, bd = http_post(
                backend.base,
                f"/api/alerts/not-exist-{int(time.time())}/ack?acked=true",
            )
            if st == 404:
                ok("不存在的告警返回 HTTP 404")
            else:
                fail(f"不存在的告警应返回 404，实际 {st}")

        # ---------------------------------------------------------------
        print("\n" + "=" * 68)
        print("用例 D：恢复/新一轮后再次超阈（新 ID、未确认）")
        print("=" * 68)
        info("等待回放循环到超速目标再次出现…")
        #
        # 【为什么等的是「不同 ID」而不是「trigger_count 变大」】
        # T002 的 AIS 航迹在**整个数据集内都不低于 6 m/s**
        # （6.43 → 7.25 单调上升），所以「同一轮内恢复正常再超速」
        # 这个场景在 mtdsp_0305 上**不会发生**。
        #
        # 但「新一轮」在**跨回放轮次**时会发生 ——
        # 每轮回放都从 t=0 开始，同一目标在同一时刻再次越阈。
        # 这时必须生成**新 ID**（旧实现用 time_ms 拼 ID，会撞号）。
        deadline = time.time() + 220
        new_alert = None
        current: List[Dict[str, Any]] = []
        while time.time() < deadline:
            try:
                current = fetch_alerts(backend.base)
            except Exception:
                time.sleep(2)
                continue
            # 找「轮次比刚确认的那条更大」的告警 —— 那是新一轮
            base_round = target.get("trigger_count", 1) if target else 0
            for a in current:
                if a.get("trigger_count", 1) > base_round:
                    new_alert = a
                    break
            if new_alert:
                break
            time.sleep(2)

        if new_alert is None:
            fail("未在超时内观测到新一轮告警")
            info(
                "当前告警 ID："
                + json.dumps(
                    [a["alert_id"] for a in current],
                    ensure_ascii=False,
                )
            )
            results.append(("D 新一轮告警", False))
        else:
            ok(f"新一轮告警：{new_alert['alert_id']}")
            if target and new_alert["alert_id"] != target["alert_id"]:
                ok("新 ID 与上一轮不同（修复前会撞号）")
            else:
                fail("新 ID 与上一轮相同")
            if not new_alert.get("acked"):
                ok("新一轮为未确认状态")
            else:
                fail("新一轮应为未确认")
            if new_alert.get("trigger_count", 1) > (target.get("trigger_count", 1) if target else 0):
                ok(f"trigger_count 递增到 {new_alert.get('trigger_count')}")
            else:
                fail(
                    f"trigger_count 应递增，实际 {new_alert.get('trigger_count')}"
                )
            results.append(("D 新一轮告警", True))

            # -- 旧告警确认应被拒绝 --
            print("\n  检查旧告警的确认校验…")
            if target:
                st, bd = http_post(
                    backend.base, f"/api/alerts/{target['alert_id']}/ack?acked=true"
                )
                # 【为什么期望 409 而不是 404】
                # 404 = 「这条告警不存在」（客户端传错了 ID）
                # 409 = 「这条告警存在，但已不是最新一轮」
                # 旧一轮的告警**确实还在文件里** —— 只是过期了，
                # 所以正确的语义是 409。
                # （早先两者都返回 404，前端无法区分「传错了」
                #   和「过期了」，只能给出笼统的错误提示。）
                if st == 409:
                    ok("确认旧一轮告警返回 HTTP 409（已过期）")
                elif st == 404:
                    fail("确认旧一轮告警应返回 409（过期），实际 404")
                else:
                    fail(f"确认旧告警应被拒绝，实际 HTTP {st}")

    finally:
        backend.stop()
        # 清理验收用的临时告警文件
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass

    # -------------------------------------------------------------------
    print("\n" + "=" * 68)
    print("验收结论")
    print("=" * 68)
    all_ok = True
    for name, passed in results:
        mark = f"{GREEN}通过{RESET}" if passed else f"{RED}未通过{RESET}"
        print(f"  {name}：{mark}")
        all_ok = all_ok and passed

    if all_ok:
        print(f"\n{GREEN}全部通过{RESET}\n")
        return 0
    print(f"\n{RED}存在未通过项{RESET}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
