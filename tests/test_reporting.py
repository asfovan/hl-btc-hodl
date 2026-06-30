"""Per-tick briefing card render (btc-hodl-aligned layout)."""

from __future__ import annotations

from bot import reporting


def _base(**over) -> dict:
    snap = {
        "mode": "mainnet",
        "bar_open_ms": 1782744300000,
        "state": "NAKED_LONG",
        "action_note": "naked_hold",
        "spot_btc": 0.0067273081,
        "equity_usd": 102.56,
        "nav_usd": 502.75,
        "last": 59487.5,
        "ema": 62982.28,
        "naked_entry": 59089.5,
        "hedge_entry": 0.0,
        "hedge_low": 0.0,
        "perp_long_qty": 0.00672,
        "perp_long_entry": 59550.0,
        "perp_short_qty": 0.0,
        "perp_short_entry": 0.0,
        "perp_upl": -0.42,
        "naked_stop_frac": 0.05,
        "tp_frac": 0.04,
        "sl_frac": 0.03,
        "warnings": [],
        "audits": [],
    }
    snap.update(over)
    return snap


def test_naked_long_card_layout() -> None:
    out = reporting.render(_base())
    lines = out.splitlines()
    assert lines[0].startswith("₿ HL-Hodl ") and "HKT" in lines[0]
    assert "维持" in lines[0] and "📝纸面" not in lines[0]  # mapped action; live -> no tag
    assert lines[1] == reporting.SEP
    assert "🎯 持仓 0.00672731 BTC" in out and "·市值 $400" in out  # stack * last
    assert "💰 NAV $503 ·USDC $103 (20.40%)" in out  # full NAV + cash share
    assert "🚦 $59,488 ·EMA21 $62,982 ·乖离 -5.55%" in out
    assert "🟢 现货多 NAKED_LONG @59,090" in out
    assert "🟢 永续多 @59,550" in out  # the unhedge_2x overlay leg
    # price is below EMA21 -> cross-down can't fire, only the naked_stop line shows.
    assert "续跌5%开空" in out and "下穿EMA21开空" not in out


def test_report_only_tag_and_warnings() -> None:
    out = reporting.render(_base(mode="report_only", warnings=["spot read failed"]))
    assert "📝纸面" in out.splitlines()[0]
    assert "⚠️ spot read failed" in out


def test_order_audit_lines_are_pretty() -> None:
    audits = [
        {"method": "market_close", "kwargs": {"symbol": "BTC", "sz": 1.0}, "dry_run": False},
        {"method": "market_open", "kwargs": {"symbol": "BTC", "is_buy": False, "sz": 0.00672}, "dry_run": False},
    ]
    out = reporting.render(_base(action_note="HEDGE:cross_dn", audits=audits))
    assert "✅ 本轮 2 笔指令:" in out
    assert "      ↳ 市价平 1BTC" in out
    assert "      ↳ 市价卖 0.00672BTC" in out


def test_unknown_audit_shape_falls_back_to_raw() -> None:
    out = reporting.render(_base(audits=[{"weird": "shape"}]))
    assert "{'weird': 'shape'}" in out  # nothing silently dropped


def test_hedged_card_shows_short_leg_and_tp_sl() -> None:
    out = reporting.render(_base(
        state="HEDGED", action_note="HEDGE:cross_dn",
        perp_long_qty=0.0, perp_short_qty=0.0067, perp_short_entry=60000.0,
        hedge_entry=60000.0, hedge_low=58000.0, perp_upl=3.2, last=59000.0,
    ))
    assert "下穿EMA开空对冲" in out.splitlines()[0]
    assert "🔴 永续空 HEDGED @60,000 +$3.20" in out
    assert "TP跌4%平空" in out and "SL反弹3%平空" in out
