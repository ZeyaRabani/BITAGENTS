"use client";

import { useCallback, useEffect, useState } from "react";
import {
  decideAomiApproval,
  loadAomiApprovals,
  type AomiApproval,
} from "@/lib/aomiApprovals";

const POLL_MS = 3000;

function describe(approval: AomiApproval): string {
  const request = approval.review?.request as
    | { title?: string; description?: string; summary?: string }
    | undefined;
  const text = request?.title || request?.summary || request?.description;
  if (text) return text;
  return JSON.stringify(approval.review ?? {}, null, 2);
}

export function PendingApprovals({ agentId, token }: { agentId: string; token: string | null }) {
  const [approvals, setApprovals] = useState<AomiApproval[]>([]);
  const [working, setWorking] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!token) return;
    try {
      setApprovals(await loadAomiApprovals(agentId, token));
    } catch {
      /* transient; next poll retries */
    }
  }, [agentId, token]);

  useEffect(() => {
    if (!token) return;
    void refresh();
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [token, refresh]);

  async function decide(commitId: string, decision: "approve" | "reject") {
    if (!token) return;
    setWorking(commitId);
    setError(null);
    try {
      await decideAomiApproval(agentId, token, commitId, decision);
      setApprovals((current) => current.filter((a) => a.commit_id !== commitId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Request failed");
    } finally {
      setWorking(null);
      void refresh();
    }
  }

  if (approvals.length === 0 && !error) return null;

  return (
    <div className="mt-4 space-y-3">
      {approvals.map((approval) => (
        <div
          key={approval.commit_id}
          className="rounded-lg border border-warn/40 bg-warn/5 p-4 text-sm"
        >
          <div className="mb-2 font-mono text-[10px] uppercase tracking-[0.18em] text-warn">
            Approval needed
          </div>
          <pre className="max-h-48 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-muted-foreground">
            {describe(approval)}
          </pre>
          <div className="mt-3 flex gap-2">
            <button
              type="button"
              disabled={working === approval.commit_id}
              onClick={() => void decide(approval.commit_id, "approve")}
              className="rounded border border-signal/50 px-3 py-1.5 font-mono text-xs text-signal disabled:opacity-50"
            >
              Approve
            </button>
            <button
              type="button"
              disabled={working === approval.commit_id}
              onClick={() => void decide(approval.commit_id, "reject")}
              className="rounded border border-grid px-3 py-1.5 font-mono text-xs text-muted-foreground disabled:opacity-50"
            >
              Reject
            </button>
          </div>
        </div>
      ))}
      {error && <p className="font-mono text-[11px] leading-relaxed text-warn">{error}</p>}
    </div>
  );
}
