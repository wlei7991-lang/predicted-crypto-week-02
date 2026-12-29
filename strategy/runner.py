"""Autonomous 24/7 live crypto trading loop for predicted-crypto-week-02.

Manages:
- Persistent order sequence & UTC-day risk state on disk
- Market data ingestion (Hyperliquid perps with Kraken spot fallback)
- MPPM(gamma=10) risk evaluation (daily loss brake, profit ratchet, deadline flatten)
- Order reconciliation with 422 size-halving fallback and strict mf1.<commit8>.<n> tagging
- Fill-quota assurance so window_fills reliably clears >= 10 without excess variance
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import signal
import sys
import time
from typing import Any

from strategy.client import Position, PredictedClient, build_client_order_id, format_qty
from strategy.config import StrategyConfig
from strategy.market_data import (
    MarketSnapshot,
    fetch_kraken_spot_snapshots,
    fetch_market_snapshots,
    parse_perp_base,
)
from strategy.risk import RiskState, evaluate_risk
from strategy.signals import build_portfolio_targets


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_persisted_state(path: Path) -> tuple[int, RiskState]:
    if not path.exists():
        return int(time.time()), RiskState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        seq = max(int(raw.get("seq", 0)), int(time.time()))
        rs_raw = raw.get("risk_state") or {}
        rs = RiskState(
            utc_day=str(rs_raw.get("utc_day", "")),
            day_start_equity=float(rs_raw.get("day_start_equity", 0.0)),
            day_peak_equity=float(rs_raw.get("day_peak_equity", 0.0)),
            global_peak_equity=float(rs_raw.get("global_peak_equity", 0.0)),
            day_status=str(rs_raw.get("day_status", "ACTIVE")),
            ratchet_armed=bool(rs_raw.get("ratchet_armed", False)),
            last_quota_trade_ts=float(rs_raw.get("last_quota_trade_ts", 0.0)),
            window_fills_est=int(rs_raw.get("window_fills_est", 0)),
        )
        return seq, rs
    except Exception:
        return int(time.time()), RiskState()


def save_persisted_state(path: Path, seq: int, risk_state: RiskState) -> None:
    tmp = path.with_suffix(".tmp")
    payload = {"seq": seq, "risk_state": asdict(risk_state), "updated_at": _utc_now_str()}
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class TradingRunner:
    def __init__(self, cfg: StrategyConfig, client: PredictedClient | None = None) -> None:
        self.cfg = cfg
        self.client = client or PredictedClient(cfg.base_url, cfg.api_key)
        self.state_path = Path(cfg.state_path)
        self.seq, self.risk_state = load_persisted_state(self.state_path)
        self._stop = False

    def next_order_id(self) -> str:
        self.seq += 1
        return build_client_order_id(self.cfg.commit8, self.seq)

    def _submit_with_retry(
        self,
        *,
        symbol: str,
        side: str,
        qty_float: float,
        exact_qty_text: str | None = None,
        use_notional: float | None = None,
        sz_decimals: int = 4,
    ) -> dict[str, Any] | None:
        """Submit a tagged market order, adapting qty_increment or halving size on HTTP 422."""
        scale = 1.0
        cur_decimals = max(0, min(6, sz_decimals))
        for attempt in range(3):
            coid = self.next_order_id()
            try:
                if use_notional is not None:
                    notional_val = use_notional * scale
                    if notional_val < 10.0:
                        return None
                    res = self.client.place_market_order(
                        client_order_id=coid,
                        symbol=symbol,
                        side=side,
                        notional=f"{notional_val:.2f}",
                    )
                else:
                    if exact_qty_text is not None and attempt == 0:
                        q_str = exact_qty_text.lstrip("-")
                    else:
                        q_str = format_qty(qty_float * scale, decimals=cur_decimals)
                    if float(q_str) <= 0.0:
                        return None
                    res = self.client.place_market_order(
                        client_order_id=coid,
                        symbol=symbol,
                        side=side,
                        qty=q_str,
                    )
                order = res.get("order") if isinstance(res.get("order"), dict) else {}
                receipt = res.get("receipt") if isinstance(res.get("receipt"), dict) else {}
                oid = receipt.get("order_id") or order.get("id") or ""
                status = order.get("status", "accepted")
                self.risk_state.window_fills_est += 1
                print(
                    f"[{_utc_now_str()}] ORDER {side.upper()} {symbol} "
                    f"coid={coid} id={oid} status={status}"
                )
                return res
            except RuntimeError as exc:
                msg = str(exc)
                print(f"[{_utc_now_str()}] WARN {symbol} attempt={attempt + 1} refused: {msg}", file=sys.stderr)
                if "qty_increment" in msg:
                    # Parse venue's required step increment (e.g. "0.0001") and re-quantize
                    try:
                        body_start = msg.find("{")
                        if body_start != -1:
                            err_doc = json.loads(msg[body_start:])
                            inc = str((err_doc.get("details") or {}).get("increment") or "")
                            if "." in inc:
                                cur_decimals = len(inc.split(".", 1)[1].rstrip("0"))
                            elif inc.isdigit():
                                cur_decimals = 0
                            exact_qty_text = None
                            continue
                    except Exception:
                        pass
                if "HTTP 422" in msg or "HTTP 400" in msg:
                    scale *= 0.5
                    exact_qty_text = None
                    continue
                return None
            except OSError as exc:
                print(f"[{_utc_now_str()}] WARN {symbol} network error: {exc}", file=sys.stderr)
                return None
        return None

    def _flatten_positions(self, positions: dict[str, Position]) -> None:
        for sym, pos in positions.items():
            if abs(pos.qty) <= 1e-9:
                continue
            close_side = "sell" if pos.qty > 0.0 else "buy"
            self._submit_with_retry(
                symbol=sym,
                side=close_side,
                qty_float=abs(pos.qty),
                exact_qty_text=pos.qty_text.lstrip("-"),
            )

    def _maybe_run_fill_quota(
        self,
        equity: float,
        positions: dict[str, Position],
        snapshots: dict[str, MarketSnapshot],
        now_ts: float,
    ) -> None:
        """Ensure >= target_min_fills over the window with tiny, low-variance spot tranches."""
        try:
            real_fills = self.client.count_filled_orders()
            self.risk_state.window_fills_est = max(self.risk_state.window_fills_est, real_fills)
        except Exception:
            pass

        if self.risk_state.window_fills_est >= self.cfg.target_min_fills:
            return
        if now_ts - self.risk_state.last_quota_trade_ts < self.cfg.quota_cooldown_sec:
            return

        # Use tiny BTC-USD spot micro-tranche (~0.6% equity) to safely build fill count
        quota_sym = "BTC-USD"
        pos = positions.get(quota_sym)
        if pos and pos.qty > 1e-8:
            # Close previous micro-tranche
            res = self._submit_with_retry(
                symbol=quota_sym,
                side="sell",
                qty_float=pos.qty,
                exact_qty_text=pos.qty_text,
            )
        else:
            notional = equity * self.cfg.quota_tranche_frac
            res = self._submit_with_retry(
                symbol=quota_sym,
                side="buy",
                qty_float=0.0,
                use_notional=notional,
            )
        if res is not None:
            self.risk_state.last_quota_trade_ts = now_ts

    def run_cycle(self, now_utc: datetime | None = None) -> None:
        now = now_utc or datetime.now(timezone.utc)
        now_ts = now.timestamp()

        account = self.client.get_account()
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError(f"Invalid account equity: {account.get('equity')}")

        positions = self.client.get_positions()
        risk_dec = evaluate_risk(self.risk_state, equity, self.cfg, now_utc=now)

        print(
            f"[{_utc_now_str()}] TICK equity=${equity:,.2f} "
            f"day_start=${self.risk_state.day_start_equity:,.2f} "
            f"positions={len(positions)} risk={risk_dec.reason} fills~={self.risk_state.window_fills_est}"
        )

        if risk_dec.flatten_all:
            self._flatten_positions(positions)
            save_persisted_state(self.state_path, self.seq, self.risk_state)
            return

        # Fetch live market snapshots (Hyperliquid perps, with Kraken spot fallback)
        try:
            snapshots = fetch_market_snapshots(self.cfg.symbols, lookback_hours=72)
        except Exception as exc:
            print(f"[{_utc_now_str()}] WARN primary market feed failed ({exc}); trying Kraken spot", file=sys.stderr)
            snapshots = fetch_kraken_spot_snapshots(list(self.cfg.spot_fallback_symbols), lookback_hours=72)

        if not snapshots:
            print(f"[{_utc_now_str()}] WARN no market snapshots available; skipping cycle", file=sys.stderr)
            save_persisted_state(self.state_path, self.seq, self.risk_state)
            return

        targets = build_portfolio_targets(snapshots, self.cfg, risk_multiplier=risk_dec.risk_multiplier)
        sig_summary = ", ".join(
            f"{sym.split('-')[0]}={sig.target_weight:+.3f}({sig.score:+.2f})"
            for sym, sig in targets.items()
        )
        print(f"[{_utc_now_str()}] SIGNALS {sig_summary}")

        # Reconcile each symbol in target universe
        traded_any = False
        for sym, sig in targets.items():
            snap = snapshots[sym]
            pos = positions.get(sym)
            cur_qty = pos.qty if pos else 0.0
            cur_notional = cur_qty * snap.mark_price
            tgt_notional = equity * sig.target_weight
            delta_notional = tgt_notional - cur_notional

            # Respect single-order 25% equity rule (cap at 20% for safety margin)
            max_order_notional = equity * 0.20
            if abs(delta_notional) > max_order_notional:
                delta_notional = math.copysign(max_order_notional, delta_notional)

            # Skip small rebalances inside deadband unless closing fully to 0
            closing_to_flat = abs(tgt_notional) < 1e-6 and abs(cur_notional) >= equity * 0.004
            if not closing_to_flat and abs(delta_notional) < equity * self.cfg.min_trade_frac:
                continue

            is_perp = parse_perp_base(sym) is not None
            if closing_to_flat and pos is not None:
                side = "sell" if cur_qty > 0.0 else "buy"
                res = self._submit_with_retry(
                    symbol=sym,
                    side=side,
                    qty_float=abs(cur_qty),
                    exact_qty_text=pos.qty_text.lstrip("-"),
                )
            elif delta_notional > 0.0:
                if is_perp:
                    qty_float = delta_notional / snap.mark_price
                    res = self._submit_with_retry(
                        symbol=sym, side="buy", qty_float=qty_float, sz_decimals=snap.sz_decimals
                    )
                else:
                    res = self._submit_with_retry(symbol=sym, side="buy", qty_float=0.0, use_notional=delta_notional)
            else:
                qty_float = abs(delta_notional) / snap.mark_price
                if not is_perp and pos is not None:
                    qty_float = min(abs(cur_qty), qty_float)
                res = self._submit_with_retry(
                    symbol=sym, side="sell", qty_float=qty_float, sz_decimals=snap.sz_decimals
                )

            if res is not None:
                traded_any = True

        # Close any stale positions outside the active universe (except quota BTC-USD)
        for sym, pos in positions.items():
            if sym in targets or sym == "BTC-USD":
                continue
            if abs(pos.qty) > 1e-9:
                side = "sell" if pos.qty > 0.0 else "buy"
                self._submit_with_retry(
                    symbol=sym,
                    side=side,
                    qty_float=abs(pos.qty),
                    exact_qty_text=pos.qty_text.lstrip("-"),
                )

        if not traded_any:
            self._maybe_run_fill_quota(equity, positions, snapshots, now_ts)

        save_persisted_state(self.state_path, self.seq, self.risk_state)

    def run_forever(self) -> int:
        def _handle_signal(signum: int, _frame: Any) -> None:
            print(f"[{_utc_now_str()}] Received signal {signum}, shutting down cleanly...")
            self._stop = True

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        print(
            f"[{_utc_now_str()}] Starting Cobalt Drift Crypto "
            f"(commit8={self.cfg.commit8}, symbols={','.join(self.cfg.symbols)}, "
            f"poll={self.cfg.poll_interval_sec}s, max_gross={self.cfg.max_gross_frac:.2f})"
        )

        while not self._stop:
            try:
                self.run_cycle()
            except Exception as exc:
                print(f"[{_utc_now_str()}] ERROR cycle failed: {exc}", file=sys.stderr)
            if self.cfg.run_once:
                break
            for _ in range(self.cfg.poll_interval_sec):
                if self._stop:
                    break
                time.sleep(1)

        save_persisted_state(self.state_path, self.seq, self.risk_state)
        print(f"[{_utc_now_str()}] Cobalt Drift Crypto stopped.")
        return 0
