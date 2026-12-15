"""Aomi marketplace custody config (developer-owned agent wallets)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent
_REPO = _ROOT.parent.parent
load_dotenv(_REPO / ".env")
load_dotenv(_REPO / ".env.local", override=True)
load_dotenv(_ROOT / ".env", override=True)

AOMI_API_URL = (os.environ.get("AOMI_API_URL") or "https://aomi.chat").rstrip("/")
AOMI_PORTAL_URL = (os.environ.get("AOMI_PORTAL_URL") or AOMI_API_URL).rstrip("/")
AOMI_WIDGET_ORIGIN = (
    os.environ.get("AOMI_WIDGET_ORIGIN") or "http://localhost:3000"
).rstrip("/")
AOMI_ACCESS_TOKEN = (os.environ.get("AOMI_ACCESS_TOKEN") or "").strip()
DEVELOPER_WALLET = (os.environ.get("DEVELOPER_WALLET") or "").strip()

SOLANA_CLUSTER = (os.environ.get("SOLANA_CLUSTER") or "mainnet").strip().lower()
AOMI_SIWS_CHAIN = (
    "solana:mainnet"
    if SOLANA_CLUSTER in ("mainnet", "mainnet-beta")
    else ("solana:devnet" if SOLANA_CLUSTER == "devnet" else "solana:testnet")
)


def is_developer_wallet(wallet: str) -> bool:
    return bool(DEVELOPER_WALLET) and wallet.strip() == DEVELOPER_WALLET


def cluster_label() -> str:
    if SOLANA_CLUSTER in ("mainnet", "mainnet-beta"):
        return "solana:mainnet"
    if SOLANA_CLUSTER == "testnet":
        return "solana:testnet"
    return "solana:devnet"
