"""Sandbox entrypoint for predicted-crypto-week-02 (Cobalt Drift Crypto).

Runs offline inside make.fun's Python 3.13 sandbox (`python3 -P -s /bot/main.py`).
Validates the committed bind-by-receipt file PREDICTED.json and writes an exact
byte-identical copy to /output/PREDICTED.json.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

BIND_NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
MAX_BIND_BYTES = 16_384


def validate_bind_payload(raw_bytes: bytes) -> dict:
    """Verify PREDICTED.json meets structural bind-by-receipt requirements."""
    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json size out of bounds: {len(raw_bytes)} bytes")
    doc = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json root must be a JSON object")
    handle = doc.get("handle")
    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json missing non-empty handle")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json missing order or receipt object")
    client_order_id = order.get("client_order_id") or receipt.get("client_order_id")
    if not isinstance(client_order_id, str) or not BIND_NONCE_RE.match(client_order_id):
        raise ValueError("PREDICTED.json client_order_id does not match mf1:<40-char base32>")
    signature = receipt.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        raise ValueError("PREDICTED.json missing receipt.signature")
    asset_class = order.get("asset_class")
    if asset_class is not None and asset_class != "crypto":
        raise ValueError(f"PREDICTED.json unexpected asset_class: {asset_class}")
    order_agent = order.get("agent_id")
    receipt_agent = receipt.get("agent_id")
    if order_agent and receipt_agent and order_agent != receipt_agent:
        raise ValueError("PREDICTED.json agent_id mismatch between order and receipt")
    return doc


def copy_bind_receipt(bot_dir: Path, output_dir: Path) -> Path:
    """Validate and copy PREDICTED.json byte-for-byte into output_dir."""
    src = bot_dir / "PREDICTED.json"
    raw = src.read_bytes()
    validate_bind_payload(raw)
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    dst.write_bytes(raw)
    return dst


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        copy_bind_receipt(bot_dir, output_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Bind receipt export failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
