"""Aomi-backed chat for marketplace agents (replaces OpenRouter tool loops)."""

from __future__ import annotations

from typing import Any, Optional

from aomi_transfer import prepare_agent_intent
from aomi_wallets import ensure_binding, normalize_agent_id


def run_aomi_marketplace_chat(
    *,
    user_wallet: str,
    message: str,
    agent_id: str = "dca",
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    agent_id = normalize_agent_id(agent_id)
    ensured = ensure_binding(user_wallet, agent_id)
    if ensured.get("need_device_oauth") or (
        ensured.get("status") == "provisioning" and not (ensured.get("binding") or {}).get("aomi_wallet_address")
    ):
        hint = ensured.get("hint") or ensured.get("error") or ensured.get("message")
        reply = (
            "Your Aomi agent wallet is still provisioning. "
            "If this persists, the developer must open /dev/aomi-link and approve device OAuth."
        )
        if hint:
            reply = f"{reply}\n\n{hint}"
        return {
            "reply": reply,
            "session_id": session_id or user_wallet,
            "actions": [{"tool": "aomi_provisioning", "result": ensured}],
        }

    result = prepare_agent_intent(
        wallet=user_wallet,
        message=message,
        agent_id=agent_id,
        intent="agent",
        session_id=session_id,
    )
    sid = str(result.get("aomi_session_id") or session_id or user_wallet)

    if result.get("status") == "sent" or result.get("sign_mode") == "aomi_auto":
        reply = (
            f"Done from `{result.get('aomi_wallet')}`.\n"
            f"Signature: `{result.get('signature')}`\n"
            f"{result.get('explorer_url') or ''}\n"
            f"{result.get('reply') or ''}"
        ).strip()
        return {
            "reply": reply,
            "session_id": sid,
            "actions": [{"tool": "aomi_auto", "result": result}],
        }

    if result.get("sign_url") or result.get("status") == "needs_signature":
        reply = str(result.get("error") or result.get("reply") or "Needs signature on the Aomi portal.")
        if result.get("sign_url"):
            reply += f"\n\nSign: {result['sign_url']}"
        if result.get("hint"):
            reply += f"\n\n{result['hint']}"
        return {
            "reply": reply,
            "session_id": sid,
            "actions": [{"tool": "aomi_sign_link", "result": result}],
        }

    if result.get("error") and result.get("status") != "answered":
        reply = str(result["error"])
        if result.get("hint"):
            reply += f"\n\n{result['hint']}"
        return {
            "reply": reply,
            "session_id": sid,
            "actions": [{"tool": "aomi_error", "result": result}],
        }

    return {
        "reply": str(result.get("reply") or "Aomi agent finished."),
        "session_id": sid,
        "actions": [{"tool": "aomi_chat", "result": result}],
    }
