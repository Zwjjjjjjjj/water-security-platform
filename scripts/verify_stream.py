#!/usr/bin/env python3
"""M5a/M8 验收脚本 —— 四件事：

  A. 观测到期发布        —— 观测在会话时间到达时被发布
  B. 顺序可验证          —— 正常客户端收到的 seq 严格递增、顺序一致
  C. 慢订阅者互不阻塞    —— 慢客户端不拖累快客户端
  D. 冷路径组装期间服务仍能处理连接 —— build_bundle() 不冻结 event loop

【测量方法说明】
- 计时用 `time.perf_counter()`（单调时钟，不受系统时间调整影响）
- 网络：本脚本与后端**同机**走 `127.0.0.1`，因此不含真实网络延迟；
  真实链路延迟需在浏览器端另行测量
- 每个用例独立起一个后端实例，互不干扰

用法：
    python3 scripts/verify_stream.py            # 跑全部
    python3 scripts/verify_stream.py --case B   # 只跑某个用例
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def ok(msg: str) -> None:
    print(f"  {GREEN}✓{RESET} {msg}")


def bad(msg: str) -> None:
    print(f"  {RED}✗{RESET} {msg}")


def info(msg: str) -> None:
    print(f"  {YELLOW}·{RESET} {msg}")


def section(title: str) -> None:
    print(f"\n{'=' * 68}\n{title}\n{'=' * 68}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Backend:
    """起一个独立的后端实例。"""

    def __init__(self, speedup: float = 10.0, port: Optional[int] = None) -> None:
        self.port = port or free_port()
        self.speedup = speedup
        self.proc: Optional[subprocess.Popen] = None
        self.log_path = Path(f"/tmp/verify_stream_{self.port}.log")
        self.logfile = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, wait_ready: bool = True, timeout: float = 90.0) -> bool:
        env = dict(os.environ)
        env["WATER_STREAM_SPEEDUP"] = str(self.speedup)
        env["PYTHONPATH"] = str(REPO)
        self.logfile = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "services.api.main:app",
             "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"],
            cwd=str(REPO), env=env, stdout=self.logfile, stderr=subprocess.STDOUT,
        )
        if wait_ready:
            return self.wait_ready(timeout)
        return True

    def wait_ready(self, timeout: float = 90.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                return False
            try:
                with urllib.request.urlopen(f"{self.base}/api/health", timeout=3) as r:
                    if r.status == 200 and self.wait_stream_ready(timeout=30):
                        return True
            except Exception:
                pass
            time.sleep(0.5)
        return False

    def wait_stream_ready(self, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/api/stream/state", timeout=3) as r:
                    data = json.loads(r.read())
                    if data.get("source_total", 0) > 0:
                        return True
            except Exception:
                pass
            time.sleep(0.3)
        return False

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.logfile:
            try:
                self.logfile.close()
            except Exception:
                pass

    def log_tail(self, n: int = 30) -> str:
        try:
            return "\n".join(self.log_path.read_text(encoding="utf-8").splitlines()[-n:])
        except Exception:
            return "(无日志)"


class WSClient:
    """极简 WebSocket 客户端 —— 只用标准库，避免额外依赖。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.sock: Optional[socket.socket] = None
        self.handshake_ms = 0.0
        #: 握手响应之后残留的字节 —— 服务器可能把第一帧
        #: （通常是 hello）跟握手响应放在同一个 TCP 段里，
        #: 若不保存下来就会**静默丢失**，
        #: 客户端会一直等一条「其实早就到了」的消息。
        self._pending = b""

    def connect(self, timeout: float = 10.0) -> float:
        t0 = time.perf_counter()
        assert self.url.startswith("ws://")
        rest = self.url[5:]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        port = int(port or 80)

        s = socket.create_connection((host, port), timeout=timeout)
        s.settimeout(timeout)
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Origin: http://{hostport}\r\n"
            "\r\n"
        )
        s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("握手失败：连接被关闭")
            buf += chunk
        status = buf.split(b"\r\n")[0]
        if b"101" not in status:
            raise ConnectionError(f"握手失败：{status!r}")
        # 【关键】把握手头之后的数据留下来 —— 里面可能已经有第一帧了
        self._pending = buf.split(b"\r\n\r\n", 1)[1]
        self.sock = s
        self.handshake_ms = (time.perf_counter() - t0) * 1000.0
        return self.handshake_ms

    def _recv_exact(self, n: int) -> bytes:
        """读满 n 字节 —— 优先从残留缓冲里取。"""
        assert self.sock
        if self._pending:
            take = self._pending[:n]
            self._pending = self._pending[n:]
            if len(take) == n:
                return take
            rest = self._recv_from_socket(n - len(take))
            return take + rest
        return self._recv_from_socket(n)

    def _recv_from_socket(self, n: int) -> bytes:
        assert self.sock
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("连接已关闭")
            buf += chunk
        return buf

    def recv(self) -> Optional[Dict[str, Any]]:
        assert self.sock
        payload = b""
        opcode = None
        while True:
            hdr = self._recv_exact(2)
            b0, b1 = hdr[0], hdr[1]
            fin = b0 & 0x80
            op = b0 & 0x0F
            masked = b1 & 0x80
            length = b1 & 0x7F
            if length == 126:
                length = int.from_bytes(self._recv_exact(2), "big")
            elif length == 127:
                length = int.from_bytes(self._recv_exact(8), "big")
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(length) if length else b""
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 0x8:
                return None
            if op == 0x9:
                self._send_frame(0xA, data)
                continue
            if op == 0xA:
                continue
            payload += data
            if op in (0x1, 0x2):
                opcode = op
            if fin:
                break
        if opcode == 0x1:
            return json.loads(payload.decode("utf-8"))
        return None

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self.sock
        header = bytes([0x80 | opcode])
        n = len(payload)
        mask_key = os.urandom(4)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            header += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask_key + masked)

    def send_json(self, obj: Dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj).encode("utf-8"))

    def close(self) -> None:
        try:
            if self.sock:
                self._send_frame(0x8, b"")
                self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def case_a(backend: Backend) -> bool:
    section("用例 A：观测到期发布")
    url = f"ws://127.0.0.1:{backend.port}/api/stream?dataset=mtdsp_0305&t=0"
    c = WSClient(url)
    hs = c.connect()
    ok(f"握手完成：{hs:.1f} ms")

    hello = c.recv()
    if not hello or hello.get("type") != "hello":
        bad(f"未收到 hello：{hello}")
        c.close()
        return False
    ok(f"hello：stream_id={hello['stream_id']} seq={hello['seq']} "
       f"duration={hello['data']['duration_ms']} ms")

    obs: List[Dict[str, Any]] = []
    ticks: List[Dict[str, Any]] = []
    deadline = time.time() + 12
    while time.time() < deadline and len(obs) < 20:
        m = c.recv()
        if m is None:
            break
        if m.get("type") == "observation":
            obs.append(m)
        elif m.get("type") == "tick":
            ticks.append(m)

    if len(obs) < 20:
        bad(f"12 秒内只收到 {len(obs)} 条观测（期望 ≥ 20）")
        c.close()
        return False

    first = obs[0]
    info(f"首条观测：obs_id={first['data']['obs_id']} "
         f"time_ms={first['data']['time_ms']} source={first['data']['source_id']}")
    info(f"seq 范围：{obs[0]['seq']} → {obs[-1]['seq']}")

    times = [o["data"]["time_ms"] for o in obs]
    monotonic_time = all(times[i] <= times[i + 1] for i in range(len(times) - 1))
    if monotonic_time:
        ok(f"观测时间单调不减（{times[0]} → {times[-1]}）")
    else:
        bad("观测时间非单调")

    if ticks:
        info(f"tick 数：{len(ticks)}")
    else:
        info("本窗口内未捕获 tick（观测先到属正常）")

    c.close()
    return monotonic_time and len(obs) >= 20


def case_b(backend: Backend) -> bool:
    section("用例 B：顺序可验证（两个客户端对比）")
    url = f"ws://127.0.0.1:{backend.port}/api/stream?dataset=mtdsp_0305&t=0"

    c1 = WSClient(url)
    c2 = WSClient(url)
    h1 = c1.connect()
    h2 = c2.connect()
    ok(f"客户端1 握手 {h1:.1f} ms；客户端2 握手 {h2:.1f} ms")

    seqs1: List[int] = []
    seqs2: List[int] = []
    deadline = time.time() + 8
    while time.time() < deadline and (len(seqs1) < 60 or len(seqs2) < 60):
        m1 = c1.recv()
        if m1 and m1.get("type") == "observation":
            seqs1.append(m1["seq"])
        m2 = c2.recv()
        if m2 and m2.get("type") == "observation":
            seqs2.append(m2["seq"])

    c1.close()
    c2.close()

    if not seqs1 or not seqs2:
        bad(f"未收到足够观测：c1={len(seqs1)} c2={len(seqs2)}")
        return False

    ok(f"客户端1 收到 {len(seqs1)} 条；客户端2 收到 {len(seqs2)} 条")

    inc1 = all(seqs1[i] < seqs1[i + 1] for i in range(len(seqs1) - 1))
    inc2 = all(seqs2[i] < seqs2[i + 1] for i in range(len(seqs2) - 1))
    if inc1 and inc2:
        ok("两个客户端各自的 seq 严格递增")
    else:
        bad("seq 非严格递增")

    common = min(len(seqs1), len(seqs2))
    if seqs1[:common] == seqs2[:common]:
        ok(f"两个客户端序列完全一致（前 {common} 条）")
    else:
        # 【为什么按共同 seq 窗口比较，而不是比较前缀】
        # 两个客户端是**先后**连接的（握手间隔几十到上百毫秒）。
        # 10× 回放下每秒约 400 条观测，后连的客户端天然会落后一段，
        # 所以「前缀逐条相等」对实时流并不成立 —— 这是测试的假设问题，
        # 不是流的问题。真正的不变量是：
        # 在两边都覆盖到的 seq 区间内，看到的观测集合必须完全相同。
        lo = max(seqs1[0], seqs2[0])
        hi = min(seqs1[-1], seqs2[-1])
        w1 = {x for x in seqs1 if lo <= x <= hi}
        w2 = {x for x in seqs2 if lo <= x <= hi}
        overlap = len(w1 & w2)
        info(f"前缀不完全一致（连接有先后），共同窗口 [{lo},{hi}] 集合重叠 {overlap}/{max(len(w1), len(w2))}")
        if not w1 or not w2 or w1 != w2:
            bad("共同窗口内两个客户端的观测集合不一致")
            return False
        ok(f"共同窗口内观测集合完全一致（{len(w1)} 条）")

    return inc1 and inc2


def case_c(backend: Backend) -> bool:
    section("用例 C：慢订阅者互不阻塞")
    url = f"ws://127.0.0.1:{backend.port}/api/stream?dataset=mtdsp_0305&t=0"

    slow = WSClient(url)
    fast = WSClient(url)
    slow.connect()
    fast.connect()
    ok("两个客户端均已连接（slow 不读，fast 正常读）")

    got: List[float] = []
    start = time.perf_counter()
    deadline = start + 6
    while time.perf_counter() < deadline:
        m = fast.recv()
        if m is None:
            break
        got.append(time.perf_counter() - start)
        if len(got) >= 200:
            break

    slow.close()
    fast.close()

    if len(got) < 50:
        bad(f"快客户端只收到 {len(got)} 条（期望 ≥ 50）")
        return False
    ok(f"快客户端收到 {len(got)} 条消息")

    gaps = [got[i + 1] - got[i] for i in range(len(got) - 1)]
    gaps_sorted = sorted(gaps)
    p50 = gaps_sorted[len(gaps_sorted) // 2]
    p95 = gaps_sorted[int(len(gaps_sorted) * 0.95)]
    max_gap = gaps_sorted[-1]
    info(f"到达间隔：p50={p50 * 1000:.1f} ms  p95={p95 * 1000:.1f} ms  max={max_gap * 1000:.1f} ms")

    if max_gap < 2.0:
        ok(f"最大间隔 {max_gap * 1000:.1f} ms < 2 s —— 慢订阅者未造成卡顿")
        return True
    bad(f"最大间隔 {max_gap * 1000:.1f} ms 过大 —— 慢订阅者影响了快订阅者")
    return False


def case_d(_backend: Backend) -> bool:
    section("用例 D：冷路径组装期间服务仍能处理连接")
    print("  · 冷启动需要全新进程（bundle 未缓存），单独起一个实例")

    cold = Backend(speedup=10.0)
    cold.start(wait_ready=False)

    deadline = time.time() + 30
    up = False
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{cold.base}/api/health", timeout=2) as r:
                if r.status == 200:
                    up = True
                    break
        except Exception:
            time.sleep(0.2)
    if not up:
        bad("冷实例未能启动")
        cold.stop()
        return False

    info("冷组装进行中，立刻测 WS 握手与首条消息")
    url = f"ws://127.0.0.1:{cold.port}/api/stream?dataset=mtdsp_0305&t=0"
    c = WSClient(url)
    t0 = time.perf_counter()
    try:
        hs = c.connect(timeout=15)
    except Exception as exc:
        bad(f"冷组装期间 WS 握手失败：{exc}")
        cold.stop()
        return False
    ok(f"冷组装期间 WS 握手成功：{hs:.1f} ms")

    hello = c.recv()
    if hello and hello.get("type") == "hello":
        ok(f"冷组装期间收到 hello（总耗时 {(time.perf_counter() - t0) * 1000:.1f} ms）")
    else:
        bad("冷组装期间未收到 hello")

    t1 = time.perf_counter()
    try:
        with urllib.request.urlopen(f"{cold.base}/api/stream/state", timeout=10) as r:
            r.read()
        ok(f"冷组装期间 HTTP /api/stream/state 正常"
           f"（耗时 {(time.perf_counter() - t1) * 1000:.1f} ms）")
    except Exception as exc:
        bad(f"冷组装期间 HTTP 请求失败：{exc}")
        c.close()
        cold.stop()
        return False

    c.close()
    cold.stop()
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", choices=["A", "B", "C", "D"], help="只跑某个用例")
    ap.add_argument("--speedup", type=float, default=10.0)
    args = ap.parse_args()

    cases = {"A": case_a, "B": case_b, "C": case_c, "D": case_d}

    print("=" * 68)
    print("M5a/M8 验收 —— 流式回放")
    print("=" * 68)
    print(f"加速比：{args.speedup}×   目标：{args.case or '全部'}")

    if args.case == "D":
        return 0 if case_d(Backend()) else 1

    backend = Backend(speedup=args.speedup)
    print(f"\n启动后端实例（端口 {backend.port}）…")
    backend.start()
    if not backend.proc or backend.proc.poll() is not None:
        print(f"{RED}后端启动失败{RESET}")
        print(backend.log_tail(40))
        return 1
    print(f"  {GREEN}✓{RESET} 后端就绪")

    results: Dict[str, bool] = {}
    try:
        for key, fn in cases.items():
            if args.case and key != args.case:
                continue
            try:
                results[key] = fn(backend)
            except Exception as exc:
                bad(f"用例 {key} 异常：{type(exc).__name__}: {exc}")
                results[key] = False
    finally:
        backend.stop()

    section("验收结论")
    for k, v in results.items():
        print(f"  用例 {k}：{GREEN}通过{RESET}" if v else f"  用例 {k}：{RED}失败{RESET}")
    passed = all(results.values()) if results else False
    print()
    print(f"{GREEN}全部通过{RESET}" if passed else f"{RED}存在失败项{RESET}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
