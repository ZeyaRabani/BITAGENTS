import { NextResponse } from "next/server";
import { getAuthToken, isMarketAgentSlug, proxyMarketAgentChat } from "@/server/agentsApiProxy";

// Aomi chat long-polls for agent replies; keep the route alive for the full turn.
export const maxDuration = 120;

export async function POST(
  request: Request,
  { params }: { params: Promise<{ slug: string }> }
) {
  const { slug } = await params;
  if (!isMarketAgentSlug(slug)) {
    return NextResponse.json({ error: "Unknown agent" }, { status: 404 });
  }
  const authToken = getAuthToken(request);
  if (!authToken) {
    return NextResponse.json({ error: "Wallet sign-in required" }, { status: 401 });
  }

  let body: { message?: string; session_id?: string };
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }

  const message = body.message?.trim();
  if (!message) {
    return NextResponse.json({ error: "message is required" }, { status: 400 });
  }

  try {
    const res = await proxyMarketAgentChat(
      slug,
      { message, session_id: body.session_id },
      authToken
    );
    const text = await res.text();
    let data: Record<string, unknown>;
    try {
      data = text.trim() ? (JSON.parse(text) as Record<string, unknown>) : {};
    } catch {
      return NextResponse.json(
        { error: "Agent API returned non-JSON", detail: text.trim().slice(0, 240) || `HTTP ${res.status}` },
        { status: 502 }
      );
    }
    return NextResponse.json(data, { status: res.status });
  } catch (err) {
    const detail = err instanceof Error ? err.message : "Cannot reach the agent API";
    const timedOut = /abort|timed?\s*out|timeout|TimeoutError/i.test(detail);
    // Soft-timeout: Aomi often already has the message; UI polls /chat/poll.
    if (timedOut) {
      return NextResponse.json(
        {
          reply: "",
          pending: true,
          status_hint: "Message sent. Waiting for Aomi…",
          session_id: body.session_id || null,
        },
        { status: 200 }
      );
    }
    return NextResponse.json(
      {
        error: "Cannot reach the agent API",
        detail: `${detail}. Check AGENTS_API_URL and that the Render agents API is up.`,
      },
      { status: 503 }
    );
  }
}
