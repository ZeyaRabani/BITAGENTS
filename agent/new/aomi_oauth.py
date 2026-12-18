"""Device OAuth for marketplace developer custody (Postgres-backed grants)."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional
from urllib.parse import quote

import requests

from aomi_config import AOMI_API_URL
from aomi_store import (
    clear_wallet_grants as store_clear_wallet_grants,
    delete_pending_login,
    load_oauth_clients,
    load_pending_logins,
    load_wallet_grants,
    merge_wallet_grants,
    save_oauth_clients,
    save_pending_login,
)

_lock = threading.Lock()
_PENDING: dict[str, dict[str, Any]] = {}


def _get_pending(login_id: str) -> Optional[dict[str, Any]]:
    with _lock:
        if login_id in _PENDING:
            return _PENDING[login_id]
        disk = load_pending_logins()
        _PENDING.clear()
        _PENDING.update(disk)
        return _PENDING.get(login_id)


def _persist_pending_locked() -> None:
    """Caller must hold _lock."""
    for login_id, row in list(_PENDING.items()):
        save_pending_login(login_id, row)


def _save_wallet_grants(app_wallet: str, grants: dict[str, Any]) -> None:
    """Merge resource grants for a wallet into Postgres immediately."""
    with _lock:
        merge_wallet_grants(app_wallet, grants)


# Bump when the registration payload changes so cached client ids are replaced.
_CLIENT_REG_VERSION = 2


def _ensure_client(kind: str, resource: str, scope: str) -> str:
    with _lock:
        clients = load_oauth_clients()
        row = clients.get(kind)
        if isinstance(row, dict) and row.get("client_id"):
            return str(row["client_id"])
        # Match current aomi.chat rules (docs' agent:* scopes are rejected).
        # Omit application_type / dpop flags — keep registration minimal.
        res = requests.post(
            f"{AOMI_API_URL}/api/auth/oauth2/register",
            json={
                "client_name": f"0_aomi_test_{kind}",
                "token_endpoint_auth_method": "none",
                "grant_types": [
                    "urn:ietf:params:oauth:grant-type:device_code",
                    "refresh_token",
                ],
                "resources": [resource],
                # No "scope": the @aomi-labs/client SDK registers without one and the
                # server grants every REST scope. A scoped registration gets tokens that
                # list/read fine but 403 scope_denied on POST /v1/account/agent-wallets.
            },
            timeout=30,
        )
        data = res.json() if res.content else {}
        if res.status_code >= 400 or not isinstance(data, dict) or not data.get("client_id"):
            raise RuntimeError(f"OAuth register failed ({res.status_code}): {(res.text or '')[:300]}")
        clients[kind] = {
            "client_id": data["client_id"],
            "resource": resource,
            "scope": scope,
            "reg": _CLIENT_REG_VERSION,
        }
        save_oauth_clients(clients)
        return str(data["client_id"])


def _cli_scope(kind: str) -> str:
    """Scopes Aomi currently accepts for REST device registration.

    Legacy ``agent:*`` / ``pipeline:*`` now return invalid_scope on aomi.chat.
    Pre-staging UX (dual codes + I've approved both) is restored; only the
    scope strings had to change to ``aomi:*``.
    """
    _ = kind
    return "aomi:read aomi:act aomi:execute offline_access"


def start_device_login(app_wallet: str) -> dict[str, Any]:
    """Start agent + pipeline device codes (pre-staging UX on aomi.chat).

    Approve both on /oauth/device while logged into Privy, then click
    **I've approved both** once. Do not poll during approval.
    """
    from aomi_config import AOMI_PORTAL_URL

    agent_resource = f"{AOMI_API_URL}/v1/agent"
    pipeline_resource = f"{AOMI_API_URL}/v1/pipeline"
    agent_scope = _cli_scope("agent")
    pipeline_scope = _cli_scope("pipeline")

    with _lock:
        clients = load_oauth_clients()
        for stale in ("account",):
            clients.pop(stale, None)
        for kind, resource, scope in (
            ("agent", agent_resource, agent_scope),
            ("pipeline", pipeline_resource, pipeline_scope),
        ):
            row = clients.get(kind)
            if not isinstance(row, dict):
                continue
            if (
                row.get("resource") != resource
                or row.get("scope") != scope
                or row.get("reg") != _CLIENT_REG_VERSION
            ):
                clients.pop(kind, None)
        save_oauth_clients(clients)

    agent_client = _ensure_client("agent", agent_resource, agent_scope)
    pipeline_client = _ensure_client("pipeline", pipeline_resource, pipeline_scope)

    steps: list[dict[str, Any]] = []
    for kind, client_id, resource, scope in (
        ("agent", agent_client, agent_resource, agent_scope),
        ("pipeline", pipeline_client, pipeline_resource, pipeline_scope),
    ):
        # Pre-staging used JSON; form-urlencoded also works (SDK). Prefer form.
        res = requests.post(
            f"{AOMI_API_URL}/api/auth/device/code",
            data={
                "client_id": client_id,
                "scope": scope,
                "resource": resource,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        data = res.json() if res.content else {}
        if res.status_code >= 400 or not isinstance(data, dict) or not data.get("device_code"):
            raise RuntimeError(f"Device code failed for {kind}: {(res.text or '')[:300]}")
        steps.append(
            {
                "kind": kind,
                "client_id": client_id,
                "resource": resource,
                "scope": scope,
                "device_code": data["device_code"],
                "user_code": data.get("user_code"),
                "verification_uri": data.get("verification_uri")
                or f"{AOMI_PORTAL_URL}/oauth/device",
                "verification_uri_complete": data.get("verification_uri_complete")
                or f"{AOMI_PORTAL_URL}/oauth/device?user_code={data.get('user_code')}",
                "interval": int(data.get("interval") or 5),
                "expires_in": int(data.get("expires_in") or 1800),
            }
        )

    login_id = f"{app_wallet}:{int(time.time())}"
    row = {
        "app_wallet": app_wallet,
        "steps": steps,
        "grants": {},
        "failures": {},
        "created_at": time.time(),
    }
    with _lock:
        disk = load_pending_logins()
        _PENDING.clear()
        for key, existing in disk.items():
            if str(existing.get("app_wallet") or "") != app_wallet:
                _PENDING[key] = existing
        _PENDING[login_id] = row
        _persist_pending_locked()

    return {
        "login_id": login_id,
        "steps": [
            {
                "kind": s["kind"],
                "user_code": s["user_code"],
                "verification_uri": s["verification_uri"],
                "verification_uri_complete": s["verification_uri_complete"],
            }
            for s in steps
        ],
        "instruction": (
            f"Stay signed into {AOMI_PORTAL_URL} with Privy. Approve BOTH links "
            "(agent + pipeline) on /oauth/device. When both show approved, click "
            "**I've approved both** once in this app."
        ),
    }


def _extract_access_token(data: dict[str, Any]) -> str:
    for key in ("access_token", "accessToken"):
        val = data.get(key)
        if isinstance(val, str) and val:
            return val
    token_obj = data.get("token")
    if isinstance(token_obj, dict):
        for key in ("access_token", "accessToken"):
            val = token_obj.get(key)
            if isinstance(val, str) and val:
                return val
    return ""


def _poll_one(step: dict[str, Any]) -> dict[str, Any]:
    """Exchange one device code once (pre-staging shape). Never retry HTTP 500."""
    res = requests.post(
        f"{AOMI_API_URL}/api/auth/oauth2/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": step["device_code"],
            "client_id": step["client_id"],
            "resource": step["resource"],
        },
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=60,
    )
    text = res.text or ""
    try:
        data = res.json() if text.strip() else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    if res.status_code == 400:
        err = str(data.get("error") or "")
        if err in ("authorization_pending", "slow_down"):
            return {"pending": True, "error": err, "slow_down": err == "slow_down"}
        return {
            "error": f"token poll failed ({res.status_code}): {text[:300] or err or 'unknown'}",
            "oauth_error": err,
        }

    if res.status_code >= 500 or (res.status_code >= 400 and not text.strip()):
        return {
            "error": (
                f"token poll failed ({res.status_code}): {text[:300] or '(empty body)'}. "
                "Aomi mint failed after approval; Link again for fresh codes."
            ),
            "retryable": False,
        }

    access = _extract_access_token(data)
    if res.status_code >= 400 or not access:
        return {
            "error": (
                f"token poll failed ({res.status_code}): "
                f"missing access_token in {(text or str(data))[:300]}"
            ),
        }

    refresh = data.get("refresh_token") or data.get("refreshToken") or ""
    expires_at = int(time.time()) + int(data.get("expires_in") or data.get("expiresIn") or 300)
    if data.get("expires_at") or data.get("expiresAt"):
        try:
            expires_at = int(data.get("expires_at") or data.get("expiresAt"))
        except Exception:
            pass
    return {
        "ok": True,
        "access_token": str(access),
        "refresh_token": str(refresh or ""),
        "expires_at": expires_at,
        "client_id": step["client_id"],
        "resource": step["resource"],
    }


def finish_device_login(login_id: str) -> dict[str, Any]:
    """Exchange device codes after the user confirms portal approval.

    Mirrors @aomi-labs/client: wait the device interval before each token poll.
    Only retries while the server says authorization_pending / slow_down.
    """
    pending = _get_pending(login_id)
    if not pending:
        return {
            "error": (
                "Unknown or expired login_id. Click Link Privy account again "
                "and approve fresh codes."
            ),
        }

    interval = 5
    for step in pending.get("steps") or []:
        try:
            interval = max(interval, int(step.get("interval") or 5))
        except Exception:
            pass

    last: dict[str, Any] = {"error": "finish not attempted"}
    # ~2 minutes of pending waits (SDK waits interval before every poll).
    for _attempt in range(24):
        time.sleep(float(interval))
        last = poll_device_login(login_id)
        if last.get("status") == "complete":
            return last
        if last.get("error"):
            return last
        if last.get("status") == "pending":
            waiting = last.get("waiting") or []
            if not waiting and last.get("failures"):
                # Terminal failures already recorded; stop.
                detail = "; ".join(
                    f"{k}: {v}" for k, v in (last.get("failures") or {}).items()
                )
                return {
                    "error": (
                        "Token mint failed after approval. "
                        f"Details: {detail[:500]}"
                    ),
                    "failures": last.get("failures"),
                    "done": last.get("done"),
                }
            continue
        break
    return last


def poll_device_login(login_id: str) -> dict[str, Any]:
    pending = _get_pending(login_id)
    if not pending:
        return {
            "error": (
                "Unknown or expired login_id (server may have restarted). "
                "Click Link Privy account again and approve both fresh codes."
            ),
        }

    app_wallet = str(pending["app_wallet"])
    grants: dict[str, Any] = dict(pending.get("grants") or {})
    failures: dict[str, str] = dict(pending.get("failures") or {})
    waiting: list[str] = []
    done: list[str] = list(grants.keys())

    # Also accept grants already flushed to disk (reload / partial success).
    for kind in ("agent", "pipeline"):
        if kind not in grants:
            existing = get_grant(app_wallet, kind)
            if existing:
                grants[kind] = existing
                if kind not in done:
                    done.append(kind)

    for step in pending["steps"]:
        kind = str(step["kind"])
        if kind in grants and grants[kind].get("access_token"):
            continue
        if kind in failures:
            low = str(failures[kind]).lower()
            # Burned / terminal mint failures — do not hammer the same device_code.
            if (
                "invalid_grant" in low
                or "burned" in low
                or "token poll failed (5" in low
                or "empty body" in low
            ):
                continue

        result = _poll_one(step)
        if result.get("pending"):
            waiting.append(kind)
            continue
        if result.get("error"):
            err = str(result["error"])
            failures[kind] = err
            pending["failures"] = failures
            pending["grants"] = grants
            with _lock:
                if login_id in _PENDING:
                    _PENDING[login_id] = pending
                    _persist_pending_locked()
            # Keep polling other resources; agent alone is enough for Ensure.
            continue

        grants[kind] = result
        failures.pop(kind, None)
        if kind not in done:
            done.append(kind)
        # Persist immediately so a later pipeline 500 cannot lose the agent grant.
        _save_wallet_grants(app_wallet, {kind: result})

    pending["grants"] = grants
    pending["failures"] = failures
    with _lock:
        if login_id in _PENDING:
            _PENDING[login_id] = pending
            _persist_pending_locked()

    if waiting:
        return {
            "status": "pending",
            "waiting": waiting,
            "done": done,
            "failures": failures,
            "steps": [
                {
                    "kind": s["kind"],
                    "user_code": s["user_code"],
                    "verification_uri_complete": s["verification_uri_complete"],
                    "approved": s["kind"] in grants,
                }
                for s in pending["steps"]
            ],
        }

    # Finished waiting: success if we have agent (pipeline optional for Ensure).
    if grants.get("agent", {}).get("access_token"):
        with _lock:
            _PENDING.pop(login_id, None)
            delete_pending_login(login_id)
        resources = list(grants.keys())
        note = None
        if "pipeline" not in grants:
            note = (
                "Agent grant saved. Pipeline token mint failed "
                f"({failures.get('pipeline', 'unknown')}). Ensure/wallet list works; "
                "retry Link later for pipeline if you need stage/simulate/commit."
            )
        return {
            "status": "complete",
            "wallet": app_wallet,
            "resources": resources,
            "grants_saved": True,
            "partial": "pipeline" not in grants,
            "failures": failures,
            "note": note,
        }

    detail = "; ".join(f"{k}: {v}" for k, v in failures.items()) or "no token"
    return {
        "error": (
            "Token mint failed after approval. Click Link Privy once for fresh codes, "
            "approve both on aomi.chat, then click I've approved both a single time. "
            f"Details: {detail[:500]}"
        ),
        "failures": failures,
        "done": done,
    }


def import_access_token(
    app_wallet: str,
    access_token: str,
    *,
    refresh_token: str = "",
    expires_at: int = 0,
) -> dict[str, Any]:
    """Save a pasted portal/OAuth bearer when device-code mint is broken."""
    token = access_token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if len(token) < 20:
        return {"error": "Token looks too short. Paste the full Bearer value."}

    # Prove the token can reach account/agent wallet APIs (Ensure needs this).
    probe = requests.get(
        f"{AOMI_API_URL}/v1/account/agent-wallets",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Origin": AOMI_API_URL,
            "Referer": f"{AOMI_API_URL}/",
        },
        timeout=30,
    )
    if probe.status_code in (401, 403):
        # Some portal session tokens only hit /v1/account/wallets.
        probe2 = requests.get(
            f"{AOMI_API_URL}/v1/account/wallets",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "Origin": AOMI_API_URL,
                "Referer": f"{AOMI_API_URL}/",
            },
            timeout=30,
        )
        if probe2.status_code in (401, 403):
            return {
                "error": (
                    f"Token rejected by Aomi ({probe.status_code}/{probe2.status_code}). "
                    "Copy a fresh Authorization Bearer from aomi.chat while signed in with Privy "
                    "(DevTools → Network → any /v1/account/* request)."
                ),
            }
        probe = probe2
    if probe.status_code >= 500:
        return {"error": f"Aomi probe failed ({probe.status_code}). Try again in a moment."}

    exp = int(expires_at) if expires_at else int(time.time()) + 12 * 3600
    grant = {
        "ok": True,
        "access_token": token,
        "refresh_token": (refresh_token or "").strip(),
        "expires_at": exp,
        "client_id": "",
        "resource": f"{AOMI_API_URL}/v1/account",
        "token_type": "imported",
        "provider": "paste",
    }
    _save_wallet_grants(app_wallet, {"agent": grant, "account": grant})
    return {
        "status": "complete",
        "wallet": app_wallet,
        "resources": ["agent", "account"],
        "grants_saved": True,
        "method": "imported_token",
        "probe_status": probe.status_code,
        "note": "Imported bearer saved. Click Ensure agent wallet next.",
    }


def get_grant(app_wallet: str, kind: str) -> Optional[dict[str, Any]]:
    grants = load_wallet_grants(app_wallet)
    g = grants.get(kind)
    if not (isinstance(g, dict) and g.get("access_token")):
        return None
    resource = str(g.get("resource") or "")
    if resource and not resource.startswith(AOMI_API_URL):
        return None
    return g


def clear_wallet_grants(app_wallet: str, *, kinds: Optional[list[str]] = None) -> None:
    """Drop dead grants so Ensure asks for a fresh Link instead of using zombies."""
    with _lock:
        store_clear_wallet_grants(app_wallet, kinds=kinds)



def refresh_grant(app_wallet: str, kind: str) -> Optional[str]:
    g = get_grant(app_wallet, kind)
    if not g:
        return None
    if int(g.get("expires_at") or 0) > int(time.time()) + 45:
        return str(g["access_token"])
    # Portal / pasted tokens are not oauth2 refreshable.
    if str(g.get("token_type") or "") in ("portal_session", "imported"):
        tok = str(g.get("access_token") or "")
        exp = int(g.get("expires_at") or 0)
        if exp and exp <= int(time.time()):
            clear_wallet_grants(app_wallet, kinds=[kind])
            return None
        return tok or None
    refresh = g.get("refresh_token")
    client_id = g.get("client_id")
    resource = g.get("resource")
    if not refresh or not client_id or not resource:
        # Expired access with nothing to refresh → force re-Link.
        clear_wallet_grants(app_wallet, kinds=[kind])
        return None
    res = requests.post(
        f"{AOMI_API_URL}/api/auth/oauth2/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
            "resource": resource,
        },
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=30,
    )
    data = res.json() if res.content else {}
    if res.status_code >= 400 or not isinstance(data, dict) or not data.get("access_token"):
        # Common after ~5m idle: invalid_grant / session not found.
        # Do not return the dead access_token (causes create 401 invalid_token).
        clear_wallet_grants(app_wallet, kinds=[kind])
        return None
    g["access_token"] = str(data["access_token"])
    if data.get("refresh_token"):
        g["refresh_token"] = str(data["refresh_token"])
    g["expires_at"] = int(time.time()) + int(data.get("expires_in") or 300)
    with _lock:
        merge_wallet_grants(app_wallet, {kind: g})
    return str(g["access_token"])


# Marketplace production path uses device OAuth + Postgres grants.
# Privy PKCE is intentionally not wired here; use /dev/aomi-link device flow.


def account_token(app_wallet: str) -> Optional[str]:
    return refresh_grant(app_wallet, "account")


def agent_token(app_wallet: str) -> Optional[str]:
    return refresh_grant(app_wallet, "agent")


def pipeline_token(app_wallet: str) -> Optional[str]:
    return refresh_grant(app_wallet, "pipeline")


def has_device_grants(app_wallet: str) -> bool:
    """True when any device grant exists (legacy account, pipeline, or agent)."""
    return bool(
        get_grant(app_wallet, "agent")
        or get_grant(app_wallet, "pipeline")
        or get_grant(app_wallet, "account")
    )


def has_agent_grant(app_wallet: str) -> bool:
    """Wallets list + unattended agent chat need the agent resource grant."""
    return bool(get_grant(app_wallet, "agent"))


def oauth_status(app_wallet: str) -> dict[str, Any]:
    """Diagnostics for Ensure / wallet UI."""
    grants = load_wallet_grants(app_wallet)
    return {
        "wallet": app_wallet,
        "api": AOMI_API_URL,
        "storage": "postgres",
        "grant_kinds": list(grants.keys()),
        "has_agent": has_agent_grant(app_wallet),
        "has_pipeline": bool(get_grant(app_wallet, "pipeline")),
        "has_any": has_device_grants(app_wallet),
    }
