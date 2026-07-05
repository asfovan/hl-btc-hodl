from __future__ import annotations

import math

import pytest

from strategy.overlay_machine import (
    OverlayLeg,
    OverlayParams,
    OverlayState,
    desired_entry_px,
    desired_sl_px,
    desired_tp_pxs,
    entry_notional,
    is_flat,
    on_anchor_update,
    on_entry_fill,
    on_reset,
    on_sl_fill,
    on_tp_fill,
    tp_leg_contracts,
)


def test_overlay_params_validate_ladder_shape() -> None:
    with pytest.raises(ValueError):
        OverlayParams(0.1, 1.0, 0.05, tp_ladder=(1.0,), tp_splits=(0.5, 0.5))
    with pytest.raises(ValueError):
        OverlayParams(0.1, 1.0, 0.05, tp_splits=(0.4, 0.3, 0.2))


def test_price_formulas_match_locked_okx_overlay() -> None:
    params = OverlayParams(drop_trigger=0.10, mult=1.0, sl=0.05)
    assert desired_entry_px(100000.0, params.drop_trigger) == 90000.0
    assert desired_tp_pxs(90000.0, params.drop_trigger, params.tp_ladder) == pytest.approx(
        [99000.0, 103500.0, 108000.0]
    )
    assert desired_sl_px(90000.0, params.sl) == 85500.0
    assert entry_notional(params.mult, 2.0, 90000.0) == 180000.0


def test_tp_leg_contracts_floor_first_legs_last_leg_gets_remainder() -> None:
    assert tp_leg_contracts(3.0, (0.5, 0.25, 0.25), 1.0) == [1.0, 0.0, 2.0]
    legs = tp_leg_contracts(0.12345, (0.5, 0.25, 0.25), 0.00001)
    assert legs == pytest.approx([0.06172, 0.03086, 0.03087])
    assert math.isclose(sum(legs), 0.12345)


def test_state_transitions() -> None:
    leg = OverlayLeg(anchor=100.0)
    assert is_flat(leg)
    on_anchor_update(leg, 110.0)
    assert leg.anchor == 110.0

    on_entry_fill(leg, entry_px=99.0, notional_usd=990.0, contracts=0.01)
    assert leg.state == OverlayState.LONG
    assert leg.contracts_remaining == 0.01
    on_anchor_update(leg, 200.0)
    assert leg.anchor == 110.0

    on_tp_fill(leg, 0, 0.005)
    assert leg.tp_done == 0b001
    assert leg.contracts_remaining == 0.005
    on_sl_fill(leg)
    assert leg.contracts_remaining == 0.0

    on_reset(leg, 95.0)
    assert leg.state == OverlayState.FLAT
    assert leg.anchor == 95.0
    assert leg.entry_px == 0.0
    assert leg.tp_done == 0
