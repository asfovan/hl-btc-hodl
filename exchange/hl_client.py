from __future__ import annotations

import re
from dataclasses import dataclass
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


class HyperliquidHodlClient:
    """Signed HL execution client for the BTC-HODL mirror.

    Perp methods mirror the V-D neighbor bot. `spot_market_buy()` adds the
    UBTC/USDC path needed by this strategy's BTC inventory ledger.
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

    def market_open(self, symbol: str, is_buy: bool, sz: float, slippage: float = 0.01) -> dict[str, Any]:
        if sz <= 0.0:
            raise ValueError("sz must be positive")
        resp = self.exchange.market_open(symbol, bool(is_buy), float(sz), None, float(slippage))
        out = _unwrap_order_response(resp)
        if out["resting"] or out["executedQty"] is None or _as_float(out["executedQty"]) <= 0.0:
            raise HlOrderError(f"market_open did not fill: {resp!r}")
        return out

    def market_close(self, symbol: str, sz: float | None = None, slippage: float = 0.01) -> dict[str, Any]:
        if sz is not None and sz <= 0.0:
            raise ValueError("sz must be positive")
        resp = self.exchange.market_close(symbol, None if sz is None else float(sz), None, float(slippage))
        return _unwrap_order_response(resp)

    def place_trigger(
        self,
        symbol: str,
        is_buy: bool,
        sz: float,
        trigger_px: float,
        tpsl: str,
        reduce_only: bool = True,
    ) -> dict[str, Any]:
        if sz <= 0.0:
            raise ValueError("sz must be positive")
        if trigger_px <= 0.0:
            raise ValueError("trigger_px must be positive")
        resp = self.exchange.order(
            symbol,
            bool(is_buy),
            float(sz),
            float(trigger_px),
            order_type={"trigger": {"triggerPx": float(trigger_px), "isMarket": True, "tpsl": tpsl}},
            reduce_only=reduce_only,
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

    def spot_market_buy(
        self,
        symbol: str = "UBTC/USDC",
        qty_btc_est: float = 0.0,
        slippage: float = 0.01,
    ) -> dict[str, Any]:
        """Buy UBTC spot by base quantity through an aggressive IOC order."""
        if qty_btc_est <= 0.0:
            raise ValueError("qty_btc_est must be positive")
        coin = self._resolve_spot_coin(symbol)
        resp = self.exchange.market_open(coin, True, float(qty_btc_est), None, float(slippage))
        out = _unwrap_order_response(resp)
        filled = _as_float(out.get("executedQty"))
        if out["resting"] or filled <= 0.0:
            raise HlOrderError(f"spot_market_buy did not fill: {resp!r}")
        out["symbol"] = symbol
        out["exchange_coin"] = coin
        out["requestedQty"] = qty_btc_est
        out["partial"] = filled < qty_btc_est
        return out
