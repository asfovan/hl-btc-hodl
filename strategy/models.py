from __future__ import annotations

from dataclasses import dataclass


NAKED_2X = "NAKED_2X"
HEDGED = "HEDGED"

HOLD = "HOLD"
TO_HEDGE = "TO_HEDGE"
TO_NAKED_TP = "TO_NAKED_TP"
TO_NAKED_SL = "TO_NAKED_SL"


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
    state: str = NAKED_2X
    naked_entry: float = 0.0
    hedge_entry: float = 0.0
    hedge_low: float = 0.0


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""

