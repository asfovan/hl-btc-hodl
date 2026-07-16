from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from strategy.overlay_machine import OverlayLeg, OverlayState


@dataclass
class OverlayOrderAnchors:
    entry_oid: int | None = None
    entry_cloid: str | None = None
    tp1_oid: int | None = None
    tp1_cloid: str | None = None
    tp2_oid: int | None = None
    tp2_cloid: str | None = None
    tp3_oid: int | None = None
    tp3_cloid: str | None = None
    sl_oid: int | None = None
    sl_cloid: str | None = None


@dataclass
class OverlayBotState:
    leg: OverlayLeg
    orders: OverlayOrderAnchors
    symbol: str = "ETH"
    account_mode: str = ""
    realized_usd: float = 0.0
    cycle_started_ms: int = 0
    owned_order_slots: dict[str, str] = field(default_factory=dict)
    processed_fill_keys: list[str] = field(default_factory=list)
    updated_ms: int = 0
    last_truth_ms: int = 0

    @classmethod
    def fresh(cls, anchor: float, *, now_ms: int = 0) -> "OverlayBotState":
        return cls(leg=OverlayLeg(state=OverlayState.FLAT, anchor=anchor),
                   orders=OverlayOrderAnchors(), cycle_started_ms=now_ms, updated_ms=now_ms)


def _leg_from_raw(raw: dict[str, Any]) -> OverlayLeg:
    return OverlayLeg(
        state=OverlayState(str(raw.get("state") or "FLAT")),
        anchor=float(raw.get("anchor") or 0.0),
        entry_px=float(raw.get("entry_px") or 0.0),
        notional_usd=float(raw.get("notional_usd") or 0.0),
        contracts_open=float(raw.get("contracts_open") or 0.0),
        contracts_remaining=float(raw.get("contracts_remaining") or 0.0),
        tp_done=int(raw.get("tp_done") or 0),
        realized_btc=float(raw.get("realized_btc") or 0.0),
    )


class OverlayStateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> OverlayBotState | None:
        if not self.path.exists():
            return None
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        orders = OverlayOrderAnchors(**(raw.get("orders") or {}))
        owned_order_slots = {
            str(key): str(value)
            for key, value in (raw.get("owned_order_slots") or {}).items()
        }
        for slot, oid in (
            ("entry", orders.entry_oid),
            ("tp1", orders.tp1_oid),
            ("tp2", orders.tp2_oid),
            ("tp3", orders.tp3_oid),
            ("sl", orders.sl_oid),
        ):
            if oid is not None:
                owned_order_slots.setdefault(str(oid), slot)
        updated_ms = int(raw.get("updated_ms") or 0)
        last_truth_ms = int(raw.get("last_truth_ms") or 0)
        return OverlayBotState(
            leg=_leg_from_raw(raw.get("leg") or {}),
            orders=orders,
            symbol=str(raw.get("symbol") or "ETH"),
            account_mode=str(raw.get("account_mode") or ""),
            realized_usd=float(raw.get("realized_usd") or 0.0),
            cycle_started_ms=int(raw.get("cycle_started_ms") or updated_ms or last_truth_ms),
            owned_order_slots=owned_order_slots,
            processed_fill_keys=[str(value) for value in (raw.get("processed_fill_keys") or [])],
            updated_ms=updated_ms,
            last_truth_ms=last_truth_ms,
        )

    def save(self, state: OverlayBotState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "leg": {
                "state": state.leg.state.value,
                "anchor": state.leg.anchor,
                "entry_px": state.leg.entry_px,
                "notional_usd": state.leg.notional_usd,
                "contracts_open": state.leg.contracts_open,
                "contracts_remaining": state.leg.contracts_remaining,
                "tp_done": state.leg.tp_done,
                "realized_btc": state.leg.realized_btc,
            },
            "orders": asdict(state.orders),
            "symbol": state.symbol,
            "account_mode": state.account_mode,
            "realized_usd": state.realized_usd,
            "cycle_started_ms": int(state.cycle_started_ms),
            "owned_order_slots": dict(state.owned_order_slots),
            "processed_fill_keys": list(state.processed_fill_keys),
            "updated_ms": int(state.updated_ms),
            "last_truth_ms": int(state.last_truth_ms),
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


class OverlayNavStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, *, ts: int, account_value: float, position_szi: float, state: str,
               entry_px: float = 0.0, upl_usd: float = 0.0,
               account_mode: str = "", account_ratio: float | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": int(ts),
            "account_value": float(account_value),
            "position_szi": float(position_szi),
            "entry_px": float(entry_px),
            "upl_usd": float(upl_usd),
            "state": str(state),
            "account_mode": str(account_mode),
            "account_ratio": None if account_ratio is None else float(account_ratio),
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
