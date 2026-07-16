from __future__ import annotations

import copy

import pytest

from bot.config import validate_config


def _production() -> dict:
    return {
        "execution": {
            "execution_target": "mainnet",
            "production_lock": True,
            "leverage": 10,
        },
        "strategy": {
            "variant": "unhedge_2x",
            "base": "15m",
            "ema_timeframe": "1d",
            "tp_pct": 4.0,
            "sl_pct": 3.0,
            "naked_stop_pct": 5.0,
            "naked_stop_intrabar": True,
            "overlay": {"enable": True},
        },
        "risk": {"reconcile_overlay": False, "min_notional_usd": 10.0, "usdc_reserve_ratio": 0.2},
    }


def test_production_profile_accepts_locked_unhedge_split() -> None:
    cfg = _production()
    assert validate_config(cfg) is cfg


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("strategy", "variant", "base"),
        ("strategy", "base", "1h"),
        ("strategy", "ema_timeframe", "4h"),
        ("strategy", "naked_stop_intrabar", False),
        ("strategy", "overlay", {"enable": False}),
        ("risk", "reconcile_overlay", True),
    ],
)
def test_production_lock_rejects_strategy_drift(section: str, key: str, value) -> None:
    cfg = copy.deepcopy(_production())
    cfg[section][key] = value
    with pytest.raises(ValueError, match="production-locked|base requires"):
        validate_config(cfg)


@pytest.mark.parametrize("key", ["max_order_btc", "reconcile_overlay", "slip", "perp_fee", "spot_fee"])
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
