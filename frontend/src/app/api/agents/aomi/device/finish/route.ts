import { NextRequest, NextResponse } from "next/server";
import { getAuthToken, proxyAomiDeviceFinish, readJsonBody } from "@/server/agentsApiProxy";

export async function POST(request: NextRequest) {
  const authToken = getAuthToken(request);
  if (!authToken) {
    return NextResponse.json({ error: "Missing session token" }, { status: 401 });
  }
  const body = await readJsonBody(request);
  const loginId = typeof body?.login_id === "string" ? body.login_id : "";
  if (!loginId) {
    return NextResponse.json({ error: "login_id required" }, { status: 400 });
  }
  try {
    const res = await proxyAomiDeviceFinish(authToken, loginId);
    const data = await res.json();
    return NextResponse.json(data, { status: res.status });
  } catch {
    return NextResponse.json({ error: "Agents API offline or finish timed out" }, { status: 503 });
  }
}
