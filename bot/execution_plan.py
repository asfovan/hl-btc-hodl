from __future__ import annotations

from dataclasses import dataclass

from bot.coin_accounting import HodlLedger
from strategy.models import HEDGE, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState
from strategy.state_machine import apply_fill


VARIANT_BASE = "base"
VARIANT_UNHEDGE_2X = "unhedge_2x"


@dataclass(frozen=True)
class FeeConfig:
    slip: float = 0.0005
    perp_fee: float = 0.0005
    spot_fee: float = 0.0010


@dataclass(frozen=True)
class OrderIntent:
    leg: str
    side: str
    qty_btc: float = 0.0
    reduce_only: bool = False
    trigger_px: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class ExecutionEvent:
    action: str
    reason: str
    fill_price: float
    state_from: str
    state_to: str
    intents: tuple[OrderIntent, ...]


def _spot_buy_intent(bought_btc: float) -> tuple[OrderIntent, ...]:
    if bought_btc <= 0.0:
        return ()
    return (OrderIntent("spot", "buy", qty_btc=bought_btc, note="use_positive_usdc_only"),)


def execute_transition(
    state: StrategyState,
    ledger: HodlLedger,
    decision: Decision,
    px_base: float,
    params: StrategyParams,
    fees: FeeConfig = FeeConfig(),
    *,
    variant: str = VARIANT_UNHEDGE_2X,
    max_debt_ratio: float | None = None,
) -> tuple[StrategyState, ExecutionEvent]:
    """Apply one filled strategy transition to the local ledger and return order intents."""
    state_from = state.state
    intents: list[OrderIntent] = []
    spot_before = ledger.spot_btc
    long_before = ledger.long_qty

    if decision.action == HEDGE:
        if variant == VARIANT_UNHEDGE_2X and ledger.long_qty > 0.0:
            intents.append(OrderIntent("perp_long", "sell", ledger.long_qty, reduce_only=True))
            ledger.close_long(px_base, fees.slip, fees.perp_fee, fees.spot_fee)
            intents.extend(_spot_buy_intent(ledger.spot_btc - spot_before))
        intents.append(OrderIntent("perp_short", "sell", ledger.spot_btc))
        ledger.open_short(px_base, fees.slip, fees.perp_fee)
    elif decision.action == UNHEDGE:
        close_short_qty = ledger.short_qty
        intents.append(OrderIntent("perp_short", "buy", close_short_qty, reduce_only=True))
        if variant == VARIANT_UNHEDGE_2X:
            ledger.on_unhedge_2x(
                px_base,
                fees.slip,
                fees.perp_fee,
                fees.spot_fee,
                long_overlay_mult=params.long_overlay_mult,
                max_debt_ratio=max_debt_ratio,
            )
            intents.extend(_spot_buy_intent(ledger.spot_btc - spot_before))
            if ledger.long_qty > long_before:
                intents.append(OrderIntent("perp_long", "buy", ledger.long_qty))
            elif ledger.long_skipped_debt:
                intents.append(OrderIntent("perp_long", "skip", 0.0, note="debt_cap"))
        else:
            ledger.close_short(px_base, fees.slip, fees.perp_fee, fees.spot_fee)
            intents.extend(_spot_buy_intent(ledger.spot_btc - spot_before))
    else:
        raise ValueError(f"unsupported action: {decision.action}")

    new_state, fill_price = apply_fill(state, decision.action, px_base, fees.slip)
    return new_state, ExecutionEvent(
        action=decision.action,
        reason=decision.reason,
        fill_price=fill_price,
        state_from=state_from,
        state_to=new_state.state,
        intents=tuple(intents),
    )


def long_stop_intent(state: StrategyState, ledger: HodlLedger, params: StrategyParams) -> OrderIntent | None:
    if state.state != NAKED_LONG or ledger.long_qty <= 0.0 or state.naked_entry <= 0.0:
        return None
    return OrderIntent(
        "perp_long_stop",
        "sell",
        qty_btc=ledger.long_qty,
        reduce_only=True,
        trigger_px=state.naked_entry * (1.0 - params.naked_stop_frac),
        note="intrabar_naked_stop",
    )


def split_fired(state: StrategyState, ledger: HodlLedger, live_long_btc: float, *, has_anchor: bool, tol_btc: float = 1e-8) -> bool:
    return state.state == NAKED_LONG and ledger.long_qty > 0.0 and has_anchor and live_long_btc <= max(0.0, tol_btc)


def complete_split_hedge(
    state: StrategyState,
    ledger: HodlLedger,
    *,
    trigger_px: float,
    proxy_px: float,
    params: StrategyParams,
    fees: FeeConfig = FeeConfig(),
) -> tuple[StrategyState, ExecutionEvent]:
    """Mirror B-split: long stop already fired intrabar, then open the full short leg."""
    if state.state != NAKED_LONG:
        raise ValueError("split hedge can only complete from NAKED_LONG")
    if ledger.long_qty <= 0.0:
        raise ValueError("split hedge requires a local long overlay")

    state_from = state.state
    closed_qty = ledger.long_qty
    ledger.close_long(trigger_px, fees.slip, fees.perp_fee, fees.spot_fee)
    ledger.open_short(proxy_px, fees.slip, fees.perp_fee)
    new_state, fill_price = apply_fill(state, HEDGE, proxy_px, fees.slip)
    return new_state, ExecutionEvent(
        action=HEDGE,
        reason="naked_stop_split",
        fill_price=fill_price,
        state_from=state_from,
        state_to=HEDGED,
        intents=(
            OrderIntent("perp_long_stop", "filled", closed_qty, reduce_only=True, trigger_px=trigger_px),
            OrderIntent("perp_short", "sell", ledger.short_qty),
        ),
    )

