import type { AomiReplyReferences } from "@/lib/aomiReply";

export type AomiChatMessage = {
  role: "user" | "assistant";
  content: string;
  references?: AomiReplyReferences;
};

export type AomiChatResult = {
  reply: string;
  session_id?: string;
  aomi_session_id?: string | null;
  pending?: boolean;
  status_hint?: string | null;
  poll_cursor?: string | null;
  references?: AomiReplyReferences;
  actions?: { tool: string; args?: Record<string, unknown>; result?: unknown }[];
  detail?: string;
  error?: string;
};

const WORKING_HINTS = [
  "Working…",
  "Finding answer on Aomi…",
  "Still working…",
  "Aomi is thinking…",
  "Almost there…",
];

function isTimeoutError(detail: string): boolean {
  return /abort|timed?\s*out|timeout|TimeoutError/i.test(detail);
}

function normalizeRole(role: string | undefined): "user" | "assistant" | "other" {
  const value = (role || "").toLowerCase();
  if (value === "user" || value === "human") return "user";
  if (value === "assistant" || value === "agent" || value === "bot") return "assistant";
  return "other";
}

function looksLikeInterimThinking(text: string): boolean {
  const lowered = text.trim().toLowerCase();
  if (lowered.length > 220) return false;
  const starters = [
    "i'll check",
    "i will check",
    "let me check",
    "looking up",
    "searching",
    "working on",
    "one moment",
    "hang on",
  ];
  return starters.some((s) => lowered.startsWith(s) || lowered.slice(0, 80).includes(s));
}

function userTurnMatches(content: string, needle: string): boolean {
  const text = content.trim();
  return text === needle || text.endsWith(needle);
}

function assistantMessagesAfterUser(
  messages: AomiChatMessage[],
  afterUser: string
): AomiChatMessage[] {
  const needle = afterUser.trim();
  if (!messages.length || !needle) return [];

  // Only the latest user turn counts. Matching an older identical question
  // (or a substring of one) used to pull every later reply into this bubble.
  let lastUserIdx = -1;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (normalizeRole(messages[i].role) === "user") {
      lastUserIdx = i;
      break;
    }
  }
  if (lastUserIdx < 0 || !userTurnMatches(messages[lastUserIdx].content, needle)) {
    return [];
  }

  const found: AomiChatMessage[] = [];
  for (let i = lastUserIdx + 1; i < messages.length; i += 1) {
    const role = normalizeRole(messages[i].role);
    if (role === "user") break;
    if (role === "assistant" && messages[i].content.trim()) {
      found.push(messages[i]);
    }
  }
  return collapseStreamingTurn(found);
}

/** Drop earlier snapshots when a later message is the same reply grown longer. */
function collapseStreamingTurn(messages: AomiChatMessage[]): AomiChatMessage[] {
  const out: AomiChatMessage[] = [];
  for (const message of messages) {
    const prev = out[out.length - 1];
    const next = message.content.trim();
    const before = prev?.content.trim() || "";
    if (prev && next.startsWith(before) && next.length > before.length) {
      out[out.length - 1] = message;
    } else if (prev && before.startsWith(next)) {
      continue;
    } else {
      out.push(message);
    }
  }
  return out;
}

function assistantTextsAfterUser(
  messages: AomiChatMessage[],
  afterUser: string
): string[] {
  return assistantMessagesAfterUser(messages, afterUser).map((m) => m.content.trim());
}

function mergeReferences(messages: AomiChatMessage[]): AomiReplyReferences | undefined {
  const merged: AomiReplyReferences = {};
  for (const message of messages) {
    if (!message.references) continue;
    for (const [key, fact] of Object.entries(message.references)) {
      merged[key] = key in merged ? null : fact;
    }
  }
  return Object.keys(merged).length ? merged : undefined;
}

/**
 * Extract the finished assistant reply for a user turn from Aomi history
 * (same data page reload shows).
 */
export function replyFromHistoryMessages(
  messages: AomiChatMessage[],
  afterUser: string,
  options?: { allowInterim?: boolean }
): string | null {
  const texts = assistantTextsAfterUser(messages, afterUser);
  if (texts.length === 0) return null;
  if (
    !options?.allowInterim &&
    texts.length === 1 &&
    looksLikeInterimThinking(texts[0])
  ) {
    return null;
  }
  const finals = texts.filter((text) => !looksLikeInterimThinking(text));
  return (finals.length ? finals : texts).join("\n\n");
}

export function workingHint(step: number): string {
  return WORKING_HINTS[Math.abs(step) % WORKING_HINTS.length];
}

async function readJson(res: Response): Promise<AomiChatResult & Record<string, unknown>> {
  const text = await res.text();
  try {
    return (text.trim() ? JSON.parse(text) : {}) as AomiChatResult & Record<string, unknown>;
  } catch {
    return { reply: "", error: text.trim().slice(0, 240) || `HTTP ${res.status}` };
  }
}

/**
 * Wait for Aomi's reply using chat history only - the same source that works
 * on page reload. Do not call /chat/poll here; that path competed for the
 * worker and often never surfaced the finished text.
 */
async function waitForHistoryReply(options: {
  agentId: string;
  token: string;
  message: string;
  sessionId?: string;
  seed?: AomiChatResult;
  onStatus?: (hint: string) => void;
  onPartialReply?: (reply: string, references?: AomiReplyReferences) => void;
}): Promise<AomiChatResult> {
  const { agentId, token, message, sessionId, seed, onStatus, onPartialReply } = options;
  let data: AomiChatResult = { reply: "", ...seed };
  let lastSnapshot = "";
  let lastReferences: AomiReplyReferences | undefined;
  let stableCount = 0;
  const startedAt = Date.now();

  for (let i = 0; i < 180; i += 1) {
    onStatus?.(
      i > 20 ? "Still working… Aomi is running tools" : workingHint(i + 1)
    );

    try {
      const hist = await loadAomiChatHistory(agentId, token);
      const turn = assistantMessagesAfterUser(hist.messages, message);
      const texts = turn.map((m) => m.content.trim());
      const finals = texts.filter((text) => !looksLikeInterimThinking(text));
      const snapshot = (finals.length ? finals : texts).join("\n\n").trim();
      const references = mergeReferences(turn);
      lastReferences = references;

      if (snapshot && snapshot !== lastSnapshot) {
        lastSnapshot = snapshot;
        stableCount = 1;
        // Show whatever Aomi has so far (including early "I'll check…").
        onPartialReply?.(snapshot, references);
        data = {
          ...data,
          session_id: hist.session_id || data.session_id || sessionId,
          aomi_session_id: hist.aomi_session_id || data.aomi_session_id,
        };
      } else if (snapshot && snapshot === lastSnapshot) {
        stableCount += 1;
      }

      const elapsedMs = Date.now() - startedAt;
      const finished =
        snapshot &&
        (
          // Final answer present (more than a brief thinking line).
          (texts.length > 1 && stableCount >= 2) ||
          (texts.length === 1 && !looksLikeInterimThinking(texts[0]) && stableCount >= 2) ||
          // Content stopped changing - accept even a short line.
          (stableCount >= 3) ||
          // Long enough that a single stable reply is the real answer.
          (stableCount >= 2 && elapsedMs >= 8_000)
        );

      if (finished) {
        return {
          ...data,
          reply: snapshot,
          references,
          pending: false,
          session_id: hist.session_id || data.session_id || sessionId,
          aomi_session_id: hist.aomi_session_id || data.aomi_session_id,
        };
      }
    } catch {
      // Keep trying - transient history failures should not drop the turn.
    }

    await new Promise((resolve) => setTimeout(resolve, 1000));
  }

  if (lastSnapshot) {
    return { ...data, reply: lastSnapshot, references: lastReferences, pending: false };
  }
  throw new Error("Aomi is still working on that. Try again in a moment.");
}

/**
 * POST the user message to Aomi, then read history until the assistant reply
 * appears (same mechanism as reload).
 */
export async function sendAomiAgentChat(options: {
  chatUrl: string;
  agentId: string;
  token: string;
  message: string;
  sessionId?: string;
  onStatus?: (hint: string) => void;
  onPartialReply?: (reply: string, references?: AomiReplyReferences) => void;
}): Promise<AomiChatResult> {
  const { chatUrl, agentId, token, message, sessionId, onStatus, onPartialReply } = options;

  onStatus?.("Sending to Aomi…");

  let data: AomiChatResult = { reply: "", pending: true, session_id: sessionId };

  try {
    const res = await fetch(chatUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ message, session_id: sessionId }),
    });
    data = { ...data, ...(await readJson(res)) };
    if (res.ok && data.reply && !data.pending) {
      onPartialReply?.(data.reply);
      return data;
    }
    if (!res.ok && !data.pending && !isTimeoutError(String(data.error || data.detail || ""))) {
      throw new Error(String(data.detail || data.error || `HTTP ${res.status}`));
    }
    onStatus?.(String(data.status_hint || "Message sent. Waiting for Aomi…"));
  } catch (err) {
    const detail = err instanceof Error ? err.message : "request failed";
    if (!isTimeoutError(detail)) {
      throw err instanceof Error ? err : new Error(detail);
    }
    onStatus?.("Message sent. Waiting for Aomi…");
    data = { ...data, pending: true, status_hint: "Message sent. Waiting for Aomi…" };
  }

  return waitForHistoryReply({
    agentId,
    token,
    message,
    sessionId,
    seed: data,
    onStatus,
    onPartialReply,
  });
}

export async function loadAomiChatHistory(
  agentId: string,
  token: string
): Promise<{ session_id?: string | null; aomi_session_id?: string | null; messages: AomiChatMessage[] }> {
  const res = await fetch(`/api/agents/chat/history?agent_id=${encodeURIComponent(agentId)}&_=${Date.now()}`, {
    cache: "no-store",
    headers: { Authorization: `Bearer ${token}` },
  });
  const data = (await res.json().catch(() => ({}))) as {
    session_id?: string | null;
    aomi_session_id?: string | null;
    messages?: AomiChatMessage[];
    error?: string;
  };
  const raw = Array.isArray(data.messages) ? data.messages : [];
  const messages: AomiChatMessage[] = raw
    .map((m) => {
      const role = normalizeRole(String((m as AomiChatMessage).role || ""));
      if (role !== "user" && role !== "assistant") return null;
      const content = String((m as AomiChatMessage).content || "").trim();
      if (!content) return null;
      const references = (m as AomiChatMessage).references;
      return references ? { role, content, references } : { role, content };
    })
    .filter((m): m is AomiChatMessage => Boolean(m));
  return {
    session_id: data.session_id,
    aomi_session_id: data.aomi_session_id,
    messages,
  };
}
