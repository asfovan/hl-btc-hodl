from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from strategy.models import NAKED_LONG, StrategyState


SCHEMA_VERSION = 2


@dataclass
class BotState:
    strategy: StrategyState
    schema_version: int = SCHEMA_VERSION
    last_bar_ms: int = 0
    long_stop_oid: int | None = None
    long_stop_trigger: float = 0.0
    long_stop_qty: float = 0.0
    protection_status: str = ""
    protection_error: str = ""
    # HL fills do not expose our own client order prefix reliably. Persist bot
    # spot-buy order ids so automatic cashflow sync can exclude strategy buys.
    bot_spot_oids: list[int] = field(default_factory=list)
    last_price: float = 0.0
    # Current daily EMA21 + its close, persisted each tick so the dashboard can
    # show EMA21 / deviation and recompute the cross-down trigger (mirrors
    # hl-btc-lever's fs.ema_i / fs.c_i). None on legacy rows written before this.
    ema_i: float | None = None
    c_i: float | None = None
    updated_at: str = ""

    @classmethod
    def fresh(cls) -> "BotState":
        return cls(strategy=StrategyState(state=NAKED_LONG))


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> BotState:
        if not self.path.exists():
            return BotState.fresh()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        st = raw.get("strategy") or {}
        return BotState(
            strategy=StrategyState(**st),
            schema_version=SCHEMA_VERSION,
            last_bar_ms=int(raw.get("last_bar_ms") or 0),
            long_stop_oid=raw.get("long_stop_oid"),
            long_stop_trigger=float(raw.get("long_stop_trigger") or 0.0),
            long_stop_qty=float(raw.get("long_stop_qty") or 0.0),
            protection_status=str(raw.get("protection_status") or ""),
            protection_error=str(raw.get("protection_error") or ""),
            bot_spot_oids=[int(x) for x in raw.get("bot_spot_oids") or []],
            last_price=float(raw.get("last_price") or 0.0),
            ema_i=(float(raw["ema_i"]) if raw.get("ema_i") is not None else None),
            c_i=(float(raw["c_i"]) if raw.get("c_i") is not None else None),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def save(self, state: BotState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(state)
        payload["schema_version"] = SCHEMA_VERSION
        payload.pop("ledger", None)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


class NavSnapshotStore:
    """Account-NAV time series (append-only JSONL, one line per tick).

    Separate responsibility from fsm_state.json (which holds only the CURRENT
    state): this keeps HISTORY for the dashboard's dense NAV / BTC-stack curve.
    Each line is a standalone JSON object, append-only — a crash loses at most the
    line being written; already-flushed lines are intact, so no atomic whole-file
    rewrite is needed. Each record:
      ts        UTC milliseconds
      nav       full account NAV in USD (equity_usd + UBTC inventory value)
      spot_btc  UBTC spot stack (the accumulation axis), optional
      state     strategy state (NAKED_LONG / HEDGED ...), optional
    Persisting is pure telemetry: a write failure loses one data point, so the
    CALLER MUST fail open — it must never block trading.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(
        self,
        *,
        ts: int,
        nav: float,
        spot_btc: float | None = None,
        state: str | None = None,
    ) -> None:
        rec: dict = {"ts": int(ts), "nav": float(nav)}
        if spot_btc is not None:
            rec["spot_btc"] = float(spot_btc)
        if state is not None:
            rec["state"] = str(state)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
