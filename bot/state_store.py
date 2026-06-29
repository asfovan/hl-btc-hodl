from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from bot.coin_accounting import HodlLedger
from strategy.models import NAKED_LONG, StrategyState


@dataclass
class BotState:
    strategy: StrategyState
    ledger: HodlLedger
    last_bar_ms: int = 0
    long_stop_oid: int | None = None
    long_stop_trigger: float = 0.0
    long_stop_qty: float = 0.0
    last_price: float = 0.0
    updated_at: str = ""

    @classmethod
    def fresh(cls) -> "BotState":
        return cls(strategy=StrategyState(state=NAKED_LONG), ledger=HodlLedger(spot_btc=0.0))


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> BotState:
        if not self.path.exists():
            return BotState.fresh()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        st = raw.get("strategy") or {}
        ledger = raw.get("ledger") or {}
        return BotState(
            strategy=StrategyState(**st),
            ledger=HodlLedger(**ledger) if ledger else HodlLedger(spot_btc=0.0),
            last_bar_ms=int(raw.get("last_bar_ms") or 0),
            long_stop_oid=raw.get("long_stop_oid"),
            long_stop_trigger=float(raw.get("long_stop_trigger") or 0.0),
            long_stop_qty=float(raw.get("long_stop_qty") or 0.0),
            last_price=float(raw.get("last_price") or 0.0),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def save(self, state: BotState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(state)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
