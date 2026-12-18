const AGENTS_API_URL =
  process.env.AGENTS_API_URL ?? process.env.DCA_AGENT_URL ?? "http://127.0.0.1:8765";
const AGENTS_INTERNAL_API_KEY =
  process.env.AGENTS_INTERNAL_API_KEY ?? process.env.DCA_INTERNAL_API_KEY ?? "";

function getAgentsBaseUrl() {
  return AGENTS_API_URL.replace(/\/$/, "");
}

function buildHeaders(authToken?: string, extra?: Record<string, string>): HeadersInit {
  const headers: Record<string, string> = { ...extra };
  if (AGENTS_INTERNAL_API_KEY) {
    headers["X-Internal-Key"] = AGENTS_INTERNAL_API_KEY;
  }
  if (authToken) {
    headers.Authorization = `Bearer ${authToken}`;
  }
  return headers;
}

function getAuthToken(request?: Request): string | undefined {
  if (!request) return undefined;
  const header = request.headers.get("authorization");
  if (!header?.startsWith("Bearer ")) return undefined;
  return header.slice("Bearer ".length).trim();
}

export async function proxyAgentsAuthChallenge(userWallet: string): Promise<Response> {
  const params = new URLSearchParams({ user_wallet: userWallet });
  return fetch(`${getAgentsBaseUrl()}/auth/challenge?${params}`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyAgentsAuthVerify(body: {
  user_wallet: string;
  message: string;
  signature: string;
}): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/auth/verify`, {
    method: "POST",
    headers: buildHeaders(undefined, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyAgentsAuthMe(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/auth/me`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyResearchAgentHealth(slug: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/${slug}/health`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyResearchAgentChat(
  slug: string,
  body: {
    message: string;
    session_id?: string;
    history?: { role: "user" | "assistant"; content: string }[];
  },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/${slug}/chat`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyAgentsHealth(pingLlm = false): Promise<Response> {
  const params = pingLlm ? "?ping_llm=true" : "";
  return fetch(`${getAgentsBaseUrl()}/health${params}`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyDcaHealth(pingLlm = false): Promise<Response> {
  return proxyAgentsHealth(pingLlm);
}

export async function proxyDcaAuthChallenge(userWallet: string): Promise<Response> {
  return proxyAgentsAuthChallenge(userWallet);
}

export async function proxyDcaAuthVerify(body: {
  user_wallet: string;
  message: string;
  signature: string;
}): Promise<Response> {
  return proxyAgentsAuthVerify(body);
}

export async function proxyDcaAuthMe(authToken: string): Promise<Response> {
  return proxyAgentsAuthMe(authToken);
}

// Soft-timeout: if the agents API has not returned yet, the Next route
// responds pending and the UI polls. The Python handler usually keeps running
// and the message is already on Aomi. Keep this short so the UI can poll soon.
const AOMI_CHAT_TIMEOUT_MS = 25_000;

export async function proxyDcaChat(
  body: { message: string; session_id?: string },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/chat`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(AOMI_CHAT_TIMEOUT_MS),
  });
}

export async function proxyChatHistory(agentId: string, authToken: string): Promise<Response> {
  const params = new URLSearchParams({ agent_id: agentId });
  return fetch(`${getAgentsBaseUrl()}/chat/history?${params}`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDeleteChatSession(
  sessionId: string,
  authToken: string,
  agentId?: string | null
): Promise<Response> {
  const qs = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return fetch(`${getAgentsBaseUrl()}/chat/${encodeURIComponent(sessionId)}${qs}`, {
    method: "DELETE",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaWalletAgent(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/wallet/agent`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaResolveToken(query: string): Promise<Response> {
  const params = new URLSearchParams({ query });
  return fetch(`${getAgentsBaseUrl()}/tokens/resolve?${params}`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyDcaWalletBalance(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/wallet/balance`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaDepositVerify(
  body: { signature: string },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/wallet/deposit/verify`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyDcaWithdraw(
  body: { token: string; amount: number },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/wallet/withdraw`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyDcaPlans(
  authToken: string,
  params?: { active_only?: boolean; status?: string }
): Promise<Response> {
  const search = new URLSearchParams();
  if (params?.active_only) search.set("active_only", "true");
  if (params?.status) search.set("status", params.status);
  const qs = search.toString();
  return fetch(`${getAgentsBaseUrl()}/plans${qs ? `?${qs}` : ""}`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaPlanExecutions(planId: string, authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/plans/${encodeURIComponent(planId)}/executions`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaPlanStatus(
  planId: string,
  action: string,
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/plans/${encodeURIComponent(planId)}/status`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify({ action }),
  });
}

export async function proxyDcaUpdatePlan(
  planId: string,
  body: {
    amount_per_buy?: number;
    interval?: string;
    max_executions?: number | null;
    total_budget?: number | null;
    slippage_bps?: number;
  },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/plans/${encodeURIComponent(planId)}`, {
    method: "PATCH",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyDcaWalletLedger(authToken: string, limit = 50): Promise<Response> {
  const params = new URLSearchParams({ limit: String(limit) });
  return fetch(`${getAgentsBaseUrl()}/wallet/ledger?${params}`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaExecutions(authToken: string, limit = 100): Promise<Response> {
  const params = new URLSearchParams({ limit: String(limit) });
  return fetch(`${getAgentsBaseUrl()}/wallet/dca-executions?${params}`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyDcaMetrics(refresh = false): Promise<Response> {
  const params = refresh ? "?refresh=true" : "";
  return fetch(`${getAgentsBaseUrl()}/metrics${params}`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyGetCustomInstructions(agentType: string, authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/v1/custom-instructions/${encodeURIComponent(agentType)}`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxySaveCustomInstructions(
  body: { agent_type: string; instructions: string },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/v1/custom-instructions`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

export async function proxyStrategiesCatalog(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/strategies`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyStrategyPlans(
  strategy: string,
  authToken: string,
  init?: { method?: string; body?: unknown }
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/strategies/${encodeURIComponent(strategy)}/plans`, {
    method: init?.method ?? "GET",
    cache: "no-store",
    headers: buildHeaders(
      authToken,
      init?.body !== undefined ? { "Content-Type": "application/json" } : undefined
    ),
    body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
  });
}

export async function proxyStrategyPlan(
  strategy: string,
  planId: string,
  authToken: string,
  init?: { method?: string; body?: unknown }
): Promise<Response> {
  return fetch(
    `${getAgentsBaseUrl()}/strategies/${encodeURIComponent(strategy)}/plans/${encodeURIComponent(planId)}`,
    {
      method: init?.method ?? "GET",
      cache: "no-store",
      headers: buildHeaders(
        authToken,
        init?.body !== undefined ? { "Content-Type": "application/json" } : undefined
      ),
      body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
    }
  );
}

export async function proxyStrategyPlanStatus(
  strategy: string,
  planId: string,
  action: string,
  authToken: string
): Promise<Response> {
  return fetch(
    `${getAgentsBaseUrl()}/strategies/${encodeURIComponent(strategy)}/plans/${encodeURIComponent(planId)}/status`,
    {
      method: "POST",
      cache: "no-store",
      headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
      body: JSON.stringify({ action }),
    }
  );
}

export async function proxyStrategyPlanExecutions(
  strategy: string,
  planId: string,
  authToken: string
): Promise<Response> {
  return fetch(
    `${getAgentsBaseUrl()}/strategies/${encodeURIComponent(strategy)}/plans/${encodeURIComponent(planId)}/executions`,
    {
      cache: "no-store",
      headers: buildHeaders(authToken),
    }
  );
}

export async function proxyStrategyRun(
  strategy: string,
  body: { plan_id: string; mode?: "preview" },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/strategies/${encodeURIComponent(strategy)}/run`, {
    method: "POST",
    cache: "no-store",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
  });
}

const MARKET_AGENT_SLUGS = new Set(["hedge-fund", "sniper"]);

export function isMarketAgentSlug(slug: string): boolean {
  return MARKET_AGENT_SLUGS.has(slug);
}

export async function proxyMarketAgentHealth(slug: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/${slug}/health`, {
    cache: "no-store",
    headers: buildHeaders(),
  });
}

export async function proxyMarketAgentWallet(slug: string, authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/${slug}/wallet`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyMarketAgentChat(
  slug: string,
  body: { message: string; session_id?: string },
  authToken: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/${slug}/chat`, {
    method: "POST",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(AOMI_CHAT_TIMEOUT_MS),
  });
}

// Agent builder (/builder/*). Compose waits on an LLM; give these a long timeout.
const BUILDER_TIMEOUT_MS = 180_000;

export async function proxyBuilder(
  path: string,
  options: { method?: "GET" | "POST"; body?: unknown; authToken?: string } = {}
): Promise<Response> {
  const method = options.method ?? "GET";
  const hasBody = options.body !== undefined;
  return fetch(`${getAgentsBaseUrl()}/builder${path}`, {
    method,
    cache: "no-store",
    headers: buildHeaders(
      options.authToken,
      hasBody ? { "Content-Type": "application/json" } : undefined
    ),
    body: hasBody ? JSON.stringify(options.body) : undefined,
    signal: AbortSignal.timeout(BUILDER_TIMEOUT_MS),
  });
}

export async function relayBuilder(
  path: string,
  options: { method?: "GET" | "POST"; body?: unknown; authToken?: string } = {}
): Promise<Response> {
  let res: Response;
  try {
    res = await proxyBuilder(path, options);
  } catch (err) {
    const reason = err instanceof Error ? err.message : "request failed";
    return Response.json(
      { detail: `Cannot reach the agent API at ${getAgentsBaseUrl()}: ${reason}` },
      { status: 503 }
    );
  }
  const text = await res.text();
  try {
    return Response.json(text.trim() ? JSON.parse(text) : {}, { status: res.status });
  } catch {
    return Response.json(
      {
        detail: `Agent API returned non-JSON (HTTP ${res.status}): ${text.trim().slice(0, 240)}`,
      },
      { status: 502 }
    );
  }
}

export function builderAuthRequired(): Response {
  return Response.json(
    { detail: "Wallet sign-in required. Connect your wallet and authenticate." },
    { status: 401 }
  );
}

export async function proxyFibOhlc(
  path: string,
  options: { method?: "GET" | "POST"; body?: unknown; authToken?: string } = {}
): Promise<Response> {
  const method = options.method ?? "GET";
  const hasBody = options.body !== undefined;
  return fetch(`${getAgentsBaseUrl()}/fib-ohlc${path}`, {
    method,
    cache: "no-store",
    headers: buildHeaders(
      options.authToken,
      hasBody ? { "Content-Type": "application/json" } : undefined
    ),
    body: hasBody ? JSON.stringify(options.body) : undefined,
    signal: AbortSignal.timeout(120_000),
  });
}

export async function readJsonBody(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const body = (await request.json()) as unknown;
    return body && typeof body === "object" && !Array.isArray(body)
      ? (body as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

export async function proxyAomiStatus(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/aomi/status`, {
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyAomiDeviceStart(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/aomi/device/start`, {
    method: "POST",
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export async function proxyAomiDeviceFinish(
  authToken: string,
  loginId: string
): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/aomi/device/finish`, {
    method: "POST",
    cache: "no-store",
    headers: buildHeaders(authToken, { "Content-Type": "application/json" }),
    body: JSON.stringify({ login_id: loginId }),
    signal: AbortSignal.timeout(150_000),
  });
}

export async function proxyAomiSync(authToken: string): Promise<Response> {
  return fetch(`${getAgentsBaseUrl()}/aomi/sync`, {
    method: "POST",
    cache: "no-store",
    headers: buildHeaders(authToken),
  });
}

export { getAuthToken, getAgentsBaseUrl, buildHeaders };
