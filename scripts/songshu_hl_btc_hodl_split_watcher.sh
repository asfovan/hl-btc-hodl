#!/usr/bin/env bash
# songshu no-agent wrapper: production unhedge_2x split completion watcher.
set -euo pipefail
exec /home/ubuntu/projects/hl-btc-hodl/scripts/run_split_watcher.sh --execute
