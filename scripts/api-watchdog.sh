#!/usr/bin/env bash
# 算法服务守护脚本 —— 保证 FastAPI 随时在跑。
#
# 【为什么需要它】
# 之前的做法是「手动跑一次 `start-api.sh`」，于是：
#   · 容器/会话重启后，后端就没了 → 前端永久显示「算法服务不可用」；
#   · 后端进程意外退出（OOM、依赖报错）→ 没人拉起它。
# 用户看到的现象就是「浏览器打不开」—— 其实前端活着，是后端死了。
#
# 【为什么不用 systemd】
# 本环境是容器，PID 1 是平台的 bash entrypoint，
# `systemctl is-system-running` 返回 `offline` —— systemd 不可用。
# 也没有 crontab。
# 所以用「**看门狗循环 + profile 钩子**」：
#   · `scripts/api-watchdog.sh`  —— 循环检查健康端点，掉了就拉起；
#   · `/etc/profile.d/` 钩子       —— 每次 SSH 登录自动启动看门狗。
#
# 【为什么还要提供 systemd unit】
# 真实交付环境（甲方机房 / K8s）会用 systemd 或 K8s，
# `deploy/` 下给了现成的 unit 文件，直接用即可，不必再写一遍。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${API_PORT:-8000}"
HOST="${API_HOST:-0.0.0.0}"
LOG="${API_LOG:-/tmp/water-security-api.log}"
WATCHDOG_LOG="${API_WATCHDOG_LOG:-/tmp/water-security-api-watchdog.log}"
PIDFILE="${API_PIDFILE:-/tmp/water-security-api.pid}"

export PYTHONPATH="$ROOT/services${PYTHONPATH:+:$PYTHONPATH}"
export API_HOST="$HOST"
export API_PORT="$PORT"
export API_LOG="$LOG"

cd "$ROOT"

# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------
# 【为什么用 /api/health 而不是「端口能连」】
# 端口通不代表服务能用 —— 预热没完成时进程活着但数据还没就绪。
# `/api/health` 会返回 `default_dataset`，那才是真正可用的标志。
healthy() {
  curl -fsS --max-time 3 "http://127.0.0.1:$PORT/api/health" 2>/dev/null \
    | grep -q '"default_dataset"'
}

# ---------------------------------------------------------------------------
# 启动后端
# ---------------------------------------------------------------------------
start_api() {
  echo "[$(date '+%F %T')] 启动 API ($HOST:$PORT)" >> "$WATCHDOG_LOG"
  # 【为什么不用 setsid】
  # `env VAR=... setsid nohup cmd &` 在这个容器里会让 setsid 丢掉环境变量
  # （表现为 uvicorn 报 "No module named 'api'"，而同一条命令前台跑完全正常）。
  # 改用最朴素的：env 注入 → nohup 脱离终端 → & 后台 → disown。
  env PYTHONPATH="$ROOT/services${PYTHONPATH:+:$PYTHONPATH}" \
    nohup python3 -m uvicorn api.main:app \
    --host "$HOST" --port "$PORT" \
    > "$LOG" 2>&1 < /dev/null &
  echo $! > "$PIDFILE"
  disown 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 看门狗主循环
# ---------------------------------------------------------------------------
watchdog_loop() {
  # 已有看门狗在跑就不重复启动
  local me=$$
  if [ -f "$PIDFILE.watchdog" ]; then
    local other
    other="$(cat "$PIDFILE.watchdog" 2>/dev/null || echo)"
    if [ -n "$other" ] && [ "$other" != "$me" ] && kill -0 "$other" 2>/dev/null; then
      return 0
    fi
  fi
  echo "$me" > "$PIDFILE.watchdog"

  echo "[$(date '+%F %T')] 看门狗启动 (pid=$me)" >> "$WATCHDOG_LOG"

  while true; do
    if healthy; then
      sleep 10
      continue
    fi

    # 不健康 → 先看进程是否还在；在但没就绪 → 可能是预热中，先宽限
    if pgrep -f "uvicorn api.main" >/dev/null 2>&1; then
      sleep 10
      continue
    fi

    echo "[$(date '+%F %T')] 健康检查失败，重新拉起" >> "$WATCHDOG_LOG"
    start_api

    # 等待就绪（预热约 20s，给 60s）
    for _ in $(seq 1 60); do
      if healthy; then
        echo "[$(date '+%F %T')] API 已恢复" >> "$WATCHDOG_LOG"
        break
      fi
      sleep 1
    done
    sleep 5
  done
}

case "${1:-daemon}" in
  daemon)
    # 后台跑看门狗
    nohup "$0" loop >> "$WATCHDOG_LOG" 2>&1 < /dev/null &
    disown 2>/dev/null || true
    # 【为什么不在这里直接 start_api】
    # 看门狗循环自己会在发现服务不健康时拉起。
    # 若这里也拉一次，两条路径会同时执行 start_api → 起两个 uvicorn 抢端口
    # （实测已复现：日志里出现连续两条「启动 API」）。
    # 所以这里只等看门狗去做。
    for _ in $(seq 1 30); do
      if healthy; then break; fi
      sleep 1
    done
    echo "✓ 看门狗已启动，日志：$WATCHDOG_LOG"
    ;;
  loop)
    watchdog_loop
    ;;
  stop)
    pkill -f "uvicorn api.main" 2>/dev/null || true
    if [ -f "$PIDFILE.watchdog" ]; then
      kill "$(cat "$PIDFILE.watchdog")" 2>/dev/null || true
      rm -f "$PIDFILE.watchdog"
    fi
    echo "✓ 已停止"
    ;;
  status)
    if healthy; then
      echo "✓ API 健康：$HOST:$PORT"
    else
      echo "✗ API 不健康"
      exit 1
    fi
    ;;
  *)
    echo "用法: $0 {daemon|loop|stop|status}" >&2
    exit 2
    ;;
esac
