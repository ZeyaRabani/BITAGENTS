# Aomi marketplace custody (production)

Marketplace agents (DCA, Hedge Fund, Sniper) use **developer-custody Aomi agent wallets** and **Aomi agent chat**. Circle trading wallets and OpenRouter chat are hard-cut on those paths.

## Render

**Start command** (root dir `agent/new`):

```text
uvicorn agents_api:app --host 0.0.0.0 --port $PORT
```

Do **not** use `dca_api` (module removed). Docker/`render.yaml` already use `agents_api`.

Yes - Aomi works on Render when `DATABASE_URL` is set.

OAuth grants and wallet bindings live in Postgres tables:

- `aomi_oauth_grants`
- `aomi_oauth_clients`
- `aomi_oauth_pending`
- `aomi_agent_bindings`

Ephemeral container disk is fine. You do **not** re-approve device codes after every deploy.

## One-time ops

1. Set env on Render / local: `DEVELOPER_WALLET`, `AOMI_API_URL`, `AOMI_PORTAL_URL`, `DATABASE_URL`, `AGENTS_INTERNAL_API_KEY`.
2. Open `https://<frontend>/dev/aomi-link` (hidden; not in nav).
3. Connect `DEVELOPER_WALLET`, Sign in, **Link device OAuth**, approve **both** codes, **I've approved both**.
4. Clients connect Phantom → SIWS → `/wallet/agent` auto-creates `0aomi:{agent}:{suffix}` and binds it.

Re-Link only if Aomi revokes the refresh session or the owner removes the app under Connections.

## Instant / Bypass

On create we try `PUT /v1/account/connections/portal/wallets` with `lane: instant`.
Device-OAuth **agent** grants often return `401 invalid_token` on that account
endpoint - that is expected. Fix once as developer:

1. Open `AOMI_PORTAL_URL` (signed in with Privy).
2. Settings → Connections (or Account → Agent wallets).
3. Set **Instant / Bypass** on the new `0aomi:{agent}:{suffix}` wallet.

After that, unattended signing works without re-Link. Re-Link with a Privy
portal session only if you need Instant to succeed via API.
