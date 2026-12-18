"use client";

import { useCallback, useEffect, useState } from "react";
import { loadAomiChatHistory, type AomiChatMessage } from "@/lib/aomiChatClient";

export type StoredChatMessage = AomiChatMessage;

/**
 * Loads the sticky Aomi chat history for (wallet, agent). Messages come from
 * Aomi - we do not store chat bodies in our database.
 */
export function useChatHistory(agentId: string, token: string | null | undefined) {
  const [sessionId, setSessionId] = useState<string | undefined>();
  const [history, setHistory] = useState<StoredChatMessage[]>([]);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    if (!token) {
      setSessionId(undefined);
      setHistory([]);
      setLoaded(false);
      return;
    }
    let cancelled = false;
    void (async () => {
      let resolvedSessionId: string | undefined;
      try {
        const data = await loadAomiChatHistory(agentId, token);
        if (!cancelled) {
          if (data.session_id) resolvedSessionId = data.session_id;
          setHistory(data.messages);
        }
      } catch {
        // Fresh session if Aomi history is unavailable.
      } finally {
        if (!cancelled) {
          setSessionId(resolvedSessionId ?? crypto.randomUUID());
          setLoaded(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [agentId, token]);

  const clearHistory = useCallback(async () => {
    const currentSessionId = sessionId;
    setHistory([]);
    setSessionId(undefined);
    setLoaded(false);
    if (!token || !currentSessionId) {
      setSessionId(crypto.randomUUID());
      setLoaded(true);
      return;
    }
    try {
      const params = new URLSearchParams({
        session_id: currentSessionId,
        agent_id: agentId,
      });
      await fetch(`/api/agents/chat/history?${params}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${token}` },
      });
    } catch {
      // Local clear is enough; next message starts a new Aomi thread.
    } finally {
      setSessionId(crypto.randomUUID());
      setLoaded(true);
    }
  }, [token, sessionId, agentId]);

  const refreshHistory = useCallback(async () => {
    if (!token) return [];
    try {
      const data = await loadAomiChatHistory(agentId, token);
      setHistory(data.messages);
      if (data.session_id) setSessionId(data.session_id);
      return data.messages;
    } catch {
      return history;
    }
  }, [token, agentId, history]);

  return { sessionId, setSessionId, history, loaded, clearHistory, refreshHistory };
}
