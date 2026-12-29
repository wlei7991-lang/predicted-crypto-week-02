# predicted-crypto-week-02

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/wlei7991-lang/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/wlei7991-lang/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

**Cobalt Drift Crypto** — a zero-dependency Python 3 live crypto trading bot built for make.fun's `predicted-crypto-week-02` competition on [predicted.gg](https://predicted.gg).

## Strategy Design (Optimized for MPPM γ=10)

Annualized `MPPM(gamma=10)` over UTC calendar-day splits heavily penalizes daily return variance and left-tail drawdowns while scoring any liquidation at `-100`. Cobalt Drift Crypto is designed specifically around that objective:

- **Universe (`asset_class: "crypto"`)**: Liquid Hyperliquid perpetuals (`BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID`, `SUI-PERP.HYPERLIQUID`) with automatic Kraken spot fallback (`BTC-USD`, `ETH-USD`, `SOL-USD`).
- **Dual-Horizon Volatility-Normalized Trend + Carry**: Combines fast (`8h/28h`) and macro (`16h/48h`) EMA divergences normalized by 24h realized volatility, damped for 24h Z-score / 14h RSI exhaustion, and tilted by live Hyperliquid hourly funding rates.
- **Inverse-Volatility Sizing & Exposure Caps**: Per-symbol cap `14%`, gross cap `42%`, net cap `30%` — well below the 25% single-order cap and 5x perpetual leverage cap so liquidation risk is eliminated.
- **UTC-Day Split Risk Brakes**:
  - Hard daily drawdown stop at `-0.65%` (flattens and pauses until `00:00Z`).
  - Trailing daily profit ratchet armed at `+1.10%` (`0.35%` giveback lock) and hard daily profit lock at `+1.85%`.
  - Pre-deadline flatten 20 minutes before `2027-01-04T21:54:00Z`.
- **Repo-to-Tape Tagging & Fill Quota**: Every live order carries `client_order_id = "mf1.<commit8>.<n>"` with persisted monotonic sequence numbers and a low-variance fill-quota guard to ensure `window_fills >= 10`.

## Run it

```sh
# 1. Run unit tests
python3 -m unittest discover -s tests -v

# 2. Verify sandbox entrypoint (offline, stdlib only)
MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=/tmp/out python3 -P -s main.py

# 3. Run live trading bot (never commit API keys)
CT_API_KEY=... RACE_COMMIT8=<commit8> PYTHONUNBUFFERED=1 python3 run_bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
