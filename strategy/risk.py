"""MPPM(gamma=10) UTC-day split risk manager and performance simulator.

Tracks UTC calendar-day equity splits, enforces daily drawdown brakes and profit
ratcheting, prevents pre-deadline exposure, and provides an exact deterministic
MPPM(gamma) calculator for unit tests and telemetry.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Sequence

from strategy.config import RACE_DEADLINE_UTC, StrategyConfig


@dataclass
class RiskState:
    utc_day: str = ""
    day_start_equity: float = 0.0
    day_peak_equity: float = 0.0
    global_peak_equity: float = 0.0
    day_status: str = "ACTIVE"  # ACTIVE | LOCKED_PROFIT | STOPPED_LOSS
    ratchet_armed: bool = False
    last_quota_trade_ts: float = 0.0
    window_fills_est: int = 0


@dataclass(frozen=True)
class RiskDecision:
    risk_multiplier: float  # 0.0 => flatten all, 0.5 => half risk, 1.0 => normal
    flatten_all: bool
    reason: str


def compute_mppm(daily_returns: Sequence[float], gamma: float = 10.0, rf: float = 0.0) -> float:
    """Compute annualized MPPM(gamma) over UTC calendar-day splits (365 periods/yr)."""
    if not daily_returns:
        return 0.0
    terms: list[float] = []
    for r in daily_returns:
        if 1.0 + r <= 0.0:
            return -100.0
        terms.append(((1.0 + r) / (1.0 + rf)) ** (1.0 - gamma))
    avg = sum(terms) / len(terms)
    if avg <= 0.0:
        return -100.0
    return (365.0 / (1.0 - gamma)) * math.log(avg)


def compute_max_drawdown(equity_curve: Sequence[float]) -> float:
    """Return max peak-to-trough drawdown in [0.0, 1.0]."""
    if not equity_curve:
        return 0.0
    peak = equity_curve[0]
    mdd = 0.0
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = (peak - eq) / peak
            if dd > mdd:
                mdd = dd
    return min(1.0, max(0.0, mdd))


def evaluate_risk(
    state: RiskState,
    equity: float,
    cfg: StrategyConfig,
    now_utc: datetime | None = None,
) -> RiskDecision:
    """Update RiskState for current equity/time and return risk multiplier."""
    now = now_utc or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    # Reset daily split tracking at UTC midnight
    if state.utc_day != today or state.day_start_equity <= 0.0:
        state.utc_day = today
        state.day_start_equity = equity
        state.day_peak_equity = equity
        state.day_status = "ACTIVE"
        state.ratchet_armed = False

    if equity > state.day_peak_equity:
        state.day_peak_equity = equity
    if equity > state.global_peak_equity:
        state.global_peak_equity = equity

    # Pre-deadline flatten window
    secs_to_deadline = (RACE_DEADLINE_UTC - now).total_seconds()
    if 0.0 <= secs_to_deadline <= cfg.pre_deadline_flatten_sec:
        return RiskDecision(0.0, True, "pre_deadline_flatten")

    if state.day_status != "ACTIVE":
        return RiskDecision(0.0, True, f"day_{state.day_status.lower()}")

    day_ret = (equity - state.day_start_equity) / state.day_start_equity
    day_peak_ret = (state.day_peak_equity - state.day_start_equity) / state.day_start_equity
    giveback = day_peak_ret - day_ret
    global_dd = (equity - state.global_peak_equity) / state.global_peak_equity if state.global_peak_equity > 0.0 else 0.0

    # 1. Global hard drawdown stop
    if global_dd <= cfg.global_dd_flatten_pct:
        state.day_status = "STOPPED_LOSS"
        return RiskDecision(0.0, True, f"global_dd_stop({global_dd:.4%})")

    # 2. Daily left-tail loss brake (protects MPPM gamma=10)
    if day_ret <= cfg.daily_loss_stop_pct:
        state.day_status = "STOPPED_LOSS"
        return RiskDecision(0.0, True, f"daily_loss_stop({day_ret:.4%})")

    # 3. Daily hard profit lock
    if day_ret >= cfg.daily_profit_hard_lock_pct:
        state.day_status = "LOCKED_PROFIT"
        return RiskDecision(0.0, True, f"daily_profit_lock({day_ret:.4%})")

    # 4. Daily trailing profit ratchet
    if day_peak_ret >= cfg.daily_profit_ratchet_arm_pct:
        state.ratchet_armed = True
    if state.ratchet_armed and giveback >= cfg.daily_profit_ratchet_giveback_pct:
        state.day_status = "LOCKED_PROFIT"
        return RiskDecision(0.0, True, f"daily_ratchet_lock(ret={day_ret:.4%},peak={day_peak_ret:.4%})")

    # 5. Moderate global drawdown -> halve exposure
    if global_dd <= cfg.global_dd_half_risk_pct:
        return RiskDecision(0.5, False, f"global_dd_half({global_dd:.4%})")

    return RiskDecision(1.0, False, f"active(day={day_ret:+.4%})")
