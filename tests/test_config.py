from __future__ import annotations

import copy

import pytest

from bot.config import DEFAULT_CONFIG, load_config, validate_config


def _production() -> dict:
    return {
        "execution": {
            "execution_target": "mainnet",
            "production_lock": True,
            "leverage": 10,
            "gap_auto_recovery": {"enabled": True, "max_hold_bars": 8},
        },
        "strategy": {
            "variant": "unhedge_2x",
            "base": "15m",
            "ema_timeframe": "1d",
            "tp_pct": 4.0,
            "sl_pct": 3.0,
            "naked_stop_pct": 5.0,
            "overlay": {"enable": False},
        },
        "risk": {
            "reconcile_overlay": False,
            "min_notional_usd": 10.0,
            "usdc_reserve_ratio": 0.2,
        },
    }


def test_production_profile_accepts_locked_unhedge_split() -> None:
    cfg = _production()
    assert validate_config(cfg) is cfg


def test_committed_production_config_keeps_eth_overlay_disabled() -> None:
    cfg = load_config(DEFAULT_CONFIG)
    assert cfg["strategy"]["variant"] == "unhedge_2x"
    assert cfg["strategy"]["overlay"]["enable"] is False
    assert cfg["execution"]["gap_auto_recovery"] == {"enabled": True, "max_hold_bars": 8}


def test_production_gap_auto_recovery_is_limited_to_eight_bars() -> None:
    cfg = copy.deepcopy(_production())
    cfg["execution"]["gap_auto_recovery"]["max_hold_bars"] = 9
    with pytest.raises(ValueError, match="production-limited to 8"):
        validate_config(cfg)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"enabled": "yes", "max_hold_bars": 8}, "enabled must be boolean"),
        ({"enabled": True, "max_hold_bars": 1}, "must be >= 2"),
        ({"enabled": True, "max_hold_bars": 2.5}, "must be an integer"),
    ],
)
def test_gap_auto_recovery_config_validation(value, message: str) -> None:
    cfg = copy.deepcopy(_production())
    cfg["execution"]["production_lock"] = False
    cfg["execution"]["gap_auto_recovery"] = value
    with pytest.raises(ValueError, match=message):
        validate_config(cfg)


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("strategy", "variant", "base"),
        ("strategy", "base", "1h"),
        ("strategy", "ema_timeframe", "4h"),
        ("strategy", "overlay", {"enable": True}),
        ("risk", "reconcile_overlay", True),
    ],
)
def test_production_lock_rejects_strategy_drift(section: str, key: str, value) -> None:
    cfg = copy.deepcopy(_production())
    cfg[section][key] = value
    with pytest.raises(ValueError, match="production-locked"):
        validate_config(cfg)


@pytest.mark.parametrize(
    "key",
    ["max_order_btc", "reconcile_overlay", "slip", "perp_fee", "spot_fee", "expected_account_mode"],
)
def test_deprecated_execution_fields_are_explicitly_rejected(key: str) -> None:
    cfg = copy.deepcopy(_production())
    cfg["execution"][key] = False if key == "reconcile_overlay" else 0.1
    with pytest.raises(ValueError, match=rf"execution\.{key} 已废弃"):
        validate_config(cfg)


def test_risk_reconcile_overlay_must_be_boolean() -> None:
    cfg = copy.deepcopy(_production())
    cfg["execution"]["production_lock"] = False
    cfg["risk"]["reconcile_overlay"] = "yes"
    with pytest.raises(ValueError, match="risk.reconcile_overlay must be boolean"):
        validate_config(cfg)


def test_research_overlay_accepts_spot_driven_sizing_without_absolute_caps() -> None:
    cfg = {
        "execution": {"execution_target": "report_only"},
        "strategy": {"overlay": {"enable": True, "require_main_engine": True}},
    }
    assert validate_config(cfg) is cfg


@pytest.mark.parametrize("key", ["long_overlay_mult", "naked_stop_intrabar", "rebalance_enabled"])
def test_deprecated_strategy_fields_are_explicitly_rejected(key: str) -> None:
    cfg = copy.deepcopy(_production())
    cfg["strategy"][key] = True
    with pytest.raises(ValueError, match=rf"strategy\.{key} 已废弃"):
        validate_config(cfg)


@pytest.mark.parametrize(
    "key",
    [
        "margin_mode",
        "max_order_notional_usd",
        "max_position_notional_usd",
        "max_unified_account_ratio_for_entry",
        "max_portfolio_margin_ratio_for_entry",
        "maker_fee",
        "taker_fee",
        "sl_slip",
    ],
)
def test_deprecated_overlay_fields_are_explicitly_rejected(key: str) -> None:
    cfg = copy.deepcopy(_production())
    cfg["strategy"]["overlay"][key] = 0.1
    with pytest.raises(ValueError, match=rf"strategy\.overlay\.{key} 已废弃"):
        validate_config(cfg)
