from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot.main_heartbeat import MainEngineHeartbeat, MainEngineHeartbeatStore
from bot.overlay_leg import _entry_risk_gate, maintain_overlay, run_once
from bot.overlay_state import OverlayBotState, OverlayStateStore
from strategy.overlay_machine import OverlayState


@dataclass
class Snap:
    spot_btc: float = 0.0
    spot_usdc_free: float = 10_000.0
    spot_usdc_available_after_maintenance: float = 10_000.0
    perp_long_qty: float = 0.0
    perp_long_entry: float = 0.0
    perp_short_qty: float = 0.0
    perp_short_entry: float = 0.0
    perp_upl: float = 0.0
    equity_usd: float = 10_000.0
    account_mode: str = "unified"
    unified_account_ratio: float | None = 0.01


class FakeInfo:
    asset_to_sz_decimals = {0: 5}

    def name_to_asset(self, name):
        return 0


class FakeExchange:
    info = FakeInfo()


class FakeClient:
    account_address = "0xabc"

    def __init__(self, *, fail_sl: bool = False, fail_cancel=None, fail_alo: bool = False) -> None:
        self.exchange = FakeExchange()
        self.fail_sl = fail_sl
        self.fail_cancel = set(fail_cancel or [])
        self.fail_alo = fail_alo
        self.calls: list[tuple] = []
        self.seq = 100

    def _oid(self) -> int:
        self.seq += 1
        return self.seq

    def place_limit_alo(self, symbol, is_buy, sz, px, *, reduce_only=False, cloid=None):
        self.calls.append(("alo", symbol, is_buy, sz, px, reduce_only, cloid))
        if self.fail_alo:
            raise RuntimeError("alo failed")
        return {"orderId": self._oid(), "resting": True}

    def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only=True, cloid=None):
        self.calls.append(("trigger", symbol, is_buy, sz, trigger_px, tpsl, reduce_only, cloid))
        if self.fail_sl:
            raise RuntimeError("sl failed")
        return {"orderId": self._oid(), "resting": True}

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", symbol, int(oid)))
        if int(oid) in self.fail_cancel:
            raise RuntimeError("cancel failed")
        return {"status": "ok"}

    def update_leverage(self, *args, **kwargs):
        self.calls.append(("update_leverage", args, kwargs))
        return {"status": "ok"}


class FakeAccount:
    def __init__(self, eth_snap: Snap, *, btc_snap: Snap | None = None, orders=None,
                 statuses=None, fills=None, fail_snapshot: bool = False) -> None:
        self.eth_snap = eth_snap
        self.btc_snap = btc_snap or Snap()
        self.orders = list(orders or [])
        self.statuses = statuses or {}
        self.fills = list(fills or [])
        self.fail_snapshot = fail_snapshot
        self.status_calls: list[int] = []
        self.snapshot_many_calls = 0

    def snapshot(self, *, symbol="BTC", **kwargs):
        if self.fail_snapshot:
            raise RuntimeError("snapshot failed")
        return self.eth_snap if symbol == "ETH" else self.btc_snap

    def snapshot_many(self, *, symbols, **kwargs):
        if self.fail_snapshot:
            raise RuntimeError("snapshot failed")
        self.snapshot_many_calls += 1
        return {symbol: self.snapshot(symbol=symbol) for symbol in symbols}

    def open_orders(self):
        return list(self.orders)

    def order_status(self, oid):
        self.status_calls.append(int(oid))
        value = self.statuses.get(int(oid), {})
        if isinstance(value, BaseException):
            raise value
        return value

    def user_fills(self, *, start_time: int, end_time: int):
        return [
            row for row in self.fills
            if int(row.get("time") or 0) >= start_time and int(row.get("time") or 0) <= end_time
        ]


class Signal:
    def __init__(self, last_price: float) -> None:
        self.last_price = last_price
        self.bar_open_ms = 1
        self.close = last_price
        self.prev_close = last_price
        self.ema = last_price
        self.prev_ema = last_price


def _config(tmp_path: Path, *, enable: bool = True) -> dict[str, Any]:
    return {
        "execution": {
            "execution_target": "mainnet",
            "perp_symbol": "BTC",
            "leverage": 10,
            "main_heartbeat_path": str(tmp_path / "main_heartbeat.json"),
        },
        "risk": {"min_notional_usd": 10.0, "max_overlay_entry_account_ratio": 0.70},
        "strategy": {
            "variant": "unhedge_2x",
            "symbol": "BTC",
            "overlay": {
                "enable": enable,
                "symbol": "ETH",
                "account_scope": "main",
                "require_main_engine": True,
                "main_engine_max_age_seconds": 1200,
                "allow_entry_when_hedged": False,
                "drop_trigger": 0.10,
                "mult": 1.0,
                "sl": 0.05,
                "tp_ladder": [1.0, 1.5, 2.0],
                "tp_splits": [0.5, 0.25, 0.25],
                "leverage": 10,
                "sizing_basis": "btc_spot_market_value",
                "min_operational_buffer_usd": 10.0,
                "state_path": str(tmp_path / "eth_overlay_state.json"),
                "nav_store": str(tmp_path / "eth_overlay_nav.jsonl"),
            },
        },
    }


def _store(cfg: dict[str, Any]) -> OverlayStateStore:
    return OverlayStateStore(cfg["strategy"]["overlay"]["state_path"])


def _heartbeat(cfg: dict[str, Any], now_ms: int, *, state: str = "NAKED_LONG",
               new_risk_allowed: bool = True, mode: str = "unified") -> None:
    MainEngineHeartbeatStore(cfg["execution"]["main_heartbeat_path"]).save(
        MainEngineHeartbeat(
            successful_at_ms=now_ms,
            fsm_state=state,
            bar_open_ms=now_ms,
            new_risk_allowed=new_risk_allowed,
            account_mode=mode,
        )
    )


def _account(*, eth: Snap | None = None, spot_btc: float = 0.1,
             available: float = 10_000.0, orders=None, statuses=None, fills=None,
             fail_snapshot: bool = False) -> FakeAccount:
    btc = Snap(
        spot_btc=spot_btc,
        spot_usdc_available_after_maintenance=available,
        spot_usdc_free=available,
    )
    eth_snap = eth or Snap(spot_btc=spot_btc)
    return FakeAccount(
        eth_snap,
        btc_snap=btc,
        orders=orders,
        statuses=statuses,
        fills=fills,
        fail_snapshot=fail_snapshot,
    )


def _owned_cloid(slot: str, tail: str = "0") -> str:
    slot_hex = {"e": "65", "t0": "30", "t1": "31", "t2": "32", "s": "73"}[slot]
    return "0x484f444c455448" + slot_hex + tail * 16


def _fill(oid: int, size: float, price: float, *, tid: int, closed_pnl: float = 0.0,
          fee: float = 0.1, time_ms: int = 1000, fee_token: str = "USDC") -> dict[str, Any]:
    return {
        "coin": "ETH",
        "oid": oid,
        "tid": tid,
        "time": time_ms,
        "px": str(price),
        "sz": str(size),
        "closedPnl": str(closed_pnl),
        "fee": str(fee),
        "feeToken": fee_token,
    }


def _seed_long(store: OverlayStateStore, *, sl_oid=9, remaining=0.30) -> None:
    state = store.load() or OverlayBotState.fresh(2000.0)
    state.leg.state = OverlayState.LONG
    state.leg.anchor = 2000.0
    state.leg.entry_px = 1800.0
    state.leg.notional_usd = 540.0
    state.leg.contracts_open = 0.30
    state.leg.contracts_remaining = remaining
    state.orders.tp1_oid = 1
    state.orders.tp1_cloid = _owned_cloid("t0")
    state.orders.tp2_oid = 2
    state.orders.tp2_cloid = _owned_cloid("t1")
    state.orders.tp3_oid = 3
    state.orders.tp3_cloid = _owned_cloid("t2")
    state.orders.sl_oid = sl_oid
    state.orders.sl_cloid = _owned_cloid("s") if sl_oid is not None else None
    store.save(state)


def _sl_order(oid: int, size: str = "0.30", tail: str = "0") -> dict[str, Any]:
    return {
        "coin": "ETH", "oid": oid, "cloid": _owned_cloid("s", tail),
        "isTrigger": True, "orderType": "Stop Market", "side": "A",
        "reduceOnly": True, "triggerPx": "1710", "sz": size,
    }


def test_disabled_overlay_skips(tmp_path) -> None:
    cfg = _config(tmp_path, enable=False)
    res = maintain_overlay(
        cfg, FakeClient(), _account(), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1, live=False,
    )
    assert res.status == "skipped"


def test_live_overlay_freezes_without_main_engine_heartbeat(tmp_path) -> None:
    cfg = _config(tmp_path)
    client = FakeClient()
    res = maintain_overlay(
        cfg, client, _account(), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "frozen"
    assert any("heartbeat missing" in warning for warning in res.warnings)
    assert client.calls == []
    assert _store(cfg).load() is None


def test_dry_run_uses_btc_inventory_usd_and_never_writes_state(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    account = _account(spot_btc=0.1)
    store = _store(cfg)
    res = maintain_overlay(
        cfg, FakeClient(), account, store,
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=False,
    )
    assert res.status == "dry_run"
    assert res.intent and res.intent["entry"]["px"] == 1800.0
    assert round(res.intent["entry"]["target_notional_usd"], 8) == 6000.0
    assert round(res.intent["entry"]["sz"], 5) == 3.33333
    assert res.intent["entry_allowed"] is True
    assert account.snapshot_many_calls == 1
    assert store.load() is None


def test_entry_fill_places_eth_tp_and_sl(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    store = _store(cfg)
    state = OverlayBotState.fresh(2000.0, now_ms=1)
    state.orders.entry_oid = 7
    state.orders.entry_cloid = _owned_cloid("e")
    store.save(state)
    client = FakeClient()
    account = _account(
        eth=Snap(perp_long_qty=0.30, perp_long_entry=1800.0),
        fills=[_fill(7, 0.30, 1800.0, tid=70, fee=0.12)],
    )
    res = maintain_overlay(
        cfg, client, account, store,
        eth_price=1800.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "ok"
    assert [c[0] for c in client.calls] == ["alo", "alo", "alo", "trigger"]
    assert all(c[1] == "ETH" for c in client.calls)
    state = store.load()
    assert state.leg.state.value == "LONG"
    assert state.leg.contracts_remaining == 0.30
    assert state.orders.sl_oid is not None
    assert state.realized_usd == -0.12


def test_healthy_flat_places_spot_sized_eth_cross_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    client = FakeClient()
    store = _store(cfg)
    res = maintain_overlay(
        cfg, client, _account(spot_btc=0.1), store,
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "ok"
    assert client.calls[0] == ("update_leverage", ("ETH", 10, True), {})
    entry = client.calls[1]
    assert entry[0:3] == ("alo", "ETH", True)
    assert round(entry[3], 5) == 3.33333
    assert store.load().orders.entry_oid is not None


def test_hedged_main_cancels_flat_entry_and_forbids_new_risk(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000, state="HEDGED")
    store = _store(cfg)
    state = OverlayBotState.fresh(2000.0)
    state.orders.entry_oid = 7
    state.orders.entry_cloid = _owned_cloid("e")
    store.save(state)
    order = {"coin": "ETH", "oid": 7, "cloid": _owned_cloid("e"), "side": "B", "px": "1800", "sz": "0.3"}
    client = FakeClient()
    res = maintain_overlay(
        cfg, client, _account(orders=[order]), store,
        eth_price=1900.0, btc_price=60_000.0, now_ms=2000, live=True,
    )
    assert res.status == "frozen"
    assert ("cancel", "ETH", 7) in client.calls
    assert any("HEDGED" in warning for warning in res.warnings)


def test_stale_heartbeat_keeps_existing_long_in_protect_only_mode(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1)
    store = _store(cfg)
    _seed_long(store, sl_oid=None)
    client = FakeClient()
    res = maintain_overlay(
        cfg, client, _account(eth=Snap(perp_long_qty=0.30, perp_long_entry=1800.0)), store,
        eth_price=1900.0, btc_price=60_000.0, now_ms=2_000_000, live=True,
    )
    assert res.status == "protect_only"
    assert any(c[0] == "trigger" and c[1] == "ETH" for c in client.calls)
    assert any("stale" in warning for warning in res.warnings)


def test_unified_reserve_shortfall_cancels_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    res = maintain_overlay(
        cfg, FakeClient(), _account(available=20.0), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "frozen"
    assert any("reserve shortfall" in warning for warning in res.warnings)


def test_unified_account_ratio_above_risk_limit_forbids_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    btc = Snap(spot_btc=0.1, unified_account_ratio=0.71)
    account = FakeAccount(Snap(), btc_snap=btc)

    res = maintain_overlay(
        cfg, FakeClient(), account, _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )

    assert res.status == "frozen"
    assert any("unified account ratio too high" in warning for warning in res.warnings)


def test_canonical_unhedge_long_releases_next_short_margin_reserve(tmp_path) -> None:
    cfg = _config(tmp_path)
    btc = Snap(
        spot_btc=0.0069,
        perp_long_qty=0.0069,
        perp_long_entry=64_000.0,
        spot_usdc_available_after_maintenance=30.0,
    )
    eth = Snap(account_mode="unified")
    gate = _entry_risk_gate(
        cfg,
        cfg["strategy"]["overlay"],
        btc,
        eth,
        btc_price=64_000.0,
        order_notional=44.16,
        heartbeat=None,
    )
    assert gate.btc_short_reserve_usd == 0.0
    assert abs(gate.total_required_usd - 14.416) < 1e-12
    assert gate.allowed is True


def test_non_unified_mode_is_fail_closed_for_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000, mode="portfolio_margin")
    btc = Snap(spot_btc=0.1, account_mode="portfolio_margin")
    eth = Snap(account_mode="portfolio_margin")
    account = FakeAccount(eth, btc_snap=btc)
    res = maintain_overlay(
        cfg, FakeClient(), account, _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "frozen"
    assert any("account mode mismatch" in warning for warning in res.warnings)


def test_partial_tp_replaces_sl_size_anchor_new_first(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    client = FakeClient(fail_cancel={9})
    res = maintain_overlay(
        cfg,
        client,
        _account(
            eth=Snap(perp_long_qty=0.24, perp_long_entry=1800.0),
            orders=[_sl_order(9)],
            fills=[_fill(1, 0.06, 1980.0, tid=1, closed_pnl=10.8, fee=0.02, time_ms=2000)],
        ),
        store,
        eth_price=1980.0,
        btc_price=60_000.0,
        now_ms=2000,
        live=True,
    )
    assert any(c[0] == "trigger" and c[3] == 0.24 for c in client.calls)
    assert ("cancel", "ETH", 9) in client.calls
    assert store.load().orders.sl_oid != 9
    assert any("new SL" in w for w in res.warnings)


def test_sl_place_failure_keeps_old_anchor(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    client = FakeClient(fail_sl=True)
    res = maintain_overlay(
        cfg,
        client,
        _account(
            eth=Snap(perp_long_qty=0.24, perp_long_entry=1800.0),
            orders=[_sl_order(9)],
            fills=[_fill(1, 0.06, 1980.0, tid=1, closed_pnl=10.8, fee=0.02, time_ms=2000)],
        ),
        store,
        eth_price=1980.0,
        btc_price=60_000.0,
        now_ms=2000,
        live=True,
    )
    assert store.load().orders.sl_oid == 9
    assert any("keep old SL 9" in w for w in res.warnings)


def test_long_sweeps_only_owned_orphan_sl(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    client = FakeClient()
    maintain_overlay(
        cfg,
        client,
        _account(
            eth=Snap(perp_long_qty=0.30, perp_long_entry=1800.0),
            orders=[_sl_order(9), _sl_order(10, tail="1")],
        ),
        store,
        eth_price=1980.0,
        btc_price=60_000.0,
        now_ms=2000,
        live=True,
    )
    assert ("cancel", "ETH", 10) in client.calls
    assert ("cancel", "ETH", 9) not in client.calls


def test_unknown_manual_eth_order_freezes_without_canceling_it(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    manual = {"coin": "ETH", "oid": 88, "cloid": "", "side": "B", "px": "1800", "sz": "0.1"}
    client = FakeClient()
    res = maintain_overlay(
        cfg, client, _account(orders=[manual]), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=2000, live=True,
    )
    assert res.status == "frozen"
    assert ("cancel", "ETH", 88) not in client.calls
    assert any("unknown/manual ETH" in warning for warning in res.warnings)


def test_full_close_filled_sl_resets(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    account = _account(
        eth=Snap(perp_long_qty=0.0),
        fills=[_fill(9, 0.30, 1705.0, tid=9, closed_pnl=-28.5, fee=0.15, time_ms=2000)],
    )
    res = maintain_overlay(
        cfg, FakeClient(), account, store,
        eth_price=1700.0, btc_price=60_000.0, now_ms=2000, live=True,
    )
    assert any(action.startswith("sl_fill:") for action in res.actions)
    assert store.load().leg.state.value == "FLAT"
    assert store.load().leg.anchor == 1700.0
    assert abs(store.load().realized_usd + 28.65) < 1e-12


def test_full_close_unknown_status_waits_without_reset(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    res = maintain_overlay(
        cfg, FakeClient(), _account(eth=Snap(perp_long_qty=0.0), statuses={9: {}}), store,
        eth_price=1700.0, btc_price=60_000.0, now_ms=2000, live=True,
    )
    assert res.status == "waiting"
    assert store.load().leg.state.value == "LONG"


def test_full_close_owned_tp_uses_real_pnl_and_resets(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store, sl_oid=None)
    fills = [
        _fill(1, 0.15, 1872.0, tid=11, closed_pnl=10.8, fee=0.03, time_ms=1900),
        _fill(2, 0.075, 1908.0, tid=12, closed_pnl=8.1, fee=0.02, time_ms=1950),
        _fill(3, 0.075, 1944.0, tid=13, closed_pnl=10.8, fee=0.02, time_ms=2000),
    ]

    res = maintain_overlay(
        cfg,
        FakeClient(),
        _account(eth=Snap(perp_long_qty=0.0), fills=fills),
        store,
        eth_price=1950.0,
        btc_price=60_000.0,
        now_ms=2000,
        live=True,
    )

    assert res.status == "ok"
    assert any(action.startswith("tp3_fill:") for action in res.actions)
    assert store.load().leg.state.value == "FLAT"
    assert abs(store.load().realized_usd - 29.63) < 1e-12


def test_owned_entry_fill_without_real_entry_price_waits(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    store = _store(cfg)
    state = OverlayBotState.fresh(2000.0, now_ms=1)
    state.orders.entry_oid = 7
    state.orders.entry_cloid = _owned_cloid("e")
    store.save(state)

    res = maintain_overlay(
        cfg,
        FakeClient(),
        _account(
            eth=Snap(perp_long_qty=0.30, perp_long_entry=0.0),
            fills=[_fill(7, 0.30, 1800.0, tid=70, fee=0.12)],
        ),
        store,
        eth_price=1800.0,
        btc_price=60_000.0,
        now_ms=1000,
        live=True,
    )

    assert res.status == "waiting"
    assert store.load().leg.state.value == "FLAT"
    assert store.load().realized_usd == 0.0
    assert any("invalid real ETH entry price" in warning for warning in res.warnings)


def test_short_position_freezes(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    res = maintain_overlay(
        cfg, FakeClient(), _account(eth=Snap(perp_short_qty=0.01)), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "frozen"
    assert any("short ETH" in warning for warning in res.warnings)


def test_truth_read_failure_is_fail_closed(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    res = maintain_overlay(
        cfg, FakeClient(), _account(fail_snapshot=True), _store(cfg),
        eth_price=2000.0, btc_price=60_000.0, now_ms=1000, live=True,
    )
    assert res.status == "error"


def test_run_once_dry_uses_one_injected_account_and_eth_signal(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 1000)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    account = _account(spot_btc=0.1)
    out = run_once(
        str(config_path),
        execute=False,
        client=FakeClient(),
        account=account,
        signal=Signal(2000.0),
        btc_price=60_000.0,
        now_ms=1000,
    )
    assert "overlay dry_run" in out
    assert "target_notional_usd': 6000.0" in out
    assert account.snapshot_many_calls == 1
    assert not Path(cfg["strategy"]["overlay"]["state_path"]).exists()


def test_full_close_without_owned_fill_waits_below_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 5000)
    store = _store(cfg)
    _seed_long(store, sl_oid=None)
    account = _account(eth=Snap(perp_long_qty=0.0))
    res = maintain_overlay(
        cfg, FakeClient(), account, store,
        eth_price=1700.0, btc_price=60_000.0, now_ms=5000, live=True,
    )
    assert res.status == "waiting"
    assert "sl_fill" not in res.actions
    assert any("matching owned fills" in w for w in res.warnings)
    assert store.load().leg.state.value == "LONG"
    assert account.status_calls == []


def test_full_close_without_owned_fill_waits_above_entry(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 5000)
    store = _store(cfg)
    _seed_long(store, sl_oid=None)
    res = maintain_overlay(
        cfg, FakeClient(), _account(eth=Snap(perp_long_qty=0.0)), store,
        eth_price=1990.0, btc_price=60_000.0, now_ms=5000, live=True,
    )
    assert res.status == "waiting"
    assert "sl_fill" not in res.actions
    assert not any(a.startswith("tp") for a in res.actions)
    assert store.load().leg.state.value == "LONG"


def test_real_fill_accounting_is_deduplicated(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    fill = _fill(1, 0.06, 1980.0, tid=123, closed_pnl=10.8, fee=0.02, time_ms=2000)
    account = _account(
        eth=Snap(perp_long_qty=0.24, perp_long_entry=1800.0),
        fills=[fill, dict(fill)],
    )

    maintain_overlay(
        cfg, FakeClient(), account, store,
        eth_price=1980.0, btc_price=60_000.0, now_ms=2000, live=True,
    )
    first = store.load().realized_usd
    maintain_overlay(
        cfg, FakeClient(), account, store,
        eth_price=1980.0, btc_price=60_000.0, now_ms=2001, live=True,
    )

    assert abs(first - 10.78) < 1e-12
    assert store.load().realized_usd == first


def test_invalid_owned_fill_fee_fails_closed_without_booking(tmp_path) -> None:
    cfg = _config(tmp_path)
    _heartbeat(cfg, 2000)
    store = _store(cfg)
    _seed_long(store)
    bad = _fill(1, 0.06, 1980.0, tid=456, closed_pnl=10.8, fee=0.02, time_ms=2000)
    bad.pop("fee")

    res = maintain_overlay(
        cfg,
        FakeClient(),
        _account(eth=Snap(perp_long_qty=0.24, perp_long_entry=1800.0), fills=[bad]),
        store,
        eth_price=1980.0,
        btc_price=60_000.0,
        now_ms=2000,
        live=True,
    )

    assert res.status == "waiting"
    assert store.load().leg.contracts_remaining == 0.30
    assert store.load().realized_usd == 0.0
    assert any("invalid owned fill" in warning for warning in res.warnings)
