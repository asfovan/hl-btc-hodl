#!/usr/bin/env bash
# hl-btc-hodl unhedge_2x 状态机引擎:评估一次,按 config 走 report_only / mainnet。
# stdout 是 cron 友好的播报(songshu 网关 no_agent 任务逐字转发 Telegram)。
# 每 15m 跑一次;NAKED_LONG<->HEDGED 转移按日线 EMA21 在引擎内自判,无 1h 再平衡。
set -euo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate

# 防重叠锁:逐币拉 K 线 + 慢市/429 退避时单轮可能超过 cron 周期;
# 非阻塞拿锁,拿不到就跳过本次 tick(避免重复下单)。
LOCK_FILE="${STATE_ENGINE_LOCK:-/tmp/hl-btc-hodl_state_engine.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "[hodl] previous run still active; skipping this cron tick"
    exit 0
fi

python -m bot.state_engine "$@"
