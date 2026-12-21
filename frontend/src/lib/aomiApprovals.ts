export type AomiApproval = {
  commit_id: string;
  version: number;
  chain_family?: string;
  chain_ref?: string;
  can_approve: boolean;
  expires_at?: number | null;
  review?: { request?: unknown; legs?: unknown[] };
  sign_url?: string;
};

function authHeaders(token: string): HeadersInit {
  return { Authorization: `Bearer ${token}` };
}

function errorText(data: unknown, fallback: string): string {
  const detail = (data as { detail?: unknown })?.detail ?? (data as { error?: unknown })?.error;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    const d = detail as { hint?: unknown; error?: unknown };
    const parts = [d.hint, d.error].filter((x): x is string => typeof x === "string");
    if (parts.length) return parts.join(" ");
  }
  return fallback;
}

export async function loadAomiApprovals(agentId: string, token: string): Promise<AomiApproval[]> {
  const res = await fetch(`/api/agents/chat/approvals?agent_id=${encodeURIComponent(agentId)}`, {
    headers: authHeaders(token),
    cache: "no-store",
  });
  if (!res.ok) return [];
  const data = (await res.json().catch(() => ({}))) as { approvals?: AomiApproval[] };
  return data.approvals ?? [];
}

export async function decideAomiApproval(
  agentId: string,
  token: string,
  commitId: string,
  decision: "approve" | "reject"
): Promise<void> {
  const params = new URLSearchParams({ agent_id: agentId, commit_id: commitId, decision });
  const res = await fetch(`/api/agents/chat/approvals?${params}`, {
    method: "POST",
    headers: authHeaders(token),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(errorText(data, `Could not ${decision} (${res.status})`));
}
