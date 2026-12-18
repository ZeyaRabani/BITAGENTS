"""Postgres persistence for Aomi OAuth grants/clients and agent wallet bindings."""

from __future__ import annotations

import time
from typing import Any, Optional

from psycopg2.extras import Json, RealDictCursor

from db import db_configured, get_conn

STATUS_PROVISIONING = "provisioning"
STATUS_READY = "ready"
PROVISIONING_MESSAGE = "Initialising (or provisioning) agent wallet"

AOMI_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS aomi_oauth_grants (
        owner_wallet    VARCHAR(64) NOT NULL,
        kind            VARCHAR(32) NOT NULL,
        payload         JSONB NOT NULL,
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (owner_wallet, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aomi_oauth_clients (
        kind            VARCHAR(32) PRIMARY KEY,
        payload         JSONB NOT NULL,
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aomi_oauth_pending (
        login_id        VARCHAR(128) PRIMARY KEY,
        payload         JSONB NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aomi_agent_bindings (
        owner_wallet            VARCHAR(64) NOT NULL,
        agent_id                VARCHAR(64) NOT NULL,
        status                  VARCHAR(20) NOT NULL DEFAULT 'ready',
        aomi_wallet_id          VARCHAR(64),
        aomi_wallet_ref         VARCHAR(64),
        aomi_wallet_address     VARCHAR(64),
        aomi_wallet_name        TEXT,
        aomi_thread_id          TEXT,
        created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (owner_wallet, agent_id)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_aomi_bindings_address
        ON aomi_agent_bindings (aomi_wallet_address)
        WHERE aomi_wallet_address IS NOT NULL AND aomi_wallet_address <> ''
    """,
    "CREATE INDEX IF NOT EXISTS idx_aomi_bindings_owner ON aomi_agent_bindings (owner_wallet)",
    "CREATE INDEX IF NOT EXISTS idx_aomi_bindings_status ON aomi_agent_bindings (status)",
]


def ensure_aomi_schema() -> None:
    if not db_configured():
        raise RuntimeError("DATABASE_URL is required for Aomi grant/binding storage.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            for stmt in AOMI_SCHEMA:
                cur.execute(stmt)
        conn.commit()


def load_oauth_clients() -> dict[str, Any]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT kind, payload FROM aomi_oauth_clients")
            rows = cur.fetchall() or []
    out: dict[str, Any] = {}
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, dict):
            out[str(row["kind"])] = payload
    return out


def save_oauth_clients(clients: dict[str, Any]) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM aomi_oauth_clients")
            for kind, payload in clients.items():
                if not isinstance(payload, dict):
                    continue
                cur.execute(
                    """
                    INSERT INTO aomi_oauth_clients (kind, payload, updated_at)
                    VALUES (%s, %s, NOW())
                    """,
                    (str(kind), Json(payload)),
                )
        conn.commit()


def load_wallet_grants(owner_wallet: str) -> dict[str, Any]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT kind, payload FROM aomi_oauth_grants WHERE owner_wallet = %s",
                (owner_wallet,),
            )
            rows = cur.fetchall() or []
    grants: dict[str, Any] = {}
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, dict) and payload.get("access_token"):
            grants[str(row["kind"])] = payload
    return grants


def merge_wallet_grants(owner_wallet: str, grants: dict[str, Any]) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            for kind, payload in grants.items():
                if not isinstance(payload, dict) or not payload.get("access_token"):
                    continue
                cur.execute(
                    """
                    INSERT INTO aomi_oauth_grants (owner_wallet, kind, payload, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (owner_wallet, kind) DO UPDATE
                    SET payload = EXCLUDED.payload, updated_at = NOW()
                    """,
                    (owner_wallet, str(kind), Json(payload)),
                )
        conn.commit()


def clear_wallet_grants(owner_wallet: str, *, kinds: Optional[list[str]] = None) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if kinds:
                cur.execute(
                    "DELETE FROM aomi_oauth_grants WHERE owner_wallet = %s AND kind = ANY(%s)",
                    (owner_wallet, list(kinds)),
                )
            else:
                cur.execute(
                    "DELETE FROM aomi_oauth_grants WHERE owner_wallet = %s",
                    (owner_wallet,),
                )
        conn.commit()


def load_pending_logins() -> dict[str, Any]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT login_id, payload FROM aomi_oauth_pending
                WHERE created_at > NOW() - INTERVAL '2 hours'
                """
            )
            rows = cur.fetchall() or []
    out: dict[str, Any] = {}
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, dict) and payload.get("steps"):
            out[str(row["login_id"])] = payload
    return out


def save_pending_login(login_id: str, payload: dict[str, Any]) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO aomi_oauth_pending (login_id, payload, created_at, updated_at)
                VALUES (%s, %s, NOW(), NOW())
                ON CONFLICT (login_id) DO UPDATE
                SET payload = EXCLUDED.payload, updated_at = NOW()
                """,
                (login_id, Json(payload)),
            )
        conn.commit()


def delete_pending_login(login_id: str) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM aomi_oauth_pending WHERE login_id = %s", (login_id,))
        conn.commit()


def get_binding(owner_wallet: str, agent_id: str) -> Optional[dict[str, Any]]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT * FROM aomi_agent_bindings
                WHERE owner_wallet = %s AND agent_id = %s
                """,
                (owner_wallet, agent_id),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def get_binding_by_address(address: str) -> Optional[dict[str, Any]]:
    if not address:
        return None
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT * FROM aomi_agent_bindings
                WHERE aomi_wallet_address = %s
                """,
                (address,),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def all_assigned_addresses() -> set[str]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT aomi_wallet_address FROM aomi_agent_bindings
                WHERE aomi_wallet_address IS NOT NULL AND aomi_wallet_address <> ''
                """
            )
            rows = cur.fetchall() or []
    out: set[str] = set()
    for row in rows:
        addr = row.get("aomi_wallet_address") if isinstance(row, dict) else None
        if addr:
            out.add(str(addr))
    return out


def list_pending() -> list[dict[str, Any]]:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT * FROM aomi_agent_bindings
                WHERE status = %s
                ORDER BY created_at ASC
                """,
                (STATUS_PROVISIONING,),
            )
            rows = cur.fetchall() or []
    return [dict(r) for r in rows]


def upsert_binding(
    *,
    owner_wallet: str,
    agent_id: str,
    status: str,
    aomi_wallet_address: Optional[str] = None,
    aomi_wallet_id: Optional[str] = None,
    aomi_wallet_ref: Optional[str] = None,
    aomi_wallet_name: Optional[str] = None,
    aomi_thread_id: Optional[str] = None,
    now: Optional[int] = None,
) -> dict[str, Any]:
    _ = now
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO aomi_agent_bindings (
                    owner_wallet, agent_id, status,
                    aomi_wallet_id, aomi_wallet_ref, aomi_wallet_address,
                    aomi_wallet_name, aomi_thread_id, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW()
                )
                ON CONFLICT (owner_wallet, agent_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    aomi_wallet_id = COALESCE(EXCLUDED.aomi_wallet_id, aomi_agent_bindings.aomi_wallet_id),
                    aomi_wallet_ref = COALESCE(EXCLUDED.aomi_wallet_ref, aomi_agent_bindings.aomi_wallet_ref),
                    aomi_wallet_address = COALESCE(EXCLUDED.aomi_wallet_address, aomi_agent_bindings.aomi_wallet_address),
                    aomi_wallet_name = COALESCE(EXCLUDED.aomi_wallet_name, aomi_agent_bindings.aomi_wallet_name),
                    aomi_thread_id = COALESCE(EXCLUDED.aomi_thread_id, aomi_agent_bindings.aomi_thread_id),
                    updated_at = NOW()
                RETURNING *
                """,
                (
                    owner_wallet,
                    agent_id,
                    status,
                    aomi_wallet_id,
                    aomi_wallet_ref,
                    aomi_wallet_address,
                    aomi_wallet_name,
                    aomi_thread_id,
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


def mark_ready(
    *,
    owner_wallet: str,
    agent_id: str,
    aomi_wallet_address: str,
    aomi_wallet_id: Optional[str] = None,
    aomi_wallet_ref: Optional[str] = None,
    aomi_wallet_name: Optional[str] = None,
    now: Optional[int] = None,
) -> dict[str, Any]:
    return upsert_binding(
        owner_wallet=owner_wallet,
        agent_id=agent_id,
        status=STATUS_READY,
        aomi_wallet_address=aomi_wallet_address,
        aomi_wallet_id=aomi_wallet_id,
        aomi_wallet_ref=aomi_wallet_ref,
        aomi_wallet_name=aomi_wallet_name,
        now=now,
    )


def get_binding_thread_id(owner_wallet: str, agent_id: str) -> Optional[str]:
    """Aomi conversation id sticky to this (user, agent) spend wallet."""
    row = get_binding(owner_wallet, agent_id)
    if not row:
        return None
    tid = row.get("aomi_thread_id")
    return str(tid).strip() if tid else None


def set_binding_thread_id(owner_wallet: str, agent_id: str, thread_id: Optional[str]) -> None:
    ensure_aomi_schema()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE aomi_agent_bindings
                SET aomi_thread_id = %s, updated_at = NOW()
                WHERE owner_wallet = %s AND agent_id = %s
                """,
                (thread_id.strip() if thread_id else None, owner_wallet, agent_id),
            )
        conn.commit()


def clear_binding_thread_id(owner_wallet: str, agent_id: str) -> None:
    set_binding_thread_id(owner_wallet, agent_id, None)
