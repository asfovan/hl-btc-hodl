#!/usr/bin/env bash
# 历史 unhedge_2x split watcher；base 生产必须保持 paused，且不能传 --execute。
# 仅研究环境用于快轮询实盘 1x 永续多腿是否已被盘中 naked_stop 平掉,
# 若已平且存档 stop 订单终态确认触发,则秒级补空——实际补空委托主引擎 run_once,
# 与 15m 引擎共用同一套 split/记账/落库实现,零语义漂移。
#
# 推荐以每分钟 cron(songshu 网关 + 内置 cron,HKT)启动一次,每次运行 ~53s,内部每 5s 轮询。
# 外层独立 flock 防 watcher 自身重叠;Python 内部每次轮询还会短暂拿 state_engine 共用锁,
# 避免与 15m 主引擎同时写库/下单(拿不到就跳过本轮)。
set -uo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate

mkdir -p logs
LOG="logs/split_watcher.log"
LOCK_FILE="${SPLIT_WATCHER_LOCK:-/tmp/hl-btc-hodl_split_watcher.lock}"
POLL="${SPLIT_WATCHER_POLL_SECONDS:-5}"
RUN_SECONDS="${SPLIT_WATCHER_RUN_SECONDS:-53}"

exec 201>"$LOCK_FILE"
if ! flock -n 201; then
    exit 0
fi

ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
out="$(python -m bot.split_watcher --loop --poll-seconds "$POLL" --run-seconds "$RUN_SECONDS" --quiet-idle "$@" 2>&1)"; rc=$?
printf '== %s (rc=%s poll=%ss run=%ss) ==\n%s\n\n' "$ts" "$rc" "$POLL" "$RUN_SECONDS" "$out" >> "$LOG"

# stdout 仅转发非空事件(completed/error)。平静轮询不刷屏。
if [ -n "$out" ]; then
    printf '%s\n' "$out"
fi
exit "$rc"
