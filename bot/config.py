from __future__ import annotations

from pathlib import Path
from typing import Any
import math

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "configs" / "config.yaml"


def _number(value: Any, name: str, *, low: float | None = None, high: float | None = None) -> float:
    if isinstance(value, bool):
        raise ValueError(f'{name} must not be boolean')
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

    for key in (
        "max_order_btc",
        "reconcile_overlay",
        "slip",
        "perp_fee",
        "spot_fee",
        "expected_account_mode",
    ):
        if key in execution:
            raise ValueError(f"execution.{key} 已废弃")

    for key in ("long_overlay_mult", "naked_stop_intrabar", "rebalance_enabled"):
        if key in strategy:
            raise ValueError(f"strategy.{key} 已废弃")

    target = str(execution.get("execution_target") or "")
    if target not in {"none", "report_only", "mainnet"}:
        raise ValueError(f"invalid execution.execution_target={target!r}")
    variant = str(strategy.get("variant") or "base")
    if variant not in {"base", "unhedge_2x"}:
        raise ValueError(f"invalid strategy.variant={variant!r}")
    if not isinstance(risk.get("reconcile_overlay", False), bool):
        raise ValueError("risk.reconcile_overlay must be boolean")

    gap_recovery = execution.get("gap_auto_recovery") or {}
    if not isinstance(gap_recovery, dict):
        raise ValueError("execution.gap_auto_recovery must be a mapping")
    if not isinstance(gap_recovery.get("enabled", False), bool):
        raise ValueError("execution.gap_auto_recovery.enabled must be boolean")
    max_hold_bars = _number(
        gap_recovery.get("max_hold_bars", 8),
        "execution.gap_auto_recovery.max_hold_bars",
        low=2.0,
        high=96.0,
    )
    if not max_hold_bars.is_integer():
        raise ValueError("execution.gap_auto_recovery.max_hold_bars must be an integer")

    for key, default in (("tp_pct", 4.0), ("sl_pct", 3.0), ("naked_stop_pct", 5.0)):
        value = _number(strategy.get(key, default), f"strategy.{key}", low=0.0, high=100.0)
        if value <= 0:
            raise ValueError(f"strategy.{key} must be > 0")
    if "leverage" in execution:
        if not _number(execution.get("leverage"), "execution.leverage", low=1.0, high=50.0).is_integer():
            raise ValueError('execution.leverage must be an integer')
    _number(risk.get("min_notional_usd", 0.0), "risk.min_notional_usd", low=0.0)
    _number(risk.get('max_debt_ratio', 0.60), 'risk.max_debt_ratio', low=0.0, high=1.0)
    _number(risk.get("usdc_reserve_ratio", 0.0), "risk.usdc_reserve_ratio", low=0.0, high=1.0)
    overlay_account_ratio = _number(
        risk.get("max_overlay_entry_account_ratio", 0.70),
        "risk.max_overlay_entry_account_ratio",
        low=0.0,
        high=1.0,
    )

    overlay = strategy.get("overlay") or {}
    if not isinstance(overlay, dict):
        raise ValueError("strategy.overlay must be a mapping")
    for key in (
        "margin_mode",
        "max_order_notional_usd",
        "max_position_notional_usd",
        "max_unified_account_ratio_for_entry",
        "max_portfolio_margin_ratio_for_entry",
        "maker_fee",
        "taker_fee",
        "sl_slip",
    ):
        if key in overlay:
            raise ValueError(f"strategy.overlay.{key} 已废弃")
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
    mult = _number(overlay.get("mult", 1.0), "strategy.overlay.mult", low=0.000001, high=10.0)
    sl = _number(overlay.get("sl", 0.05), "strategy.overlay.sl", low=0.0, high=0.999999)
    _number(overlay.get("leverage", 10), "strategy.overlay.leverage", low=1.0, high=50.0)
    _number(overlay.get("min_operational_buffer_usd", 10.0), "strategy.overlay.min_operational_buffer_usd", low=0.0)
    if str(overlay.get("symbol") or "ETH") != "ETH":
        raise ValueError("strategy.overlay.symbol must be ETH")
    if str(overlay.get("account_scope") or "main") != "main":
        raise ValueError("strategy.overlay.account_scope must be main")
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
    if overlay.get("enable", False):
        if not overlay.get("require_main_engine", True):
            raise ValueError("enabled overlay requires strategy.overlay.require_main_engine=true")

    if "production_lock" in execution and not isinstance(execution.get("production_lock"), bool):
        raise ValueError("execution.production_lock must be boolean")
    if target == "mainnet" and execution.get("production_lock", False):
        if gap_recovery.get("enabled", False) and int(max_hold_bars) > 8:
            raise ValueError("execution.gap_auto_recovery.max_hold_bars is production-limited to 8")
        locked = {
            'execution.perp_symbol': (execution.get('perp_symbol', 'BTC'), 'BTC'),
            'execution.spot_symbol': (execution.get('spot_symbol', 'UBTC/USDC'), 'UBTC/USDC'),
            'strategy.symbol': (strategy.get('symbol', 'BTC'), 'BTC'),
            "strategy.variant": (variant, "unhedge_2x"),
            "strategy.base": (str(strategy.get("base") or ""), "15m"),
            "strategy.ema_timeframe": (str(strategy.get("ema_timeframe") or ""), "1d"),
            "strategy.tp_pct": (float(strategy["tp_pct"]), 4.0),
            "strategy.sl_pct": (float(strategy["sl_pct"]), 3.0),
            "strategy.naked_stop_pct": (float(strategy["naked_stop_pct"]), 5.0),
            "risk.reconcile_overlay": (risk.get("reconcile_overlay", False), False),
            "strategy.overlay.enable": (overlay.get("enable", False), False),
            "strategy.overlay.symbol": (str(overlay.get("symbol") or "ETH"), "ETH"),
        }
        for name, (actual, expected) in locked.items():
            if actual != expected:
                raise ValueError(f"{name} is production-locked to {expected!r}, got {actual!r}")
    return data


def load_config(path: str | Path = DEFAULT_CONFIG) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return validate_config(data)
