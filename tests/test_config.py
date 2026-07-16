from __future__ import annotations

import copy

import pytest

from bot.config import validate_config


def _production() -> dict:
    return {
        "execution": {
            "execution_target": "mainnet",
            "production_lock": True,
            "max_order_btc": 0.01,
            "leverage": 10,
            "reconcile_overlay": False,
        },
        "strategy": {
            "variant": "base",
            "base": "15m",
            "ema_timeframe": "1d",
            "tp_pct": 4.0,
            "sl_pct": 3.0,
            "naked_stop_pct": 5.0,
            "naked_stop_intrabar": False,
            "overlay": {"enable": False},
        },
        "risk": {"min_notional_usd": 10.0, "usdc_reserve_ratio": 0.2},
    }


def test_production_profile_accepts_locked_base() -> None:
    cfg = _production()
    assert validate_config(cfg) is cfg


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("strategy", "variant", "unhedge_2x"),
        ("strategy", "base", "1h"),
        ("strategy", "ema_timeframe", "4h"),
        ("strategy", "naked_stop_intrabar", True),
        ("execution", "reconcile_overlay", True),
    ],
)
def test_production_lock_rejects_strategy_drift(section: str, key: str, value) -> None:
    cfg = copy.deepcopy(_production())
    cfg[section][key] = value
    with pytest.raises(ValueError, match="production-locked|base requires"):
        validate_config(cfg)


def test_production_lock_accepts_approved_same_account_eth_overlay() -> None:
    cfg = _production()
    cfg["strategy"]["overlay"]["enable"] = True
    assert validate_config(cfg) is cfg


def test_production_lock_rejects_overlay_absolute_cap_drift() -> None:
    cfg = _production()
    cfg["strategy"]["overlay"]["max_order_notional_usd"] = 50.0
    with pytest.raises(ValueError, match="production-locked"):
        validate_config(cfg)


def test_disabled_overlay_minimal_config_remains_loadable() -> None:
    cfg = {
        "execution": {"execution_target": "mainnet"},
        "strategy": {"overlay": {"enable": False}},
    }
    assert validate_config(cfg) is cfg


def test_research_overlay_accepts_spot_driven_sizing_without_absolute_caps() -> None:
    cfg = {
        "execution": {"execution_target": "report_only"},
        "strategy": {"overlay": {"enable": True, "require_main_engine": True}},
    }
    assert validate_config(cfg) is cfg
