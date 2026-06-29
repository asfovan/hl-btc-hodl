from __future__ import annotations

from bot.coin_accounting import HodlLedger


SLIP = 0.0005
PERP_FEE = 0.0005
SPOT_FEE = 0.0010


def test_unhedge_profit_buys_btc_and_opens_fixed_long() -> None:
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_short(100.0, SLIP, PERP_FEE)
    ledger.on_unhedge_2x(90.0, SLIP, PERP_FEE, SPOT_FEE)

    assert ledger.short_qty == 0.0
    assert ledger.spot_btc > 1.0
    assert ledger.long_qty == ledger.spot_btc
    assert ledger.usdc < 0.0


def test_next_hedge_closes_long_buys_profit_then_opens_full_short() -> None:
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_short(100.0, SLIP, PERP_FEE)
    ledger.on_unhedge_2x(90.0, SLIP, PERP_FEE, SPOT_FEE)
    spot_before = ledger.spot_btc

    ledger.on_hedge_2x(110.0, SLIP, PERP_FEE, SPOT_FEE)

    assert ledger.long_qty == 0.0
    assert ledger.long_pnl_total > 0.0
    assert ledger.spot_btc > spot_before
    assert ledger.short_qty == ledger.spot_btc


def test_debt_cap_skips_new_long_without_selling_spot() -> None:
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_short(100.0, SLIP, PERP_FEE)

    ledger.on_unhedge_2x(110.0, SLIP, PERP_FEE, SPOT_FEE, max_debt_ratio=0.001)

    assert ledger.usdc < 0.0
    assert ledger.spot_btc == 1.0
    assert ledger.long_qty == 0.0
    assert ledger.long_skipped_debt == 1


def test_funding_short_receives_and_long_pays_positive_rate() -> None:
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_short(100.0, SLIP, PERP_FEE)
    assert ledger.apply_funding(100.0, 0.0001) > 0.0

    ledger.close_short(90.0, SLIP, PERP_FEE, SPOT_FEE)
    ledger.open_long(90.0, SLIP, PERP_FEE)
    assert ledger.apply_funding(90.0, 0.0001) < 0.0

