"""
BIT Agents API.

Live agents: DCA, Hedge Fund, and Sniper. Each Jupiter swap is simulated on Aomi
before that agent's Circle wallet signs.

DCA is also exposed as an Aomi strategy skill through `/strategies/dca/...`.
Aomi can own that conversation; BIT Agents keeps schedule, deposits, and signing.

Run locally:
  cd agent/new
  python agents_api.py

Default: http://127.0.0.1:8765
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from aomi_pipeline import aomi_configured
from circle_dca_wallets import circle_dca_enabled
from db import (
    assert_chat_session_access,
    db_configured,
    delete_chat_session,
    delete_chat_sessions_for_agent,
    get_custom_instructions,
    get_platform_metrics,
    init_db,
    resolve_sticky_chat_session,
    save_custom_instructions,
)
from dca_agent import (
    DCA_LLM_PROVIDER,
    JUPITER_BUILD_API,
    MODEL,
    SCHEDULER_POLL_SECONDS,
    SOLANA_CLUSTER,
    SOLANA_RPC,
    get_dca_history,
    get_dca_plan,
    get_wallet_pubkey,
    list_dca_plans,
    resolve_token,
    run_agent_with_actions,
    start_metrics_scheduler,
    start_scheduler,
    update_dca_plan,
    update_dca_plan_status,
)
from market_agents import AGENTS, run_market_agent, wallet_status
import dca_agent as dca_strategy_service
from strategy_api import DcaStrategy, create_strategy_router
from deposit_ledger import (
    get_agent_wallet_info,
    get_user_balances,
    get_user_dca_executions,
    list_user_deposits,
    list_user_ledger_history,
    verify_and_record_deposit,
    withdraw_user_tokens,
)
from wallet_auth import (
    create_auth_challenge,
    get_session_info,
    internal_api_configured,
    resolve_session_token,
    revoke_session_token,
    verify_auth_challenge,
    verify_internal_api_key,
)


def _resolve_api_host() -> str:
    explicit = os.environ.get("AGENTS_API_HOST") or os.environ.get("DCA_API_HOST")
    if explicit:
        return explicit
    if os.environ.get("PORT"):
        return "0.0.0.0"
    return "127.0.0.1"


def _resolve_api_port() -> int:
    if os.environ.get("PORT"):
        return int(os.environ["PORT"])
    return int(os.environ.get("AGENTS_API_PORT", os.environ.get("DCA_API_PORT", "8765")))


def _cors_allow_origins() -> list[str]:
    defaults = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    raw = (os.environ.get("CORS_ALLOW_ORIGINS") or "").strip()
    if not raw:
        return defaults
    extra = [origin.strip() for origin in raw.split(",") if origin.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for origin in defaults + extra:
        if origin not in seen:
            seen.add(origin)
            out.append(origin)
    return out


API_HOST = _resolve_api_host()
API_PORT = _resolve_api_port()

app = FastAPI(title="BIT Agents API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_allow_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_MAINTENANCE_START_UTC = datetime(2026, 9, 10, 7, 30, 0, tzinfo=timezone.utc)
_MAINTENANCE_END_UTC = datetime(2026, 9, 10, 10, 0, 0, tzinfo=timezone.utc)
_MAINTENANCE_ALLOW_PATHS = {"/health", "/docs", "/openapi.json", "/redoc"}


def _maintenance_active() -> bool:
    if os.environ.get("MAINTENANCE_FORCE", "").strip() in ("1", "true", "True", "yes"):
        return True
    now = datetime.now(timezone.utc)
    return _MAINTENANCE_START_UTC <= now < _MAINTENANCE_END_UTC


@app.middleware("http")
async def maintenance_gate(request, call_next):
    path = request.url.path or "/"
    if _maintenance_active() and path not in _MAINTENANCE_ALLOW_PATHS:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=503,
            content={
                "error": (
                    "BIT Agents is under scheduled maintenance "
                    "(1:00-3:30 PM IST, 10 Sep 2026). Please try again shortly."
                ),
                "maintenance": True,
                "until_ist": "2026-09-10T15:30:00+05:30",
            },
            headers={"Retry-After": "9000"},
        )
    return await call_next(request)


class AuthChallengeResponse(BaseModel):
    user_wallet: str
    message: str
    nonce: str
    expires_at: str


class AuthVerifyRequest(BaseModel):
    user_wallet: str = Field(min_length=32)
    message: str = Field(min_length=8)
    signature: str = Field(min_length=32)


class AuthVerifyResponse(BaseModel):
    status: str
    token: str
    user_wallet: str
    expires_at: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    session_id: Optional[str] = None


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    actions: list[dict[str, Any]]
    pending: bool = False
    aomi_session_id: Optional[str] = None
    status_hint: Optional[str] = None
    poll_cursor: Optional[str] = None


class DepositVerifyRequest(BaseModel):
    signature: str = Field(min_length=32)


class WithdrawRequest(BaseModel):
    token: str = Field(min_length=1)
    amount: float = Field(gt=0)


class PlanStatusRequest(BaseModel):
    action: str = Field(min_length=3)


class UpdateDcaPlanRequest(BaseModel):
    amount_per_buy: Optional[float] = Field(default=None, gt=0)
    interval: Optional[str] = Field(default=None, min_length=1)
    max_executions: Optional[int] = Field(default=None, ge=1)
    total_budget: Optional[float] = Field(default=None, gt=0)
    slippage_bps: Optional[int] = Field(default=None, ge=1, le=5000)


class CustomInstructionsRequest(BaseModel):
    agent_type: str = Field(min_length=1, max_length=32)
    instructions: str = Field(max_length=10000)


def _redact_rpc_url(rpc_url: str) -> str:
    parts = urlsplit(rpc_url)
    if not parts.query:
        return rpc_url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "api-key=REDACTED", parts.fragment))


def _normalize_chat_history(history: Optional[list[dict[str, str]]]) -> list[dict[str, str]]:
    if not history:
        return []
    normalized: list[dict[str, str]] = []
    for msg in history[-20:]:
        role = (msg.get("role") or "").strip()
        content = (msg.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            normalized.append({"role": role, "content": content})
    return normalized


def require_internal_key(x_internal_key: Optional[str] = Header(default=None)) -> None:
    if not verify_internal_api_key(x_internal_key):
        raise HTTPException(status_code=403, detail="Invalid internal API key.")


def require_wallet_session(
    authorization: Optional[str] = Header(default=None),
    _: None = Depends(require_internal_key),
) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Wallet sign-in required. Connect your wallet and authenticate.",
        )
    token = authorization.removeprefix("Bearer ").strip()
    wallet = resolve_session_token(token)
    if not wallet:
        raise HTTPException(status_code=401, detail="Invalid or expired session. Sign in again.")
    return wallet


from aomi_routes import attach_aomi_routes
from aomi_store import ensure_aomi_schema

try:
    ensure_aomi_schema()
except Exception as _aomi_schema_exc:
    print(f"Aomi schema init deferred: {_aomi_schema_exc}")

attach_aomi_routes(app, require_wallet_session)

app.include_router(
    create_strategy_router(
        require_wallet_session,
        {"dca": DcaStrategy(dca_strategy_service)},
    )
)

from agent_builder import store as builder_store
from agent_builder.api import make_router as make_builder_router

app.include_router(make_builder_router(require_wallet_session, require_internal_key))


@app.on_event("startup")
def _startup() -> None:
    if not db_configured():
        raise RuntimeError("DATABASE_URL is not set. Add your Neon connection string to agent/new/.env")
    try:
        init_db()
        builder_store.init()
    except Exception as exc:
        raise RuntimeError(f"Neon database init failed: {exc}") from exc
    print("  database ready")
    print("  agent builder routes mounted at /builder")
    if internal_api_configured():
        print("  internal API key enabled")
    else:
        print("  AGENTS_INTERNAL_API_KEY not set (optional for local dev)")
    if start_scheduler():
        print(f"  DCA scheduler started (every {SCHEDULER_POLL_SECONDS}s)")
    if start_metrics_scheduler():
        print("  platform metrics scheduler started")
    print(f"  live agents: DCA, Hedge Fund, Sniper via {DCA_LLM_PROVIDER} ({MODEL})")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "agents": {
            "dca": {
                "path_prefix": "/",
                "chat": "/chat",
                "strategies": "/strategies/dca",
                "llm": DCA_LLM_PROVIDER,
                "model": MODEL,
                "execution": "jupiter build, aomi simulate, circle sign",
                "aomi_skill": "bitagents/dca",
            },
            "hedge-fund": {
                "chat": "/hedge-fund/chat",
                "wallet": "/hedge-fund/wallet",
                "llm": DCA_LLM_PROVIDER,
                "model": MODEL,
                "execution": "jupiter build, aomi simulate, circle sign",
            },
            "sniper": {
                "chat": "/sniper/chat",
                "wallet": "/sniper/wallet",
                "llm": DCA_LLM_PROVIDER,
                "model": MODEL,
                "execution": "jupiter build, aomi simulate, circle sign",
            },
            "fib-ohlc": {
                "chat": "/fib-ohlc/chat",
                "paper": "/fib-ohlc/paper",
                "live": "/fib-ohlc/live",
                "backtest": "/fib-ohlc/backtest",
                "mode": "aomi-live",
                "execution": "yahoo daily OHLC fib 61.8% · 1:3 R:R · live trades via Aomi for any signed-in wallet",
            },
        },
        "aomi_configured": aomi_configured(),
        "database": "neon_postgres" if db_configured() else "unconfigured",
        "auth": "wallet_signature",
        "internal_api_key_required": internal_api_configured(),
        "model": MODEL,
        "llm": DCA_LLM_PROVIDER,
        "llm_configured": True,
        "cluster": SOLANA_CLUSTER,
        "rpc": _redact_rpc_url(SOLANA_RPC),
        "wallet": get_wallet_pubkey(),
        "wallet_configured": bool(get_wallet_pubkey()),
        "circle_configured": circle_dca_enabled(),
    }


@app.get("/auth/challenge", response_model=AuthChallengeResponse)
def auth_challenge(
    user_wallet: str = Query(..., min_length=32),
    _: None = Depends(require_internal_key),
) -> dict[str, Any]:
    result = create_auth_challenge(user_wallet.strip())
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/auth/verify", response_model=AuthVerifyResponse)
def auth_verify(
    body: AuthVerifyRequest,
    _: None = Depends(require_internal_key),
) -> dict[str, Any]:
    result = verify_auth_challenge(body.user_wallet.strip(), body.message, body.signature.strip())
    if "error" in result:
        raise HTTPException(status_code=401, detail=result["error"])
    return result


@app.get("/auth/me")
def auth_me(
    authorization: Optional[str] = Header(default=None),
    _: None = Depends(require_internal_key),
) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing session token.")
    info = get_session_info(authorization.removeprefix("Bearer ").strip())
    if not info:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")
    return info


@app.post("/auth/logout")
def auth_logout(
    authorization: Optional[str] = Header(default=None),
    _: None = Depends(require_internal_key),
) -> dict[str, bool]:
    if authorization and authorization.startswith("Bearer "):
        revoke_session_token(authorization.removeprefix("Bearer ").strip())
    return {"ok": True}


@app.get("/tokens/resolve")
def resolve_token_info(
    query: str = Query(..., min_length=2),
    _: None = Depends(require_internal_key),
) -> dict[str, Any]:
    result = resolve_token(query.strip())
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return {
        "symbol": result["symbol"],
        "mint": result["mint"],
        "decimals": result["decimals"],
        "name": result.get("name"),
    }


@app.get("/wallet/agent")
def wallet_agent(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    return get_agent_wallet_info(auth_wallet)


@app.get("/wallet/balance")
def wallet_balance(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    return get_user_balances(auth_wallet)


@app.get("/wallet/deposits")
def wallet_deposits(
    auth_wallet: str = Depends(require_wallet_session),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    return list_user_deposits(auth_wallet, limit)


@app.post("/wallet/deposit/verify")
def wallet_deposit_verify(
    body: DepositVerifyRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    result = verify_and_record_deposit(body.signature.strip(), auth_wallet)
    if "error" in result:
        if result.get("status") == "already_recorded":
            return result
        status = 403 if result.get("status") == "rejected" else 400
        raise HTTPException(status_code=status, detail=result["error"])
    return result


@app.post("/wallet/withdraw")
def wallet_withdraw(
    body: WithdrawRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    try:
        result = withdraw_user_tokens(auth_wallet, body.token.strip(), float(body.amount))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Withdrawal failed: {exc}") from exc
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/plans")
def list_plans(
    auth_wallet: str = Depends(require_wallet_session),
    active_only: bool = Query(False),
    status: Optional[str] = Query(None),
) -> dict[str, Any]:
    result = list_dca_plans(status=status, user_wallet=auth_wallet, active_only=active_only)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/plans/{plan_id}")
def get_plan(plan_id: str, auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    result = get_dca_plan(plan_id, user_wallet=auth_wallet)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.get("/plans/{plan_id}/executions")
def plan_executions(plan_id: str, auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    result = get_dca_history(plan_id, user_wallet=auth_wallet)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.patch("/plans/{plan_id}")
def update_plan(
    plan_id: str,
    body: UpdateDcaPlanRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    result = update_dca_plan(
        plan_id,
        auth_wallet,
        amount_per_buy=body.amount_per_buy,
        interval=body.interval,
        max_executions=body.max_executions,
        total_budget=body.total_budget,
        slippage_bps=body.slippage_bps,
    )
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/plans/{plan_id}/status")
def plan_status(
    plan_id: str,
    body: PlanStatusRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    result = update_dca_plan_status(plan_id, body.action.strip(), user_wallet=auth_wallet)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/wallet/ledger")
def wallet_ledger(
    auth_wallet: str = Depends(require_wallet_session),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    return list_user_ledger_history(auth_wallet, limit)


@app.get("/wallet/dca-executions")
def wallet_dca_executions(
    auth_wallet: str = Depends(require_wallet_session),
    limit: int = Query(100, ge=1, le=200),
) -> dict[str, Any]:
    return get_user_dca_executions(auth_wallet, limit)


@app.get("/metrics")
def platform_metrics(
    refresh: bool = Query(False),
    _: None = Depends(require_internal_key),
) -> dict[str, Any]:
    return get_platform_metrics(refresh=refresh)


def _chat_response(
    *,
    session_id: str,
    result: dict[str, Any],
) -> ChatResponse:
    reply = str(result.get("reply") or "")
    actions = result.get("actions") or []
    aomi_sid = result.get("aomi_session_id")
    pending = bool(result.get("pending")) or (
        not reply and result.get("status") in (None, "pending", "processing")
    )
    cursor = result.get("poll_cursor") or result.get("cursor")
    return ChatResponse(
        reply=reply,
        session_id=session_id,
        actions=actions,
        pending=pending and not reply,
        aomi_session_id=str(aomi_sid) if aomi_sid else None,
        status_hint=(
            "Working… finding answer on Aomi"
            if pending and not reply
            else None
        ),
        poll_cursor=str(cursor) if cursor else None,
    )


@app.post("/chat", response_model=ChatResponse)
def dca_chat(
    body: ChatRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> ChatResponse:
    from aomi_agent_chat import run_aomi_marketplace_chat

    # Sticky Aomi thread per (wallet, agent). Message history lives on Aomi only.
    session_id, prior_aomi_sid = resolve_sticky_chat_session(
        auth_wallet, "dca", body.session_id
    )
    user_message = body.message.strip()
    try:
        result = run_aomi_marketplace_chat(
            user_wallet=auth_wallet,
            message=user_message,
            agent_id="dca",
            aomi_session_id=prior_aomi_sid,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _chat_response(session_id=session_id, result=result)


@app.delete("/chat/{session_id}")
def clear_dca_session(
    session_id: str,
    auth_wallet: str = Depends(require_wallet_session),
    agent_id: Optional[str] = Query(default=None, max_length=64),
) -> dict[str, bool]:
    access_error = assert_chat_session_access(session_id, auth_wallet)
    if access_error:
        raise HTTPException(status_code=403, detail=access_error)
    if agent_id:
        try:
            from aomi_store import clear_binding_thread_id
            from aomi_wallets import normalize_agent_id

            normalized = normalize_agent_id(agent_id)
            delete_chat_sessions_for_agent(auth_wallet, normalized)
            clear_binding_thread_id(auth_wallet, normalized)
            return {"ok": True}
        except Exception:
            pass
    return {"ok": delete_chat_session(session_id)}


@app.get("/chat/history")
def chat_history(
    agent_id: str = Query(..., min_length=1, max_length=64),
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    """Load chat history from the sticky Aomi session (not our Postgres messages)."""
    from aomi_client_api import resolve_agent_bearer
    from aomi_config import DEVELOPER_WALLET
    from aomi_store import get_binding_thread_id
    from aomi_transfer import fetch_aomi_chat_messages
    from aomi_wallets import normalize_agent_id

    normalized = normalize_agent_id(agent_id)
    session_id, aomi_sid = resolve_sticky_chat_session(auth_wallet, normalized, None)
    thread = aomi_sid or get_binding_thread_id(auth_wallet, normalized)
    if not thread:
        return {
            "session_id": session_id,
            "aomi_session_id": None,
            "messages": [],
            "source": "aomi",
        }
    if not DEVELOPER_WALLET:
        return {
            "session_id": session_id,
            "aomi_session_id": thread,
            "messages": [],
            "error": "DEVELOPER_WALLET is not set",
            "source": "aomi",
        }
    token = resolve_agent_bearer(DEVELOPER_WALLET)
    if not token:
        return {
            "session_id": session_id,
            "aomi_session_id": thread,
            "messages": [],
            "error": "Developer Aomi OAuth missing",
            "source": "aomi",
        }
    loaded = fetch_aomi_chat_messages(token, thread)
    from aomi_store import get_binding
    from aomi_transfer import scope_chat_messages

    binding = get_binding(auth_wallet, normalized) or {}
    messages = scope_chat_messages(
        list(loaded.get("messages") or []),
        allowed_address=str(binding.get("aomi_wallet_address") or ""),
        allowed_ref=str(binding.get("aomi_wallet_ref") or ""),
    )
    return {
        "session_id": session_id,
        "aomi_session_id": loaded.get("aomi_session_id") or thread,
        "messages": messages,
        "error": loaded.get("error"),
        "source": "aomi",
    }


def _approval_context(auth_wallet: str, agent_id: str) -> tuple[str, str]:
    """(developer Aomi token, this user's Aomi thread) or raise."""
    from aomi_client_api import resolve_agent_bearer
    from aomi_config import DEVELOPER_WALLET
    from aomi_store import get_binding_thread_id
    from aomi_wallets import normalize_agent_id

    thread = get_binding_thread_id(auth_wallet, normalize_agent_id(agent_id))
    if not thread:
        raise HTTPException(status_code=404, detail="No Aomi session for this agent yet")
    if not DEVELOPER_WALLET:
        raise HTTPException(status_code=500, detail="DEVELOPER_WALLET is not set")
    token = resolve_agent_bearer(DEVELOPER_WALLET)
    if not token:
        raise HTTPException(status_code=401, detail="Developer Aomi OAuth missing")
    return token, thread


@app.get("/chat/approvals")
def chat_approvals(
    agent_id: str = Query(..., min_length=1, max_length=64),
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    """Trades in this user's Aomi thread that are waiting for approval."""
    from aomi_transfer import list_pending_approvals

    token, thread = _approval_context(auth_wallet, agent_id)
    return list_pending_approvals(token, thread)


@app.post("/chat/approvals/{commit_id}")
def chat_decide_approval(
    commit_id: str,
    decision: str = Query(..., pattern="^(approve|reject)$"),
    agent_id: str = Query(..., min_length=1, max_length=64),
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    """The signed-in user approves/rejects a trade; we relay it to Aomi."""
    from aomi_transfer import decide_commit

    token, thread = _approval_context(auth_wallet, agent_id)
    result = decide_commit(token, thread, commit_id, approve=decision == "approve")
    if result.get("error"):
        status = int(result.get("status_code") or 400)
        raise HTTPException(status_code=status if 400 <= status < 600 else 400, detail=result)
    return {"ok": True, "commit": result}


@app.get("/chat/poll")
def chat_poll(
    agent_id: str = Query(..., min_length=1, max_length=64),
    auth_wallet: str = Depends(require_wallet_session),
    after_user: str = Query("", max_length=4000),
    cursor: str = Query("", max_length=2000),
) -> dict[str, Any]:
    """Non-blocking check for the finished assistant reply after ``after_user``.

    Pass the ``poll_cursor`` from the chat POST when available so we only fetch
    new Aomi events (keeps the worker free for the next message POST).
    """
    from aomi_client_api import resolve_agent_bearer
    from aomi_config import DEVELOPER_WALLET
    from aomi_store import get_binding, get_binding_thread_id
    from aomi_transfer import poll_aomi_session_reply
    from aomi_wallets import normalize_agent_id

    normalized = normalize_agent_id(agent_id)
    thread = get_binding_thread_id(auth_wallet, normalized)
    if not thread:
        return {
            "pending": True,
            "reply": "",
            "status": "pending",
            "status_hint": "Starting Aomi session…",
        }
    if not (after_user or "").strip():
        return {
            "pending": True,
            "reply": "",
            "status": "pending",
            "status_hint": "Working… finding answer on Aomi",
            "error": "after_user is required",
        }
    if not DEVELOPER_WALLET:
        raise HTTPException(status_code=500, detail="DEVELOPER_WALLET is not set")
    token = resolve_agent_bearer(DEVELOPER_WALLET)
    if not token:
        raise HTTPException(status_code=401, detail="Developer Aomi OAuth missing")
    wallet_ref = None
    try:
        binding = get_binding(auth_wallet, normalized) or {}
        wallet_ref = binding.get("aomi_wallet_ref") or binding.get("aomi_wallet_id")
    except Exception:
        wallet_ref = None
    polled = poll_aomi_session_reply(
        token,
        thread,
        wait_ms=0,
        after_user=after_user.strip(),
        cursor=(cursor or "").strip() or None,
        preferred_wallet_ref=str(wallet_ref) if wallet_ref else None,
    )
    reply = str(polled.get("reply") or "")
    pending = bool(polled.get("pending")) or not reply
    poll_cursor = polled.get("poll_cursor") or polled.get("cursor")
    return {
        "pending": pending,
        "reply": reply,
        "status": polled.get("status") or ("pending" if pending else "answered"),
        "aomi_session_id": polled.get("aomi_session_id") or thread,
        "poll_cursor": poll_cursor,
        "status_hint": "Working… finding answer on Aomi" if pending else None,
    }


def _market_chat(slug: str, body: ChatRequest, auth_wallet: str) -> ChatResponse:
    from aomi_agent_chat import run_aomi_marketplace_chat

    if slug not in AGENTS:
        raise HTTPException(status_code=404, detail="Unknown agent.")
    agent_id = "hedge_fund" if slug == "hedge-fund" else slug.replace("-", "_")
    session_id, prior_aomi_sid = resolve_sticky_chat_session(
        auth_wallet, agent_id, body.session_id
    )
    user_message = body.message.strip()
    try:
        result = run_aomi_marketplace_chat(
            user_wallet=auth_wallet,
            message=user_message,
            agent_id=agent_id,
            aomi_session_id=prior_aomi_sid,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _chat_response(session_id=session_id, result=result)


@app.get("/hedge-fund/health")
def hedge_fund_health() -> dict[str, Any]:
    return {"status": "ok", "agent": "hedge-fund", "model": MODEL, "cluster": SOLANA_CLUSTER, "execution": "aomi"}


@app.get("/hedge-fund/wallet")
def hedge_fund_wallet(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    return wallet_status("hedge-fund", auth_wallet)


@app.post("/hedge-fund/chat", response_model=ChatResponse)
def hedge_fund_chat(
    body: ChatRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> ChatResponse:
    return _market_chat("hedge-fund", body, auth_wallet)


@app.get("/sniper/health")
def sniper_health() -> dict[str, Any]:
    return {"status": "ok", "agent": "sniper", "model": MODEL, "cluster": SOLANA_CLUSTER, "execution": "aomi"}


@app.get("/sniper/wallet")
def sniper_wallet(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    return wallet_status("sniper", auth_wallet)


@app.post("/sniper/chat", response_model=ChatResponse)
def sniper_chat(
    body: ChatRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> ChatResponse:
    return _market_chat("sniper", body, auth_wallet)


class FibBody(BaseModel):
    asset: Optional[str] = Field(default="BTC", max_length=32)
    lookback_days: int = Field(default=120, ge=20, le=500)
    notional_usd: float = Field(default=1000.0, gt=0, le=1_000_000)


@app.get("/fib-ohlc/health")
def fib_ohlc_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "agent": "fib-ohlc",
        "mode": "aomi-live",
        "default_asset": "BTC",
        "risk_reward": "1:3",
        "fib_entry": 0.618,
        "live_wallets": None,
        "execution": "aomi",
    }


@app.get("/fib-ohlc/mode")
def fib_ohlc_mode(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    from fib_ohlc_strategy import live_enabled_for

    live = live_enabled_for(auth_wallet)
    return {
        "wallet": auth_wallet,
        "live": live,
        "mode": "live" if live else "paper",
        "execution": "aomi" if live else "paper",
        "note": (
            "Live Fib trades route through Aomi agent chat + your bound spend wallet."
            if live
            else "Paper simulation only for this wallet."
        ),
    }


@app.get("/fib-ohlc/inspect")
def fib_ohlc_inspect(
    asset: str = Query(default="BTC"),
    lookback_days: int = Query(default=120, ge=20, le=500),
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    from fib_ohlc_strategy import inspect_asset

    _ = auth_wallet
    result = inspect_asset(asset, lookback_days=lookback_days)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/fib-ohlc/paper")
def fib_ohlc_paper(
    body: FibBody,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    from fib_ohlc_strategy import run_paper

    result = run_paper(
        wallet=auth_wallet,
        asset=body.asset,
        notional_usd=body.notional_usd,
        lookback_days=body.lookback_days,
    )
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/fib-ohlc/live")
def fib_ohlc_live(
    body: FibBody,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    from fib_ohlc_strategy import live_enabled_for, run_live

    if not live_enabled_for(auth_wallet):
        raise HTTPException(
            status_code=403,
            detail="Live Fib trading is not enabled for this wallet. Use paper mode.",
        )
    result = run_live(
        wallet=auth_wallet,
        asset=body.asset,
        notional_usd=body.notional_usd,
        lookback_days=body.lookback_days,
    )
    if result.get("error") and not result.get("reply"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/fib-ohlc/backtest")
def fib_ohlc_backtest(
    body: FibBody,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    from fib_ohlc_strategy import backtest

    _ = auth_wallet
    result = backtest(
        asset=body.asset,
        lookback_days=body.lookback_days,
        notional_usd=body.notional_usd,
    )
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/fib-ohlc/book")
def fib_ohlc_book(auth_wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
    from fib_ohlc_strategy import paper_book

    return paper_book(auth_wallet)


@app.post("/fib-ohlc/chat", response_model=ChatResponse)
def fib_ohlc_chat(
    body: ChatRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> ChatResponse:
    from fib_ohlc_strategy import run_chat

    session_id, prior_aomi_sid = resolve_sticky_chat_session(
        auth_wallet, "fib_ohlc", body.session_id
    )
    user_message = body.message.strip()
    try:
        reply, actions, new_aomi_sid = run_chat(
            auth_wallet,
            user_message,
            aomi_session_id=prior_aomi_sid,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return _chat_response(
        session_id=session_id,
        result={
            "reply": reply,
            "actions": actions,
            "aomi_session_id": new_aomi_sid,
            "pending": not bool(reply),
        },
    )


@app.get("/v1/custom-instructions/{agent_type}")
def get_user_custom_instructions(
    agent_type: str,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    instructions = get_custom_instructions(auth_wallet, agent_type)
    return {"agent_type": agent_type, "instructions": instructions or ""}


@app.post("/v1/custom-instructions")
def save_user_custom_instructions(
    req: CustomInstructionsRequest,
    auth_wallet: str = Depends(require_wallet_session),
) -> dict[str, Any]:
    result = save_custom_instructions(auth_wallet, req.agent_type, req.instructions)
    return {
        "success": True,
        "agent_type": req.agent_type,
        "instructions": result.get("instructions", ""),
    }


if __name__ == "__main__":
    import uvicorn

    print(f"Starting BIT Agents API on http://{API_HOST}:{API_PORT}")
    uvicorn.run(app, host=API_HOST, port=API_PORT)
