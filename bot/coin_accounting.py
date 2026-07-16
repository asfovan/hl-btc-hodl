from __future__ import annotations

from dataclasses import dataclass


@dataclass
class HodlLedger:
    """BTC inventory ledger shared by base production and legacy unhedge_2x research."""

    spot_btc: float
    usdc: float = 0.0
    short_qty: float = 0.0
    short_entry: float = 0.0
    long_qty: float = 0.0
    long_entry: float = 0.0
    fee_total: float = 0.0
    funding_total: float = 0.0
    short_pnl_total: float = 0.0
    long_pnl_total: float = 0.0
    usdc_min: float = 0.0
    long_skipped_debt: int = 0

    def _mark_usdc_min(self) -> None:
        self.usdc_min = min(self.usdc_min, self.usdc)

    def _buy_positive_usdc(self, px_base: float, slip: float, spot_fee: float) -> float:
        if self.usdc <= 0.0:
            return 0.0
        buy_px = px_base * (1.0 + slip)
        bought = self.usdc * (1.0 - spot_fee) / buy_px
        self.fee_total += self.usdc * spot_fee
        self.spot_btc += bought
        self.usdc = 0.0
        return bought

    def open_short(self, px_base: float, slip: float, perp_fee: float, qty: float | None = None) -> float:
        qty = self.spot_btc if qty is None else float(qty)
        if qty <= 0.0:
            return 0.0
        px_fill = px_base * (1.0 - slip)
        self.short_qty = qty
        self.short_entry = px_fill
        fee = qty * px_fill * perp_fee
        self.fee_total += fee
        self.usdc -= fee
        self._mark_usdc_min()
        return px_fill

    def close_short(self, px_base: float, slip: float, perp_fee: float, spot_fee: float) -> float:
        if self.short_qty <= 0.0:
            return 0.0
        px_fill = px_base * (1.0 + slip)
        pnl = self.short_qty * (self.short_entry - px_fill)
        self.usdc += pnl
        self.short_pnl_total += pnl
        fee = self.short_qty * px_fill * perp_fee
        self.fee_total += fee
        self.usdc -= fee
        self.short_qty = 0.0
        self.short_entry = 0.0
        self._buy_positive_usdc(px_base, slip, spot_fee)
        self._mark_usdc_min()
        return px_fill

    def open_long(
        self,
        px_base: float,
        slip: float,
        perp_fee: float,
        *,
        qty: float | None = None,
        mult: float = 1.0,
    ) -> float:
        if self.long_qty > 0.0:
            raise ValueError("long overlay already open")
        qty = self.spot_btc * mult if qty is None else float(qty)
        if qty <= 0.0:
            return 0.0
        px_fill = px_base * (1.0 + slip)
        self.long_qty = qty
        self.long_entry = px_fill
        fee = qty * px_fill * perp_fee
        self.fee_total += fee
        self.usdc -= fee
        self._mark_usdc_min()
        return px_fill

    def close_long(self, px_base: float, slip: float, perp_fee: float, spot_fee: float) -> float:
        if self.long_qty <= 0.0:
            return 0.0
        px_fill = px_base * (1.0 - slip)
        pnl = self.long_qty * (px_fill - self.long_entry)
        self.usdc += pnl
        self.long_pnl_total += pnl
        fee = self.long_qty * px_fill * perp_fee
        self.fee_total += fee
        self.usdc -= fee
        self.long_qty = 0.0
        self.long_entry = 0.0
        self._buy_positive_usdc(px_base, slip, spot_fee)
        self._mark_usdc_min()
        return px_fill

    def on_unhedge_2x(
        self,
        px_base: float,
        slip: float,
        perp_fee: float,
        spot_fee: float,
        *,
        long_overlay_mult: float = 1.0,
        max_debt_ratio: float | None = None,
    ) -> float:
        px_fill = self.close_short(px_base, slip, perp_fee, spot_fee)
        if (
            max_debt_ratio is not None
            and self.usdc < 0.0
            and self.spot_btc > 0.0
            and (-self.usdc) / (self.spot_btc * px_base) > max_debt_ratio
        ):
            self.long_skipped_debt += 1
            return px_fill
        self.open_long(px_base, slip, perp_fee, mult=long_overlay_mult)
        return px_fill

    def on_hedge_2x(self, px_base: float, slip: float, perp_fee: float, spot_fee: float) -> float:
        self.close_long(px_base, slip, perp_fee, spot_fee)
        return self.open_short(px_base, slip, perp_fee)

    def apply_funding(self, price: float, rate: float) -> float:
        payment = 0.0
        if self.short_qty > 0.0 and rate:
            payment += self.short_qty * price * rate
        if self.long_qty > 0.0 and rate:
            payment -= self.long_qty * price * rate
        if payment:
            self.usdc += payment
            self.funding_total += payment
            self._mark_usdc_min()
        return payment
