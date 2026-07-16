#!/usr/bin/env bash
# songshu no-agent wrapper: same-account ETH Overlay small-NAV live watcher.
# Both this explicit --execute gate and the production config/heartbeat/risk
# gates must pass before any entry order can be created.
set -euo pipefail
exec /home/ubuntu/projects/hl-btc-hodl/scripts/run_overlay_watcher.sh --execute
