from __future__ import annotations

from dataclasses import dataclass


NAKED_LONG = "NAKED_LONG"
LEGACY_NAKED_2X = "NAKED_2X"
HEDGED = "HEDGED"

HOLD = "HOLD"
HEDGE = "HEDGE"
UNHEDGE = "UNHEDGE"

# Backward-compatible names used by the bootstrap scaffold/tests.
NAKED_2X = NAKED_LONG
TO_HEDGE = HEDGE
TO_NAKED_TP = UNHEDGE
TO_NAKED_SL = UNHEDGE


@dataclass(frozen=True)
class StrategyParams:
    tp_pct: float = 4.0
    sl_pct: float = 3.0
    naked_stop_pct: float = 5.0
    long_overlay_mult: float = 1.0

    @property
    def tp_frac(self) -> float:
        return self.tp_pct / 100.0

    @property
    def sl_frac(self) -> float:
        return self.sl_pct / 100.0

    @property
    def naked_stop_frac(self) -> float:
        return self.naked_stop_pct / 100.0


@dataclass(frozen=True)
class StrategyState:
    state: str = NAKED_LONG
    naked_entry: float = 0.0
    hedge_entry: float = 0.0
    hedge_low: float = 0.0


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""
