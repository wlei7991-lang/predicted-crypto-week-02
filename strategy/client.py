"""predicted.gg REST API client with strict repo-to-tape order tagging.

All live race orders are sent with:
- asset_class = "crypto"
- time_in_force = "gtc"
- client_order_id = "mf1.<commit8>.<seq>" (strictly monotonic)
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "cobalt-drift-crypto/1.0"
QTY_DECIMALS = 6


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: float
    qty_text: str
    avg_entry_price: float = 0.0
    market_value: float = 0.0
    side: str = ""


def format_qty(qty: float, decimals: int = QTY_DECIMALS) -> str:
    """Round quantity down cleanly to fixed decimal precision."""
    if qty <= 0.0 or not math.isfinite(qty):
        return "0"
    scale = 10**decimals
    floored = math.floor(qty * scale + 1e-12) / scale
    if floored <= 0.0:
        return "0"
    text = f"{floored:.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def build_client_order_id(commit8: str, seq: int) -> str:
    return f"mf1.{commit8.lower()}.{seq}"


class PredictedClient:
    """Minimal stdlib HTTP client for https://api.predicted.gg."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 30) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {body[:400]}") from exc

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/v1/account")

    def get_positions(self) -> dict[str, Position]:
        doc = self._request("GET", "/v1/positions")
        out: dict[str, Position] = {}
        for item in doc.get("items", []):
            sym = str(item.get("symbol", "")).strip()
            if not sym:
                continue
            qty_text = str(item.get("qty") or "0")
            qty = float(qty_text)
            side = str(item.get("side") or "").lower()
            # Normalize signed quantity if venue reports positive qty with side="short"
            if side == "short" and qty > 0.0:
                qty = -qty
            out[sym] = Position(
                symbol=sym,
                qty=qty,
                qty_text=qty_text,
                avg_entry_price=float(item.get("avg_entry_price") or 0.0),
                market_value=float(item.get("market_value") or 0.0),
                side=side,
            )
        return out

    def count_filled_orders(self) -> int:
        """Count accepted filled orders (excluding resting mf1: bind orders)."""
        doc = self._request("GET", "/v1/orders?limit=100")
        fills = 0
        for item in doc.get("items", []):
            coid = str(item.get("client_order_id") or "")
            if coid.startswith("mf1:"):
                continue
            status = str(item.get("status") or "").lower()
            filled_qty = float(item.get("filled_qty") or 0.0)
            if status in ("filled", "partially_filled") or filled_qty > 0.0:
                fills += 1
        return fills

    def place_market_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        qty: str | None = None,
        notional: str | None = None,
    ) -> dict[str, Any]:
        if side not in ("buy", "sell"):
            raise ValueError(f"Invalid side: {side}")
        if (qty is None) == (notional is None):
            raise ValueError("Provide exactly one of qty or notional")
        payload: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if qty is not None:
            payload["qty"] = qty
        else:
            payload["notional"] = notional
        return self._request("POST", "/v1/orders", payload=payload)
