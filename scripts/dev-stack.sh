#!/usr/bin/env bash
# 一键起栈：算法服务 + 前端 dev server。
#
# 【为什么需要这个脚本】
# 之前要「随时能打开浏览器」得手动做三件事：
#   1. 起后端（`scripts/start-api.sh`）
#   2. 起前端（`cd apps/es-big-screen && npx vite`）
#   3. 记住端口、确认隧道转发
# 任何一步漏了，浏览器就是打不开的。
#
# 这个脚本把 1+2 合成一条命令，且**后端带看门狗**（掉了自动拉起）。
#
# 【用法】
#   ./scripts/dev-stack.sh            # 起后端 + 前端
#   ./scripts/dev-stack.sh api        # 只起后端
#   ./scripts/dev-stack.sh web        # 只起前端
#   ./scripts/dev-stack.sh status     # 看状态
#   ./scripts/dev-stack.sh stop       # 全停
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
API_PORT="${API_PORT:-8000}"
API_HOST="${API_HOST:-0.0.0.0}"
WEB_PORT="${WEB_PORT:-3021}"
WEB_HOST="${WEB_HOST:-0.0.0.0}"

start_api() {
  echo "==> 算法服务 (:$API_PORT)"
  "$ROOT/scripts/api-watchdog.sh" daemon
}

start_web() {
  echo "==> 前端 dev server (:$WEB_PORT)"
  cd "$ROOT/apps/es-big-screen"
  # 【为什么要前台跑】
  # Vite 必须把端口写进它的 stdout，Cursor 的 `vscode.tunnel-forwarding`
  # 靠扫描这个输出来发现端口并建立客户端侧代理。
  # 之前把输出重定向到文件（`> /tmp/vite.log`），隧道就再也发现不了端口了 ——
  # 表现为「容器内 curl 正常，但浏览器打不开」。
  # 所以这里**不重定向、不 nohup**，让它占住当前终端。
  exec npx vite --host "$WEB_HOST" --port "$WEB_PORT"
}

status() {
  printf "  后端 %s: " "http://127.0.0.1:$API_PORT"
  curl -fsS --max-time 3 "http://127.0.0.1:$API_PORT/api/health" >/dev/null 2>&1 \
    && echo "健康" || echo "不健康"
  printf "  前端 %s: " "http://127.0.0.1:$WEB_PORT"
  curl -fsS --max-time 3 "http://127.0.0.1:$WEB_PORT/" >/dev/null 2>&1 \
    && echo "可达" || echo "不可达"
}

case "${1:-all}" in
  api)   start_api ;;
  web)   start_web ;;
  all)   start_api; start_web ;;
  status) status ;;
  stop)
    "$ROOT/scripts/api-watchdog.sh" stop || true
    pkill -f "vite --host" 2>/dev/null || true
    echo "✓ 已停止"
    ;;
  *) echo "用法: $0 {all|api|web|status|stop}" >&2; exit 2 ;;
esac
