#!/usr/bin/env bash
# 检查正在运行的开发后端**是否比代码新**。
#
# 【为什么需要这个】
# 改完代码后，如果忘了重启后端，进程会一直跑着旧代码 ——
# 而现象是「代码明明改了却没效果」，极难排查。
#
# 本轮就踩过一次：
#   进程启动于 20:14:47，提交于 20:18:22 —— 进程比提交早 4 分钟。
#   表现为前端看到「同一目标两条告警」，我一度以为取代策略没生效，
#   实际只是进程没重启。
#
# 【判定口径】
# 比较「进程启动时刻」与「代码目录里最新文件的修改时刻」。
# 进程更早 → 代码比进程新 → 需要重启。
#
# 用法：
#   bash scripts/check-backend-stale.sh          # 只报告
#   bash scripts/check-backend-stale.sh --fix   # 报告并自动重启
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${API_PORT:-8000}"
LOG="${API_LOG:-/tmp/api_m7.log}"
PATTERN="[u]vicorn services.api.main"
FIX=0
[ "${1:-}" = "--fix" ] && FIX=1

cd "$ROOT"

# -- 后端在跑吗 -----------------------------------------------------------
PIDS="$(pgrep -f "$PATTERN" || true)"
if [ -z "$PIDS" ]; then
  echo "后端未运行。"
  if [ "$FIX" = "1" ]; then
    echo "==> 启动后端"
    bash "$ROOT/scripts/restart-api-m7.sh"
  else
    echo "提示：运行 scripts/restart-api-m7.sh 启动，或加 --fix 自动处理。"
  fi
  exit 0
fi

# -- 进程启动时刻（取最早的） ----------------------------------------------
# 用 /proc/<pid>/stat 的 starttime 换算成墙钟时间。
# 比 `ps -o lstart=` 稳 —— 不依赖 ps 的格式，也不受时区影响。
PROC_START=""
for pid in $PIDS; do
  [ -r "/proc/$pid/stat" ] || continue
  # stat 字段 22 = starttime（自开机起的时钟滴答）
  st_ticks="$(awk '{print $22}' "/proc/$pid/stat" 2>/dev/null || true)"
  [ -z "$st_ticks" ] && continue
  # 换算：启动墙钟 = 开机墙钟 + starttime / CLK_TCK
  uptime_s="$(awk '{print $1}' /proc/uptime)"
  start_epoch="$(awk -v up="$uptime_s" -v t="$st_ticks" 'BEGIN{printf "%.0f", systime() - up + t/100.0}')"
  if [ -z "$PROC_START" ] || [ "$start_epoch" -lt "$PROC_START" ]; then
    PROC_START="$start_epoch"
    PROC_PID="$pid"
  fi
done

if [ -z "$PROC_START" ]; then
  echo "无法读取进程启动时刻（PID: $PIDS）—— 跳过检查。"
  exit 0
fi

# -- 代码最新修改时刻 ------------------------------------------------------
# 只看后端源码目录 —— 前端改动由 Vite HMR 生效，不需要重启后端。
CODE_NEWEST="$(find "$ROOT/services/api" -type f -name '*.py' -printf '%T@\n' 2>/dev/null | sort -rn | head -1 | cut -d. -f1)"
[ -z "$CODE_NEWEST" ] && CODE_NEWEST=0

# 配置文件也算 —— 改阈值不重启同样不生效
CONF_NEWEST="$(find "$ROOT/config" -type f -name '*.json' -printf '%T@\n' 2>/dev/null | sort -rn | head -1 | cut -d. -f1)"
[ -n "$CONF_NEWEST" ] && [ "$CONF_NEWEST" -gt "$CODE_NEWEST" ] && CODE_NEWEST="$CONF_NEWEST"

PROC_HUMAN="$(date -d "@$PROC_START" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "epoch=$PROC_START")"
CODE_HUMAN="$(date -d "@$CODE_NEWEST" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "epoch=$CODE_NEWEST")"

echo "后端进程 : PID $PROC_PID  启动于 $PROC_HUMAN"
echo "代码最后改动 : $CODE_HUMAN"

if [ "$CODE_NEWEST" -gt "$PROC_START" ]; then
  DELTA=$((CODE_NEWEST - PROC_START))
  echo "✗ 代码比进程新 ${DELTA}s —— 跑的是旧代码，需要重启。"
  if [ "$FIX" = "1" ]; then
    echo "==> 自动重启"
    bash "$ROOT/scripts/restart-api-m7.sh"
  else
    echo "提示：运行 scripts/restart-api-m7.sh，或用 --fix 自动重启。"
  fi
  exit 1
fi

echo "✓ 进程与代码同步（进程不早于代码）。"
exit 0
