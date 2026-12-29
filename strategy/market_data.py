"""Public market data adapters for Hyperliquid perpetuals and Kraken spot.

Zero third-party dependencies: uses urllib.request only.
predicted.gg serves execution, account, and positions only (no market quotes),
so prices, hourly candles, and funding rates are sourced from Hyperliquid's
public info endpoint with Kraken spot ticker as a clean fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import time
from typing import Any
from urllib.request import Request, urlopen

USER_AGENT = "cobalt-drift-crypto/1.0"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker"
KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"

PERP_RE = re.compile(r"^([A-Z0-9]+)-PERP\.HYPERLIQUID$")
SPOT_RE = re.compile(r"^([A-Z0-9]+)-USD$")


@dataclass(frozen=True)
class MarketSnapshot:
    symbol: str
    mark_price: float
    hourly_closes: tuple[float, ...]
    funding_rate_hourly: float = 0.0
    is_perp: bool = True
    volume_24h_usd: float = 0.0
    sz_decimals: int = 4


def _http_json(url: str, payload: Any = None, timeout: int = 15) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(
        url,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_perp_base(symbol: str) -> str | None:
    m = PERP_RE.match(symbol)
    return m.group(1) if m else None


def parse_spot_base(symbol: str) -> str | None:
    m = SPOT_RE.match(symbol)
    return m.group(1) if m else None


def fetch_hyperliquid_meta_and_ctxs() -> dict[str, dict[str, float]]:
    """Fetch live mark prices, hourly funding, and 24h notional volume for all HL perps."""
    body = _http_json(HYPERLIQUID_INFO_URL, payload={"type": "metaAndAssetCtxs"})
    if not isinstance(body, list) or len(body) < 2:
        raise RuntimeError("Unexpected Hyperliquid metaAndAssetCtxs payload")
    universe = body[0].get("universe", [])
    ctxs = body[1]
    out: dict[str, dict[str, float]] = {}
    for meta, ctx in zip(universe, ctxs):
        coin = str(meta.get("name", "")).upper()
        if not coin:
            continue
        try:
            mark = float(ctx.get("markPx") or ctx.get("midPx") or 0.0)
            funding = float(ctx.get("funding") or 0.0)
            vol24 = float(ctx.get("dayNtlVlm") or 0.0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(mark) and mark > 0.0:
            sz_dec = int(meta.get("szDecimals") if meta.get("szDecimals") is not None else 4)
            out[coin] = {
                "mark_price": mark,
                "funding_rate_hourly": funding if math.isfinite(funding) else 0.0,
                "volume_24h_usd": vol24 if math.isfinite(vol24) else 0.0,
                "sz_decimals": max(0, min(6, sz_dec)),
            }
    return out


def fetch_hyperliquid_hourly_closes(coin: str, lookback_hours: int = 72) -> list[float]:
    """Fetch recent 1h close prices for a Hyperliquid perpetual coin."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - (lookback_hours + 2) * 3600 * 1000
    candles = _http_json(
        HYPERLIQUID_INFO_URL,
        payload={
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": "1h",
                "startTime": start_ms,
                "endTime": now_ms,
            },
        },
    )
    if not isinstance(candles, list):
        return []
    closes: list[float] = []
    for row in candles:
        try:
            c = float(row["c"])
            if math.isfinite(c) and c > 0.0:
                closes.append(c)
        except (KeyError, TypeError, ValueError):
            continue
    return closes[-lookback_hours:]


def fetch_kraken_spot_snapshots(symbols: list[str], lookback_hours: int = 72) -> dict[str, MarketSnapshot]:
    """Fetch spot mid prices and 1h OHLC closes from Kraken public API."""
    spot_syms = [s for s in symbols if parse_spot_base(s) is not None]
    if not spot_syms:
        return {}
    query = ",".join(s.replace("-", "/") for s in spot_syms)
    ticker_doc = _http_json(f"{KRAKEN_TICKER_URL}?assetVersion=1&pair={query}")
    result = ticker_doc.get("result") or {}
    out: dict[str, MarketSnapshot] = {}
    for sym in spot_syms:
        pair = sym.replace("-", "/")
        tick = result.get(pair)
        if not tick:
            continue
        ask = float(tick["a"][0])
        bid = float(tick["b"][0])
        if not (ask > 0.0 and bid > 0.0):
            continue
        mid = 0.5 * (ask + bid)
        closes: list[float] = []
        try:
            ohlc_doc = _http_json(f"{KRAKEN_OHLC_URL}?pair={pair}&interval=60")
            ohlc_res = ohlc_doc.get("result") or {}
            for k, rows in ohlc_res.items():
                if k == "last" or not isinstance(rows, list):
                    continue
                for r in rows[-lookback_hours:]:
                    c = float(r[4])
                    if math.isfinite(c) and c > 0.0:
                        closes.append(c)
                break
        except Exception:
            closes = [mid]
        if not closes:
            closes = [mid]
        out[sym] = MarketSnapshot(
            symbol=sym,
            mark_price=mid,
            hourly_closes=tuple(closes),
            funding_rate_hourly=0.0,
            is_perp=False,
        )
    return out


def fetch_market_snapshots(symbols: tuple[str, ...], lookback_hours: int = 72) -> dict[str, MarketSnapshot]:
    """Fetch unified MarketSnapshot map for both perp and spot symbols."""
    snapshots: dict[str, MarketSnapshot] = {}
    perp_syms = [s for s in symbols if parse_perp_base(s) is not None]
    spot_syms = [s for s in symbols if parse_spot_base(s) is not None]

    if perp_syms:
        hl_meta = fetch_hyperliquid_meta_and_ctxs()
        for sym in perp_syms:
            base = parse_perp_base(sym)
            if not base or base not in hl_meta:
                continue
            info = hl_meta[base]
            closes = fetch_hyperliquid_hourly_closes(base, lookback_hours=lookback_hours)
            mark = info["mark_price"]
            if closes:
                closes = closes[:-1] + [mark] if len(closes) >= 2 else closes + [mark]
            else:
                closes = [mark]
            snapshots[sym] = MarketSnapshot(
                symbol=sym,
                mark_price=mark,
                hourly_closes=tuple(closes),
                funding_rate_hourly=info["funding_rate_hourly"],
                is_perp=True,
                volume_24h_usd=info["volume_24h_usd"],
                sz_decimals=int(info.get("sz_decimals", 4)),
            )

    if spot_syms:
        snapshots.update(fetch_kraken_spot_snapshots(spot_syms, lookback_hours=lookback_hours))

    return snapshots
