#!/usr/bin/env bash
# Historical/research-only independent overlay watcher. Production config keeps
# it disabled; live mode also requires a recent main-engine FSM heartbeat.
# Intended for a per-minute songshu
# no_agent cron; the inner loop polls every few seconds and exits before the
# next cron fire.
#
# Two-level locking (mirrors run_split_watcher.sh): this wrapper takes its OWN
# anti-overlap lock; the Python loop takes a DIFFERENT lock (OVERLAY_WATCHER_LOCK,
# default /tmp/hl-btc-hodl_overlay.lock). They MUST be different files — flock is
# per open file description, so sharing one file would make the inner acquisition
# fail on every poll while this wrapper holds it (watcher would never act).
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
