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
    _number(risk.get("min_notional_usd", 0.0), "risk.min_notional_usd", low=0.0)
    _number(risk.get("usdc_reserve_ratio", 0.0), "risk.usdc_reserve_ratio", low=0.0, high=1.0)

    overlay = strategy.get("overlay") or {}
    if not isinstance(overlay, dict):
        raise ValueError("strategy.overlay must be a mapping")
    if not isinstance(overlay.get("enable", False), bool):
        raise ValueError("strategy.overlay.enable must be boolean")
    if not isinstance(overlay.get("require_main_heartbeat", True), bool):
        raise ValueError("strategy.overlay.require_main_heartbeat must be boolean")
    _number(
        overlay.get("main_heartbeat_max_age_minutes", 45.0),
        "strategy.overlay.main_heartbeat_max_age_minutes",
        low=1.0,
        high=1440.0,
    )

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
        }
        for name, (actual, expected) in locked.items():
            if actual != expected:
                raise ValueError(f"{name} is production-locked to {expected!r}, got {actual!r}")
    return data


def load_config(path: str | Path = DEFAULT_CONFIG) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return validate_config(data)
