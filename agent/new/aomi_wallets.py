"""Developer-custody Aomi agent wallets: auto-create + bind per (user, agent)."""

from __future__ import annotations

import re
import time
from typing import Any, Optional

from aomi_client_api import (
    list_linked_wallets,
    parse_agent_wallet_rows,
    provision_named_agent_wallet,
    resolve_agent_bearer,
    set_agent_wallets_instant,
)
from aomi_config import DEVELOPER_WALLET
from aomi_store import (
    PROVISIONING_MESSAGE,
    STATUS_PROVISIONING,
    STATUS_READY,
    all_assigned_addresses,
    get_binding,
    get_binding_by_address,
    list_pending,
    mark_ready,
    upsert_binding,
)

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", re.I)

AGENT_TYPE_MAP = {
    "dca": "dca",
    "hedge_fund": "hedge_fund",
    "hedge-fund": "hedge_fund",
    "sniper": "sniper",
    "builder": "builder",
    "transfer": "transfer",
    "jupiter": "jupiter",
}


def normalize_agent_id(agent_id: str) -> str:
    value = (agent_id or "").strip().lower().replace("-", "_")
    mapped = AGENT_TYPE_MAP.get(value, value)
    if not _AGENT_ID_RE.match(mapped):
        raise ValueError("agent_id must be alphanumeric (plus _-), 1-64 chars.")
    return mapped


def wallet_name_for_binding(agent_id: str, owner_wallet: str) -> str:
    suffix = (owner_wallet or "x")[-6:]
    return f"0aomi:{agent_id}:{suffix}"


def developer_oauth_ready() -> bool:
    if not DEVELOPER_WALLET:
        return False
    return bool(resolve_agent_bearer(DEVELOPER_WALLET))


def list_developer_agent_wallets() -> dict[str, Any]:
    if not DEVELOPER_WALLET:
        return {"error": "DEVELOPER_WALLET is not set", "wallets": []}
    token = resolve_agent_bearer(DEVELOPER_WALLET)
    if not token:
        from aomi_oauth import oauth_status

        status = oauth_status(DEVELOPER_WALLET)
        return {
            "error": (
                "Developer Aomi link missing. Open /dev/aomi-link, approve both device codes."
            ),
            "wallets": [],
            "need_device_oauth": True,
            "oauth_status": status,
        }
    info = list_linked_wallets(token)
    rows = parse_agent_wallet_rows(info)
    err = str(info.get("error") or "")
    detail = info.get("detail")
    blob = f"{err} {detail}".lower()
    if ("invalid_token" in blob or "401" in blob) and not rows:
        from aomi_oauth import clear_wallet_grants, oauth_status

        clear_wallet_grants(DEVELOPER_WALLET)
        return {
            "error": "Developer Aomi session expired. Re-Link at /dev/aomi-link.",
            "wallets": [],
            "need_device_oauth": True,
            "oauth_status": oauth_status(DEVELOPER_WALLET),
        }
    if info.get("error") and not rows:
        return {"error": str(info["error"]), "wallets": []}
    return {"ok": True, "wallets": rows, "token": token}


def unbound_agent_wallets(rows: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    if rows is None:
        listed = list_developer_agent_wallets()
        rows = listed.get("wallets") or []
    used = all_assigned_addresses()
    return [r for r in rows if str(r.get("address") or "") and str(r.get("address")) not in used]


def _claim_row(
    *,
    owner_wallet: str,
    agent_id: str,
    chosen: dict[str, Any],
    now: int,
) -> dict[str, Any]:
    return mark_ready(
        owner_wallet=owner_wallet,
        agent_id=agent_id,
        aomi_wallet_address=str(chosen.get("address") or ""),
        aomi_wallet_id=str(chosen.get("aomi_wallet_id") or "") or None,
        aomi_wallet_ref=str(chosen.get("wallet_ref") or "") or None,
        aomi_wallet_name=str(chosen.get("name") or wallet_name_for_binding(agent_id, owner_wallet)),
        now=now,
    )


def sync_provision() -> dict[str, Any]:
    pending = list_pending()
    if not pending:
        # Do not call Aomi wallet list here - that was adding seconds to every
        # chat turn even when nothing was pending.
        return {"ok": True, "assigned": [], "pending": 0, "unbound": 0}
    listed = list_developer_agent_wallets()
    if listed.get("error"):
        return {
            "ok": False,
            "error": listed["error"],
            "need_device_oauth": listed.get("need_device_oauth"),
            "assigned": [],
            "pending": len(pending),
        }
    token = listed.get("token")
    rows = list(listed.get("wallets") or [])
    remaining = unbound_agent_wallets(rows)
    assigned: list[dict[str, Any]] = []
    now = int(time.time())
    for req in pending:
        agent_id = str(req["agent_id"])
        owner = str(req["owner_wallet"])
        want = wallet_name_for_binding(agent_id, owner).lower()
        chosen: Optional[dict[str, Any]] = None
        for i, row in enumerate(remaining):
            if str(row.get("name") or "").lower() == want:
                chosen = remaining.pop(i)
                break
        # Never claim a random unbound wallet - that would leak another
        # user's spend address. Only bind exact name match or create new.
        if not chosen and token:
            provisioned = provision_named_agent_wallet(
                str(token), wallet_name_for_binding(agent_id, owner)
            )
            if not provisioned.get("error") and isinstance(provisioned.get("wallet"), dict):
                chosen = provisioned["wallet"]
                if chosen.get("aomi_wallet_id"):
                    from aomi_oauth import account_token, pipeline_token

                    set_agent_wallets_instant(
                        str(token),
                        [str(chosen["aomi_wallet_id"])],
                        alt_tokens=[
                            account_token(DEVELOPER_WALLET) or "",
                            pipeline_token(DEVELOPER_WALLET) or "",
                        ],
                    )
        if not chosen:
            continue
        assigned.append(
            _claim_row(owner_wallet=owner, agent_id=agent_id, chosen=chosen, now=now)
        )
    return {
        "ok": True,
        "assigned": assigned,
        "pending": len(list_pending()),
        "unbound": len(unbound_agent_wallets()),
    }


def ensure_binding(owner_wallet: str, agent_id: str) -> dict[str, Any]:
    """Ensure client has a unique Aomi agent wallet (create if needed)."""
    if not DEVELOPER_WALLET:
        return {"error": "DEVELOPER_WALLET is not set in agent/new/.env"}

    agent_id = normalize_agent_id(agent_id)
    existing = get_binding(owner_wallet, agent_id)
    if existing and existing.get("status") == STATUS_READY and existing.get("aomi_wallet_address"):
        # Fast path for chat: never hit Aomi account/wallet APIs when the
        # binding is already ready (sync_provision + list wallets was timing out
        # the Next.js proxy before POST /v1/agent/chat ran).
        return {
            "ok": True,
            "created": False,
            "status": STATUS_READY,
            "binding": existing,
        }

    sync = sync_provision()
    existing = get_binding(owner_wallet, agent_id)
    if existing and existing.get("status") == STATUS_READY and existing.get("aomi_wallet_address"):
        return {
            "ok": True,
            "created": False,
            "status": STATUS_READY,
            "binding": existing,
            "sync": sync,
        }

    listed = list_developer_agent_wallets()
    if listed.get("error"):
        return {
            "error": listed["error"],
            "need_device_oauth": listed.get("need_device_oauth"),
            "status": STATUS_PROVISIONING,
            "message": PROVISIONING_MESSAGE,
        }

    rows = list(listed.get("wallets") or [])
    token = listed.get("token")
    now = int(time.time())
    free = unbound_agent_wallets(rows)
    want_name = wallet_name_for_binding(agent_id, owner_wallet)
    # Only reclaim this user's exact named wallet - never another unbound address.
    chosen = next(
        (r for r in free if str(r.get("name") or "").lower() == want_name.lower()),
        None,
    )

    provision: Optional[dict[str, Any]] = None
    instant_result = None
    if not chosen and token:
        provision = provision_named_agent_wallet(token, want_name)
        if not provision.get("error") and isinstance(provision.get("wallet"), dict):
            chosen = provision["wallet"]
            instant_result = provision.get("instant")

    if chosen and token:
        wid = str(chosen.get("aomi_wallet_id") or "")
        mode = str(chosen.get("ask_mode") or "").lower()
        if wid and mode not in ("instant", "bypass", "auto"):
            from aomi_oauth import account_token, pipeline_token

            # provision_named_agent_wallet already proposed Instant for a fresh
            # wallet; proposing again would replace the pending approval link.
            already_proposed = bool(instant_result) and not instant_result.get("skipped")
            if not already_proposed:
                instant_result = set_agent_wallets_instant(
                    token,
                    [wid],
                    alt_tokens=[
                        account_token(DEVELOPER_WALLET) or "",
                        pipeline_token(DEVELOPER_WALLET) or "",
                    ],
                )
            if instant_result.get("pending_approval"):
                # Instant was proposed; trades wait for the admin until approved.
                for url in instant_result.get("approval_urls") or []:
                    print(f"  ℹ️  Approve Instant for {want_name}: {url}")
            elif instant_result.get("error"):
                print(
                    f"  ⚠️  set instant mode failed for wallet {chosen.get('address')} "
                    f"({want_name}): {instant_result.get('error')} "
                    f"{instant_result.get('detail')}. "
                    f"{instant_result.get('hint') or 'Set Instant/Bypass manually on the Aomi portal.'}"
                )
            else:
                chosen = {**chosen, "ask_mode": "instant"}

    if chosen:
        taken = get_binding_by_address(str(chosen.get("address") or ""))
        if taken and not (
            taken.get("owner_wallet") == owner_wallet and taken.get("agent_id") == agent_id
        ):
            # Address already bound to someone else - create a fresh named wallet.
            chosen = None
            if token:
                provision = provision_named_agent_wallet(token, want_name)
                if not provision.get("error") and isinstance(provision.get("wallet"), dict):
                    chosen = provision["wallet"]
                    instant_result = provision.get("instant")
                    wid = str(chosen.get("aomi_wallet_id") or "")
                    if wid and str(chosen.get("ask_mode") or "").lower() not in (
                        "instant",
                        "bypass",
                        "auto",
                    ):
                        from aomi_oauth import account_token, pipeline_token

                        instant_result = set_agent_wallets_instant(
                            token,
                            [wid],
                            alt_tokens=[
                                account_token(DEVELOPER_WALLET) or "",
                                pipeline_token(DEVELOPER_WALLET) or "",
                            ],
                        )

    if chosen and chosen.get("address"):
        binding = _claim_row(
            owner_wallet=owner_wallet,
            agent_id=agent_id,
            chosen=chosen,
            now=now,
        )
        return {
            "ok": True,
            "created": True,
            "status": STATUS_READY,
            "binding": binding,
            "ask_mode": chosen.get("ask_mode") or "instant",
            "provision": provision,
            "instant": instant_result,
            "sync": sync,
        }

    binding = upsert_binding(
        owner_wallet=owner_wallet,
        agent_id=agent_id,
        status=STATUS_PROVISIONING,
        aomi_wallet_address=None,
        aomi_wallet_name=want_name,
        now=now,
    )
    create_err = ""
    if provision and provision.get("error"):
        create_err = str(provision.get("error") or "")
        detail = provision.get("detail")
        if detail:
            create_err = f"{create_err}: {str(detail)[:120]}"
    hint = provision.get("hint") if provision else None
    if not hint and create_err:
        hint = (
            f"Auto-create failed ({create_err[:200]}). "
            f"Developer: open /dev/aomi-link and re-Link, then reload."
        )
    return {
        "ok": False,
        "status": STATUS_PROVISIONING,
        "message": PROVISIONING_MESSAGE,
        "binding": binding,
        "hint": hint,
        "error": create_err or None,
        "sync": sync,
    }


def ensure_aomi_wallet_for_user(user_wallet: str, agent_type: str = "dca") -> dict[str, Any]:
    """Auto-provision entry used by /wallet/agent and market wallet endpoints."""
    result = ensure_binding(user_wallet, agent_type)
    binding = result.get("binding") or {}
    address = binding.get("aomi_wallet_address")
    ready = result.get("status") == STATUS_READY and bool(address)
    return {
        "ok": ready,
        "agent_wallet": address if ready else None,
        "configured": ready,
        "wallet_provider": "aomi",
        "per_user_wallet": True,
        "status": result.get("status") or binding.get("status"),
        "binding": binding,
        "need_device_oauth": result.get("need_device_oauth"),
        "message": result.get("message"),
        "hint": result.get("hint"),
        "error": result.get("error") if not ready else None,
        "provisioning": (result.get("status") == STATUS_PROVISIONING) or (not ready),
    }
