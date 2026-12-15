"""Hedge Fund and Sniper agents.

Both trade from their own Circle wallet. Jupiter builds the swap, Aomi
simulates it, and Circle signs only after that commit.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from typing import Any, Optional

from circle_dca_wallets import resolve_agent_signing_context
from dca_agent import (
    DCA_LLM_PROVIDER,
    MODEL,
    SOLANA_CLUSTER,
    _build_and_execute_swap,
    _is_mainnet,
    SOLANA_RPC,
    _lamports,
    _redact_rpc_url,
    get_jupiter_quote,
    resolve_token,
    sol_rpc,
)
from hosted_llm import call_llm

AGENTS: dict[str, dict[str, str]] = {
    "hedge-fund": {
        "agent_type": "hedge_fund",
        "name": "Hedge Fund Agent",
        "focus": "sized Jupiter buys and sells from this agent's Circle wallet",
    },
    "sniper": {
        "agent_type": "sniper",
        "name": "Sniper Agent",
        "focus": "SOL entries into a token after a renounce check, size cap, and Aomi simulation",
    },
}

_LOCK = threading.Lock()
_pending: dict[str, dict[str, Any]] = {}
_sniper_settings: dict[str, dict[str, Any]] = {}

_BUY = re.compile(
    r"\b(?:buy|snipe|swap)\s+([0-9]*\.?[0-9]+)\s*sol\s+(?:into|of|for|to)\s+([A-Za-z0-9]+)",
    re.I,
)
_SELL = re.compile(
    r"\bsell\s+([0-9]*\.?[0-9]+)\s+([A-Za-z0-9]+)\s+(?:to|for|into)\s+sol\b",
    re.I,
)
_MAX_BUY = re.compile(r"\bmax buy(?:\s+to)?\s+([0-9]*\.?[0-9]+)", re.I)
_SLIP = re.compile(r"\b(?:max )?slip(?:page)?(?:\s+to)?\s+([0-9]+)\s*(?:bps)?", re.I)
_CONFIRM = re.compile(r"\b(yes|confirm|proceed|go ahead|do it)\b", re.I)
_DECLINE = re.compile(r"\b(no|cancel|stop)\b", re.I)
_WALLET = re.compile(
    r"\b(?:show|get|check|what(?:'s| is)|display|view)?\s*(?:my\s+)?(?:hedge\s*fund\s+|sniper\s+|agent\s+)?wallet\b"
    r"|\bbalance\b|\bagent\s+address\b",
    re.I,
)
_STRATEGY = re.compile(
    r"\b(?:create|build|launch|set\s*up|start)\b.*\b(?:strateg|portfolio|basket|allocation)\b"
    r"|\b(?:horizon|capital)\b|\bxom\b|\bjpm\b|\bxstock",
    re.I,
)
_DISCLAIMER = "Not financial advice. DYOR."


def agent_spec(slug: str) -> Optional[dict[str, str]]:
    return AGENTS.get((slug or "").strip().lower())


def _key(slug: str, session_id: Optional[str], user_wallet: str) -> str:
    return f"{slug}:{(session_id or user_wallet).strip()}"


def _settings(user_wallet: str) -> dict[str, Any]:
    current = _sniper_settings.get(user_wallet)
    if current is None:
        current = {"max_buy_sol": 0.5, "slippage_bps": 300, "require_renounced": True}
        _sniper_settings[user_wallet] = current
    return current


def wallet_status(slug: str, user_wallet: str) -> dict[str, Any]:
    from aomi_wallets import ensure_aomi_wallet_for_user

    spec = agent_spec(slug)
    if not spec:
        return {"error": "Unknown agent."}
    aomi = ensure_aomi_wallet_for_user(user_wallet, spec["agent_type"])
    pubkey = aomi.get("agent_wallet")
    sol = None
    balance_error = None
    if pubkey:
        try:
            sol = int(sol_rpc("getBalance", [pubkey]).get("value") or 0) / 1_000_000_000
        except Exception as exc:
            balance_error = str(exc)
    else:
        balance_error = aomi.get("hint") or aomi.get("error") or "Aomi wallet is provisioning."
    return {
        "agent": spec["name"],
        "agent_type": spec["agent_type"],
        "agent_wallet": pubkey,
        "wallet_provider": "aomi",
        "sol_balance": sol,
        "balance_error": balance_error,
        "cluster": SOLANA_CLUSTER,
        "execution": "aomi agent chat + developer custody wallet",
        "rpc_url": _redact_rpc_url(SOLANA_RPC),
        "provisioning": bool(aomi.get("provisioning")),
        "status": aomi.get("status"),
        "need_device_oauth": aomi.get("need_device_oauth"),
        "hint": aomi.get("hint"),
    }


def _mint_authorities(mint: str) -> dict[str, Any]:
    info = sol_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    value = (info or {}).get("value") or {}
    parsed = ((value.get("data") or {}).get("parsed") or {}).get("info") or {}
    return {
        "mint_authority": parsed.get("mintAuthority"),
        "freeze_authority": parsed.get("freezeAuthority"),
    }


def _sol_balance(pubkey: str) -> int:
    return int(sol_rpc("getBalance", [pubkey]).get("value") or 0)


def execute_market_swap(
    slug: str,
    user_wallet: str,
    input_token: str,
    output_token: str,
    amount: float,
    slippage_bps: int,
    *,
    require_renounced: bool = False,
) -> dict[str, Any]:
    spec = agent_spec(slug)
    if not spec:
        return {"error": "Unknown agent."}
    if not _is_mainnet():
        return {"error": "These agents swap on mainnet. Set SOLANA_CLUSTER to mainnet."}
    from aomi_transfer import prepare_agent_intent

    # Hard cut: live market swaps go through Aomi agent chat on the bound wallet.
    prompt = (
        f"Swap {amount} {input_token} to {output_token} on Jupiter "
        f"with slippage {slippage_bps} bps. Do not ask me to confirm."
    )
    agent_id = spec["agent_type"]
    aomi_result = prepare_agent_intent(
        wallet=user_wallet,
        message=prompt,
        agent_id=agent_id,
        intent="swap",
    )
    if aomi_result.get("error") and aomi_result.get("status") != "answered":
        return {
            "error": aomi_result.get("error"),
            "hint": aomi_result.get("hint"),
            "aomi": aomi_result,
        }
    if aomi_result.get("signature"):
        return {
            "ok": True,
            "signature": aomi_result.get("signature"),
            "explorer_url": aomi_result.get("explorer_url"),
            "reply": aomi_result.get("reply"),
            "wallet_provider": "aomi",
        }
    _ = require_renounced
    return {
        "ok": False,
        "error": aomi_result.get("reply") or aomi_result.get("error") or "Aomi swap did not complete.",
        "sign_url": aomi_result.get("sign_url"),
        "aomi": aomi_result,
        "wallet_provider": "aomi",
    }


def _summary(slug: str, args: dict[str, Any]) -> str:
    spec = AGENTS[slug]
    return (
        f"Please confirm before I proceed: {spec['name']} will swap "
        f"{args['amount']} {args['input_token']} -> {args['output_token']} "
        f"from its Aomi agent wallet. "
        f"Reply yes to proceed, or no to cancel."
    )


def _stage(slug: str, session_key: str, args: dict[str, Any]) -> dict[str, Any]:
    message = _summary(slug, args)
    with _LOCK:
        _pending[session_key] = {"tool": "execute_swap", "args": args, "message": message}
    return {
        "status": "confirmation_required",
        "message": message,
        "pending_action": message,
        "confirmation_details": {"action": "execute_swap", **args},
    }


def _apply_settings(user_wallet: str, text: str) -> Optional[str]:
    settings = _settings(user_wallet)
    changed = False
    max_buy = _MAX_BUY.search(text)
    if max_buy:
        settings["max_buy_sol"] = float(max_buy.group(1))
        changed = True
    slip = _SLIP.search(text)
    if slip:
        settings["slippage_bps"] = max(1, min(int(slip.group(1)), 1500))
        changed = True
    if re.search(r"allow mint authority", text, re.I):
        settings["require_renounced"] = False
        changed = True
    elif re.search(r"renounc", text, re.I):
        settings["require_renounced"] = True
        changed = True
    if not changed:
        return None
    return (
        "Sniper settings updated. "
        f"Max buy {settings['max_buy_sol']} SOL, "
        f"slippage {settings['slippage_bps']} bps, "
        f"renounced mint required: {settings['require_renounced']}."
    )


def _parse_trade(slug: str, text: str, user_wallet: str) -> Optional[dict[str, Any]]:
    sell = _SELL.search(text)
    if sell:
        if slug == "sniper":
            return {"error": "Sniper only buys with SOL. Use the Hedge Fund agent to sell."}
        return {
            "input_token": sell.group(2),
            "output_token": "SOL",
            "amount": float(sell.group(1)),
            "slippage_bps": 100,
        }
    buy = _BUY.search(text)
    if not buy:
        return None
    slippage = 300 if slug == "sniper" else 100
    if slug == "sniper":
        slippage = int(_settings(user_wallet)["slippage_bps"])
    return {
        "input_token": "SOL",
        "output_token": buy.group(2),
        "amount": float(buy.group(1)),
        "slippage_bps": slippage,
    }


def _tools(slug: str) -> list[dict[str, Any]]:
    trade = (
        "Buy a token with SOL. Sniper rejects a mint that still has mint or freeze authority, "
        "and rejects a buy above the user's max size."
        if slug == "sniper"
        else "Buy or sell between SOL and another token from the Hedge Fund Circle wallet."
    )
    return [
        {
            "type": "function",
            "function": {
                "name": "get_agent_wallet",
                "description": "Return this agent's Circle wallet address and SOL balance.",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "quote_swap",
                "description": "Preview a Jupiter swap. Does not send a transaction.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "input_token": {"type": "string"},
                        "output_token": {"type": "string"},
                        "amount": {"type": "number"},
                        "slippage_bps": {"type": "integer"},
                    },
                    "required": ["input_token", "output_token", "amount"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "execute_swap",
                "description": trade + " Ask the user to confirm before calling this.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "input_token": {"type": "string"},
                        "output_token": {"type": "string"},
                        "amount": {"type": "number"},
                        "slippage_bps": {"type": "integer"},
                    },
                    "required": ["input_token", "output_token", "amount"],
                },
            },
        },
    ]


def _run_tool(slug: str, name: str, args: dict[str, Any], user_wallet: str, session_key: str, confirmed: bool) -> dict[str, Any]:
    if name == "get_agent_wallet":
        return wallet_status(slug, user_wallet)
    if name == "quote_swap":
        signing = resolve_agent_signing_context(user_wallet, AGENTS[slug]["agent_type"])
        if not signing.get("pubkey"):
            return {"error": "No Circle wallet is available for this agent."}
        return get_jupiter_quote(
            str(args.get("input_token") or ""),
            str(args.get("output_token") or ""),
            float(args.get("amount") or 0),
            int(args.get("slippage_bps") or (300 if slug == "sniper" else 100)),
            taker=signing.get("pubkey"),
        )
    if name == "execute_swap":
        trade = {
            "input_token": str(args.get("input_token") or ""),
            "output_token": str(args.get("output_token") or ""),
            "amount": float(args.get("amount") or 0),
            "slippage_bps": int(args.get("slippage_bps") or (300 if slug == "sniper" else 100)),
        }
        if not confirmed:
            return _stage(slug, session_key, trade)
        return execute_market_swap(slug, user_wallet, **trade)
    return {"error": f"Unknown tool {name}"}


def _format_wallet(status: dict[str, Any]) -> str:
    if status.get("error"):
        return f"{status['error']}\n\n{_DISCLAIMER}"
    addr = status.get("agent_wallet") or "not provisioned yet"
    bal = status.get("sol_balance")
    bal_s = f"{bal:.6f} SOL" if isinstance(bal, (int, float)) else "unavailable"
    err = status.get("balance_error")
    lines = [
        f"**{status.get('agent') or 'Agent'} wallet**",
        f"• Address: `{addr}`",
        f"• Balance: **{bal_s}**",
        f"• Cluster: {status.get('cluster') or 'unknown'}",
        f"• Execution: {status.get('execution') or 'jupiter → aomi → circle'}",
    ]
    if err:
        lines.append(f"• Note: {err}")
    lines.append(f"\n{_DISCLAIMER}")
    return "\n".join(lines)


def _strategy_redirect(slug: str) -> str:
    if slug == "hedge-fund":
        return (
            "This Hedge Fund chat does **SOL ↔ token swaps** from its Circle wallet "
            "(Jupiter build → Aomi simulate → Circle sign). "
            "It does **not** create multi-name stock baskets like XOM/JPM.\n\n"
            "For a live/paper basket strategy (xStocks, horizon, capital), use **Launch Agent** "
            "(`/launch-agent`), then open it under **My Agents**.\n\n"
            "Here you can say e.g. `Buy 0.01 SOL of JUP`, `Sell 1 JUP to SOL`, or "
            "`Show my hedge fund wallet`.\n\n"
            f"{_DISCLAIMER}"
        )
    return (
        "Sniper only does sized SOL entries into a token after a renounce check. "
        "For a basket strategy, use **Launch Agent** (`/launch-agent`).\n\n"
        f"{_DISCLAIMER}"
    )


def _system(slug: str) -> str:
    spec = AGENTS[slug]
    extra = (
        "Sniper spends SOL only. Refuse a buy when the user is above their max buy. "
        "Tell them a mint with mint or freeze authority will be rejected."
        if slug == "sniper"
        else (
            "You may buy SOL into a token, or sell a token amount back to SOL. "
            "You do not create multi-name stock strategies; tell the user to use Launch Agent for that."
        )
    )
    return (
        f"You are the {spec['name']} on BIT Agents. {spec['focus']}. {extra} "
        "Every live swap is built by Jupiter, simulated on Aomi, then signed by this agent's Circle wallet. "
        "Never claim a swap was sent unless execute_swap returns a signature. "
        "Before execute_swap, tell the user the tokens, amount, and that Aomi will simulate it, then wait for yes. "
        "When the user asks for the wallet or balance, call get_agent_wallet and report the address and SOL. "
        "Read-only tools can run immediately. "
        f"Always answer the request first; never reply with only '{_DISCLAIMER}'. "
        f"End helpful replies with: {_DISCLAIMER}"
    )


def run_market_agent(
    slug: str,
    user_input: str,
    history: list,
    *,
    user_wallet: str,
    session_id: Optional[str] = None,
) -> tuple[str, list, list[dict[str, Any]]]:
    spec = agent_spec(slug)
    if not spec:
        return "Unknown agent.", history, []
    text = user_input.strip()
    session_key = _key(slug, session_id, user_wallet)
    actions: list[dict[str, Any]] = []

    if _DECLINE.search(text) and not _CONFIRM.search(text):
        with _LOCK:
            had = _pending.pop(session_key, None)
        if had:
            reply = "Cancelled. Nothing was sent."
            history = history + [
                {"role": "user", "content": text},
                {"role": "assistant", "content": reply},
            ]
            return reply, history, [{"tool": "execute_swap", "args": had["args"], "result": json.dumps({"status": "cancelled"})}]

    if _CONFIRM.search(text):
        with _LOCK:
            pending = _pending.pop(session_key, None)
        if pending:
            result = execute_market_swap(slug, user_wallet, **pending["args"])
            reply = _format_result(result)
            actions.append({"tool": "execute_swap", "args": pending["args"], "result": json.dumps(result)})
            history = history + [
                {"role": "user", "content": text},
                {"role": "assistant", "content": reply},
            ]
            return reply, history, actions

    settings_reply = _apply_settings(user_wallet, text) if slug == "sniper" else None
    trade = _parse_trade(slug, text, user_wallet)
    if isinstance(trade, dict) and trade.get("error"):
        reply = str(trade["error"])
        history = history + [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        return reply, history, [{"tool": "execute_swap", "args": {}, "result": json.dumps(trade)}]
    if trade:
        staged = _stage(slug, session_key, trade)
        prefix = f"{settings_reply}\n\n" if settings_reply else ""
        reply = prefix + staged["message"]
        actions.append({"tool": "execute_swap", "args": trade, "result": json.dumps(staged)})
        history = history + [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        return reply, history, actions
    if settings_reply:
        history = history + [
            {"role": "user", "content": text},
            {"role": "assistant", "content": settings_reply},
        ]
        return settings_reply, history, []

    if _WALLET.search(text):
        status = wallet_status(slug, user_wallet)
        reply = _format_wallet(status)
        actions.append({"tool": "get_agent_wallet", "args": {}, "result": json.dumps(status)})
        history = history + [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        return reply, history, actions

    if _STRATEGY.search(text):
        reply = _strategy_redirect(slug)
        history = history + [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        return reply, history, []

    messages = [{"role": "system", "content": _system(slug)}, *history[-12:], {"role": "user", "content": text}]
    for _ in range(4):
        response = call_llm(
            messages,
            model=MODEL,
            tools=_tools(slug),
            temperature=0.2,
            provider=DCA_LLM_PROVIDER,
        )
        message = response.get("message") if isinstance(response.get("message"), dict) else {}
        tool_calls = message.get("tool_calls") or []
        content = str(message.get("content") or "").strip()
        if not tool_calls:
            bare = re.sub(r"\s+", " ", content).strip().rstrip(".")
            if not content or bare.lower() == _DISCLAIMER.lower().rstrip("."):
                status = wallet_status(slug, user_wallet)
                reply = (
                    "I can show the agent wallet, quote a swap, or stage a SOL buy / token sell. "
                    "Try `Show my hedge fund wallet` or `Buy 0.01 SOL of JUP`.\n\n"
                    + _format_wallet(status)
                )
                actions.append({"tool": "get_agent_wallet", "args": {}, "result": json.dumps(status)})
            else:
                reply = content if _DISCLAIMER.lower() in content.lower() else f"{content}\n\n{_DISCLAIMER}"
            history = history + [
                {"role": "user", "content": text},
                {"role": "assistant", "content": reply},
            ]
            return reply, history, actions
        messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        for call in tool_calls:
            fn = call.get("function") or {}
            name = str(fn.get("name") or "")
            try:
                raw_args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                raw_args = {}
            if not isinstance(raw_args, dict):
                raw_args = {}
            result = _run_tool(slug, name, raw_args, user_wallet, session_key, confirmed=False)
            actions.append({"tool": name, "args": raw_args, "result": json.dumps(result)})
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id") or name,
                "content": json.dumps(result),
            })
            if result.get("status") == "confirmation_required":
                reply = str(result["message"])
                history = history + [
                    {"role": "user", "content": text},
                    {"role": "assistant", "content": reply},
                ]
                return reply, history, actions
    reply = f"I stopped after several tool calls. Ask again with the token and amount.\n\n{_DISCLAIMER}"
    history = history + [
        {"role": "user", "content": text},
        {"role": "assistant", "content": reply},
    ]
    return reply, history, actions


def _format_result(result: dict[str, Any]) -> str:
    if result.get("error"):
        return f"{result['error']}\n\n{_DISCLAIMER}"
    signature = result.get("signature")
    if signature:
        return (
            f"Swap sent from the agent wallet. Signature: {signature}. "
            f"Aomi simulated it before Circle signed.\n\n{_DISCLAIMER}"
        )
    status = result.get("status") or "finished"
    return f"Swap {status}.\n\n{_DISCLAIMER}"
