from __future__ import annotations

from pathlib import Path

from bot.market_data import MarketSignal
from bot.state_engine import run_once
from exchange.hl_account import AccountSnapshot


def _config(tmp_path: Path, *, execution_target: str = "none") -> Path:
    path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.json"
    path.write_text(
        f"""
execution:
  execution_target: {execution_target}
  env_path: unused.env
  spot_symbol: UBTC/USDC
  perp_symbol: BTC
  state_path: "{state_path}"
  max_order_btc: 2.0
strategy:
  variant: unhedge_2x
  symbol: BTC
  ema_timeframe: 1d
  base: 15m
  tp_pct: 4.0
  sl_pct: 3.0
  naked_stop_pct: 5.0
  long_overlay_mult: 1.0
  naked_stop_intrabar: true
risk:
  max_debt_ratio: 0.60
hyperliquid:
  base_url: https://api.hyperliquid.xyz
  timeout_seconds: 1
""",
        encoding="utf-8",
    )
    return path


class FakeClient:
    account_address = "0xabc"

    def __init__(self) -> None:
        self.exchange = type("Exchange", (), {"info": object()})()
        self.calls = []

    def market_open(self, **kwargs):
        self.calls.append(("market_open", kwargs))
        return {"orderId": 1, "executedQty": kwargs.get("sz"), "avgPrice": "100"}

    def market_close(self, **kwargs):
        self.calls.append(("market_close", kwargs))
        return {"orderId": 2, "executedQty": kwargs.get("sz"), "avgPrice": "100"}

    def place_trigger(self, **kwargs):
        self.calls.append(("place_trigger", kwargs))
        return {"orderId": 3, "resting": True}

    def spot_market_buy(self, **kwargs):
        self.calls.append(("spot_market_buy", kwargs))
        return {"orderId": 4, "executedQty": kwargs.get("qty_btc_est"), "avgPrice": "100"}

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", {"symbol": symbol, "oid": oid}))
        return {"status": "ok"}


class FakeAccount:
    def __init__(self, snap: AccountSnapshot) -> None:
        self.snap = snap

    def snapshot(self, **kwargs):
        return self.snap


def test_run_once_report_only_routes_hedge_without_saving(tmp_path) -> None:
    cfg = _config(tmp_path)
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    out = run_once(str(cfg), client=client, account=account, signal=signal, now_ms=2000)

    assert "report_only" in out
    assert "HEDGE:cross_dn" in out
    assert "market_close" in out
    assert "market_open" in out
    assert client.calls == []
    assert not (tmp_path / "state.json").exists()


def test_run_once_live_executes_and_saves(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    out = run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    assert "mainnet" in out
    assert client.calls[0][0] == "market_close"
    assert client.calls[-1][0] == "market_open"
    assert (tmp_path / "state.json").exists()


def test_run_once_live_guards_large_order(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    text = cfg.read_text(encoding="utf-8").replace("max_order_btc: 2.0", "max_order_btc: 0.5")
    cfg.write_text(text, encoding="utf-8")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    try:
        run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)
    except RuntimeError as exc:
        assert "exceeds max_order_btc" in str(exc)
    else:
        raise AssertionError("expected max_order_btc guard")


def test_run_once_live_cancels_orphan_long_stop_on_cross_dn_hedge(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    client = FakeClient()
    account = FakeAccount(
        AccountSnapshot(
            spot_btc=1.0,
            perp_long_qty=1.0,
            perp_long_entry=100.0,
            long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0},),
        )
    )
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    methods = [name for name, _ in client.calls]
    assert "cancel" in methods
    cancel_kwargs = next(kw for name, kw in client.calls if name == "cancel")
    assert cancel_kwargs["oid"] == 999


def test_run_once_report_only_reconciles_missing_naked_overlay(tmp_path) -> None:
    cfg = _config(tmp_path)
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=100.0,
        close=101.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=101.0,
    )

    out = run_once(str(cfg), client=client, account=account, signal=signal, now_ms=2000)

    assert "action=naked_hold" in out
    assert "market_open" in out
    assert "'is_buy': True" in out
    assert client.calls == []
