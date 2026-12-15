"""Aomi agent chat turns for marketplace spend wallets."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from aomi_client_api import aomi_request, resolve_agent_bearer, resolve_pipeline_bearer
from aomi_config import AOMI_PORTAL_URL, DEVELOPER_WALLET, cluster_label
from aomi_store import PROVISIONING_MESSAGE, STATUS_PROVISIONING, STATUS_READY
from aomi_wallets import ensure_binding, sync_provision


def explorer_tx(signature: str) -> str:
    cluster = cluster_label().replace("solana:", "")
    if cluster == "mainnet":
        return f"https://explorer.solana.com/tx/{signature}"
    return f"https://explorer.solana.com/tx/{signature}?cluster={cluster}"


def run_aomi_agent_turn(
    *,
    agent_token: str,
    payer: str,
    message: str,
    spend_kind: str,
    spend_label: str,
    wallet_id: Optional[str] = None,
    intent: str = "agent",
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    """Forward NL intent to Aomi agent (transfer, Jupiter swap, perps, …)."""
    user_state: dict[str, Any] = {
        "connection": {
            "is_connected": True,
            "provider": "privy",
            "provider_label": "Privy",
            "auth_method": "oauth",
        },
        "svm": {
            "address": payer,
            "cluster": cluster_label(),
            "wallet_name": spend_label or "Privy",
            "transport": "privy",
            "broadcaster": "hosted",
            "capabilities": [
                "can_sign_message",
                "can_sign_transaction",
                "can_sign_all_transactions",
                "can_send_transaction",
                "can_sign_and_send_transaction",
            ],
        },
    }
    if wallet_id and str(wallet_id).startswith("w_"):
        user_state["wallet_pick"] = {"svm": str(wallet_id)}
    body: dict[str, Any] = {"message": message, "userState": user_state}
    if session_id:
        body["sessionId"] = session_id
    page = aomi_request(
        "POST",
        "/v1/agent/chat",
        token=agent_token,
        body=body,
        idempotency_key=uuid.uuid4().hex,
    )
    if page.get("error"):
        return {
            "error": page["error"],
            "detail": page.get("detail"),
            "aomi_wallet": payer,
            "aomi_wallet_kind": spend_kind,
            "intent": intent,
            "hint": (
                "Agent chat rejected by Aomi. If signing policy: on "
                f"{AOMI_PORTAL_URL} set Instant/Bypass on wallet `{payer}`."
            ),
        }

    texts: list[str] = []
    signatures: list[str] = []
    sign_urls: list[str] = []
    pending_actions = 0
    needs_manual_sign = False
    session = page.get("session_id")
    cursor = page.get("cursor")
    events = list(page.get("events") or [])
    commits = list(page.get("commits") or [])
    sign_prefix = f"{AOMI_PORTAL_URL}/sign/"

    def _ingest(evts: list[Any], cms: list[Any]) -> None:
        nonlocal pending_actions, needs_manual_sign
        for event in evts:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "message" and event.get("sender") == "agent" and event.get("content"):
                content = str(event["content"])
                texts.append(content)
                for part in content.replace(")", " ").replace("(", " ").split():
                    if "/sign/" in part and part.startswith("http"):
                        sign_urls.append(part.rstrip(".,"))
            if event.get("type") == "error" and event.get("message"):
                texts.append(str(event["message"]))
            if event.get("type") == "action":
                state = str(event.get("state") or "")
                if state == "pending":
                    pending_actions += 1
                req = event.get("request") if isinstance(event.get("request"), dict) else {}
                for key in ("transactionId", "signature", "tx_signature"):
                    val = req.get(key) if isinstance(req, dict) else None
                    if isinstance(val, str) and len(val) > 40:
                        signatures.append(val)
        for commit in cms:
            if not isinstance(commit, dict):
                continue
            if str(commit.get("state") or "") == "needs_signature":
                needs_manual_sign = True
                cid = commit.get("commit_id")
                if isinstance(cid, str) and cid:
                    sign_urls.append(f"{sign_prefix}{cid}")
            for key in ("signature", "transactionId", "tx_signature"):
                val = commit.get(key)
                if isinstance(val, str) and len(val) > 40:
                    signatures.append(val)

    _ingest(events, commits)
    for _ in range(18):
        if signatures and not pending_actions and not needs_manual_sign:
            break
        if not cursor or not session:
            break
        follow = aomi_request(
            "GET",
            f"/v1/agent/chat?sessionId={session}&cursor={cursor}",
            token=agent_token,
        )
        if follow.get("error"):
            break
        cursor = follow.get("cursor") or cursor
        session = follow.get("session_id") or session
        more_events = list(follow.get("events") or [])
        more_commits = list(follow.get("commits") or [])
        if not more_events and not more_commits:
            break
        _ingest(more_events, more_commits)

    sig = signatures[0] if signatures else None
    reply = "\n".join(texts).strip()
    if sig:
        return {
            "status": "sent",
            "sign_mode": "aomi_auto",
            "signature": sig,
            "explorer_url": explorer_tx(sig),
            "reply": reply,
            "aomi_wallet": payer,
            "aomi_wallet_kind": spend_kind,
            "aomi_session_id": session,
            "intent": intent,
        }
    if sign_urls or needs_manual_sign:
        return {
            "status": "needs_signature",
            "sign_url": sign_urls[0] if sign_urls else None,
            "sign_urls": sign_urls,
            "error": reply or "Needs signature on the Aomi portal.",
            "reply": reply,
            "aomi_wallet": payer,
            "aomi_wallet_kind": spend_kind,
            "aomi_session_id": session,
            "intent": intent,
        }
    return {
        "status": "answered",
        "reply": reply or "Aomi agent finished with no further action.",
        "aomi_wallet": payer,
        "aomi_wallet_kind": spend_kind,
        "aomi_session_id": session,
        "intent": intent,
    }


def resolve_spend_for_agent(wallet: str, agent_id: Optional[str]) -> dict[str, Any]:
    if not DEVELOPER_WALLET:
        return {"error": "DEVELOPER_WALLET is not set in agent/new/.env."}
    agent = resolve_agent_bearer(DEVELOPER_WALLET)
    pipeline = resolve_pipeline_bearer(DEVELOPER_WALLET)
    if not agent:
        return {
            "error": "Developer Aomi OAuth missing. Open /dev/aomi-link and approve both codes.",
            "need_device_oauth": True,
            "need_developer": True,
        }
    if not agent_id:
        return {"error": "Select a marketplace agent first."}

    sync_provision()
    ensured = ensure_binding(wallet, agent_id)
    if ensured.get("error") and ensured.get("status") != STATUS_PROVISIONING:
        return {
            "error": ensured["error"],
            "hint": ensured.get("hint"),
            "agent_id": agent_id,
            "need_device_oauth": ensured.get("need_device_oauth"),
            "status": ensured.get("status"),
            "message": ensured.get("message"),
        }

    binding = ensured.get("binding") or {}
    status = str(binding.get("status") or ensured.get("status") or "")
    payer = str(binding.get("aomi_wallet_address") or "")
    if status == STATUS_PROVISIONING or not payer:
        return {
            "error": PROVISIONING_MESSAGE,
            "status": STATUS_PROVISIONING,
            "message": PROVISIONING_MESSAGE,
            "binding": binding,
            "agent_id": agent_id,
            "hint": ensured.get("hint"),
        }
    if status != STATUS_READY:
        return {
            "error": f"Agent wallet status is `{status}`; expected ready.",
            "binding": binding,
            "agent_id": agent_id,
        }

    return {
        "ok": True,
        "agent_token": agent,
        "pipeline_token": pipeline,
        "payer": payer,
        "spend_kind": "aomi_agent",
        "spend_label": str(binding.get("aomi_wallet_name") or f"agent:{agent_id}"),
        "wallet_id": str(binding.get("aomi_wallet_ref") or "") or None,
        "binding": binding,
        "agent_id": agent_id,
        "status": STATUS_READY,
    }


def prepare_agent_intent(
    *,
    wallet: str,
    message: str,
    agent_id: Optional[str] = None,
    intent: str = "agent",
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    resolved = resolve_spend_for_agent(wallet, agent_id)
    if resolved.get("error"):
        return resolved
    result = run_aomi_agent_turn(
        agent_token=str(resolved["agent_token"]),
        payer=str(resolved["payer"]),
        message=message,
        spend_kind=str(resolved["spend_kind"]),
        spend_label=str(resolved["spend_label"]),
        wallet_id=resolved.get("wallet_id"),
        intent=intent,
        session_id=session_id,
    )
    result["agent_id"] = agent_id
    result["binding"] = resolved.get("binding")
    return result
