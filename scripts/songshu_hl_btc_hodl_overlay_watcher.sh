#!/usr/bin/env bash
# Retired production wrapper retained for audit/recovery only.
# The no_agent job must stay paused and committed production config hard-locks
# strategy.overlay.enable=false, so accidental invocation exits as disabled.
set -euo pipefail
exec /home/ubuntu/projects/hl-btc-hodl/scripts/run_overlay_watcher.sh --execute
