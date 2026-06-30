#!/usr/bin/env bash
# hl-btc-hodl 每日只读对账日报:对齐邻仓 btc-hodl 的 reconcile 推送范式。
# READ-ONLY —— 只读本地 FSM + HL 账户真值做对账,绝不下单、绝不改状态。
# stdout 是 cron 友好的对账卡(songshu 网关 no_agent 任务逐字转发 Telegram)。
# 与引擎不同:引擎稳态静默,但日报哪怕「✅ reconciled」也要发 —— 作为每日存活心跳。
# 每天 12:00 HKT 跑一次。
set -euo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate

# 防重叠锁:独立锁文件,与 15m 引擎 / 1m watcher 互不干扰;
# 非阻塞拿锁,拿不到(极少:上一次还没拉完 K 线)就跳过本次 tick。
LOCK_FILE="${DAILY_REPORT_LOCK:-/tmp/hl-btc-hodl_daily_report.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "[hodl-report] previous run still active; skipping this cron tick"
    exit 0
fi

python -m bot.daily_report "$@"
