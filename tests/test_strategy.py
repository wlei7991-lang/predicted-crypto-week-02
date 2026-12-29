"""Unit tests for Cobalt Drift Crypto (zero external dependencies)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import tempfile
import unittest

import main as sandbox_main
from strategy.bind import compute_bind_nonce
from strategy.client import Position, build_client_order_id, format_qty
from strategy.config import StrategyConfig
from strategy.market_data import MarketSnapshot
from strategy.risk import RiskState, compute_max_drawdown, compute_mppm, evaluate_risk
from strategy.runner import TradingRunner
from strategy.signals import build_portfolio_targets, compute_ema, compute_rsi, evaluate_symbol_signal


class TestSandboxEntrypoint(unittest.TestCase):
    def test_copy_bind_receipt_is_byte_identical(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            dst = sandbox_main.copy_bind_receipt(repo_root, out_dir)
            self.assertEqual(dst.read_bytes(), (repo_root / "PREDICTED.json").read_bytes())

    def test_invalid_bind_nonce_rejected(self) -> None:
        bad = json.dumps({"handle": "x", "order": {"client_order_id": "bad"}, "receipt": {"signature": "s"}}).encode()
        with self.assertRaises(ValueError):
            sandbox_main.validate_bind_payload(bad)

    def test_deterministic_bind_nonce_format(self) -> None:
        nonce = compute_bind_nonce(
            "predicted-crypto-week-02",
            "01a2bbd2-5f58-72e0-88d7-cd5970597a02",
            "agt_agd6hz4pfoqnqjug4we72sbd7y",
        )
        self.assertEqual(len(nonce), 44)
        self.assertTrue(nonce.startswith("mf1:"))


class TestSignalsAndPortfolio(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = StrategyConfig(base_url="https://api.predicted.gg", api_key="test", commit8="abcdef12")

    def test_uptrend_generates_positive_weight(self) -> None:
        # Smooth upward drift (+0.15% per hour over 60 hours)
        closes = tuple(100.0 * (1.0015**i) for i in range(60))
        snap = MarketSnapshot(
            symbol="BTC-PERP.HYPERLIQUID",
            mark_price=closes[-1],
            hourly_closes=closes,
            funding_rate_hourly=0.00001,
            is_perp=True,
        )
        sig = evaluate_symbol_signal(snap, self.cfg)
        self.assertGreater(sig.score, 0.0)
        self.assertGreater(sig.target_weight, 0.0)
        self.assertLessEqual(sig.target_weight, self.cfg.max_symbol_frac)

    def test_downtrend_generates_short_on_perp_and_flat_on_spot(self) -> None:
        closes = tuple(100.0 * (0.9985**i) for i in range(60))
        perp = MarketSnapshot("ETH-PERP.HYPERLIQUID", closes[-1], closes, 0.0, is_perp=True)
        spot = MarketSnapshot("ETH-USD", closes[-1], closes, 0.0, is_perp=False)
        sig_perp = evaluate_symbol_signal(perp, self.cfg)
        sig_spot = evaluate_symbol_signal(spot, self.cfg)
        self.assertLess(sig_perp.target_weight, 0.0)
        self.assertEqual(sig_spot.target_weight, 0.0)

    def test_portfolio_caps_gross_and_net(self) -> None:
        closes = tuple(100.0 * (1.0018**i) for i in range(60))
        snaps = {
            f"{coin}-PERP.HYPERLIQUID": MarketSnapshot(f"{coin}-PERP.HYPERLIQUID", closes[-1], closes, 0.0, True)
            for coin in ("BTC", "ETH", "SOL", "SUI")
        }
        targets = build_portfolio_targets(snaps, self.cfg, risk_multiplier=1.0)
        gross = sum(abs(s.target_weight) for s in targets.values())
        net = sum(s.target_weight for s in targets.values())
        self.assertLessEqual(gross, self.cfg.max_gross_frac + 1e-9)
        self.assertLessEqual(abs(net), self.cfg.max_net_frac + 1e-9)

    def test_ema_and_rsi_bounds(self) -> None:
        flat = [100.0] * 30
        self.assertAlmostEqual(compute_ema(flat, 8), 100.0)
        self.assertAlmostEqual(compute_rsi(flat, 14), 50.0)


class TestMPPMRiskManager(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = StrategyConfig(base_url="https://api.predicted.gg", api_key="test", commit8="abcdef12")

    def test_mppm_penalizes_variance_strongly(self) -> None:
        steady = compute_mppm([0.003] * 8, gamma=10.0)
        volatile = compute_mppm([0.03, -0.024, 0.03, -0.024, 0.03, -0.024, 0.03, -0.024], gamma=10.0)
        self.assertGreater(steady, 0.8)
        self.assertGreater(steady, volatile)
        self.assertEqual(compute_mppm([-1.0], gamma=10.0), -100.0)

    def test_daily_loss_brake_and_midnight_reset(self) -> None:
        st = RiskState()
        t1 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
        d1 = evaluate_risk(st, 100_000.0, self.cfg, now_utc=t1)
        self.assertEqual(d1.risk_multiplier, 1.0)
        self.assertFalse(d1.flatten_all)

        # Drop -0.70% -> triggers daily loss brake (-0.65%)
        d2 = evaluate_risk(st, 99_300.0, self.cfg, now_utc=t1)
        self.assertTrue(d2.flatten_all)
        self.assertEqual(st.day_status, "STOPPED_LOSS")

        # Next UTC day -> resets cleanly
        t2 = datetime(2026, 12, 31, 0, 5, tzinfo=timezone.utc)
        d3 = evaluate_risk(st, 99_300.0, self.cfg, now_utc=t2)
        self.assertFalse(d3.flatten_all)
        self.assertEqual(st.day_status, "ACTIVE")

    def test_daily_profit_ratchet_locks_green_day(self) -> None:
        st = RiskState()
        t1 = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        evaluate_risk(st, 100_000.0, self.cfg, now_utc=t1)
        # Hit +1.30% -> arms ratchet
        d_arm = evaluate_risk(st, 101_300.0, self.cfg, now_utc=t1)
        self.assertTrue(st.ratchet_armed)
        self.assertFalse(d_arm.flatten_all)
        # Give back 0.40% -> locks profit at +0.90%
        d_lock = evaluate_risk(st, 100_900.0, self.cfg, now_utc=t1)
        self.assertTrue(d_lock.flatten_all)
        self.assertEqual(st.day_status, "LOCKED_PROFIT")

    def test_pre_deadline_flatten(self) -> None:
        st = RiskState()
        t_near = datetime(2027, 1, 4, 21, 45, tzinfo=timezone.utc)
        dec = evaluate_risk(st, 102_000.0, self.cfg, now_utc=t_near)
        self.assertTrue(dec.flatten_all)
        self.assertEqual(dec.reason, "pre_deadline_flatten")

    def test_max_drawdown_and_order_formatting(self) -> None:
        self.assertAlmostEqual(compute_max_drawdown([100.0, 110.0, 99.0, 105.0]), 0.1)
        self.assertEqual(format_qty(0.123456789), "0.123456")
        self.assertEqual(build_client_order_id("ABCDEF12", 42), "mf1.abcdef12.42")


class _MockClient:
    def __init__(self, fail_first_422: bool = False) -> None:
        self.orders: list[dict] = []
        self.fail_first_422 = fail_first_422

    def get_account(self) -> dict:
        return {"equity": "100000"}

    def get_positions(self) -> dict[str, Position]:
        return {}

    def count_filled_orders(self) -> int:
        return len(self.orders)

    def place_market_order(self, **kwargs) -> dict:
        if self.fail_first_422:
            self.fail_first_422 = False
            raise RuntimeError("HTTP 422 POST /v1/orders: order too large")
        self.orders.append(kwargs)
        return {"order": {"id": "ord_mock", "status": "filled"}, "receipt": {"order_id": "ord_mock"}}


class TestRunnerExecution(unittest.TestCase):
    def test_submit_with_retry_halves_on_422_and_tags_orders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = StrategyConfig(
                base_url="https://api.predicted.gg",
                api_key="test",
                commit8="deadbeef",
                state_path=str(Path(tmp) / "state.json"),
            )
            mock = _MockClient(fail_first_422=True)
            runner = TradingRunner(cfg, client=mock)
            res = runner._submit_with_retry(symbol="BTC-PERP.HYPERLIQUID", side="buy", qty_float=0.2)
            self.assertIsNotNone(res)
            self.assertEqual(len(mock.orders), 1)
            placed = mock.orders[0]
            self.assertTrue(placed["client_order_id"].startswith("mf1.deadbeef."))
            self.assertAlmostEqual(float(placed["qty"]), 0.1, places=6)


if __name__ == "__main__":
    unittest.main()
