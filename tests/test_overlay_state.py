from __future__ import annotations

import json

from bot.overlay_state import OverlayBotState, OverlayNavStore, OverlayOrderAnchors, OverlayStateStore
from strategy.overlay_machine import OverlayLeg, OverlayState


def test_overlay_state_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "overlay_state.json"
    store = OverlayStateStore(path)
    state = OverlayBotState(
        leg=OverlayLeg(
            state=OverlayState.LONG,
            anchor=100.0,
            entry_px=90.0,
            notional_usd=900.0,
            contracts_open=0.01,
            contracts_remaining=0.005,
            tp_done=1,
        ),
        orders=OverlayOrderAnchors(entry_oid=1, entry_cloid="0x" + "1" * 32, sl_oid=9),
        symbol="ETH",
        account_mode="unified",
        realized_usd=12.5,
        updated_ms=123,
        last_truth_ms=122,
    )

    store.save(state)
    loaded = store.load()

    assert loaded is not None
    assert loaded.leg.state == OverlayState.LONG
    assert loaded.leg.contracts_remaining == 0.005
    assert loaded.orders.entry_oid == 1
    assert loaded.orders.sl_oid == 9
    assert loaded.realized_usd == 12.5
    assert loaded.updated_ms == 123
    assert loaded.symbol == "ETH"
    assert loaded.account_mode == "unified"
    assert loaded.last_truth_ms == 122


def test_overlay_nav_store_appends_jsonl(tmp_path) -> None:
    path = tmp_path / "overlay_nav.jsonl"
    store = OverlayNavStore(path)

    store.append(ts=1, account_value=100.0, position_szi=0.01, state="LONG")
    store.append(ts=2, account_value=101.0, position_szi=0.0, state="FLAT")

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows == [
        {"ts": 1, "account_value": 100.0, "position_szi": 0.01, "entry_px": 0.0,
         "upl_usd": 0.0, "state": "LONG", "account_mode": "", "account_ratio": None},
        {"ts": 2, "account_value": 101.0, "position_szi": 0.0, "entry_px": 0.0,
         "upl_usd": 0.0, "state": "FLAT", "account_mode": "", "account_ratio": None},
    ]
