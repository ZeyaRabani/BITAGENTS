import { NextResponse } from "next/server";
import { getAuthToken, proxyFibOhlc } from "@/server/agentsApiProxy";

export const dynamic = "force-dynamic";
export const maxDuration = 120;

export async function POST(request: Request) {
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
    const res = await proxyFibOhlc("/chat", {
      method: "POST",
      body: { message, session_id: body.session_id },
      authToken,
    });
    const data = await res.json().catch(() => ({}));
    return NextResponse.json(data, { status: res.status });
  } catch (err) {
    const detail = err instanceof Error ? err.message : "Cannot reach agent API";
    if (/abort|timed?\s*out|timeout|TimeoutError/i.test(detail)) {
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
    return NextResponse.json({ error: detail }, { status: 503 });
  }
}
