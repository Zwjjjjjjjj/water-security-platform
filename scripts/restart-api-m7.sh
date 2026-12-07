#!/usr/bin/env bash
# 重启开发后端（services.api.main 版）—— 本轮 M7 验收用。
#
# 【为什么不用 scripts/start-api.sh】
# 那个脚本跑的是 `api.main`（PYTHONPATH=services），是旧入口。
# 本轮 M7 的代码在 `services/api/` 下，用的是 `services.api.main`。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${API_PORT:-8000}"
HOST="${API_HOST:-0.0.0.0}"
LOG="${API_LOG:-/tmp/api_m7.log}"

cd "$ROOT"

echo "==> 停止旧进程"
pgrep -f "[u]vicorn services.api.main" | xargs -r kill -9 2>/dev/null || true
for _ in $(seq 1 20); do
  pgrep -f "[u]vicorn services.api.main" >/dev/null || break
  sleep 0.3
done

echo "==> 启动服务 ($HOST:$PORT)"
# 【为什么要 double-fork】
# 直接 `nohup ... &` 在这个容器里不保险 ——
# 外层 shell 退出时子进程会跟着被收走（实测启动后进程即消失）。
# 用 setsid 脱离会话 + 二次 fork，让它彻底脱离当前终端。
setsid bash -c "
  cd '$ROOT'
  export PYTHONPATH='$ROOT'
  exec python3 -m uvicorn services.api.main:app --host '$HOST' --port '$PORT'
" >>"$LOG" 2>&1 < /dev/null &
disown

echo "==> 等待就绪（冷组装约 130 秒）"
for i in $(seq 1 400); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    echo "✓ 服务已就绪：http://127.0.0.1:$PORT"
    exit 0
  fi
  sleep 0.5
done

echo "✗ 启动失败，日志尾部："
tail -30 "$LOG"
exit 1
