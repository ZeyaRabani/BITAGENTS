"""Aomi REST helpers for marketplace wallet create + agent chat."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from urllib.parse import quote

import requests

from aomi_config import AOMI_API_URL, AOMI_PORTAL_URL, AOMI_WIDGET_ORIGIN, cluster_label


def _api_headers(token: Optional[str] = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": AOMI_API_URL,
        "Referer": f"{AOMI_API_URL}/",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def aomi_request(
    method: str,
    path: str,
    *,
    token: str,
    body: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    url = path if path.startswith("http") else f"{AOMI_API_URL}{path if path.startswith('/') else '/' + path}"
    headers = _api_headers(token)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:160]
    try:
        # Keep non-wait GETs snappy so chat POST is never stuck behind poll.
        if method.upper() == "GET":
            wait_ms = 0
            if "wait=" in url:
                try:
                    wait_ms = int(url.split("wait=", 1)[1].split("&", 1)[0])
                except ValueError:
                    wait_ms = 8000
            timeout = 15 if wait_ms <= 0 else min(90, max(20, wait_ms // 1000 + 12))
        else:
            timeout = 45
        res = requests.request(
            method,
            url,
            headers=headers,
            json=body if method.upper() != "GET" else None,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {"error": f"Aomi request failed: {exc}"}
    try:
        data = res.json()
    except ValueError:
        data = {"raw": (res.text or "")[:800]}
    if res.status_code >= 400:
        detail = data.get("error") if isinstance(data, dict) else data
        return {
            "error": f"Aomi {method} {path} failed ({res.status_code})",
            "detail": detail,
            "status_code": res.status_code,
        }
    return data if isinstance(data, dict) else {"data": data}


def resolve_agent_bearer(wallet: str) -> Optional[str]:
    try:
        from aomi_oauth import account_token, agent_token, get_grant

        for kind in ("account", "agent"):
            g = get_grant(wallet, kind)
            if g and str(g.get("token_type") or "") == "portal_session":
                tok = account_token(wallet) if kind == "account" else agent_token(wallet)
                if tok:
                    return tok
        return agent_token(wallet) or account_token(wallet)
    except Exception:
        return None


def resolve_pipeline_bearer(wallet: str) -> Optional[str]:
    try:
        from aomi_oauth import pipeline_token

        return pipeline_token(wallet)
    except Exception:
        return None


def list_linked_wallets(token: str) -> dict[str, Any]:
    linked = aomi_request("GET", "/v1/account/wallets", token=token)
    agents = aomi_request("GET", "/v1/account/agent-wallets", token=token)
    browser = []
    if isinstance(linked, dict) and isinstance(linked.get("wallets"), list):
        browser = linked["wallets"]
    agent_rows = []
    if isinstance(agents, dict) and isinstance(agents.get("wallets"), list):
        agent_rows = agents["wallets"]
    err = detail = status_code = None
    for resp in (linked, agents):
        if isinstance(resp, dict) and resp.get("error"):
            err = resp.get("error")
            detail = resp.get("detail")
            status_code = resp.get("status_code")
            break
    return {
        "linked_wallets": browser,
        "agent_wallets": agent_rows,
        "error": err,
        "detail": detail,
        "status_code": status_code,
    }


def parse_agent_wallet_rows(info: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(
        *,
        address: str,
        wallet_ref: Optional[str],
        agent_wallet_id: Optional[str],
        name: str,
        ask_mode: Optional[str] = None,
    ) -> None:
        if address in seen or len(address) < 32:
            return
        seen.add(address)
        out.append(
            {
                "address": address,
                "wallet_ref": wallet_ref,
                "aomi_wallet_id": agent_wallet_id,
                "name": name,
                "ask_mode": ask_mode,
                "kind": "aomi_agent",
            }
        )

    for row in info.get("agent_wallets") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("label") or "Agent wallet")
        agent_wallet_id = str(row.get("id") or row.get("agent_wallet_id") or "") or None
        ask_mode = None
        for conn in row.get("connections") or []:
            if isinstance(conn, dict) and conn.get("key") == "portal":
                ask_mode = str(conn.get("ask_mode") or "") or None
                break
        if isinstance(row.get("addresses"), list):
            for addr in row["addresses"]:
                if isinstance(addr, dict) and addr.get("family") == "svm" and addr.get("address"):
                    _add(
                        address=str(addr["address"]),
                        wallet_ref=str(addr.get("wallet_id") or "") or None,
                        agent_wallet_id=agent_wallet_id,
                        name=name,
                        ask_mode=ask_mode or str(row.get("ask_mode") or "") or None,
                    )
        elif str(row.get("family") or "").lower() == "svm" and row.get("address"):
            _add(
                address=str(row["address"]),
                wallet_ref=str(row.get("id") or "") or None,
                agent_wallet_id=str(row.get("agent_wallet_id") or agent_wallet_id or "") or None,
                name=name,
                ask_mode=str(row.get("ask_mode") or "") or None,
            )

    for row in info.get("linked_wallets") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("kind") or "").lower() != "agent":
            continue
        if str(row.get("family") or "").lower() != "svm":
            continue
        if not row.get("address"):
            continue
        _add(
            address=str(row["address"]),
            wallet_ref=str(row.get("id") or "") or None,
            agent_wallet_id=str(row.get("agent_wallet_id") or "") or None,
            name=str(row.get("label") or "Agent wallet"),
            ask_mode=str(row.get("ask_mode") or "") or None,
        )
    return out


def try_create_agent_wallet(token: str, name: str) -> dict[str, Any]:
    wallet_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"0aomi-wallet:{name.lower()}"))
    # Aomi's SDK `askMode: "instant"` is create + a separate propose request
    # (see request_instant_proposal); the create body itself carries no ask mode.
    bodies: list[dict[str, Any]] = [
        {"id": wallet_id, "name": name, "families": ["svm"]},
        {"name": name, "families": ["svm"]},
        {"name": name},
    ]
    last: dict[str, Any] = {"error": "create not attempted"}
    for body in bodies:
        created = aomi_request(
            "POST",
            "/v1/account/agent-wallets",
            token=token,
            body=body,
            idempotency_key=uuid.uuid4().hex,
        )
        last = created if isinstance(created, dict) else {"error": "unexpected create response"}
        if not last.get("error"):
            last["ok"] = True
            last["requested_name"] = name
            return last
        detail = last.get("detail")
        code = ""
        if isinstance(detail, dict):
            code = str(detail.get("code") or detail.get("error") or "")
        elif isinstance(detail, str):
            code = detail
        text = f"{last.get('error')} {detail} {code}".lower()
        status = int(last.get("status_code") or 0)
        if "portal_session_required" in text or (status == 401 and "invalid_token" in text):
            return {
                "error": "portal_session_required",
                "detail": detail,
                "status_code": status,
                "hint": "Developer must Link device OAuth (or Privy portal) so Aomi can create wallets.",
            }
        if status == 403 and "scope_denied" in text:
            return {
                "error": "scope_denied",
                "detail": detail,
                "status_code": status,
                "hint": "Re-Link device OAuth with a fresh client (no scope restriction), then retry.",
            }
        if status not in (400, 422):
            break
    return last


def set_agent_wallets_instant(
    token: str,
    agent_wallet_ids: list[str],
    *,
    alt_tokens: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Set portal ask lane to Instant/Bypass.

    Device-OAuth *agent* grants often 401 on this account endpoint. Try the
    primary token, then any alternate account/pipeline bearers.
    """
    ids = [wid for wid in dict.fromkeys(agent_wallet_ids) if wid]
    if not ids:
        return {"ok": True, "updated": [], "skipped": True}
    # Preferred (aomi PR #1084): propose Instant; the wallet admin approves
    # the returned link once. Falls back to the old owner-only PUT below.
    proposals = [request_instant_proposal(token, wid) for wid in ids]
    if all(p.get("ok") for p in proposals):
        return {
            "ok": True,
            "pending_approval": True,
            "approval_urls": [p["approval_url"] for p in proposals],
        }
    body = {"wallets": [{"id": wid, "lane": "instant"} for wid in ids]}
    tokens: list[str] = []
    for tok in [token, *(alt_tokens or [])]:
        t = (tok or "").strip()
        if t and t not in tokens:
            tokens.append(t)
    last: dict[str, Any] = {"error": "no token"}
    for tok in tokens:
        updated = aomi_request(
            "PUT",
            "/v1/account/connections/portal/wallets",
            token=tok,
            body=body,
            idempotency_key=uuid.uuid4().hex,
        )
        if not updated.get("error"):
            return {"ok": True, "updated": ids, "response": updated}
        last = {
            "error": updated.get("error"),
            "detail": updated.get("detail"),
            "status_code": updated.get("status_code"),
            "requested_ids": ids,
            "hint": (
                "Device OAuth often cannot set Instant via API (401 invalid_token). "
                f"On {AOMI_API_URL}: Settings → Connections → set Instant/Bypass on the "
                "new agent wallet. Re-Link with Privy portal session if you need API Instant."
            ),
        }
        # Retry other tokens only on auth failures.
        status = int(updated.get("status_code") or 0)
        if status not in (401, 403):
            break
    return last


def request_instant_proposal(token: str, wallet_id: str) -> dict[str, Any]:
    """Propose Instant for this OAuth connection on a wallet (aomi PR #1084).

    Same as the SDK's `requestInstant`. Grants nothing until the wallet admin
    opens `approval_url` on Aomi and approves; a new proposal replaces a
    pending one, so callers should not re-propose while one is waiting.
    """
    res = aomi_request(
        "POST",
        f"/v1/account/agent-wallets/{wallet_id}/policy/propose",
        token=token,
        body={"instant_here": True},
        idempotency_key=uuid.uuid4().hex,
    )
    if res.get("error"):
        return {
            "error": res.get("error"),
            "detail": res.get("detail"),
            "status_code": res.get("status_code"),
        }
    rules = res.get("rules") if isinstance(res.get("rules"), dict) else {}
    pending = rules.get("pending") if isinstance(rules.get("pending"), dict) else {}
    change_id = str(pending.get("id") or "")
    if res.get("status") != "waiting" or not change_id:
        return {"error": "expected a pending Instant approval", "detail": res}
    path = f"/policy/{quote(change_id, safe='')}"
    return {
        "ok": True,
        "approval_path": path,
        "approval_url": f"{AOMI_PORTAL_URL.rstrip('/')}{path}",
    }


def provision_named_agent_wallet(token: str, name: str) -> dict[str, Any]:
    before = parse_agent_wallet_rows(list_linked_wallets(token))
    existing = next(
        (r for r in before if str(r.get("name") or "").lower() == name.lower()),
        None,
    )
    if existing:
        from aomi_store import get_binding_by_address

        if get_binding_by_address(str(existing.get("address") or "")):
            existing = None
    create_attempt: Optional[dict[str, Any]] = None
    if not existing:
        create_attempt = try_create_agent_wallet(token, name)
        if create_attempt.get("error"):
            return {
                "error": create_attempt["error"],
                "detail": create_attempt.get("detail"),
                "hint": create_attempt.get("hint"),
                "create_attempt": create_attempt,
                "wallets": before,
            }

    after_info = list_linked_wallets(token)
    rows = parse_agent_wallet_rows(after_info)
    row = next(
        (r for r in rows if str(r.get("name") or "").lower() == name.lower()),
        None,
    )
    if not row:
        before_addrs = {str(r.get("address")) for r in before}
        fresh = [r for r in rows if str(r.get("address")) not in before_addrs]
        row = fresh[-1] if fresh else (rows[-1] if rows else None)
    if not row:
        return {
            "error": "Agent wallet create returned no SVM address",
            "create_attempt": create_attempt,
            "wallets": rows,
        }

    wallet_id = str(row.get("aomi_wallet_id") or "")
    instant: dict[str, Any] = {"skipped": True}
    if wallet_id and str(row.get("ask_mode") or "").lower() not in ("instant", "bypass", "auto"):
        instant = set_agent_wallets_instant(token, [wallet_id])
        rows = parse_agent_wallet_rows(list_linked_wallets(token))
        row = next((r for r in rows if r.get("address") == row.get("address")), row)

    return {"ok": True, "wallet": row, "instant": instant, "create_attempt": create_attempt}
