"""Configuration and risk parameters for Cobalt Drift Crypto.

All parameters are tuned for annualized MPPM(gamma=10) over 8 UTC calendar-day
splits: moderate gross exposure, strict daily left-tail drawdown brakes, profit
ratcheting, and zero-liquidation leverage margins.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
DEFAULT_PERP_SYMBOLS = (
    "BTC-PERP.HYPERLIQUID",
    "ETH-PERP.HYPERLIQUID",
    "SOL-PERP.HYPERLIQUID",
    "SUI-PERP.HYPERLIQUID",
)
DEFAULT_SPOT_FALLBACK = ("BTC-USD", "ETH-USD", "SOL-USD")
RACE_DEADLINE_UTC = datetime(2027, 1, 4, 21, 54, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class StrategyConfig:
    base_url: str
    api_key: str
    commit8: str
    symbols: tuple[str, ...] = DEFAULT_PERP_SYMBOLS
    spot_fallback_symbols: tuple[str, ...] = DEFAULT_SPOT_FALLBACK
    poll_interval_sec: int = 90
    state_path: str = "bot_state.json"

    # Exposure caps (well below 25% single-order cap and 5x perp leverage cap)
    max_symbol_frac: float = 0.14
    max_gross_frac: float = 0.42
    max_net_frac: float = 0.30
    min_trade_frac: float = 0.015

    # Signal thresholds
    min_signal_strength: float = 0.28
    ema_fast_hours: int = 8
    ema_slow_hours: int = 28
    ema_macro_fast_hours: int = 16
    ema_macro_slow_hours: int = 48
    vol_lookback_hours: int = 24
    target_hourly_vol: float = 0.0085
    max_hourly_vol_cap: float = 0.030

    # MPPM(gamma=10) UTC-day split risk brakes
    daily_loss_stop_pct: float = -0.0065
    daily_profit_ratchet_arm_pct: float = 0.0110
    daily_profit_ratchet_giveback_pct: float = 0.0035
    daily_profit_hard_lock_pct: float = 0.0185
    global_dd_half_risk_pct: float = -0.020
    global_dd_flatten_pct: float = -0.035

    # Fill quota & deadline safety
    target_min_fills: int = 12
    quota_tranche_frac: float = 0.006
    quota_cooldown_sec: int = 1800
    pre_deadline_flatten_sec: int = 1200

    run_once: bool = False


def load_config_from_env() -> StrategyConfig:
    """Build StrategyConfig from environment variables (never hardcode keys)."""
    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = os.environ.get("CT_API_KEY", "").strip() or os.environ.get("PREDICTED_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing required environment variable: CT_API_KEY")

    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 lowercase hex characters")

    raw_syms = os.environ.get("TRADE_SYMBOLS", "").strip()
    symbols = (
        tuple(s.strip() for s in raw_syms.split(",") if s.strip())
        if raw_syms
        else DEFAULT_PERP_SYMBOLS
    )
    poll_sec = max(15, int(os.environ.get("POLL_INTERVAL_SEC", "90")))
    state_path = os.environ.get("BOT_STATE_PATH", "bot_state.json").strip() or "bot_state.json"
    max_sym = min(0.22, max(0.02, float(os.environ.get("MAX_SYMBOL_FRAC", "0.14"))))
    max_gross = min(0.80, max(0.05, float(os.environ.get("MAX_GROSS_FRAC", "0.42"))))
    run_once = os.environ.get("ONCE", "") == "1"

    return StrategyConfig(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        poll_interval_sec=poll_sec,
        state_path=state_path,
        max_symbol_frac=max_sym,
        max_gross_frac=max_gross,
        run_once=run_once,
    )
