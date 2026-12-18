import { NextResponse } from "next/server";
import { getAuthToken, getAgentsBaseUrl, buildHeaders } from "@/server/agentsApiProxy";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

export async function GET(request: Request) {
  const authToken = getAuthToken(request);
  if (!authToken) {
    return NextResponse.json({ error: "Wallet sign-in required" }, { status: 401 });
  }
  const { searchParams } = new URL(request.url);
  const agentId = searchParams.get("agent_id");
  if (!agentId) {
    return NextResponse.json({ error: "agent_id is required" }, { status: 400 });
  }
  const afterUser = searchParams.get("after_user") || "";
  const cursor = searchParams.get("cursor") || "";
  const params = new URLSearchParams({
    agent_id: agentId,
    after_user: afterUser,
  });
  if (cursor) params.set("cursor", cursor);
  try {
    const res = await fetch(`${getAgentsBaseUrl()}/chat/poll?${params}`, {
      cache: "no-store",
      headers: buildHeaders(authToken),
      signal: AbortSignal.timeout(20_000),
    });
    const data = await res.json().catch(() => ({}));
    return NextResponse.json(data, { status: res.status });
  } catch (err) {
    const detail = err instanceof Error ? err.message : "Cannot reach the agent API";
    return NextResponse.json(
      {
        pending: true,
        reply: "",
        status: "pending",
        status_hint: "Working… finding answer on Aomi",
        detail,
      },
      { status: 200 }
    );
  }
}
