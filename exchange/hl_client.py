from __future__ import annotations

import re
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Any


DEFAULT_BASE_URL = "https://api.hyperliquid.xyz"

_HEX_PRIVKEY = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HEX_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class HlOrderError(RuntimeError):
    """Hyperliquid order response was rejected or did not fill."""


@dataclass(frozen=True)
class HyperliquidCredentials:
    secret_key: str
    account_address: str


def load_env_file(path: str | Path) -> dict[str, str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"env file not found: {p}")
    out: dict[str, str] = {}
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def load_mainnet_credentials(path: str | Path = "configs/.env.mainnet") -> HyperliquidCredentials:
    """Load HL agent credentials.

    Accept both this repo's bootstrap names and hl-btc-lever's names:
    `HL_PRIVATE_KEY`/`HL_WALLET_ADDRESS` or `HL_SECRET_KEY`/`HL_ACCOUNT_ADDRESS`.
    """
    env = load_env_file(path)
    secret_key = env.get("HL_SECRET_KEY") or env.get("HL_PRIVATE_KEY") or ""
    account_address = env.get("HL_ACCOUNT_ADDRESS") or env.get("HL_WALLET_ADDRESS") or ""
    if not _HEX_PRIVKEY.fullmatch(secret_key):
        raise ValueError(f"missing/invalid HL private key in {path}")
    if not _HEX_ADDRESS.fullmatch(account_address):
        raise ValueError(f"missing/invalid HL account address in {path}")
    return HyperliquidCredentials(secret_key=secret_key, account_address=account_address)


def _unwrap_order_response(resp: Any) -> dict[str, Any]:
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise HlOrderError(f"order action failed: {resp!r}")
    data = ((resp.get("response") or {}).get("data") or {})
    statuses = data.get("statuses") or []
    if not statuses:
        raise HlOrderError(f"order action returned no statuses: {resp!r}")
    st = statuses[0]
    if "error" in st:
        raise HlOrderError(str(st["error"]))
    if "filled" in st:
        f = st["filled"]
        for key in ('totalSz', 'avgPx'):
            try:
                value = float(f[key])
            except (KeyError, ValueError, TypeError):
                raise HlOrderError(f'invalid fill field {key}') from None
            if isinstance(f[key], bool) or not math.isfinite(value) or value <= 0:
                raise HlOrderError(f'invalid fill field {key}')
        if type(f.get('oid')) is not int or f['oid'] <= 0:
            raise HlOrderError('invalid fill order id')
        return {
            "orderId": f.get("oid"),
            "executedQty": f.get("totalSz"),
            "avgPrice": f.get("avgPx"),
            "resting": False,
            "raw": resp,
        }
    if "resting" in st:
        return {
            "orderId": st["resting"].get("oid"),
            "executedQty": None,
            "avgPrice": None,
            "resting": True,
            "raw": resp,
        }
    raise HlOrderError(f"unrecognized order status: {st!r}")


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _coerce_cloid(cloid: Any | None) -> Any | None:
    """Normalize SDK cloid input.

    hyperliquid-python-sdk exposes `Cloid`, `Exchange.order(..., cloid=...)`,
    and `Exchange.cancel_by_cloid(...)`; `Cloid` must be `0x` + 32 hex chars.
    """
    if cloid is None:
        return None
    from hyperliquid.utils.types import Cloid

    if isinstance(cloid, Cloid):
        return cloid
    return Cloid.from_str(str(cloid))


class HyperliquidHodlClient:
    """Signed HL execution client for the BTC-HODL mirror.

    Perp methods mirror the V-D neighbor bot. `spot_market_buy()` adds the
    UBTC/USDC path needed by this strategy's live spot accumulation flow.
    """

    def __init__(
        self,
        creds: HyperliquidCredentials | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 10,
        exchange: Any | None = None,
    ) -> None:
        if exchange is not None:
            self.exchange = exchange
            self.account_address = getattr(exchange, "account_address", "")
            return
        if creds is None:
            raise ValueError("creds required when exchange is not injected")
        if "testnet" in base_url.lower():
            raise ValueError(f"refusing to trade against testnet base_url: {base_url!r}")
        from eth_account import Account
        from hyperliquid.exchange import Exchange

        wallet = Account.from_key(creds.secret_key)
        self.exchange = Exchange(
            wallet,
            base_url=base_url.rstrip("/"),
            account_address=creds.account_address,
            timeout=timeout_seconds,
        )
        self.account_address = creds.account_address

    @classmethod
    def from_env(
        cls,
        env_path: str | Path = "configs/.env.mainnet",
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 10,
    ) -> "HyperliquidHodlClient":
        return cls(load_mainnet_credentials(env_path), base_url=base_url, timeout_seconds=timeout_seconds)

    def _resolve_spot_coin(self, symbol: str) -> str:
        info = getattr(self.exchange, "info", None)
        name_to_coin = getattr(info, "name_to_coin", {}) if info is not None else {}
        return str(name_to_coin.get(symbol, symbol))

    def _round_size(self, symbol: str, sz: float) -> float:
        info = getattr(self.exchange, "info", None)
        decimals = 5
        if info is not None:
            try:
                asset = info.name_to_asset(symbol)
                decimals = int(info.asset_to_sz_decimals[asset])
            except Exception:
                decimals = 5
        step = Decimal(1).scaleb(-decimals)
        rounded = (Decimal(str(sz)) / step).to_integral_value(rounding=ROUND_DOWN) * step
        out = float(rounded)
        if out <= 0.0:
            raise ValueError(f"size rounds to zero for {symbol}: {sz}")
        return out

    def _round_price(self, symbol: str, price: float, *, is_buy: bool, passive: bool = False) -> float:
        info = getattr(self.exchange, "info", None)
        decimals = 5
        if info is not None:
            try:
                asset = info.name_to_asset(symbol)
                decimals = int(info.asset_to_sz_decimals[asset])
            except Exception:
                decimals = 5
        p = abs(Decimal(str(price)))
        if p <= 0:
            raise ValueError(f"price must be positive for {symbol}: {price}")
        max_decimals = max(0, 6 - decimals)
        int_digits = p.adjusted() + 1
        allowed_decimals = min(max_decimals, 5 - int_digits)
        if allowed_decimals < 0:
            allowed_decimals = 0
        tick = Decimal(1).scaleb(-allowed_decimals)
        if passive:
            mode = ROUND_DOWN if is_buy else ROUND_UP
        else:
            mode = ROUND_UP if is_buy else ROUND_DOWN
        return float((Decimal(str(price)) / tick).to_integral_value(rounding=mode) * tick)

    def market_open(self, symbol: str, is_buy: bool, sz: float, slippage: float = 0.01, cloid: Any = None) -> dict[str, Any]:
        if sz <= 0.0:
            raise ValueError("sz must be positive")
        sz = self._round_size(symbol, sz)
        kwargs = {'cloid': _coerce_cloid(cloid)} if cloid is not None else {}
        resp = self.exchange.market_open(symbol, bool(is_buy), sz, None, float(slippage), **kwargs)
        out = _unwrap_order_response(resp)
        if out["resting"] or out["executedQty"] is None or _as_float(out["executedQty"]) <= 0.0:
            raise HlOrderError(f"market_open did not fill: {resp!r}")
        return out

    def update_leverage(self, symbol: str, leverage: int, is_cross: bool = True) -> dict[str, Any]:
        resp = self.exchange.update_leverage(int(leverage), symbol, is_cross)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise HlOrderError(f"update_leverage failed: {resp!r}")
        return resp

    def market_close(self, symbol: str, sz: float | None = None, slippage: float = 0.01, cloid: Any = None) -> dict[str, Any]:
        if sz is not None and sz <= 0.0:
            raise ValueError("sz must be positive")
        kwargs = {'cloid': _coerce_cloid(cloid)} if cloid is not None else {}
        resp = self.exchange.market_close(symbol, None if sz is None else self._round_size(symbol, sz), None, float(slippage), **kwargs)
        out = _unwrap_order_response(resp)
        if out["resting"] or out["executedQty"] is None or _as_float(out["executedQty"]) <= 0.0:
            raise HlOrderError(f"market_close did not fill: {resp!r}")
        return out

    def place_trigger(
        self,
        symbol: str,
        is_buy: bool,
        sz: float,
        trigger_px: float,
        tpsl: str,
        reduce_only: bool = True,
        cloid: Any | None = None,
    ) -> dict[str, Any]:
        """Place an HL trigger order.

        `cloid` follows the SDK `Cloid` format (`0x` + 32 hex chars). HL docs
        expose reduce-only rejection/cancel statuses, but do not document an
        over-size trigger clamp guarantee; callers should keep SL size synced
        to the live position instead of relying on exchange-side trimming.
        """
        if sz <= 0.0:
            raise ValueError("sz must be positive")
        if trigger_px <= 0.0:
            raise ValueError("trigger_px must be positive")
        sz = self._round_size(symbol, sz)
        trigger_px = self._round_price(symbol, trigger_px, is_buy=is_buy)
        resp = self.exchange.order(
            symbol,
            bool(is_buy),
            sz,
            float(trigger_px),
            order_type={"trigger": {"triggerPx": float(trigger_px), "isMarket": True, "tpsl": tpsl}},
            reduce_only=reduce_only,
            cloid=_coerce_cloid(cloid),
        )
        return _unwrap_order_response(resp)

    def place_limit_alo(
        self,
        symbol: str,
        is_buy: bool,
        sz: float,
        px: float,
        *,
        reduce_only: bool = False,
        cloid: Any | None = None,
    ) -> dict[str, Any]:
        """Place a post-only ALO limit order.

        HL returns an order-response `statuses[0].error` when an ALO would
        immediately match; `_unwrap_order_response` surfaces that as
        `HlOrderError`, so callers can handle gap/reprice paths explicitly.
        """
        if sz <= 0.0:
            raise ValueError("sz must be positive")
        if px <= 0.0:
            raise ValueError("px must be positive")
        sz = self._round_size(symbol, sz)
        px = self._round_price(symbol, px, is_buy=is_buy, passive=True)
        resp = self.exchange.order(
            symbol,
            bool(is_buy),
            sz,
            float(px),
            order_type={"limit": {"tif": "Alo"}},
            reduce_only=reduce_only,
            cloid=_coerce_cloid(cloid),
        )
        return _unwrap_order_response(resp)

    def cancel(self, symbol: str, oid: int) -> dict[str, Any]:
        resp = self.exchange.cancel(symbol, int(oid))
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise HlOrderError(f"cancel failed: {resp!r}")
        data = ((resp.get("response") or {}).get("data") or {})
        statuses = data.get("statuses") or []
        if statuses and isinstance(statuses[0], dict) and "error" in statuses[0]:
            raise HlOrderError(str(statuses[0]["error"]))
        return resp

    def cancel_by_cloid(self, symbol: str, cloid: Any) -> dict[str, Any]:
        """Cancel one order by SDK `Cloid` (`0x` + 32 hex chars)."""
        resp = self.exchange.cancel_by_cloid(symbol, _coerce_cloid(cloid))
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise HlOrderError(f"cancel_by_cloid failed: {resp!r}")
        data = ((resp.get("response") or {}).get("data") or {})
        statuses = data.get("statuses") or []
        if statuses and isinstance(statuses[0], dict) and "error" in statuses[0]:
            raise HlOrderError(str(statuses[0]["error"]))
        return resp

    def spot_market_buy(
        self,
        symbol: str = "UBTC/USDC",
        qty_btc_est: float = 0.0,
        slippage: float = 0.01,
        cloid: Any = None,
    ) -> dict[str, Any]:
        """Buy UBTC spot by base quantity through an aggressive IOC order."""
        if qty_btc_est <= 0.0:
            raise ValueError("qty_btc_est must be positive")
        coin = self._resolve_spot_coin(symbol)
        qty_btc_est = self._round_size(coin, qty_btc_est)
        kwargs = {'cloid': _coerce_cloid(cloid)} if cloid is not None else {}
        resp = self.exchange.market_open(coin, True, qty_btc_est, None, float(slippage), **kwargs)
        out = _unwrap_order_response(resp)
        filled = _as_float(out.get("executedQty"))
        if out["resting"] or filled <= 0.0:
            raise HlOrderError(f"spot_market_buy did not fill: {resp!r}")
        out["symbol"] = symbol
        out["exchange_coin"] = coin
        out["requestedQty"] = qty_btc_est
        out["partial"] = filled < qty_btc_est
        return out
