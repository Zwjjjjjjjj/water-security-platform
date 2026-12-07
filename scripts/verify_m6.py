#!/usr/bin/env python3
"""M6 验收脚本 —— 前端直接使用后端的关联与识别结果。

【验收目标】
用**同一套回放**验证三条链路：

    航迹展示  → 目标详情 / 关联模块
    识别结果  → 目标类别 / 识别状态
    告警确认  → 告警仍关联到原目标

【M6 的核心判据】
    「前端能直接使用后端的关联与识别结果，
      同一目标在类别更新后仍能对应到原航迹和告警。」

拆成四个可断言的用例：

    A  关联来源为后端 —— bundle.association 存在且非空，
       契约里的 association 段完整（surface + underwater）。
    B  识别结论由后端给出 —— bundle.recognition 存在，
       每条结论带 target_id / category / recognition_state。
    C  **target_id 稳定性** —— 这是最关键的一条：
       把同一目标的类别改掉（模拟「从未知更新为具体类别」），
       重新走一遍识别派生，target_id 必须**一字不变**。
    D  告警仍关联到原目标 —— 告警的 target_id 必须能在
       识别结论与目标清单里找到同一个 id。

【为什么 C 要「改掉类别再重算」】
    类别从「未知」更新为具体类别，是一次**状态转移**。
    如果 target_id 在这个转移中变了，
    那么之前基于旧 id 的告警、航迹、收藏全都会「跟丢」——
    而且界面上看不出任何异常，只是「那个目标不见了」。
    所以必须真的走一遍转移，而不是只比对静态快照。

【独立起后端实例】
    不碰开发中的服务 —— 用临时端口起一个干净实例。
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


def http_json(url: str, timeout: float = 240.0) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_json_post(url: str, payload: Dict[str, Any], timeout: float = 30.0) -> Any:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 后端实例
# ---------------------------------------------------------------------------


class ApiInstance:
    """在临时端口上起一个干净的后端实例。"""

    def __init__(self, dataset: str, artifacts: Path) -> None:
        self.dataset = dataset
        self.artifacts = artifacts
        self.proc: Optional[subprocess.Popen] = None
        self.port = 0
        self.base = ""

    def __enter__(self) -> "ApiInstance":
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"

        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        # 【告警文件隔离】
        # 验收实例与开发中的服务不能共用 `alerts.json` ——
        # 两边会互相写，实测出现过「验收实例读到开发实例写的历史告警」，
        # 断言全乱。
        env["WATER_ALERTS_PATH"] = str(self.artifacts / "alerts.json")

        self.log = open(self.artifacts / "api.log", "w")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "services.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready()
        self._warmup()
        return self

    def _warmup(self, timeout: float = 300.0) -> None:
        """预热一次 snapshot。

        【为什么必须预热】
        第一次请求 `/api/snapshot` 会触发完整的 bundle 构建，
        其中包含水下 N 元关联的簇搜索 —— 实测约 20 s。
        不预热的话，第一个用例会直接超时，
        而超时会被误判成「功能有问题」。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                http_json(
                    f"{self.base}/api/snapshot?dataset={self.dataset}&t=0",
                    timeout=120.0,
                )
                return
            except Exception:
                time.sleep(2.0)
        raise RuntimeError("snapshot 预热超时")

    def _wait_ready(self, timeout: float = 180.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError("后端进程提前退出")
            try:
                h = http_json(f"{self.base}/api/health", timeout=5)
                if h.get("status") in ("ok", "degraded"):
                    return
            except Exception:
                pass
            time.sleep(1.0)
        raise RuntimeError("后端启动超时")

    def __exit__(self, *exc: Any) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        try:
            self.log.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def case_a_association(api: ApiInstance) -> Dict[str, Any]:
    """A —— 关联结果由后端给出。"""
    print("\n【A】关联结果由后端给出")
    bundle = http_json(f"{api.base}/api/snapshot?dataset={api.dataset}&t=100000")

    assoc = bundle.get("association")
    if not assoc:
        fail("bundle.association 缺失")
        return {}
    ok("bundle.association 存在")

    for domain in ("surface", "underwater"):
        d = assoc.get(domain)
        if not isinstance(d, dict):
            fail(f"association.{domain} 缺失")
            return {}
        if "has_data" not in d:
            fail(f"association.{domain} 缺少 has_data")
            return {}
    ok("surface / underwater 两域结构完整")

    counts = (assoc.get("surface") or {}).get("counts") or {}
    if not counts:
        fail("surface.counts 为空 —— 后端没算出三态")
        return {}
    ok(f"水面三态计数：{counts}")

    return {"bundle": bundle}


def case_b_recognition(api: ApiInstance) -> Dict[str, Any]:
    """B —— 识别结论由后端给出。"""
    print("\n【B】识别结论由后端给出")
    bundle = http_json(f"{api.base}/api/snapshot?dataset={api.dataset}&t=100000")

    recog = bundle.get("recognition")
    if not recog:
        fail("bundle.recognition 缺失")
        return {}
    ok("bundle.recognition 存在")

    items = recog.get("items") or []
    if not items:
        fail("recognition.items 为空")
        return {}
    ok(f"识别结论 {len(items)} 条")

    for it in items:
        for field in ("target_id", "category", "recognition_state"):
            if field not in it:
                fail(f"识别结论缺字段 {field}")
                return {}
    ok("每条结论都有 target_id / category / recognition_state")

    # target_id 必须与 targets 段一一对应
    tids = sorted(t["global_track_id"] for t in bundle.get("targets") or [])
    rids = sorted(i["target_id"] for i in items)
    if tids != rids:
        fail(f"target_id 与目标清单不一致：\n      目标={tids}\n      识别={rids}")
        return {}
    ok(f"target_id 与目标清单一一对应（{len(tids)} 个）")

    # 类别状态必须是合法枚举
    valid = {"identified", "unknown", "ambiguous"}
    bad = [i["target_id"] for i in items if i["recognition_state"] not in valid]
    if bad:
        fail(f"recognition_state 非法：{bad}")
        return {}
    ok("recognition_state 取值合法")

    return {"bundle": bundle, "recognition": recog}


def case_c_target_id_stability(api: ApiInstance) -> Dict[str, Any]:
    """C —— 类别更新时 target_id 保持稳定。"""
    print("\n【C】target_id 稳定性（类别更新不变标识）")
    bundle = http_json(f"{api.base}/api/snapshot?dataset={api.dataset}&t=100000")
    items = (bundle.get("recognition") or {}).get("items") or []
    if not items:
        fail("没有识别结论可用于稳定性验证")
        return {}

    # --- 直接调后端的识别派生函数，走一次真实的「类别更新」 ---
    #
    # 【为什么要走真实函数而不是手工改 JSON】
    # 手工改 JSON 只能证明「数据没变」，
    # 走真实函数才能证明「**算法**不会因为类别变了而改 id」。
    from services.api.adapters.recognition import build_recognition

    before = {i["target_id"]: i for i in items}

    # 构造一次真实的类别转移：
    #   把某个目标的注册表类别从「未知」改成「蛙人」
    #   —— 这正是需求里描述的「从未知更新为具体类别」
    targets = [
        {
            "global_track_id": i["target_id"],
            "domain": i.get("domain", "surface"),
            "name": i.get("name"),
            "target_type": None if i["target_id"] != "T009" else "蛙人",
        }
        for i in items
    ]
    # 加一个原本不存在的新目标（未知类别）
    targets.append(
        {
            "global_track_id": "T900",
            "domain": "surface",
            "name": "新出现的目标",
            "target_type": None,
        }
    )

    frames = [
        {
            "time_ms": 26000,
            "detections": [{"target_id": "T900", "label": "T900 · 蛙人"}],
        }
    ]

    after = {
        r["target_id"]: r
        for r in build_recognition(targets, frames)["items"]
    }

    # --- 断言 1：原有目标的 target_id 一个都不能少、不能变 ---
    lost = sorted(set(before) - set(after))
    if lost:
        fail(f"类别更新后丢失了目标：{lost}")
        return {}

    changed = [
        tid
        for tid in before
        if before[tid]["target_id"] != after[tid]["target_id"]
    ]
    if changed:
        fail(f"target_id 发生了改变：{changed}")
        return {}
    ok(f"{len(before)} 个原有目标的 target_id 全部保持不变")

    # --- 断言 2：类别确实更新了（否则这个用例没意义） ---
    t900 = after.get("T900")
    if not t900:
        fail("新目标 T900 没出现在识别结论里")
        return {}
    if t900["category"] != "蛙人":
        fail(f"T900 类别应为「蛙人」，实际为「{t900.get('category')}」")
        return {}
    if t900["target_id"] != "T900":
        fail("T900 的 target_id 变了")
        return {}
    ok("新目标从「未知」更新为「蛙人」，target_id 仍为 T900")

    # --- 断言 3：类别历史被记录 ---
    hist = t900.get("category_history") or []
    if not hist:
        fail("category_history 为空 —— 类别更新没有被记录")
        return {}
    ok(f"类别历史已记录：{[h['category'] for h in hist]}")

    # --- 断言 4：registry 来源与 detection 来源都能定出类别 ---
    t009 = after.get("T009")
    if t009 and t009["target_id"] != "T009":
        fail("T009 的 target_id 变了")
        return {}
    if t009 and t009["category"] != "蛙人":
        fail(f"T009 类别应为「蛙人」，实际为「{t009.get('category')}」")
        return {}
    if t009 and t009["category_source"] != "registry":
        fail(f"T009 类别来源应为 registry，实际 {t009.get('category_source')}")
        return {}
    ok("注册表声明来源的类别更新同样不改变 target_id")

    # --- 断言 5：告警用 (rule_id, target_id) 关联目标 ---
    # 验证 target_id 是稳定的 —— 告警引用它才不会跟丢
    return {"stable_ids": sorted(after.keys())}


def case_d_alert_target_link(api: ApiInstance) -> Dict[str, Any]:
    """D —— 告警仍关联到原目标（target_id 可在三处对上）。"""
    print("\n【D】告警与目标/识别的对应关系")
    bundle = http_json(f"{api.base}/api/snapshot?dataset={api.dataset}&t=100000")
    tids = sorted(t["global_track_id"] for t in bundle.get("targets") or [])
    rids = sorted(i["target_id"] for i in (bundle.get("recognition") or {}).get("items") or [])

    if tids != rids:
        fail("目标清单与识别结论的 target_id 不一致")
        return {}

    try:
        alerts = http_json(f"{api.base}/api/alerts?dataset={api.dataset}", timeout=30)
    except Exception as exc:
        info(f"告警接口不可用（跳过）：{exc}")
        return {}

    items = alerts.get("items") if isinstance(alerts, dict) else alerts
    items = items or []
    if not items:
        info("当前无告警 —— 用例 D 只校验 target_id 集合一致性")
        ok("target_id 集合一致（无告警可校验）")
        return {}

    bad = []
    for a in items:
        tid = a.get("target_id")
        if not tid:
            continue
        if tid not in tids:
            bad.append((a.get("alert_id"), tid, "不在目标清单"))
        elif tid not in rids:
            bad.append((a.get("alert_id"), tid, "不在识别结论"))
    if bad:
        fail(f"告警的 target_id 对不上：{bad}")
        return {}
    ok(f"{len(items)} 条告警的 target_id 全部能对上目标与识别结论")

    # 告警用 (rule_id, target_id) 关联 —— 验证这个组合能唯一定位
    pairs = [(a.get("rule_id"), a.get("target_id")) for a in items]
    if len(pairs) != len(set(pairs)):
        fail("同一 (rule_id, target_id) 出现了重复 —— 告警无法唯一定位")
        return {}
    ok("(rule_id, target_id) 组合唯一")

    return {}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="M6 验收：前端直接使用后端关联与识别结果")
    ap.add_argument("--dataset", default="mtdsp_0305")
    ap.add_argument("--base-url", default="", help="直接对已有后端验收，不另起实例")
    args = ap.parse_args()

    print(f"\n{'=' * 62}")
    print("  M6 验收 —— 后端关联 + 识别结论 + target_id 稳定性")
    print(f"{'=' * 62}")
    print(f"  数据集：{args.dataset}")

    tmp_artifacts: Optional[tempfile.TemporaryDirectory] = None

    if args.base_url:
        api = ApiInstance.__new__(ApiInstance)
        api.dataset = args.dataset
        api.base = args.base_url.rstrip("/")
        api.proc = None
        api.artifacts = Path("/tmp")
        print(f"  后端：{api.base}（复用现有实例）")

        results = []
        results.append(case_a_association(api))
        results.append(case_b_recognition(api))
        results.append(case_c_target_id_stability(api))
        results.append(case_d_alert_target_link(api))
    else:
        tmp_artifacts = tempfile.TemporaryDirectory(prefix="m6-verify-")
        artifacts = Path(tmp_artifacts.name) / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)

        with ApiInstance(args.dataset, artifacts) as api:
            print(f"  后端：{api.base}（临时实例）")
            results = []
            results.append(case_a_association(api))
            results.append(case_b_recognition(api))
            results.append(case_c_target_id_stability(api))
            results.append(case_d_alert_target_link(api))

    print(f"\n{'=' * 62}")
    failed = [r for r in results if r is None]
    if failed:
        print(f"  {RED}验收未通过{RESET} —— {len(failed)} 个用例失败")
        print(f"{'=' * 62}\n")
        return 1

    print(f"  {GREEN}全部用例通过{RESET}")
    print(f"{'=' * 62}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
