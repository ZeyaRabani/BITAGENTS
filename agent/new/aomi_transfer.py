"""Aomi agent chat turns for marketplace spend wallets."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from aomi_client_api import aomi_request, resolve_agent_bearer, resolve_pipeline_bearer
from aomi_config import AOMI_PORTAL_URL, DEVELOPER_WALLET, cluster_label
from aomi_store import PROVISIONING_MESSAGE, STATUS_PROVISIONING, STATUS_READY
from aomi_wallets import ensure_binding, sync_provision

# In-process poll state so we can advance with Aomi cursors instead of
# replaying the whole session on every /chat/poll (that blocked the worker
# and delayed the next user message from ever POSTing to Aomi).
_TURN_POLL_LOCK = threading.Lock()
_TURN_POLL: dict[str, dict[str, Any]] = {}


def explorer_tx(signature: str) -> str:
    cluster = cluster_label().replace("solana:", "")
    if cluster == "mainnet":
        return f"https://explorer.solana.com/tx/{signature}"
    return f"https://explorer.solana.com/tx/{signature}?cluster={cluster}"


def json_safe(value: Any) -> Any:
    """Make DB rows / nested results JSON-serializable for chat actions + Postgres."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    return str(value)


def binding_summary(binding: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not isinstance(binding, dict):
        return None
    keys = (
        "owner_wallet",
        "agent_id",
        "status",
        "aomi_wallet_address",
        "aomi_wallet_id",
        "aomi_wallet_ref",
        "aomi_wallet_name",
    )
    return {k: json_safe(binding.get(k)) for k in keys if binding.get(k) is not None}


def _page_session(page: dict[str, Any]) -> Optional[str]:
    for key in ("session_id", "sessionId"):
        val = page.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _page_cursor(page: dict[str, Any]) -> Optional[str]:
    for key in ("cursor", "next_cursor", "nextCursor"):
        val = page.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _event_text(event: dict[str, Any]) -> str:
    raw = event.get("content") or event.get("text") or event.get("message")
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = []
        for chunk in raw:
            if isinstance(chunk, str):
                parts.append(chunk)
            elif isinstance(chunk, dict) and chunk.get("text"):
                parts.append(str(chunk["text"]))
        return "\n".join(parts).strip()
    if isinstance(raw, dict) and raw.get("text"):
        return str(raw["text"]).strip()
    return ""


_CHIP_KEYS = (
    "kind",
    "label",
    "icon",
    "symbol",
    "chain",
    "address",
    "badge",
    "name",
    "amount",
    "vouched",
)


def _display_references(event: dict[str, Any]) -> dict[str, Any]:
    display = event.get("display")
    if not isinstance(display, dict):
        return {}
    refs = display.get("references")
    return refs if isinstance(refs, dict) else {}


def _slim_reference(fact: Any) -> Optional[dict[str, Any]]:
    if not isinstance(fact, dict):
        return None
    out: dict[str, Any] = {}
    entity = fact.get("entity")
    if isinstance(entity, str) and entity:
        out["entity"] = entity
    chip = fact.get("chip")
    if isinstance(chip, dict):
        slim = {k: chip[k] for k in _CHIP_KEYS if k in chip and chip[k] is not None}
        if slim:
            out["chip"] = slim
    return out or None


def _merge_references(bucket: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Keep Aomi's rule: a handle that appears twice in one answer is ambiguous."""
    for key, fact in incoming.items():
        if not isinstance(key, str) or not key:
            continue
        slim = _slim_reference(fact)
        if key in bucket:
            bucket[key] = None
        else:
            bucket[key] = slim


def _message_events_to_chat(events: list[Any]) -> list[dict[str, Any]]:
    """User/assistant text, plus the tool display references for each reply.

    Aomi leaves `{{wallet:…}}` and `{{out:…}}` in the message and the portal
    fills them from the tool steps of that same answer.
    """
    out: list[dict[str, Any]] = []
    pending: dict[str, Any] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = str(event.get("type") or "")
        if etype in ("tool_complete", "tool_update", "tool_output"):
            _merge_references(pending, _display_references(event))
            continue
        if etype != "message":
            continue
        _merge_references(pending, _display_references(event))
        sender = str(event.get("sender") or event.get("role") or "").lower()
        content = _event_text(event)
        if not content:
            continue
        key = str(event.get("message_key") or "")
        if sender in ("user", "human"):
            pending = {}
            # A streamed user line can be rewritten in place under the same key.
            if key and out and out[-1].get("role") == "user" and out[-1].get("_key") == key:
                out[-1]["content"] = content
            else:
                out.append({"role": "user", "content": content, "_key": key})
        elif sender in ("agent", "assistant"):
            msg: dict[str, Any] = {"role": "assistant", "content": content, "_key": key}
            refs = {k: v for k, v in pending.items() if v}
            if refs:
                msg["references"] = refs
            prev = out[-1] if out and out[-1].get("role") == "assistant" else None
            # Streaming updates repeat the same message_key, and some snapshots
            # are the previous text plus a suffix. Replace instead of appending,
            # otherwise the turn becomes every earlier reply glued together.
            if prev and (
                (key and prev.get("_key") == key)
                or (
                    content.startswith(str(prev.get("content") or ""))
                    and len(content) > len(str(prev.get("content") or ""))
                )
            ):
                if prev.get("references") and not msg.get("references"):
                    msg["references"] = prev["references"]
                out[-1] = msg
            else:
                out.append(msg)
    for msg in out:
        msg.pop("_key", None)
    return out


_TERMINAL_TURN_STATES = frozenset(
    {"complete", "completed", "failed", "interrupted", "done", "success", "cancelled", "canceled"}
)
_ACTIVE_TURN_STATES = frozenset(
    {
        "running",
        "working",
        "pending",
        "thinking",
        "started",
        "in_progress",
        "in-progress",
        "tool",
        "tools",
        "streaming",
    }
)
_TRANSCRIPT_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def fetch_aomi_chat_messages(token: str, session_id: str) -> dict[str, Any]:
    """Replay Aomi session event pages into user/assistant messages (no DB)."""
    transcript = fetch_aomi_chat_transcript(token, session_id)
    return {
        "messages": transcript.get("messages") or [],
        "aomi_session_id": transcript.get("aomi_session_id"),
        "error": transcript.get("error"),
        "detail": transcript.get("detail"),
    }


def fetch_aomi_chat_transcript(
    token: str, session_id: str, *, use_cache: bool = False, cache_ttl: float = 1.5
) -> dict[str, Any]:
    """Replay Aomi session pages into messages + raw events (for turn state)."""
    sid = (session_id or "").strip()
    if not sid:
        return {"messages": [], "events": [], "aomi_session_id": None}
    if use_cache:
        with _TRANSCRIPT_CACHE_LOCK:
            hit = _TRANSCRIPT_CACHE.get(sid)
            if hit and (time.time() - hit[0]) < cache_ttl:
                return hit[1]
    messages: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    commits_by_id: dict[str, dict[str, Any]] = {}
    cursor: Optional[str] = None
    for _ in range(40):
        path = f"/v1/agent/chat/{sid}?wait=0"
        if cursor:
            path = f"{path}&cursor={cursor}"
        page = aomi_request("GET", path, token=token)
        if page.get("error"):
            # Expired cursor - restart from the head once.
            if int(page.get("status_code") or 0) in (400, 410) and cursor:
                cursor = None
                continue
            return {
                "messages": _message_events_to_chat(events),
                "events": events,
                "aomi_session_id": sid,
                "error": page.get("error"),
                "detail": page.get("detail"),
            }
        sid = _page_session(page) or sid
        page_events = [e for e in (page.get("events") or []) if isinstance(e, dict)]
        events.extend(page_events)
        for commit in page.get("commits") or []:
            if isinstance(commit, dict) and commit.get("commit_id"):
                commits_by_id[str(commit["commit_id"])] = commit
        cursor = _page_cursor(page) or cursor
        if not page.get("has_more"):
            break
        if not page_events and not page.get("has_more"):
            break
    messages = _message_events_to_chat(events)
    result = {
        "messages": messages,
        "events": events,
        "commits": list(commits_by_id.values()),
        "aomi_session_id": sid,
    }
    with _TRANSCRIPT_CACHE_LOCK:
        _TRANSCRIPT_CACHE[sid] = (time.time(), result)
        if len(_TRANSCRIPT_CACHE) > 64:
            oldest = sorted(_TRANSCRIPT_CACHE.items(), key=lambda kv: kv[1][0])[:16]
            for key, _ in oldest:
                _TRANSCRIPT_CACHE.pop(key, None)
    return result


def _find_user_message_index(messages: list[dict[str, str]], after_user: str) -> int:
    needle = (after_user or "").strip()
    if not needle or not messages:
        return -1
    last_user_idx = -1
    for i, msg in enumerate(messages):
        if msg.get("role") == "user" and str(msg.get("content") or "").strip() == needle:
            last_user_idx = i
    if last_user_idx >= 0:
        return last_user_idx
    for i, msg in enumerate(messages):
        if msg.get("role") != "user":
            continue
        content = str(msg.get("content") or "").strip()
        if needle in content or (len(content) >= 12 and content in needle):
            last_user_idx = i
    return last_user_idx


def reply_after_user_message(
    messages: list[dict[str, str]],
    after_user: str,
    *,
    events: Optional[list[dict[str, Any]]] = None,
    require_turn_complete: bool = True,
) -> Optional[str]:
    """Return the finished assistant reply for the latest matching user turn.

    Aomi often emits an early "I'll check…" message, then tools, then the real
    answer. We wait until the turn is no longer active, then return all assistant
    texts for that turn (same content history reload would show).
    """
    last_user_idx = _find_user_message_index(messages, after_user)
    if last_user_idx < 0:
        return None

    assistant_texts: list[str] = []
    for msg in messages[last_user_idx + 1 :]:
        role = msg.get("role")
        content = str(msg.get("content") or "").strip()
        if role == "user":
            break
        if role == "assistant" and content:
            assistant_texts.append(content)
    if not assistant_texts:
        return None

    if require_turn_complete:
        needle = (after_user or "").strip()
        # Cursor polls often miss turn_state_changed; history reload still shows
        # the final messages. Once the turn is not actively running, accept the
        # assistant texts the same way reload does.
        if _turn_active_after_user(events or [], needle):
            return None
        if (
            len(assistant_texts) == 1
            and _looks_like_interim_thinking(assistant_texts[0])
            and not _turn_complete_after_user(events or [], needle)
        ):
            # Only the early "I'll check…" line and no terminal state yet.
            return None

    if len(assistant_texts) == 1:
        return assistant_texts[0]
    return "\n\n".join(assistant_texts)


def _looks_like_interim_thinking(text: str) -> bool:
    lowered = (text or "").strip().lower()
    if len(lowered) > 220:
        return False
    starters = (
        "i'll check",
        "i will check",
        "let me check",
        "looking up",
        "searching",
        "working on",
        "one moment",
        "hang on",
    )
    return any(lowered.startswith(s) or s in lowered[:80] for s in starters)


def _match_user_event(content: str, needle: str) -> bool:
    content = (content or "").strip()
    needle = (needle or "").strip()
    if not content or not needle:
        return False
    return content == needle or needle in content or (
        len(content) >= 12 and content in needle
    )


def _turn_complete_after_user(events: list[dict[str, Any]], after_user: str) -> bool:
    """True once Aomi marks the turn after ``after_user`` terminal."""
    needle = (after_user or "").strip()
    if not needle:
        return False
    seen_user = False
    terminal = False
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = str(event.get("type") or "")
        sender = str(event.get("sender") or event.get("role") or "").lower()
        if etype == "message" and sender in ("user", "human"):
            content = _event_text(event)
            if _match_user_event(content, needle):
                seen_user = True
                terminal = False
            elif seen_user and content:
                return True
            continue
        if not seen_user:
            continue
        if etype == "turn_state_changed":
            state = str(event.get("state") or "").lower()
            if state in _TERMINAL_TURN_STATES:
                terminal = True
            elif state in _ACTIVE_TURN_STATES:
                terminal = False
    return terminal


def _turn_active_after_user(events: list[dict[str, Any]], after_user: str) -> bool:
    """True when the latest turn_state after ``after_user`` is still running."""
    needle = (after_user or "").strip()
    if not needle:
        return False
    seen_user = False
    last_state: Optional[str] = None
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = str(event.get("type") or "")
        sender = str(event.get("sender") or event.get("role") or "").lower()
        if etype == "message" and sender in ("user", "human"):
            content = _event_text(event)
            if _match_user_event(content, needle):
                seen_user = True
                last_state = None
            continue
        if not seen_user:
            continue
        if etype == "turn_state_changed":
            last_state = str(event.get("state") or "").lower()
    if last_state is None:
        return False
    if last_state in _TERMINAL_TURN_STATES:
        return False
    return last_state in _ACTIVE_TURN_STATES


def _turn_poll_key(session_id: str, after_user: str) -> str:
    return f"{(session_id or '').strip()}::{(after_user or '').strip()}"


def remember_turn_poll(
    *,
    session_id: Optional[str],
    after_user: str,
    cursor: Optional[str],
    assistant_texts: Optional[list[str]] = None,
    turn_complete: bool = False,
    preferred_wallet_ref: Optional[str] = None,
) -> None:
    sid = (session_id or "").strip()
    needle = (after_user or "").strip()
    if not sid or not needle:
        return
    key = _turn_poll_key(sid, needle)
    with _TURN_POLL_LOCK:
        prev = _TURN_POLL.get(key) or {}
        texts = list(prev.get("assistant_texts") or [])
        for text in assistant_texts or []:
            if text and text not in texts:
                texts.append(text)
        _TURN_POLL[key] = {
            "cursor": cursor or prev.get("cursor"),
            "assistant_texts": texts,
            "turn_complete": bool(turn_complete or prev.get("turn_complete")),
            "preferred_wallet_ref": preferred_wallet_ref
            or prev.get("preferred_wallet_ref"),
            "updated_at": time.time(),
        }
        # Drop stale turns so memory does not grow without bound.
        cutoff = time.time() - 3600
        dead = [k for k, v in _TURN_POLL.items() if float(v.get("updated_at") or 0) < cutoff]
        for k in dead:
            _TURN_POLL.pop(k, None)


def _approval_view(view: dict[str, Any]) -> dict[str, Any]:
    review = view.get("review") if isinstance(view.get("review"), dict) else {}
    approval = view.get("approval") if isinstance(view.get("approval"), dict) else {}
    return {
        "commit_id": view.get("commit_id"),
        "version": view.get("version"),
        "review_digest": review.get("digest") or "",
        "state": view.get("state"),
        "chain_family": view.get("chain_family"),
        "chain_ref": view.get("chain_ref"),
        "can_approve": bool(view.get("can_approve")),
        "expires_at": approval.get("expires_at"),
        "review": {"request": review.get("request"), "legs": review.get("legs") or []},
        "sign_url": view.get("sign_url"),
    }


def list_pending_approvals(token: str, session_id: str) -> dict[str, Any]:
    """Commits in this Aomi thread that are waiting for approval."""
    transcript = fetch_aomi_chat_transcript(token, session_id)
    if transcript.get("error"):
        return {"error": transcript.get("error"), "approvals": []}
    approvals: list[dict[str, Any]] = []
    for commit in transcript.get("commits") or []:
        if str(commit.get("state") or "") != "awaiting_approval":
            continue
        # The page copy can be stale; the commit ref view is authoritative.
        view = aomi_request("GET", f"/v1/commits/{commit['commit_id']}", token=token)
        if view.get("error") or str(view.get("state") or "") != "awaiting_approval":
            continue
        approvals.append(_approval_view(view))
    return {"approvals": approvals, "aomi_session_id": session_id}


def decide_commit(
    token: str, session_id: str, commit_id: str, *, approve: bool
) -> dict[str, Any]:
    """Approve or reject a commit, only if it belongs to the caller's own thread."""
    view = aomi_request("GET", f"/v1/commits/{commit_id}", token=token)
    if view.get("error"):
        return {"error": view.get("error"), "detail": view.get("detail")}
    if str(view.get("thread_id") or "") != str(session_id):
        return {"error": "commit_not_in_session", "status_code": 403}
    if str(view.get("state") or "") != "awaiting_approval":
        return {"error": f"commit is {view.get('state')}, not awaiting approval", "status_code": 409}
    version = view.get("version")
    if approve:
        review = view.get("review") if isinstance(view.get("review"), dict) else {}
        body = {"version": version, "review_digest": review.get("digest") or ""}
        res = aomi_request("POST", f"/v1/commits/{commit_id}/approve", token=token, body=body)
        if res.get("error") and (
            int(res.get("status_code") or 0) == 403 or "commit_approval_forbidden" in str(res)
        ):
            res["hint"] = (
                "Aomi only lets the app approve when the wallet's ask mode is "
                "'Ask in your app' (or Instant). Set it once in aomi.chat Settings → "
                f"Connections, or approve at {view.get('sign_url') or AOMI_PORTAL_URL}."
            )
        return res
    return aomi_request("POST", f"/v1/commits/{commit_id}/reject", token=token, body={"version": version})


def poll_aomi_session_reply(
    token: str,
    session_id: str,
    *,
    wait_ms: int = 0,
    after_user: str = "",
    cursor: Optional[str] = None,
    preferred_wallet_ref: Optional[str] = None,
) -> dict[str, Any]:
    """Non-blocking poll for the finished reply after ``after_user``.

    Cursor advances handle wallet forms quickly; the reply itself always comes
    from the session transcript (same source as page reload / history).
    """
    sid = (session_id or "").strip()
    needle = (after_user or "").strip()
    if not sid:
        return {"status": "error", "error": "Missing Aomi session id.", "pending": True}
    if not needle:
        return {"status": "pending", "reply": "", "pending": True, "aomi_session_id": sid}

    key = _turn_poll_key(sid, needle)
    with _TURN_POLL_LOCK:
        state = dict(_TURN_POLL.get(key) or {})
    poll_cursor = (cursor or state.get("cursor") or "").strip() or None
    texts: list[str] = list(state.get("assistant_texts") or [])
    turn_complete = bool(state.get("turn_complete"))
    wallet_ref = preferred_wallet_ref or state.get("preferred_wallet_ref")
    wait = max(0, min(int(wait_ms), 2000))

    # Advance the live cursor once (forms + incremental hints). Failures here
    # must not block the transcript check below.
    path = f"/v1/agent/chat/{sid}?wait={wait}"
    if poll_cursor:
        path = f"{path}&cursor={poll_cursor}"
    page = aomi_request("GET", path, token=token)
    if page.get("error") and poll_cursor and int(page.get("status_code") or 0) in (400, 410):
        poll_cursor = None
        page = aomi_request("GET", f"/v1/agent/chat/{sid}?wait=0", token=token)

    if not page.get("error"):
        sid = _page_session(page) or sid
        poll_cursor = _page_cursor(page) or poll_cursor
        events = [e for e in (page.get("events") or []) if isinstance(e, dict)]
        pending_form: Optional[tuple[str, dict[str, Any]]] = None

        for event in events:
            etype = str(event.get("type") or "")
            if etype == "turn_state_changed":
                st = str(event.get("state") or "").lower()
                if st in _TERMINAL_TURN_STATES:
                    turn_complete = True
                elif st in _ACTIVE_TURN_STATES:
                    turn_complete = False
            sender = str(event.get("sender") or event.get("role") or "").lower()
            if etype == "message" and sender in ("agent", "assistant"):
                content = _event_text(event)
                if content and content not in texts:
                    texts.append(content)
            if etype == "action" and str(event.get("state") or "") == "pending":
                req = event.get("request") if isinstance(event.get("request"), dict) else {}
                if isinstance(req, dict) and req.get("kind") == "form":
                    call_id = str(req.get("call_id") or event.get("id") or "")
                    if call_id:
                        pending_form = (call_id, req)

        if pending_form:
            _call_id, req = pending_form
            answer = _select_pending_form_answer(
                req, wallet_ref if isinstance(wallet_ref, str) else None
            )
            if answer:
                reply_text = " ".join(answer.values()).strip()
                if reply_text:
                    posted = aomi_request(
                        "POST",
                        "/v1/agent/chat",
                        token=token,
                        body={"message": reply_text, "sessionId": sid},
                        idempotency_key=uuid.uuid4().hex,
                    )
                    if not posted.get("error"):
                        poll_cursor = _page_cursor(posted) or poll_cursor
                        sid = _page_session(posted) or sid
                        # Invalidate transcript cache after we post a form answer.
                        with _TRANSCRIPT_CACHE_LOCK:
                            _TRANSCRIPT_CACHE.pop(sid, None)

        remember_turn_poll(
            session_id=sid,
            after_user=needle,
            cursor=poll_cursor,
            assistant_texts=texts,
            turn_complete=turn_complete,
            preferred_wallet_ref=wallet_ref if isinstance(wallet_ref, str) else None,
        )

    # Source of truth: same transcript history reload uses. Cached ~1.5s so
    # frequent FE polls do not replay dozens of Aomi pages every tick.
    full = fetch_aomi_chat_transcript(token, sid, use_cache=True, cache_ttl=1.5)
    reply = (
        reply_after_user_message(
            list(full.get("messages") or []),
            needle,
            events=list(full.get("events") or []),
        )
        or ""
    )
    if not reply and turn_complete and texts:
        # Incremental path already saw a finished turn.
        joined = "\n\n".join(texts).strip()
        if joined and not (
            len(texts) == 1 and _looks_like_interim_thinking(texts[0])
        ):
            reply = joined

    return {
        "status": "answered" if reply else "pending",
        "reply": reply,
        "aomi_session_id": full.get("aomi_session_id") or sid,
        "cursor": poll_cursor,
        "poll_cursor": poll_cursor,
        "pending": not bool(reply),
        "message_count": len(full.get("messages") or []),
    }


def _select_pending_form_answer(
    request: dict[str, Any], preferred_wallet_ref: Optional[str]
) -> Optional[dict[str, Any]]:
    """Pick an answer for Aomi's `ask_user` wallet-selection prompt (a pending
    `action` event with `request.kind == "form"`), so a chat turn never just
    hangs on it until the long-poll gives up.

    Only answers single-select fields (e.g. "which wallet?"); any other field
    type is left alone so the real question reaches the user instead of a
    guess. Prefers the option matching our own assigned wallet, then whichever
    option is already on instant/active signing, then the first option.
    """
    if not isinstance(request, dict) or request.get("kind") != "form":
        return None
    fields = request.get("fields")
    if not isinstance(fields, list) or not fields:
        return None
    answers: dict[str, str] = {}
    for field in fields:
        if not isinstance(field, dict) or field.get("field_type") != "select":
            return None
        options = field.get("options")
        name = field.get("name")
        if not isinstance(options, list) or not options or not isinstance(name, str):
            return None
        chosen: Optional[dict[str, Any]] = None
        if preferred_wallet_ref:
            chosen = next(
                (
                    o
                    for o in options
                    if isinstance(o, dict) and o.get("id") == f"wallet:{preferred_wallet_ref}"
                ),
                None,
            )
        # Do not fall back to another wallet when this chat has an assigned one.
        if preferred_wallet_ref and not chosen:
            return None
        if not chosen:
            chosen = next(
                (
                    o
                    for o in options
                    if isinstance(o, dict) and "instant" in str(o.get("description") or "").lower()
                ),
                None,
            )
        if not chosen:
            chosen = next(
                (
                    o
                    for o in options
                    if isinstance(o, dict) and "active" in str(o.get("description") or "").lower()
                ),
                None,
            )
        if not chosen:
            chosen = next((o for o in options if isinstance(o, dict)), None)
        if not chosen:
            return None
        answers[name] = str(chosen.get("label") or chosen.get("id") or "")
    return answers or None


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
    # Bound spend wallet is selected via userState.svm / wallet_pick. The
    # scope line tells Aomi not to discuss any other wallet on this account.
    scoped = _scoped_user_message(message, payer, wallet_id)
    body: dict[str, Any] = {"message": scoped, "userState": user_state}
    # `session_id` here must already be Aomi's own conversation id (set by a
    # caller that only ever forwards what Aomi itself returned), never our
    # marketplace chat_sessions UUID.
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
            "detail": json_safe(page.get("detail")),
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
    turn_complete = False
    pending_form: Optional[tuple[str, dict[str, Any]]] = None
    auto_answers: list[dict[str, Any]] = []
    session = _page_session(page)
    cursor = _page_cursor(page)
    events = list(page.get("events") or [])
    commits = list(page.get("commits") or [])
    sign_prefix = f"{AOMI_PORTAL_URL}/sign/"

    def _ingest(evts: list[Any], cms: list[Any]) -> None:
        nonlocal pending_actions, needs_manual_sign, pending_form, turn_complete
        for event in evts:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "turn_state_changed":
                state = str(event.get("state") or "").lower()
                if state in _TERMINAL_TURN_STATES:
                    turn_complete = True
                elif state in _ACTIVE_TURN_STATES:
                    turn_complete = False
            sender = str(event.get("sender") or event.get("role") or "").lower()
            raw_content = event.get("content") or event.get("text") or event.get("message")
            if event.get("type") in ("message", "assistant_message", "agent_message") or sender in (
                "agent",
                "assistant",
            ):
                content = ""
                if isinstance(raw_content, str):
                    content = raw_content
                elif isinstance(raw_content, list):
                    parts: list[str] = []
                    for chunk in raw_content:
                        if isinstance(chunk, str):
                            parts.append(chunk)
                        elif isinstance(chunk, dict) and chunk.get("text"):
                            parts.append(str(chunk["text"]))
                    content = "\n".join(parts)
                elif isinstance(raw_content, dict) and raw_content.get("text"):
                    content = str(raw_content["text"])
                if content.strip():
                    texts.append(content.strip())
                    for part in content.replace(")", " ").replace("(", " ").split():
                        if "/sign/" in part and part.startswith("http"):
                            sign_urls.append(part.rstrip(".,"))
                        elif part.startswith(sign_prefix):
                            sign_urls.append(part.rstrip(".,"))
            if event.get("type") == "error" and event.get("message"):
                texts.append(str(event["message"]))
            if event.get("type") == "action":
                state = str(event.get("state") or "")
                if state == "pending":
                    pending_actions += 1
                req = event.get("request") if isinstance(event.get("request"), dict) else {}
                if state == "pending" and isinstance(req, dict) and req.get("kind") == "form":
                    call_id = str(req.get("call_id") or event.get("id") or "")
                    if call_id:
                        pending_form = (call_id, req)
                for key in ("transactionId", "signature", "tx_signature"):
                    val = req.get(key) if isinstance(req, dict) else None
                    if isinstance(val, str) and len(val) > 40:
                        signatures.append(val)
                result = event.get("result") if isinstance(event.get("result"), dict) else {}
                for leg in result.get("legs") or []:
                    if isinstance(leg, dict) and isinstance(leg.get("transactionId"), str):
                        signatures.append(leg["transactionId"])
        for commit in cms:
            if not isinstance(commit, dict):
                continue
            if str(commit.get("state") or "") == "needs_signature":
                needs_manual_sign = True
                cid = commit.get("commit_id") or commit.get("commitId")
                if isinstance(cid, str) and cid:
                    sign_urls.append(f"{sign_prefix}{cid}")
            mode = str(commit.get("signing_mode") or commit.get("signingMode") or "").lower()
            if mode in ("manual", "auto-approve", "auto_approve"):
                needs_manual_sign = True
            for key in ("signature", "transactionId", "tx_signature"):
                val = commit.get(key)
                if isinstance(val, str) and len(val) > 40:
                    signatures.append(val)

    answered_call_ids: set[str] = set()

    def _try_auto_answer_pending_form() -> bool:
        """If Aomi is waiting on a `which wallet?` style form, answer it the
        same way a human would by typing into "Or write your own answer" -
        instead of leaving the turn to hang until the long-poll gives up.
        Returns True if an answer was posted (caller should keep polling).
        """
        nonlocal session, cursor, pending_form, pending_actions
        if not pending_form or not session:
            return False
        call_id, req = pending_form
        pending_form = None
        if call_id in answered_call_ids:
            return False
        answered_call_ids.add(call_id)
        answer = _select_pending_form_answer(req, wallet_id)
        if not answer:
            return False
        reply_text = " ".join(answer.values()).strip()
        if not reply_text:
            return False
        auto_answers.append({"title": req.get("title"), "answer": answer})
        follow_body = {"message": reply_text, "sessionId": session}
        posted = aomi_request(
            "POST",
            "/v1/agent/chat",
            token=agent_token,
            body=follow_body,
            idempotency_key=uuid.uuid4().hex,
        )
        if posted.get("error"):
            return False
        pending_actions = 0
        cursor = _page_cursor(posted) or cursor
        session = _page_session(posted) or session
        _ingest(list(posted.get("events") or []), list(posted.get("commits") or []))
        return True

    _ingest(events, commits)
    # Return as soon as Aomi accepts the user message. Wallet forms and the
    # final assistant reply are handled by /chat/poll so the Next proxy does
    # not abort with "signal timed out" while we still look busy.
    if pending_form:
        _try_auto_answer_pending_form()

    signatures = list(dict.fromkeys(signatures))
    sign_urls = list(dict.fromkeys(sign_urls))
    unique_texts = list(dict.fromkeys(texts))
    reply = ("\n\n".join(unique_texts) if unique_texts else "").strip()
    remember_turn_poll(
        session_id=session,
        after_user=message,
        cursor=cursor,
        assistant_texts=unique_texts,
        turn_complete=turn_complete,
        preferred_wallet_ref=wallet_id,
    )
    base = {
        "aomi_wallet": payer,
        "aomi_wallet_kind": spend_kind,
        "aomi_session_id": session,
        "intent": intent,
        "reply": reply,
        "user_message": message,
        "poll_cursor": cursor,
        "cursor": cursor,
    }
    if auto_answers:
        base["auto_answers"] = auto_answers
    if signatures:
        sig = signatures[0]
        return {
            **base,
            "status": "sent",
            "sign_mode": "aomi_auto",
            "signature": sig,
            "explorer_url": explorer_tx(sig),
            "pending": False,
        }
    if sign_urls or needs_manual_sign:
        return {
            **base,
            "status": "needs_signature",
            "sign_url": sign_urls[0] if sign_urls else None,
            "sign_urls": sign_urls,
            "error": reply or "Needs signature on the Aomi portal.",
            "pending": False,
        }
    if reply and turn_complete:
        return {
            **base,
            "status": "answered",
            "pending": False,
        }
    return {
        **base,
        "status": "pending",
        "reply": "",
        "pending": True,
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

    # ensure_binding is a DB fast-path when the wallet is already ready.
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


_SCOPE_MARK = "[[bitagents-wallet:"


def _scoped_user_message(message: str, payer: str, wallet_id: Optional[str]) -> str:
    ref = (wallet_id or "").strip()
    return (
        f"{_SCOPE_MARK}{payer}|{ref}]] "
        "Use only this assigned wallet for balances, holdings, and transactions. "
        "Do not list, compare, or reveal any other wallet.\n"
        f"{message}"
    )


def public_user_content(content: str) -> str:
    text = (content or "").strip()
    if not text.startswith(_SCOPE_MARK):
        return text
    nl = text.find("\n")
    return text[nl + 1 :].strip() if nl >= 0 else text


def scope_chat_messages(
    messages: list[dict[str, Any]],
    *,
    allowed_address: str,
    allowed_ref: str = "",
) -> list[dict[str, Any]]:
    """Hide the scope line and drop other assigned wallets from the reply."""
    from aomi_store import all_assigned_addresses

    allowed = (allowed_address or "").strip()
    try:
        foreign = {a for a in all_assigned_addresses() if a and a != allowed}
    except Exception:
        foreign = set()
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = str(msg.get("content") or "")
        if role == "user":
            content = public_user_content(content)
        elif role == "assistant":
            content = _redact_foreign_wallets(content, allowed, allowed_ref, foreign)
        if not content:
            continue
        item = {**msg, "content": content}
        refs = item.get("references")
        if isinstance(refs, dict):
            item["references"] = _scope_references(refs, allowed, allowed_ref)
        out.append(item)
    return out


def _redact_foreign_wallets(
    text: str, allowed: str, allowed_ref: str, foreign: set[str]
) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if "other wallet" in low:
            continue
        if any(addr in line for addr in foreign):
            continue
        if (
            allowed_ref
            and "wallet:w_" in line
            and f"wallet:{allowed_ref}" not in line
            and allowed_ref not in line
        ):
            continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    if allowed and allowed in text and allowed not in cleaned:
        # Keep a one-line pointer if redaction removed the only balance line.
        cleaned = (cleaned + f"\n\nAssigned wallet: {allowed}").strip()
    return cleaned


def _scope_references(
    refs: dict[str, Any], allowed: str, allowed_ref: str
) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for key, fact in refs.items():
        if not isinstance(fact, dict):
            continue
        entity = str(fact.get("entity") or "")
        chip = fact.get("chip") if isinstance(fact.get("chip"), dict) else {}
        address = str(chip.get("address") or "")
        if entity.startswith("wallet:") and allowed_ref and entity != f"wallet:{allowed_ref}":
            continue
        if address and allowed and address != allowed and chip.get("kind") == "wallet":
            continue
        kept[key] = fact
    return kept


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
    result["binding"] = binding_summary(resolved.get("binding"))
    return json_safe(result)
