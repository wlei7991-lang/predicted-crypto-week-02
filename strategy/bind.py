"""Deterministic bind-by-receipt utility for predicted-crypto-week-02."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys

from strategy.client import PredictedClient


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the 44-char deterministic bind nonce: mf1:<40-char lowercase base32>."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").strip()
    api_key = os.environ.get("CT_API_KEY", "").strip()
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    agent_id = os.environ.get("PREDICTED_AGENT_ID", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    slug = os.environ.get("COMPETITION_SLUG", "predicted-crypto-week-02").strip()
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json")).resolve()

    if not all([api_key, account_id, agent_id, handle]):
        print("Required env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID, PREDICTED_AGENT_HANDLE", file=sys.stderr)
        return 1

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    client = PredictedClient(base_url, api_key)
    accepted = client._request(
        "POST",
        "/v1/orders",
        payload={
            "client_order_id": nonce,
            "symbol": "BTC-USD",
            "asset_class": "crypto",
            "side": "buy",
            "type": "limit",
            "qty": "0.0001",
            "limit_price": "1",
            "time_in_force": "gtc",
        },
    )
    out_path.write_text(
        json.dumps({"handle": handle, "order": accepted["order"], "receipt": accepted["receipt"]}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote PREDICTED.json for @{handle} ({nonce}) -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
