"use client";

import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { Panel } from "@/components/AppShell";
import { PendingApprovals } from "@/components/agents/PendingApprovals";
import { LegalSignInNotice } from "@/components/legal/LegalSignInNotice";
import { useDcaWalletAuth } from "@/hooks/useDcaWalletAuth";
import { useChatHistory } from "@/hooks/useChatHistory";
import { sendAomiAgentChat } from "@/lib/aomiChatClient";
import { AomiReply } from "@/components/agents/AomiReply";
import type { AomiReplyReferences } from "@/lib/aomiReply";
import { useWallet } from "@solana/wallet-adapter-react";
import { fibOhlcApi, type FibBook } from "@/lib/fibOhlcClient";

const HISTORY_PREVIEW_COUNT = 4;

type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  references?: AomiReplyReferences;
};

type ActionRow = {
  id: string;
  tool: string;
  result: string;
};

const PAPER_PROMPTS = [
  "Show Fib setup for BTC",
  "Run paper trade on BTC",
  "Backtest BTC 90 days",
  "Show my paper book",
  "Show Fib setup for ETH",
];

const LIVE_PROMPTS = [
  "Show Fib setup for BTC",
  "Run live trade on BTC",
  "Run paper trade on BTC",
  "Backtest BTC 90 days",
  "Show my paper book",
];

export function FibOhlcConsole() {
  const { publicKey } = useWallet();
  const { token, busy: authBusy, error: authError, isAuthenticated } = useDcaWalletAuth();
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { sessionId, setSessionId, history, loaded: historyLoaded, clearHistory } =
    useChatHistory("fib_ohlc", token);
  const [liveMode, setLiveMode] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      id: "intro",
      role: "assistant",
      content:
        "Connected to the BTC Fibonacci Agent. Ask for a setup, run a trade via Aomi, or backtest. Default asset is BTC. Risk:reward is 1:3.",
    },
  ]);
  const [openedHistoryCount, setOpenedHistoryCount] = useState(0);
  const [historyExpanded, setHistoryExpanded] = useState(false);
  const [actions, setActions] = useState<ActionRow[]>([]);
  const [book, setBook] = useState<FibBook | null>(null);
  const [statusHint, setStatusHint] = useState<string | null>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);
  const historyBootstrapped = useRef(false);

  const prompts = useMemo(() => (liveMode ? LIVE_PROMPTS : PAPER_PROMPTS), [liveMode]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy]);

  useEffect(() => {
    if (!historyLoaded || historyBootstrapped.current) return;
    historyBootstrapped.current = true;
    setOpenedHistoryCount(history.length);
    if (history.length === 0) return;
    setMessages((current) => {
      const introMsg = current.find((m) => m.id === "intro");
      const historyMsgs = history.map((m, i) => ({
        id: `history-${i}`,
        role: m.role,
        content: m.content,
        references: m.references,
      }));
      return introMsg ? [introMsg, ...historyMsgs] : historyMsgs;
    });
  }, [history, historyLoaded]);

  const hiddenHistoryCount = Math.max(0, openedHistoryCount - HISTORY_PREVIEW_COUNT);
  const visibleMessages =
    !historyExpanded && hiddenHistoryCount > 0
      ? messages.filter((m) => {
          if (!m.id.startsWith("history-")) return true;
          const index = Number(m.id.slice("history-".length));
          return index >= hiddenHistoryCount;
        })
      : messages;

  async function handleClearHistory() {
    await clearHistory();
    historyBootstrapped.current = true;
    setOpenedHistoryCount(0);
    setHistoryExpanded(false);
    setMessages((current) => current.filter((m) => m.id === "intro"));
  }

  useEffect(() => {
    if (!token) {
      setBook(null);
      setLiveMode(false);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const [bookData, modeData] = await Promise.all([
          fibOhlcApi.book(token),
          fibOhlcApi.mode(token).catch(() => null),
        ]);
        if (cancelled) return;
        setBook(bookData);
        setLiveMode(Boolean(modeData?.live ?? true));
      } catch {
        if (!cancelled) {
          setBook(null);
          setLiveMode(false);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [token, actions.length]);

  async function runCommand(command: string) {
    const text = command.trim();
    if (!text || !token || !historyLoaded) return;
    setBusy(true);
    setError(null);
    setStatusHint("Working…");
    const agentMsgId = `agent-${Date.now()}`;
    setMessages((current) => [
      ...current,
      { id: `user-${Date.now()}`, role: "user", content: text },
      { id: agentMsgId, role: "assistant", content: "" },
    ]);
    try {
      const data = await sendAomiAgentChat({
        chatUrl: "/api/agents/fib-ohlc/chat",
        agentId: "fib_ohlc",
        token,
        message: text,
        sessionId,
        onStatus: setStatusHint,
        onPartialReply: (reply, references) => {
          setMessages((current) =>
            current.map((m) =>
              m.id === agentMsgId ? { ...m, content: reply, references: references ?? m.references } : m
            )
          );
        },
      });
      if (data.session_id) setSessionId(data.session_id);
      const nextActions = (data.actions ?? []).map((item, index) => ({
        id: `${Date.now()}-${index}`,
        tool: item.tool,
        result: typeof item.result === "string" ? item.result : JSON.stringify(item.result ?? {}),
      }));
      setActions((current) => [...current, ...nextActions]);
      setMessages((current) =>
        current.map((m) =>
          m.id === agentMsgId
            ? {
                ...m,
                content: data.reply || m.content || "No reply.",
                references: data.references ?? m.references,
              }
            : m
        )
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Request failed");
      setMessages((current) =>
        current.map((m) =>
          m.id === agentMsgId && !m.content
            ? { ...m, content: "No reply yet. Reload if Aomi already answered." }
            : m
        )
      );
    } finally {
      setBusy(false);
      setStatusHint(null);
      setInput("");
    }
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    void runCommand(input);
  }

  return (
    <div className="space-y-6">
      {error && (
        <div className="border border-warn/40 bg-warn/10 px-4 py-3 font-mono text-xs text-warn">{error}</div>
      )}
      {authError && (
        <div className="border border-warn/40 bg-warn/10 px-4 py-3 font-mono text-xs text-warn">
          Wallet sign-in: {authError}
        </div>
      )}
      {publicKey && authBusy && (
        <div className="border border-grid bg-surface/40 px-4 py-3 font-mono text-xs text-muted-foreground">
          Approve the wallet sign-in message to authenticate.
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-3">
        <Panel title="Command BTC Fibonacci Agent" className="lg:col-span-2">
          <div
            className={`mb-3 inline-flex border px-2 py-0.5 font-mono text-[10px] uppercase tracking-[0.14em] ${
              liveMode
                ? "border-warn/50 text-warn"
                : "border-signal/50 text-signal"
            }`}
          >
            {liveMode ? "Live via Aomi" : "Paper mode"}
          </div>
          {hiddenHistoryCount > 0 && !historyExpanded && (
            <div className="mb-3 flex items-center justify-between gap-2 border border-grid/60 bg-surface/20 px-3 py-2 font-mono text-[10px] uppercase tracking-[0.12em] text-muted-foreground">
              <span>{hiddenHistoryCount} earlier message{hiddenHistoryCount === 1 ? "" : "s"} hidden</span>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => setHistoryExpanded(true)}
                  className="border border-grid px-2 py-1 hover:border-signal hover:text-foreground"
                >
                  Show earlier
                </button>
                <button
                  type="button"
                  onClick={() => void handleClearHistory()}
                  className="border border-warn/40 px-2 py-1 text-warn hover:border-warn"
                >
                  Clear previous messages
                </button>
              </div>
            </div>
          )}
          <div className="flex max-h-[420px] flex-col gap-4 overflow-y-auto pr-1">
            {visibleMessages.map((msg) => (
              <div
                key={msg.id}
                className={`rounded border px-4 py-3 text-sm leading-relaxed ${
                  msg.role === "user"
                    ? "border-grid bg-surface/60 text-foreground"
                    : "border-signal/30 bg-surface/30 text-muted-foreground"
                }`}
              >
                <div className="mb-1.5 font-mono text-[10px] uppercase tracking-[0.18em] text-signal">
                  {msg.role === "user" ? "You" : "Agent"}
                </div>
                {msg.role === "assistant" ? (
                  <AomiReply text={msg.content} references={msg.references} />
                ) : (
                  <p className="whitespace-pre-wrap">{msg.content}</p>
                )}
              </div>
            ))}
            {busy && (
              <div className="animate-pulse font-mono text-xs text-muted-foreground">
                {statusHint || "Working…"}
              </div>
            )}
            <div ref={chatEndRef} />
          </div>
          <PendingApprovals agentId="fib_ohlc" token={token ?? null} />
          <form onSubmit={onSubmit} className="mt-4 border-t border-grid pt-4">
            <div className="flex flex-col gap-3 sm:flex-row">
              <input
                value={input}
                onChange={(event) => setInput(event.target.value)}
                disabled={busy || !token || !historyLoaded}
                placeholder={
                  token
                    ? liveMode
                      ? "Ask for a Fib setup or live/paper trade"
                      : "Ask for a Fib setup or paper trade"
                    : "Sign in with wallet to chat"
                }
                className="flex-1 border border-grid bg-background px-4 py-3 font-mono text-sm text-foreground outline-none transition placeholder:text-muted-foreground focus:border-signal disabled:opacity-50"
              />
              <button
                type="submit"
                disabled={busy || !input.trim() || !token || !historyLoaded}
                className="bg-signal px-5 py-3 font-mono text-xs font-semibold uppercase tracking-[0.14em] text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
              >
                Send
              </button>
            </div>
          </form>
          <div className="mt-4 flex flex-wrap gap-2">
            {prompts.map((prompt) => (
              <button
                key={prompt}
                type="button"
                disabled={busy || !token || !historyLoaded}
                onClick={() => void runCommand(prompt)}
                className="border border-grid px-2.5 py-1.5 font-mono text-[10px] uppercase tracking-[0.12em] text-muted-foreground transition hover:border-signal hover:text-foreground disabled:opacity-40"
              >
                {prompt}
              </button>
            ))}
          </div>
        </Panel>

        <Panel title="Agent action">
          <div className="max-h-[520px] space-y-3 overflow-y-auto pr-1 font-mono text-xs">
            {actions.length === 0 && (
              <p className="text-muted-foreground">
                Inspect, paper fills, Aomi live turns, and backtest summaries show up here.
              </p>
            )}
            {actions.map((act) => (
              <div key={act.id} className="border border-grid px-3 py-2">
                <div className="uppercase tracking-[0.14em] text-signal">done {act.tool}</div>
                <p className="mt-1 break-words text-muted-foreground">{act.result}</p>
              </div>
            ))}
          </div>
        </Panel>
      </div>

      <Panel title={liveMode ? "Paper book · live via Aomi" : "Paper book"}>
        {!isAuthenticated && (
          <p className="font-mono text-xs text-muted-foreground">
            Sign in with your wallet to run Fib trades and keep a session book.
          </p>
        )}
        {isAuthenticated && !book && (
          <p className="font-mono text-xs text-muted-foreground">Loading paper book…</p>
        )}
        {book && (
          <div className="grid gap-4 font-mono text-xs sm:grid-cols-3">
            <div>
              <div className="text-[9px] uppercase tracking-[0.16em] text-muted-foreground">Cash</div>
              <div className="mt-1 text-foreground">${book.cash_usd}</div>
            </div>
            <div>
              <div className="text-[9px] uppercase tracking-[0.16em] text-muted-foreground">Realized PnL</div>
              <div className="mt-1 text-foreground">${book.realized_pnl_usd}</div>
            </div>
            <div>
              <div className="text-[9px] uppercase tracking-[0.16em] text-muted-foreground">Trades</div>
              <div className="mt-1 text-foreground">{book.trades?.length ?? 0}</div>
            </div>
            <p className="sm:col-span-3 text-muted-foreground">
              {liveMode
                ? "Paper book is simulation history. Live fills go through Aomi (Instant/Bypass may be required)."
                : "Paper mode only. Daily Fib 61.8% entries with 1:3 risk reward. No live orders."}
            </p>
          </div>
        )}
      </Panel>

      <LegalSignInNotice />
    </div>
  );
}
