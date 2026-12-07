#!/usr/bin/env python3
"""诊断：权威时钟 vs 实际观测流位置 vs 源游标。

【为什么怀疑三者不同步】
丢失告警是按「权威回放时刻 - 最后观测时刻」判定的。
若权威时钟比观测流**快**，判定用的时间基准就偏了 ——
差值会被放大，看起来「目标比我实际观测到的更久没出现」。

【采什么】
每 1 秒同时取：
- `clock_ms`   —— 服务端权威回放时刻（tick 校准用的那个）
- `obs_ms`     —— WS 里收到的**最后一条观测**的 time_ms（真实数据位置）
- `cursor`     —— 服务端源游标
- `published`  —— 已发布观测数

三者两两之差就是偏差。

用法：
    PYTHONPATH=. python3 scripts/diag_clock_alignment.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = "http://127.0.0.1:8000"


def get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


async def sample(duration_s: float = 40.0) -> None:
    import websockets

    url = "ws://127.0.0.1:8000/api/stream?dataset=mtdsp_0305&t=0"
    print(f"{'墙钟s':>7} {'clock_ms':>9} {'obs_ms':>9} {'clock-obs':>10} "
          f"{'cursor':>7} {'pub':>7} {'Δcursor':>8}")
    print("-" * 66)

    prev_obs = -1
    prev_cursor = -1
    t0 = time.monotonic()
    async with websockets.connect(url, max_size=None) as ws:
        while time.monotonic() - t0 < duration_s:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            msg = json.loads(raw)
            if msg.get("type") != "observation":
                continue
            obs_ms = msg["data"]["time_ms"]
            if obs_ms < prev_obs:
                print("        ^ 观测时间回退 → 回放循环")
                prev_cursor = -1
            prev_obs = obs_ms

            try:
                st = get("/api/stream/state")
            except Exception:
                continue
            clock = st.get("time_ms", 0)
            cursor = st.get("source_cursor", 0)
            pub = st.get("observations_published", 0)
            d_cursor = cursor - prev_cursor
            prev_cursor = cursor
            print(f"{time.monotonic() - t0:>7.2f} {clock:>9} {obs_ms:>9} "
                  f"{clock - obs_ms:>10} {cursor:>7} {pub:>7} {d_cursor:>8}")


def main() -> int:
    print("等待回放源就绪…", end="", flush=True)
    for _ in range(400):
        try:
            st = get("/api/stream/state")
            if st.get("source_total", 0) > 0:
                break
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(3)
    print(" 就绪\n")
    asyncio.run(sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
