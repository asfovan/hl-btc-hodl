from __future__ import annotations

import json
from pathlib import Path

from bot.config import load_config
from bot.daily_report import _liq_px, _nav_tail, reconcile, render_daily
from bot.market_data import MarketSignal
from bot.overlay_state import OverlayBotState, OverlayOrderAnchors, OverlayStateStore
from exchange.hl_account import AccountSnapshot
from strategy.overlay_machine import OverlayLeg, OverlayState
from tests.test_state_engine import FakeClient, _config


# --- fixtures -------------------------------------------------------------------

class FakeAccount:
    """Read-only account stub exposing both snapshot() and user_state()."""

    def __init__(self, snap: AccountSnapshot, user_state: dict | None = None) -> None:
        self.snap = snap
        self._user_state = user_state or {}

    def snapshot(self, **kwargs):
        return self.snap

    def user_state(self):
        return self._user_state


class FakeOverlayAccount:
    def __init__(self, snap: AccountSnapshot, orders=None) -> None:
        self.snap = snap
        self.orders = list(orders or [])

    def snapshot(self, **kwargs):
        return self.snap

    def open_orders(self):
        return list(self.orders)


def _signal(last_price: float, ema: float = 100.0) -> MarketSignal:
    return MarketSignal(bar_open_ms=1000, prev_close=last_price, close=last_price,
                        prev_ema=ema, ema=ema, last_price=last_price)


def _user_state(*, coin="BTC", szi="1.0", liq="80.0") -> dict:
    return {"assetPositions": [{"position": {
        "coin": coin, "szi": szi, "entryPx": "100.0",
        "unrealizedPnl": "0.0", "liquidationPx": liq, "leverage": {"value": 10},
    }}]}


def _seed_naked(cfg: Path, *, spot=1.0, long_qty=1.0, naked_entry=100.0,
                long_stop_oid: int | None = 999, long_stop_trigger=95.0) -> Path:
    state_path = cfg.parent / "state.json"
    state_path.write_text(json.dumps({
        "strategy": {"state": "NAKED_LONG", "naked_entry": naked_entry,
                     "hedge_entry": 0.0, "hedge_low": 0.0},
        "last_bar_ms": 1000, "long_stop_oid": long_stop_oid,
        "long_stop_trigger": long_stop_trigger, "long_stop_qty": long_qty,
        "last_price": naked_entry, "updated_at": "2026-06-30T07:00:00+00:00",
    }), encoding="utf-8")
    return state_path


# --- pure helpers ---------------------------------------------------------------

def test_liq_px_reads_matching_coin() -> None:
    assert _liq_px(_user_state(liq="80.0")) == 80.0


def test_liq_px_skips_flat_and_other_coins() -> None:
    us = {"assetPositions": [
        {"position": {"coin": "ETH", "szi": "5.0", "liquidationPx": "999"}},
        {"position": {"coin": "BTC", "szi": "0.0", "liquidationPx": "123"}},
    ]}
    assert _liq_px(us) == 0.0


def test_nav_tail_returns_last_records(tmp_path) -> None:
    p = tmp_path / "nav.jsonl"
    p.write_text("\n".join(json.dumps({"ts": i, "nav": 100.0 + i}) for i in range(5)) + "\n",
                 encoding="utf-8")
    tail = _nav_tail(p, limit=2)
    assert [r["nav"] for r in tail] == [103.0, 104.0]


def test_nav_tail_missing_file_fail_open(tmp_path) -> None:
    assert _nav_tail(tmp_path / "nope.jsonl") == []


def test_nav_tail_skips_corrupt_lines(tmp_path) -> None:
    p = tmp_path / "nav.jsonl"
    p.write_text('{"nav": 1.0}\nGARBAGE\n{"nav": 2.0}\n', encoding="utf-8")
    assert [r["nav"] for r in _nav_tail(p, limit=5)] == [1.0, 2.0]


# --- no-local-state path: informative, never crashes ----------------------------

def test_no_local_state_reports_real_truth(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    config = load_config(str(cfg))
    snap = AccountSnapshot(spot_btc=0.0067, perp_long_qty=0.0, equity_usd=0.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(szi="0.0")),
                  signal=_signal(60000.0))
    assert r.has_local is False
    assert "no local FSM state" in r.flags[0]
    out = render_daily(r)
    assert "daily reconcile" in out
    assert "UBTC" in out


# --- reconciled (quiet) path ----------------------------------------------------

def test_reconciled_emits_positive_heartbeat(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    snap = AccountSnapshot(
        spot_btc=1.0,
        perp_long_qty=1.0,
        perp_long_entry=100.0,
        perp_upl=5.0,
        equity_usd=120.0,
        account_mode="unified",
        long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0,
                     'market': True, 'reduce_only': True, 'is_buy': False},),
    )
    from tests.test_hl_client import FakeInfo
    client = FakeClient()
    client.exchange.info = FakeInfo()
    r = reconcile(config, client=client,
                  account=FakeAccount(snap, _user_state(liq="60.0")),
                  signal=_signal(100.0))
    assert r.has_local is True
    assert r.state == "NAKED_LONG"
    assert r.state_match is True
    assert len(r.flags) == 1 and r.flags[0].startswith("✅ reconciled")
    out = render_daily(r)
    assert "✅ reconciled" in out
    assert "NAV" in out


# --- drift triage paths ---------------------------------------------------------

def test_daily_report_uses_real_spot_without_local_ledger_comparison(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    snap = AccountSnapshot(spot_btc=0.5, perp_long_qty=0.5, perp_long_entry=100.0, equity_usd=60.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(liq="80.0")),
                  signal=_signal(100.0))
    assert r.real_spot_btc == 0.5
    assert not any("spot drift" in f for f in r.flags)
    assert "spot UBTC (exchange): 0.50000000" in render_daily(r)


def test_overlay_drift_flagged(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    # spot 1.0 expects 1x long 1.0 but real long is 0.3 -> overlay drift.
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=0.3, perp_long_entry=100.0, equity_usd=60.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(liq="80.0")),
                  signal=_signal(100.0))
    assert any("perp long drift" in f for f in r.flags)


def test_state_desync_when_real_short_on_naked_book(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=0.0)
    config = load_config(str(cfg))
    # FSM says NAKED_LONG, but a real perp short exists -> implied HEDGED.
    snap = AccountSnapshot(spot_btc=1.0, perp_short_qty=1.0, perp_short_entry=100.0, equity_usd=60.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(szi="-1.0", liq="130.0")),
                  signal=_signal(100.0))
    assert any("state desync" in f for f in r.flags)
    assert any("unexpected perp short" in f for f in r.flags)


def test_thin_liq_buffer_flagged(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    # price 100, liq 95 -> 5% buffer, below 20% warn threshold.
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0, equity_usd=60.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(liq="95.0")),
                  signal=_signal(100.0))
    assert any("liq buffer thin" in f for f in r.flags)


def test_missing_stop_anchor_flagged(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0, long_stop_oid=None)
    config = load_config(str(cfg))
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0, equity_usd=60.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(liq="80.0")),
                  signal=_signal(100.0))
    assert any("no resting naked_stop anchor" in f for f in r.flags)


# --- NAV delta + rendering robustness -------------------------------------------

def test_nav_delta_rendered_from_history(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    # seed a NAV history file at the configured nav_store default (data/ sibling).
    nav_path = Path(config["execution"]["state_path"]).parent / "nav_snapshots.jsonl"
    nav_path.parent.mkdir(parents=True, exist_ok=True)
    nav_path.write_text(json.dumps({"ts": 1, "nav": 200.0}) + "\n"
                        + json.dumps({"ts": 2, "nav": 210.0}) + "\n", encoding="utf-8")
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0, equity_usd=120.0)
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, _user_state(liq="80.0")),
                  signal=_signal(100.0))
    assert r.nav_prev == 200.0
    out = render_daily(r)
    assert "Δ" in out


def test_render_never_raises_on_zeros(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=0.0, long_qty=0.0, naked_entry=0.0, long_stop_oid=None, long_stop_trigger=0.0)
    config = load_config(str(cfg))
    snap = AccountSnapshot()  # all zeros
    r = reconcile(config, client=FakeClient(),
                  account=FakeAccount(snap, {"assetPositions": []}),
                  signal=_signal(0.0))
    out = render_daily(r)  # must not raise
    assert "daily reconcile" in out


def test_overlay_daily_section_reports_invariants(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    overlay_path = tmp_path / "overlay_state.json"
    config["strategy"]["overlay"] = {
        "enable": True,
        "state_path": str(overlay_path),
        "nav_store": str(tmp_path / "overlay_nav.jsonl"),
    }
    OverlayStateStore(overlay_path).save(OverlayBotState(
        leg=OverlayLeg(state=OverlayState.LONG, anchor=100.0, entry_px=90.0,
                       notional_usd=900.0, contracts_open=0.01, contracts_remaining=0.01),
        orders=OverlayOrderAnchors(sl_oid=9),
        realized_usd=12.5,
        updated_ms=1,
    ))
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, equity_usd=120.0)
    overlay_snap = AccountSnapshot(
        symbol="ETH",
        perp_long_qty=0.01,
        equity_usd=100.0,
        spot_usdc_available_after_maintenance=1000.0,
        account_mode="unified",
        unified_account_ratio=0.01,
    )

    r = reconcile(config, client=FakeClient(), account=FakeAccount(snap, _user_state(liq="80.0")),
                  overlay_account=FakeOverlayAccount(overlay_snap, orders=[
                      {"coin": "ETH", "oid": 9, "cloid": "0x484f444c45544873" + "0" * 16},
                  ]),
                  signal=_signal(100.0))
    out = render_daily(r)

    assert "overlay(on): LONG" in out
    assert "✅ overlay invariants ok" in out
    assert r.overlay is not None
    assert r.overlay.reserve_required_usd == 20.0


def test_overlay_daily_section_flags_flat_with_orders(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    overlay_path = tmp_path / "overlay_state.json"
    config["strategy"]["overlay"] = {"enable": True, "state_path": str(overlay_path)}
    OverlayStateStore(overlay_path).save(OverlayBotState.fresh(100.0))
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, equity_usd=120.0)

    r = reconcile(config, client=FakeClient(), account=FakeAccount(snap, _user_state(liq="80.0")),
                  overlay_account=FakeOverlayAccount(AccountSnapshot(
                      symbol="ETH", equity_usd=100.0,
                      spot_usdc_available_after_maintenance=1000.0,
                      account_mode="unified", unified_account_ratio=0.01,
                  ), orders=[
                      {"coin": "ETH", "oid": 1, "cloid": "0x484f444c45544865" + "0" * 16},
                      {"coin": "ETH", "oid": 2, "cloid": "0x484f444c45544865" + "1" * 16},
                  ]),
                  signal=_signal(100.0))

    assert r.overlay is not None
    assert any("duplicate entries" in f for f in r.overlay.flags)


def test_overlay_daily_flat_allows_one_owned_entry(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked(cfg, spot=1.0, long_qty=1.0)
    config = load_config(str(cfg))
    overlay_path = tmp_path / "eth_overlay_state.json"
    config["strategy"]["overlay"] = {"enable": True, "symbol": "ETH", "state_path": str(overlay_path)}
    OverlayStateStore(overlay_path).save(OverlayBotState.fresh(2000.0))
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, equity_usd=120.0)
    overlay_snap = AccountSnapshot(
        symbol="ETH", equity_usd=100.0,
        spot_usdc_available_after_maintenance=1000.0,
        account_mode="unified", unified_account_ratio=0.01,
    )

    r = reconcile(
        config,
        client=FakeClient(),
        account=FakeAccount(snap, _user_state(liq="80.0")),
        overlay_account=FakeOverlayAccount(overlay_snap, orders=[
            {"coin": "ETH", "oid": 1, "cloid": "0x484f444c45544865" + "0" * 16},
        ]),
        signal=_signal(100.0),
    )

    assert r.overlay is not None
    assert r.overlay.flags == ["✅ overlay invariants ok"]
