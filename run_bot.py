#!/usr/bin/env python3
"""Live execution launcher for Cobalt Drift Crypto (predicted-crypto-week-02)."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategy.config import load_config_from_env
from strategy.runner import TradingRunner


def main() -> int:
    cfg = load_config_from_env()
    runner = TradingRunner(cfg)
    return runner.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
