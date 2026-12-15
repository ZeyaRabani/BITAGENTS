async function parse<T>(res: Response): Promise<T> {
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail =
      typeof data === "object" && data && "detail" in data
        ? String((data as { detail: unknown }).detail)
        : typeof data === "object" && data && "error" in data
          ? String((data as { error: unknown }).error)
          : res.statusText;
    throw new Error(detail || `HTTP ${res.status}`);
  }
  return data as T;
}

export async function fetchAomiStatus(token: string) {
  return parse<{
    wallet: string;
    is_developer: boolean;
    developer_wallet_set: boolean;
    developer_oauth_ready: boolean;
    oauth?: Record<string, unknown>;
  }>(
    await fetch("/api/agents/aomi/status", {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
    })
  );
}

export async function startAomiDeviceLogin(token: string) {
  return parse<{
    login_id: string;
    instruction: string;
    steps: Array<{
      kind: string;
      user_code: string;
      verification_uri?: string;
      verification_uri_complete?: string;
    }>;
  }>(
    await fetch("/api/agents/aomi/device/start", {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    })
  );
}

export async function finishAomiDeviceLogin(token: string, loginId: string) {
  return parse<{
    status: string;
    resources?: string[];
    note?: string;
    waiting?: string[];
    done?: string[];
    error?: string;
  }>(
    await fetch("/api/agents/aomi/device/finish", {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ login_id: loginId }),
    })
  );
}
