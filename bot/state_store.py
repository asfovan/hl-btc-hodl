from __future__ import annotations

import json
import os
import math
import tempfile
import fcntl
import re
from contextlib import contextmanager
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
    effective_ms: int = 0
    pending_transition: dict | None = None
    pending_stop: dict | None = None
    stop_exit: dict | None = None
    last_transition: dict | None = None

    def validate(self) -> None:
        if self.strategy.state not in {'NAKED_LONG', 'HEDGED', 'NAKED_2X'}:
            raise ValueError('invalid FSM state')
        for value in (self.strategy.naked_entry, self.strategy.hedge_entry, self.strategy.hedge_low,
                      self.long_stop_trigger, self.long_stop_qty, self.last_price):
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError('invalid FSM numeric field')
        for value in (self.last_bar_ms, self.effective_ms):
            if type(value) is not int or value < 0:
                raise ValueError('invalid FSM timestamp')
        for value in (self.pending_transition, self.pending_stop, self.stop_exit):
            if value is not None and (not isinstance(value, dict) or not value):
                raise ValueError('invalid recovery journal')
        def order_fields(row):
            if not isinstance(row, dict) or not re.fullmatch(r'0x[0-9a-fA-F]{32}', str(row.get('cloid', ''))):
                raise ValueError('invalid journal cloid')
            if type(row.get('submitted')) is not bool:
                raise ValueError('invalid journal submitted flag')
            value = row.get('qty')
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise ValueError('invalid journal quantity')
        if self.pending_stop:
            order_fields(self.pending_stop)
            value = self.pending_stop.get('px')
            if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                raise ValueError('invalid pending stop price')
        if self.pending_transition:
            journal = self.pending_transition
            target = {'HEDGE': 'HEDGED', 'UNHEDGE': 'NAKED_LONG'}.get(journal.get('action'))
            if target is None or journal.get('target') != target or type(journal.get('stage')) is not int or journal['stage'] not in range(4):
                raise ValueError('invalid pending transition action/stage')
            if not isinstance(journal.get('orders'), list):
                raise ValueError('invalid pending order collection')
            for row in journal['orders']:
                order_fields(row)
                leg = row.get('leg')
                method = {'close': 'market_close', 'open': 'market_open', 'spot': 'spot_market_buy'}.get(leg)
                if method is None or row.get('method') != method:
                    raise ValueError('invalid journal order method')
                if type(row.get('confirmed')) is not bool or (row['confirmed'] and not row.get('ack')):
                    raise ValueError('invalid journal confirmation')
                if leg != 'spot' and row.get('coin') != 'BTC':
                    raise ValueError('invalid journal coin')
                side = 'B' if leg == 'spot' or (leg == 'open' and target == 'NAKED_LONG') or (leg == 'close' and target == 'NAKED_LONG') else 'A'
                if row.get('side') != side or row.get('symbol') != ('UBTC/USDC' if leg == 'spot' else 'BTC'):
                    raise ValueError('invalid journal side/symbol')
                if type(row.get('created_ms')) is not int or row['created_ms'] < 0:
                    raise ValueError('invalid journal timestamp')
                if not isinstance(row.get('before'), list) or len(row['before']) != 3:
                    raise ValueError('invalid pre-order snapshot')
                if any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in row['before']):
                    raise ValueError('invalid pre-order quantity')
        # Recursively reject NaN/Infinity in acknowledgements and fill archives.
        json.dumps(asdict(self), allow_nan=False)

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
        state = BotState(
            strategy=StrategyState(**st),
            schema_version=SCHEMA_VERSION,
            last_bar_ms=raw.get("last_bar_ms", 0),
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
            effective_ms=raw.get('effective_ms', 0),
            pending_transition=raw.get('pending_transition'),
            pending_stop=raw.get('pending_stop'),
            stop_exit=raw.get('stop_exit'),
            last_transition=raw.get('last_transition'),
        )
        state.validate()
        return state

    def save(self, state: BotState) -> None:
        state.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(state)
        payload["schema_version"] = SCHEMA_VERSION
        payload.pop("ledger", None)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + '.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @contextmanager
    def lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(self.path.suffix + '.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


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
