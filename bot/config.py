from __future__ import annotations

from pathlib import Path
from typing import Any
import math

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "configs" / "config.yaml"


def _number(value: Any, name: str, *, low: float | None = None, high: float | None = None) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if low is not None and out < low:
        raise ValueError(f"{name} must be >= {low}, got {out}")
    if high is not None and out > high:
        raise ValueError(f"{name} must be <= {high}, got {out}")
    return out


def validate_config(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("config root must be a mapping")
    execution = data.get("execution")
    strategy = data.get("strategy")
    risk = data.get("risk") or {}
    if not isinstance(execution, dict) or not isinstance(strategy, dict) or not isinstance(risk, dict):
        raise ValueError("execution and strategy must be mappings; risk must be a mapping when present")

    target = str(execution.get("execution_target") or "")
    if target not in {"none", "report_only", "mainnet"}:
        raise ValueError(f"invalid execution.execution_target={target!r}")
    variant = str(strategy.get("variant") or "base")
    if variant not in {"base", "unhedge_2x"}:
        raise ValueError(f"invalid strategy.variant={variant!r}")
    if not isinstance(strategy.get("naked_stop_intrabar", False), bool):
        raise ValueError("strategy.naked_stop_intrabar must be boolean")
    if variant == "base" and strategy.get("naked_stop_intrabar", False):
        raise ValueError("base requires strategy.naked_stop_intrabar=false")
    if not isinstance(execution.get("reconcile_overlay", False), bool):
        raise ValueError("execution.reconcile_overlay must be boolean")

    for key, default in (("tp_pct", 4.0), ("sl_pct", 3.0), ("naked_stop_pct", 5.0)):
        value = _number(strategy.get(key, default), f"strategy.{key}", low=0.0, high=100.0)
        if value <= 0:
            raise ValueError(f"strategy.{key} must be > 0")
    _number(strategy.get("long_overlay_mult", 1.0), "strategy.long_overlay_mult", low=0.0, high=10.0)
    if "max_order_btc" in execution:
        _number(execution.get("max_order_btc"), "execution.max_order_btc", low=0.00000001)
    if "leverage" in execution:
        _number(execution.get("leverage"), "execution.leverage", low=1.0, high=50.0)
    expected_account_mode = str(execution.get("expected_account_mode") or "unified")
    if expected_account_mode not in {"unified", "portfolio_margin"}:
        raise ValueError(f"invalid execution.expected_account_mode={expected_account_mode!r}")
    _number(risk.get("min_notional_usd", 0.0), "risk.min_notional_usd", low=0.0)
    _number(risk.get("usdc_reserve_ratio", 0.0), "risk.usdc_reserve_ratio", low=0.0, high=1.0)

    overlay = strategy.get("overlay") or {}
    if not isinstance(overlay, dict):
        raise ValueError("strategy.overlay must be a mapping")
    if not isinstance(overlay.get("enable", False), bool):
        raise ValueError("strategy.overlay.enable must be boolean")
    if not isinstance(overlay.get("require_main_engine", True), bool):
        raise ValueError("strategy.overlay.require_main_engine must be boolean")
    if not isinstance(overlay.get("allow_entry_when_hedged", False), bool):
        raise ValueError("strategy.overlay.allow_entry_when_hedged must be boolean")
    _number(
        overlay.get("main_engine_max_age_seconds", 1200.0),
        "strategy.overlay.main_engine_max_age_seconds",
        low=60.0,
        high=86400.0,
    )
    drop = _number(overlay.get("drop_trigger", 0.10), "strategy.overlay.drop_trigger", low=0.000001, high=0.999999)
    mult = _number(overlay.get("mult", 0.10), "strategy.overlay.mult", low=0.000001, high=10.0)
    sl = _number(overlay.get("sl", 0.05), "strategy.overlay.sl", low=0.0, high=0.999999)
    _number(overlay.get("leverage", 5), "strategy.overlay.leverage", low=1.0, high=50.0)
    max_order_notional = _number(
        overlay.get("max_order_notional_usd", 0.0),
        "strategy.overlay.max_order_notional_usd",
        low=0.0,
    )
    max_position_notional = _number(
        overlay.get("max_position_notional_usd", 0.0),
        "strategy.overlay.max_position_notional_usd",
        low=0.0,
    )
    _number(overlay.get("min_base_reserve_ratio", 0.20), "strategy.overlay.min_base_reserve_ratio", low=0.0, high=1.0)
    _number(overlay.get("min_operational_buffer_usd", 10.0), "strategy.overlay.min_operational_buffer_usd", low=0.0)
    _number(
        overlay.get("max_unified_account_ratio_for_entry", 0.70),
        "strategy.overlay.max_unified_account_ratio_for_entry",
        low=0.0,
        high=1.0,
    )
    _number(
        overlay.get("max_portfolio_margin_ratio_for_entry", 0.70),
        "strategy.overlay.max_portfolio_margin_ratio_for_entry",
        low=0.0,
        high=0.95,
    )
    if str(overlay.get("symbol") or "ETH") != "ETH":
        raise ValueError("strategy.overlay.symbol must be ETH")
    if str(overlay.get("account_scope") or "main") != "main":
        raise ValueError("strategy.overlay.account_scope must be main")
    if str(overlay.get("margin_mode") or "cross") != "cross":
        raise ValueError("strategy.overlay.margin_mode must be cross")
    if str(overlay.get("sizing_basis") or "btc_spot_market_value") != "btc_spot_market_value":
        raise ValueError("strategy.overlay.sizing_basis must be btc_spot_market_value")
    ladder = overlay.get("tp_ladder", [1.0, 1.5, 2.0])
    splits = overlay.get("tp_splits", [0.5, 0.25, 0.25])
    if not isinstance(ladder, list) or not isinstance(splits, list) or len(ladder) != len(splits) or not ladder:
        raise ValueError("strategy.overlay tp_ladder/tp_splits must be non-empty equal-length lists")
    if abs(sum(_number(x, "strategy.overlay.tp_splits[]", low=0.0, high=1.0) for x in splits) - 1.0) > 1e-9:
        raise ValueError("strategy.overlay.tp_splits must sum to 1")
    for value in ladder:
        _number(value, "strategy.overlay.tp_ladder[]", low=0.0)
    if (
        target == "mainnet"
        and execution.get("production_lock", False)
        and overlay.get("enable", False)
    ):
        raise ValueError("strategy.overlay.enable is production-locked to false, got true")
    if overlay.get("enable", False):
        if not overlay.get("require_main_engine", True):
            raise ValueError("enabled overlay requires strategy.overlay.require_main_engine=true")
        if max_order_notional <= 0 or max_position_notional <= 0:
            raise ValueError("enabled overlay requires positive USD notional caps")
        if max_order_notional > max_position_notional:
            raise ValueError("overlay max_order_notional_usd cannot exceed max_position_notional_usd")

    if "production_lock" in execution and not isinstance(execution.get("production_lock"), bool):
        raise ValueError("execution.production_lock must be boolean")
    if target == "mainnet" and execution.get("production_lock", False):
        locked = {
            "strategy.variant": (variant, "base"),
            "strategy.base": (str(strategy.get("base") or ""), "15m"),
            "strategy.ema_timeframe": (str(strategy.get("ema_timeframe") or ""), "1d"),
            "strategy.tp_pct": (float(strategy["tp_pct"]), 4.0),
            "strategy.sl_pct": (float(strategy["sl_pct"]), 3.0),
            "strategy.naked_stop_pct": (float(strategy["naked_stop_pct"]), 5.0),
            "strategy.naked_stop_intrabar": (strategy.get("naked_stop_intrabar"), False),
            "execution.reconcile_overlay": (execution.get("reconcile_overlay"), False),
            "strategy.overlay.enable": (overlay.get("enable", False), False),
            "strategy.overlay.symbol": (str(overlay.get("symbol") or "ETH"), "ETH"),
            "strategy.overlay.account_scope": (str(overlay.get("account_scope") or "main"), "main"),
            "strategy.overlay.margin_mode": (str(overlay.get("margin_mode") or "cross"), "cross"),
            "strategy.overlay.drop_trigger": (drop, 0.10),
            "strategy.overlay.mult": (mult, 0.10),
            "strategy.overlay.sl": (sl, 0.05),
            "strategy.overlay.allow_entry_when_hedged": (overlay.get("allow_entry_when_hedged", False), False),
        }
        for name, (actual, expected) in locked.items():
            if actual != expected:
                raise ValueError(f"{name} is production-locked to {expected!r}, got {actual!r}")
    return data


def load_config(path: str | Path = DEFAULT_CONFIG) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return validate_config(data)
