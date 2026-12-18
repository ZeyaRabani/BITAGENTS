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

def _clean_aomi_origin(raw: str) -> str:
    """Normalize host URL - strip trailing slash and accidental /v1 suffix."""
    value = (raw or "").strip().rstrip("/")
    if value.lower().endswith("/v1"):
        value = value[:-3].rstrip("/")
    return value


AOMI_API_URL = _clean_aomi_origin(os.environ.get("AOMI_API_URL") or "https://aomi.chat")
AOMI_PORTAL_URL = _clean_aomi_origin(os.environ.get("AOMI_PORTAL_URL") or AOMI_API_URL)
AOMI_WIDGET_ORIGIN = (
    os.environ.get("AOMI_WIDGET_ORIGIN") or "http://localhost:3000"
).rstrip("/")
AOMI_ACCESS_TOKEN = (os.environ.get("AOMI_ACCESS_TOKEN") or "").strip()
DEVELOPER_WALLET = (os.environ.get("DEVELOPER_WALLET") or "").strip()

# BTC Fib agent: every wallet now routes live trades through Aomi (developer-custody
# agent wallet, same as DCA/Hedge Fund/Sniper). FIB_LIVE_WALLETS is kept only so an
# operator can shrink back to an allowlist by setting it explicitly.
FIB_LIVE_WALLETS = {
    w.strip()
    for w in (os.environ.get("FIB_LIVE_WALLETS") or "").split(",")
    if w.strip()
}

SOLANA_CLUSTER = (os.environ.get("SOLANA_CLUSTER") or "mainnet").strip().lower()
AOMI_SIWS_CHAIN = (
    "solana:mainnet"
    if SOLANA_CLUSTER in ("mainnet", "mainnet-beta")
    else ("solana:devnet" if SOLANA_CLUSTER == "devnet" else "solana:testnet")
)


def is_developer_wallet(wallet: str) -> bool:
    return bool(DEVELOPER_WALLET) and wallet.strip() == DEVELOPER_WALLET


def is_fib_live_wallet(wallet: str) -> bool:
    """True when this SIWS wallet may execute live Fib trades via Aomi.

    Live via Aomi is the default for every wallet. FIB_LIVE_WALLETS only narrows
    this back down to an allowlist when an operator sets it.
    """
    if not wallet:
        return False
    if not FIB_LIVE_WALLETS:
        return True
    return wallet.strip() in FIB_LIVE_WALLETS


def cluster_label() -> str:
    if SOLANA_CLUSTER in ("mainnet", "mainnet-beta"):
        return "solana:mainnet"
    if SOLANA_CLUSTER == "testnet":
        return "solana:testnet"
    return "solana:devnet"
