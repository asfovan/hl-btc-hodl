#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from bot.config import load_config
from bot.reporting import render_state
from bot.state_store import StateStore

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser(description="Report-only scaffold for hl-usdc-hodl.")
    ap.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    ap.add_argument("--state", default=str(ROOT / "data" / "fsm_state.json"))
    args = ap.parse_args()

    cfg = load_config(args.config)
    store = StateStore(args.state)
    st = store.load()

    print(f"hl-usdc-hodl report_only {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S UTC}")
    print(f"execution_target={cfg.get('execution', {}).get('execution_target', 'none')}")
    print(render_state(st.strategy))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

