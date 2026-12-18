"""Aomi-backed chat for marketplace agents.

All user messages go to Aomi agent chat on the sticky session for this
(user, agent). We do not answer locally with OpenAI/CapIX or custom tool
loops - Aomi owns replies and transaction execution.
"""

from __future__ import annotations

from typing import Any, Optional

from aomi_store import get_binding_thread_id, set_binding_thread_id
from aomi_transfer import binding_summary, json_safe, prepare_agent_intent
from aomi_wallets import ensure_binding, normalize_agent_id


def run_aomi_marketplace_chat(
    *,
    user_wallet: str,
    message: str,
    agent_id: str = "dca",
    aomi_session_id: Optional[str] = None,
) -> dict[str, Any]:
    """Forward one user message to Aomi and return Aomi's reply.

    Continues the sticky Aomi conversation for this (user, agent) when
    ``aomi_session_id`` (or the binding's ``aomi_thread_id``) is set. Never pass
    our marketplace chat_sessions UUID here.
    """
    agent_id = normalize_agent_id(agent_id)
    # Ready bindings skip Aomi wallet-list calls so the chat POST reaches
    # /v1/agent/chat before the frontend proxy times out.
    ensured = ensure_binding(user_wallet, agent_id)
    if ensured.get("need_device_oauth") or (
        ensured.get("status") == "provisioning"
        and not (ensured.get("binding") or {}).get("aomi_wallet_address")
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
            "aomi_session_id": aomi_session_id,
            "actions": [
                {
                    "tool": "aomi_provisioning",
                    "result": json_safe(
                        {
                            "status": ensured.get("status"),
                            "need_device_oauth": ensured.get("need_device_oauth"),
                            "hint": ensured.get("hint"),
                            "binding": binding_summary(ensured.get("binding")),
                        }
                    ),
                }
            ],
        }

    # Sticky Aomi thread on the binding so close/reopen continues the same chat.
    thread = (aomi_session_id or "").strip() or get_binding_thread_id(user_wallet, agent_id)

    result = prepare_agent_intent(
        wallet=user_wallet,
        message=message,
        agent_id=agent_id,
        intent="agent",
        session_id=thread,
    )
    new_aomi_sid = result.get("aomi_session_id") or thread
    sid = str(new_aomi_sid).strip() if new_aomi_sid else None
    if sid:
        try:
            set_binding_thread_id(user_wallet, agent_id, sid)
        except Exception:
            pass

    aomi_reply = str(result.get("reply") or "").strip()

    poll_cursor = result.get("poll_cursor") or result.get("cursor")

    if result.get("status") == "sent" or result.get("sign_mode") == "aomi_auto":
        extras = []
        if result.get("signature"):
            extras.append(f"Signature: `{result['signature']}`")
        if result.get("explorer_url"):
            extras.append(str(result["explorer_url"]))
        reply = aomi_reply
        if extras:
            reply = (reply + "\n\n" if reply else "") + "\n".join(extras)
        return {
            "reply": reply or "Aomi completed the turn.",
            "aomi_session_id": sid,
            "actions": [{"tool": "aomi_auto", "result": result}],
            "poll_cursor": poll_cursor,
            "pending": False,
        }

    if result.get("sign_url") or result.get("status") == "needs_signature":
        reply = aomi_reply or str(result.get("error") or "Needs signature on the Aomi portal.")
        if result.get("sign_url") and str(result["sign_url"]) not in reply:
            reply += f"\n\nSign: {result['sign_url']}"
        if result.get("hint") and str(result["hint"]) not in reply:
            reply += f"\n\n{result['hint']}"
        return {
            "reply": reply,
            "aomi_session_id": sid,
            "actions": [{"tool": "aomi_sign_link", "result": result}],
            "poll_cursor": poll_cursor,
            "pending": False,
        }

    if result.get("error") and result.get("status") != "answered":
        reply = str(result["error"])
        if result.get("hint") and str(result["hint"]) not in reply:
            reply += f"\n\n{result['hint']}"
        detail = result.get("detail")
        if detail and str(detail) not in reply:
            reply += f"\n\n{detail}"
        return {
            "reply": reply,
            "aomi_session_id": sid,
            "actions": [{"tool": "aomi_error", "result": result}],
            "pending": False,
            "status": result.get("status") or "error",
            "poll_cursor": poll_cursor,
        }

    # Aomi accepted the message but the assistant reply is not ready yet.
    # Frontend keeps showing Working… and polls /chat/poll with after_user.
    if result.get("pending") or result.get("status") == "pending" or not aomi_reply:
        return {
            "reply": "",
            "aomi_session_id": sid,
            "actions": [{"tool": "aomi_chat", "result": result}],
            "pending": True,
            "status": "pending",
            "poll_cursor": poll_cursor,
        }

    return {
        "reply": aomi_reply,
        "aomi_session_id": sid,
        "actions": [{"tool": "aomi_chat", "result": result}],
        "pending": False,
        "status": result.get("status") or "answered",
        "poll_cursor": poll_cursor,
    }
