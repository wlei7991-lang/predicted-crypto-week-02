"""Quantitative signal generation optimized for MPPM(gamma=10).

Combines:
1. Volatility-normalized dual-horizon EMA trend (fast 8h/28h + macro 16h/48h)
2. Overextension / exhaustion damping (24h Z-score + 14h RSI)
3. Hourly funding-rate carry tilt for perpetuals
4. Inverse-volatility portfolio weighting with gross and net caps
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

from strategy.config import StrategyConfig
from strategy.market_data import MarketSnapshot


@dataclass(frozen=True)
class SymbolSignal:
    symbol: str
    score: float            # [-1.0, +1.0] signed conviction
    hourly_vol: float       # realized 1h log-return volatility
    target_weight: float    # signed fraction of account equity
    reason: str


def compute_ema(values: Sequence[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    ema = float(values[0])
    for v in values[1:]:
        ema = alpha * float(v) + (1.0 - alpha) * ema
    return ema


def compute_hourly_vol(closes: Sequence[float], lookback: int = 24) -> float:
    if len(closes) < 4:
        return 0.015
    window = closes[-(lookback + 1):]
    rets: list[float] = []
    for i in range(1, len(window)):
        if window[i - 1] > 0.0 and window[i] > 0.0:
            rets.append(math.log(window[i] / window[i - 1]))
    if len(rets) < 3:
        return 0.015
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
    return max(0.002, math.sqrt(var))


def compute_rsi(closes: Sequence[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    recent = closes[-(period + 1):]
    for i in range(1, len(recent)):
        delta = recent[i] - recent[i - 1]
        if delta >= 0.0:
            gains += delta
        else:
            losses -= delta
    if losses <= 1e-12:
        return 100.0 if gains > 0.0 else 50.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def compute_zscore(closes: Sequence[float], lookback: int = 24) -> float:
    if len(closes) < lookback:
        return 0.0
    window = closes[-lookback:]
    mean = sum(window) / len(window)
    var = sum((x - mean) ** 2 for x in window) / max(1, len(window) - 1)
    std = math.sqrt(var)
    if std <= 1e-12:
        return 0.0
    return (window[-1] - mean) / std


def evaluate_symbol_signal(snap: MarketSnapshot, cfg: StrategyConfig) -> SymbolSignal:
    closes = snap.hourly_closes
    if len(closes) < 30:
        return SymbolSignal(snap.symbol, 0.0, 0.015, 0.0, "insufficient_history")

    hvol = compute_hourly_vol(closes, lookback=cfg.vol_lookback_hours)
    if hvol > cfg.max_hourly_vol_cap:
        return SymbolSignal(snap.symbol, 0.0, hvol, 0.0, f"vol_spike({hvol:.4f})")

    ema_fast = compute_ema(closes, cfg.ema_fast_hours)
    ema_slow = compute_ema(closes, cfg.ema_slow_hours)
    ema_mfast = compute_ema(closes, cfg.ema_macro_fast_hours)
    ema_mslow = compute_ema(closes, cfg.ema_macro_slow_hours)

    if ema_slow <= 0.0 or ema_mslow <= 0.0:
        return SymbolSignal(snap.symbol, 0.0, hvol, 0.0, "invalid_ema")

    # Volatility-normalized trend divergences
    short_trend = ((ema_fast - ema_slow) / ema_slow) / (hvol * math.sqrt(6.0))
    macro_trend = ((ema_mfast - ema_mslow) / ema_mslow) / (hvol * math.sqrt(12.0))

    # Blend short and macro trend; require alignment for high conviction
    raw_trend = 0.55 * math.tanh(short_trend) + 0.45 * math.tanh(macro_trend)
    if short_trend * macro_trend < 0.0:
        raw_trend *= 0.45  # dampen conflicting timeframes

    # Exhaustion damper: avoid chasing stretched moves
    z24 = compute_zscore(closes, 24)
    rsi14 = compute_rsi(closes, 14)
    if raw_trend > 0.0 and (z24 > 2.3 or rsi14 > 78.0):
        raw_trend *= 0.35
    elif raw_trend < 0.0 and (z24 < -2.3 or rsi14 < 22.0):
        raw_trend *= 0.35

    # Funding carry tilt (perpetuals only): hourly funding > 0 means longs pay shorts
    funding_tilt = 0.0
    if snap.is_perp:
        ann_funding = snap.funding_rate_hourly * 24.0 * 365.0
        # Penalize paying > 25% annualized funding; reward receiving carry
        funding_tilt = max(-0.18, min(0.18, -ann_funding * 0.35))

    score = max(-1.0, min(1.0, raw_trend + funding_tilt))

    # Spot cannot short
    if not snap.is_perp and score < 0.0:
        score = 0.0

    if abs(score) < cfg.min_signal_strength:
        return SymbolSignal(snap.symbol, score, hvol, 0.0, f"below_threshold({score:+.2f})")

    # Inverse-volatility sizing scaled to target_hourly_vol
    vol_scale = min(1.25, cfg.target_hourly_vol / max(hvol, 0.003))
    raw_weight = score * cfg.max_symbol_frac * vol_scale
    clipped = max(-cfg.max_symbol_frac, min(cfg.max_symbol_frac, raw_weight))
    return SymbolSignal(
        symbol=snap.symbol,
        score=score,
        hourly_vol=hvol,
        target_weight=clipped,
        reason=f"trend={raw_trend:+.2f} z24={z24:+.2f} rsi={rsi14:.0f} fund={funding_tilt:+.2f}",
    )


def build_portfolio_targets(
    snapshots: dict[str, MarketSnapshot],
    cfg: StrategyConfig,
    risk_multiplier: float = 1.0,
) -> dict[str, SymbolSignal]:
    """Compute portfolio-level target weights obeying per-symbol, gross, and net caps."""
    signals = {sym: evaluate_symbol_signal(snap, cfg) for sym, snap in snapshots.items()}
    if risk_multiplier <= 0.0:
        return {
            sym: SymbolSignal(sig.symbol, sig.score, sig.hourly_vol, 0.0, f"{sig.reason}|risk_off")
            for sym, sig in signals.items()
        }

    # Scale by risk_multiplier first
    weights = {sym: sig.target_weight * risk_multiplier for sym, sig in signals.items()}

    # Enforce gross cap
    max_gross = cfg.max_gross_frac * risk_multiplier
    gross = sum(abs(w) for w in weights.values())
    if gross > max_gross and gross > 1e-12:
        factor = max_gross / gross
        weights = {sym: w * factor for sym, w in weights.items()}

    # Enforce net cap (reduce the dominant side proportionally)
    max_net = cfg.max_net_frac * risk_multiplier
    net = sum(weights.values())
    if abs(net) > max_net and abs(net) > 1e-12:
        excess = abs(net) - max_net
        dominant_sign = 1.0 if net > 0.0 else -1.0
        dom_total = sum(abs(w) for w in weights.values() if w * dominant_sign > 0.0)
        if dom_total > 1e-12:
            shrink = max(0.0, (dom_total - excess) / dom_total)
            weights = {
                sym: (w * shrink if w * dominant_sign > 0.0 else w)
                for sym, w in weights.items()
            }

    return {
        sym: SymbolSignal(
            symbol=sig.symbol,
            score=sig.score,
            hourly_vol=sig.hourly_vol,
            target_weight=weights[sym],
            reason=sig.reason,
        )
        for sym, sig in signals.items()
    }
