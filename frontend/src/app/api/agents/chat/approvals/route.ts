import { NextResponse } from "next/server";
import { getAuthToken, getAgentsBaseUrl, buildHeaders } from "@/server/agentsApiProxy";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

async function forward(request: Request, path: string, method: "GET" | "POST") {
  const authToken = getAuthToken(request);
  if (!authToken) {
    return NextResponse.json({ error: "Wallet sign-in required" }, { status: 401 });
  }
  try {
    const res = await fetch(`${getAgentsBaseUrl()}${path}`, {
      method,
      cache: "no-store",
      headers: buildHeaders(authToken),
      signal: AbortSignal.timeout(30_000),
    });
    const data = await res.json().catch(() => ({}));
    return NextResponse.json(data, { status: res.status });
  } catch (err) {
    const detail = err instanceof Error ? err.message : "Cannot reach the agent API";
    return NextResponse.json({ error: detail }, { status: 503 });
  }
}

export async function GET(request: Request) {
  const agentId = new URL(request.url).searchParams.get("agent_id");
  if (!agentId) {
    return NextResponse.json({ error: "agent_id is required" }, { status: 400 });
  }
  return forward(request, `/chat/approvals?${new URLSearchParams({ agent_id: agentId })}`, "GET");
}

export async function POST(request: Request) {
  const { searchParams } = new URL(request.url);
  const agentId = searchParams.get("agent_id");
  const commitId = searchParams.get("commit_id");
  const decision = searchParams.get("decision");
  if (!agentId || !commitId || (decision !== "approve" && decision !== "reject")) {
    return NextResponse.json(
      { error: "agent_id, commit_id and decision=approve|reject are required" },
      { status: 400 }
    );
  }
  const params = new URLSearchParams({ agent_id: agentId, decision });
  return forward(
    request,
    `/chat/approvals/${encodeURIComponent(commitId)}?${params}`,
    "POST"
  );
}
