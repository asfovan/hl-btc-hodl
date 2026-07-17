#!/usr/bin/env bash
# Historical same-main-account ETH cross Overlay watcher. Production has
# strategy.overlay.enable=false and keeps its no_agent task paused. This runner
# remains for tests/research and must return disabled before constructing live
# runtime when invoked with the committed production config.
#
# Three locks: wrapper anti-overlap, Python watcher anti-overlap, and the shared
# BTC-main/ETH-Overlay account lock (default state_engine lock). The two watcher
# locks must differ from each other; the shared account lock intentionally matches
# scripts/run_state_engine.sh so BTC and ETH never mutate the shared margin pool
# concurrently.
set -uo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate

mkdir -p logs
LOG="logs/overlay_watcher.log"
LOCK_FILE="${OVERLAY_WRAPPER_LOCK:-/tmp/hl-btc-hodl_overlay_watcher.lock}"
POLL="${OVERLAY_WATCHER_POLL_SECONDS:-5}"
RUN_SECONDS="${OVERLAY_WATCHER_RUN_SECONDS:-55}"

exec 201>"$LOCK_FILE"
if ! flock -n 201; then
    exit 0
fi

ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
out="$(python -m bot.overlay_watcher --loop --poll-seconds "$POLL" --run-seconds "$RUN_SECONDS" --quiet-idle "$@" 2>&1)"; rc=$?
printf '== %s (rc=%s poll=%ss run=%ss) ==\n%s\n\n' "$ts" "$rc" "$POLL" "$RUN_SECONDS" "$out" >> "$LOG"

if [ -n "$out" ]; then
    printf '%s\n' "$out"
fi
exit "$rc"
