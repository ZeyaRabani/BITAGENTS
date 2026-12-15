"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { useWallet } from "@solana/wallet-adapter-react";
import { WalletMultiButton } from "@solana/wallet-adapter-react-ui";

import { useDcaWalletAuth } from "@/hooks/useDcaWalletAuth";
import {
  fetchAomiStatus,
  finishAomiDeviceLogin,
  startAomiDeviceLogin,
} from "@/lib/aomiDevClient";

type DeviceStep = {
  kind: string;
  user_code: string;
  url?: string;
};

export default function AomiDevLinkPage() {
  const { connected } = useWallet();
  const { token, busy: authBusy, error: authError, signIn } = useDcaWalletAuth();
  const [busy, setBusy] = useState(false);
  const [statusLine, setStatusLine] = useState<string | null>(null);
  const [isDeveloper, setIsDeveloper] = useState(false);
  const [oauthReady, setOauthReady] = useState(false);
  const [loginId, setLoginId] = useState<string | null>(null);
  const [steps, setSteps] = useState<DeviceStep[]>([]);

  const refresh = useCallback(async (bearer: string) => {
    const status = await fetchAomiStatus(bearer);
    setIsDeveloper(Boolean(status.is_developer));
    setOauthReady(Boolean(status.developer_oauth_ready));
    setStatusLine(
      status.developer_oauth_ready
        ? "Developer OAuth ready. Clients can auto-create Aomi wallets."
        : status.is_developer
          ? "Developer wallet signed in. Link device OAuth next."
          : "This page only works when DEVELOPER_WALLET is connected."
    );
  }, []);

  useEffect(() => {
    if (!token) return;
    refresh(token).catch((err) => {
      setStatusLine(err instanceof Error ? err.message : "Failed to load Aomi status.");
    });
  }, [token, refresh]);

  const onSignIn = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      setBusy(true);
      try {
        const next = await signIn();
        if (next) await refresh(next);
      } finally {
        setBusy(false);
      }
    },
    [signIn, refresh]
  );

  const onStart = useCallback(async () => {
    if (!token) {
      setStatusLine("Sign in first.");
      return;
    }
    setBusy(true);
    setStatusLine("Starting device OAuth…");
    try {
      const started = await startAomiDeviceLogin(token);
      setLoginId(started.login_id);
      setSteps(
        (started.steps || []).map((s) => ({
          kind: s.kind,
          user_code: s.user_code,
          url: s.verification_uri_complete || s.verification_uri,
        }))
      );
      setStatusLine("Approve BOTH codes on Aomi, then click I've approved both.");
    } catch (err) {
      setStatusLine(err instanceof Error ? err.message : "Device start failed.");
    } finally {
      setBusy(false);
    }
  }, [token]);

  const onFinish = useCallback(async () => {
    if (!token || !loginId) {
      setStatusLine("Start device OAuth first.");
      return;
    }
    setBusy(true);
    setStatusLine("Finishing device link…");
    try {
      const finished = await finishAomiDeviceLogin(token, loginId);
      if (finished.status !== "complete") {
        setStatusLine(
          `Still pending: waiting=${(finished.waiting || []).join(", ") || "—"} done=${(finished.done || []).join(", ") || "—"}`
        );
        return;
      }
      setLoginId(null);
      setSteps([]);
      await refresh(token);
      setStatusLine(
        `Linked (${(finished.resources || []).join(", ") || "ok"}). Grants stored in Postgres.`
      );
    } catch (err) {
      setStatusLine(err instanceof Error ? err.message : "Finish failed.");
    } finally {
      setBusy(false);
    }
  }, [token, loginId, refresh]);

  return (
    <main style={{ maxWidth: 720, margin: "2rem auto", padding: "0 1rem", fontFamily: "ui-sans-serif, system-ui" }}>
      <h1 style={{ fontSize: "1.5rem", marginBottom: "0.5rem" }}>Aomi developer link</h1>
      <p style={{ opacity: 0.8, marginBottom: "1.25rem" }}>
        Hidden ops page. Connect the configured developer wallet, sign in, approve agent + pipeline
        device codes once. Grants persist in the database across Render deploys.
      </p>

      <div style={{ display: "flex", gap: "0.75rem", flexWrap: "wrap", marginBottom: "1rem" }}>
        <WalletMultiButton />
        <button type="button" disabled={!connected || busy || authBusy} onClick={() => void onSignIn()}>
          Sign in
        </button>
        <button type="button" disabled={!token || !isDeveloper || busy} onClick={() => void onStart()}>
          Link device OAuth
        </button>
        <button type="button" disabled={!token || !loginId || busy} onClick={() => void onFinish()}>
          I&apos;ve approved both
        </button>
      </div>

      {authError ? <p style={{ color: "#b00020" }}>{authError}</p> : null}
      {statusLine ? <p>{statusLine}</p> : null}
      <p>
        Developer: {isDeveloper ? "yes" : "no"} · OAuth ready: {oauthReady ? "yes" : "no"}
      </p>

      {steps.length ? (
        <section style={{ marginTop: "1.5rem" }}>
          <h2 style={{ fontSize: "1.1rem" }}>Approve on Aomi</h2>
          <ul>
            {steps.map((step) => (
              <li key={step.kind} style={{ marginBottom: "0.75rem" }}>
                <strong>{step.kind}</strong>: code <code>{step.user_code}</code>
                {step.url ? (
                  <>
                    {" "}
                    →{" "}
                    <a href={step.url} target="_blank" rel="noreferrer">
                      open
                    </a>
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </main>
  );
}
