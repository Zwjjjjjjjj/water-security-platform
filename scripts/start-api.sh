#!/usr/bin/env bash
# 启动 / 重启 算法服务（开发用）
#
# 【为什么单独写脚本】
# 直接在 shell 里 `pkill` + `nohup` 有竞态：
# pkill 刚结束、setsid 还没 fork 完，下一条命令就查不到端口。
# 脚本里加了等待与健康检查轮询。
set -euo pipefail

# 【路径怎么算】
# 本脚本在 `<repo>/scripts/start-api.sh`，仓库根就是 `..`。
# （写 `../..` 会算到 /root —— services 目录根本不在那儿，
#   症状是 uvicorn 报 "No module named 'api'"，很有迷惑性。）
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${API_PORT:-8000}"
HOST="${API_HOST:-127.0.0.1}"
LOG="${API_LOG:-/tmp/water-security-api.log}"

cd "$ROOT"

echo "==> 停止旧进程"
pkill -f "uvicorn api.main" 2>/dev/null || true
for _ in $(seq 1 20); do
  pgrep -f "uvicorn api.main" >/dev/null || break
  sleep 0.3
done

echo "==> 启动服务 ($HOST:$PORT)"
# 【为什么这样写】
# `env VAR=... setsid nohup cmd &` 这条组合在容器里会让 setsid 丢掉
# 环境变量（表现为 uvicorn 报 "No module named 'api'"，
# 而同样的命令前台跑完全正常 —— 极难排查）。
#
# 改用最朴素的写法：`env` 注入变量 → nohup 脱离终端 → & 后台 → disown。
# nohup 本身就够用了（它会忽略 SIGHUP），不必再套 setsid。
env PYTHONPATH="$ROOT/services${PYTHONPATH:+:$PYTHONPATH}" \
  nohup python3 -m uvicorn api.main:app \
  --host "$HOST" --port "$PORT" \
  > "$LOG" 2>&1 < /dev/null &
disown

echo "==> 等待就绪"
for i in $(seq 1 40); do
  if curl -fsS "http://$HOST:$PORT/api/health" >/dev/null 2>&1; then
    echo "✓ 服务已就绪：http://$HOST:$PORT"
    echo "  文档：http://$HOST:$PORT/api/docs"
    exit 0
  fi
  sleep 0.5
done

echo "✗ 启动失败，日志尾部："
tail -30 "$LOG"
exit 1
