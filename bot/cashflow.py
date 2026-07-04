from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    except OSError:
        return []
    return out


class CashflowStore:
    """Append-only BTC cashflow JSONL.

    Rows are external spot BTC flows only. Strategy-owned UBTC buys are excluded
    before insertion, so dashboard can feed `amount_btc` directly into coin TWR.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def ext_ids(self) -> set[str]:
        return {str(r.get("ext_id")) for r in _read_jsonl(self.path) if r.get("ext_id")}

    def append_if_new(
        self,
        *,
        ext_id: str,
        ts: int,
        amount_btc: float,
        kind: str,
        note: str,
        created_ms: int,
        source: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not ext_id or ext_id in self.ext_ids():
            return None
        rec = {
            "ts": int(ts),
            "amount_btc": float(amount_btc),
            "kind": str(kind),
            "note": str(note),
            "created_ms": int(created_ms),
            "ext_id": str(ext_id),
        }
        if source:
            rec["source"] = source
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
        return rec


def read_cashflows(path: str | Path) -> list[dict[str, Any]]:
    return _read_jsonl(Path(path))


def _nav_ts_at_or_after(path: str | Path, ts: int) -> int | None:
    candidates: list[int] = []
    for r in _read_jsonl(Path(path)):
        row_ts = _i(r.get("ts"))
        if row_ts >= ts and r.get("spot_btc") is not None:
            candidates.append(row_ts)
    return min(candidates) if candidates else None


def _spot_aliases(info: Any, spot_symbol: str, spot_token: str) -> set[str]:
    aliases = {spot_symbol, spot_token}
    base = spot_symbol.split("/", 1)[0]
    if base:
        aliases.add(base)
    name_to_coin = getattr(info, "name_to_coin", {}) if info is not None else {}
    if isinstance(name_to_coin, dict):
        for key in (spot_symbol, spot_token, base):
            val = name_to_coin.get(key)
            if val:
                aliases.add(str(val))
    return {a for a in aliases if a}


def _fill_side(fill: dict[str, Any]) -> str | None:
    side = str(fill.get("side") or "").lower()
    if side in ("b", "buy"):
        return "buy"
    if side in ("a", "s", "sell"):
        return "sell"
    direction = str(fill.get("dir") or "").lower()
    if "buy" in direction or "open long" in direction or "close short" in direction:
        return "buy"
    if "sell" in direction or "close long" in direction or "open short" in direction:
        return "sell"
    return None


def _fee_asset(fill: dict[str, Any]) -> str:
    for key in ("feeToken", "feeCcy", "feeCurrency", "feeCoin"):
        raw = fill.get(key)
        if raw:
            return str(raw)
    return ""


def _amount_btc(fill: dict[str, Any], *, spot_aliases: set[str]) -> float:
    side = _fill_side(fill)
    if side is None:
        return 0.0
    sz = _f(fill.get("sz"))
    if sz <= 0.0:
        return 0.0
    amount = sz if side == "buy" else -sz
    fee_asset = _fee_asset(fill)
    if fee_asset and fee_asset in spot_aliases:
        fee = _f(fill.get("fee"))
        amount -= fee
    return amount


def _source_audit(fill: dict[str, Any]) -> dict[str, Any]:
    return {
        "coin": fill.get("coin"),
        "side": fill.get("side") or fill.get("dir"),
        "oid": fill.get("oid"),
        "time": fill.get("time"),
        "px": fill.get("px"),
        "sz": fill.get("sz"),
        "fee": fill.get("fee"),
        "fee_asset": _fee_asset(fill) or None,
    }


def _fill_ext_id(fill: dict[str, Any]) -> str:
    coin = str(fill.get("coin") or "")
    oid = str(fill.get("oid") or "")
    t = str(fill.get("time") or "")
    h = str(fill.get("hash") or "")
    side = str(fill.get("side") or fill.get("dir") or "")
    px = str(fill.get("px") or "")
    sz = str(fill.get("sz") or "")
    return "spot-" + "-".join([coin, oid, t, h, side, px, sz])


def _user_fills(account: Any, *, start_time: int, end_time: int) -> list[dict[str, Any]]:
    fn = getattr(account, "user_fills", None)
    if fn is None:
        return []
    try:
        rows = fn(start_time=start_time, end_time=end_time)
    except TypeError:
        rows = fn()
    return list(rows or []) if isinstance(rows, list) else []


def sync_spot_cashflows(
    *,
    account: Any,
    info: Any,
    cashflow_path: str | Path,
    nav_path: str | Path,
    now_ms: int,
    spot_symbol: str = "UBTC/USDC",
    spot_token: str = "UBTC",
    ignored_oids: Iterable[int] = (),
    lookback_ms: int = 3 * 24 * 60 * 60 * 1000,
) -> list[dict[str, Any]]:
    """Register manual UBTC spot fills as BTC-denominated external cashflows.

    Bot-owned spot buys are excluded by persisted order id. Cashflows are aligned
    to the first NAV point that already reflects the fill, matching TWR's
    beginning-of-period cashflow convention.
    """

    aliases = _spot_aliases(info, spot_symbol, spot_token)
    ignored = {int(x) for x in ignored_oids if x is not None}
    start = max(0, int(now_ms) - int(lookback_ms))
    store = CashflowStore(cashflow_path)
    inserted: list[dict[str, Any]] = []

    for fill in _user_fills(account, start_time=start, end_time=int(now_ms)):
        if str(fill.get("coin") or "") not in aliases:
            continue
        oid = _i(fill.get("oid"))
        if oid in ignored:
            continue
        fill_ts = _i(fill.get("time"))
        if fill_ts <= 0:
            continue
        aligned_ts = _nav_ts_at_or_after(nav_path, fill_ts)
        if aligned_ts is None:
            continue
        amount = _amount_btc(fill, spot_aliases=aliases)
        if amount == 0.0:
            continue
        kind = "deposit" if amount > 0 else "withdraw"
        rec = store.append_if_new(
            ext_id=_fill_ext_id(fill),
            ts=aligned_ts,
            amount_btc=amount,
            kind=kind,
            note=f"auto:spot-{_fill_side(fill)}:{fill.get('coin')}",
            created_ms=int(now_ms),
            source=_source_audit(fill),
        )
        if rec is not None:
            inserted.append(rec)
    return inserted
