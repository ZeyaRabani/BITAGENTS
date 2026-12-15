# Aomi testing notes (`0_aomi_test`)

Living notes from the isolated Aomi transfer experiment in `0_aomi_test/`.  
No Circle. Goal: list the real Aomi/Privy spend address and send SOL/tokens, ideally without a Phantom popup per tx.

Related code: `0_aomi_test/README.md`, backend under `0_aomi_test/backend/`, UI on `http://localhost:3001`.

Official Aomi docs:

- [Configure approvals](https://aomi.dev/docs/security/configure-approvals)
- [Accounts and wallets](https://aomi.dev/docs/concepts/accounts-and-wallets)
- [Authentication](https://aomi.dev/docs/integrate/authentication)

---

## 1. What we are testing

| Area | What we check |
| --- | --- |
| Account linking | Phantom SIWS vs Privy portal account (different Aomi accounts if you mix them) |
| Device OAuth | Agent + pipeline grants so the local app can call Aomi APIs as the Privy user |
| Wallet listing | `/v1/account/wallets` returns Privy SVM + any agent wallets |
| Spend address | Transfers debit Privy/agent wallet, not the connected Phantom |
| Transfer path | Agent chat `Send X SOL to <addr>` → stage/simulate → sign → broadcast |
| Swap / perps | Same agent chat NL → Jupiter (no local Jupiter SDK) |
| Unattended signing | Agent wallet ask mode (Bypass) so sends need no popup |

Chat commands in the test UI:

- `Show my balance`
- `Send 0.001 SOL to <solana-address>`
- `Buy USDC with 0.01 SOL` / `Swap 0.01 SOL to USDC on Jupiter`
- `Open a 2x long SOL-PERP on Jupiter with 0.05 SOL`
- `Help`

Swap/perps are forwarded to `POST /v1/agent/chat` with the bound spend wallet. Venue min size applies (`0.0001 SOL` is often too small).

Caps default to `0.05` SOL and `100` tokens (`MAX_SEND_*`) for the deterministic transfer path.

---

## 2. How wallets work on Aomi

One Aomi **account** can hold several wallets. They are not interchangeable.

### Sign-in wallets (Privy / Phantom / etc.)

In aomi.chat → Settings → Account:

- Labeled **Sign-in wallets** - “You sign with these yourself”.
- Example we saw: Privy EVM `0x1423…` and Privy SVM `7Mr5udsN6AgBPrRhmLY6CR78degTXf8G6ETXo53u4Xwn`.
- These prove who you are and can pay when **you** approve (Manual).
- They do **not** expose Bypass / ask mode in the current Account UI.

### Agent wallets (hosted by Aomi)

- Section **Agent wallets** - “Hosted by Aomi - each connection has an ask mode on it”.
- Create with **+ Add a wallet** (SVM/Solana).
- This is a **new address**. Fund it separately. Do not assume it is the Privy sign-in address.
- Ask mode on the agent-wallet row is where unattended policy lives (Manual / Auto / Bypass-style).
- Until an agent wallet exists, every automated send stays Manual and needs a human sign step.

### Phantom in `0_aomi_test`

- Phantom is only the **app session** identity (Sign in) and optional **Link Phantom SIWS**.
- Linking Phantom does **not** create a Privy or agent wallet.
- Spending address equals Phantom only when no Privy/agent wallet is visible on the OAuth token.

### Mental model

```
Aomi account (Privy email login)
├── Sign-in wallets (you always approve)
│   ├── Privy EVM
│   └── Privy SVM  ← e.g. 7Mr5… (fund if you spend from here with Manual)
└── Agent wallets (ask mode / Bypass here)
    └── SVM agent wallet  ← create via + Add a wallet, then fund THIS for unattended
```

Phantom connected on localhost is a separate key and often a separate Aomi account unless you device-OAuth while logged into the same Privy portal session.

---

## 3. Auth paths we tested

### A. Phantom widget SIWS only

1. Connect Phantom → Sign in → Link Phantom SIWS.
2. Pipeline can stage txs for that Phantom address.
3. Every send still needs Phantom approval.
4. `/v1/account/wallets` on this token does **not** show the Privy provisioned address.

### B. Link Privy account (developer) - device code on `/oauth/device`

1. Sign in with Phantom (local session only; must be `DEVELOPER_WALLET`).
2. Click **Link Privy account** - the app starts an **agent** device code.
3. Open the approve link (`https://aomi.chat/oauth/device?...`) while signed in with **Privy**. Keep the app tab open; it polls automatically.
4. When linked, click **Ensure agent wallet**.

**Notes:** `https://aomi.chat/device-auth` (CLI Privy PKCE page) is **not deployed** (404). Use `/oauth/device` only. Self-registered clients must use `aomi:read|act|execute` scopes (legacy `agent:*` are `invalid_scope`). If token mint returns empty HTTP 500 after approve, that is an Aomi server bug - Link again for a fresh code.

### C. Origin gotcha (important)

Device-OAuth calls fail with `401 invalid_token` if the request sends `Origin: http://localhost:3001`.

- Widget SIWS endpoints: use the local widget origin.
- Agent / account / pipeline REST: use `Origin: https://aomi.chat` matching `AOMI_API_URL` (or omit localhost Origin).

`0_aomi_test` splits `_widget_headers` vs `_api_headers` for this.

---

## 4. How transfers work

### Preferred path (Privy / agent spend ≠ Phantom)

1. Resolve agent bearer + list wallets → pick Privy or agent SVM as payer.
2. `POST /v1/agent/chat` with message like `Send 0.001 SOL to <destination>`.
3. Pass `userState.svm` with valid capabilities, e.g.:
   - `can_sign_message`
   - `can_sign_transaction`
   - `can_sign_all_transactions`
   - `can_send_transaction`
   - `can_sign_and_send_transaction`
4. Optional: `wallet_pick.svm = "w_…"` so the session uses the listed wallet id.
5. Poll `/v1/agent/chat/{session}` until signature or `needs_signature`.

Wrong capability strings (`sign`, `send`) return **422**.

### Fallback path (Phantom = payer)

1. Build unsigned Solana transfer on the backend.
2. Aomi pipeline: `stage` → `simulate` → `commit`.
3. Phantom signs in the browser.
4. Backend broadcasts (avoids public RPC 403 from the browser).

### Signing outcomes

| Wallet policy | What happens |
| --- | --- |
| Manual (default for Privy sign-in) | Agent returns `signing_mode: manual` and `https://aomi.chat/sign/<commit_id>`. Open that while logged into Privy and approve. |
| Agent wallet + Bypass / Auto with live grant | Agent can complete without a Phantom popup in our app. |
| Locked / no grant | No signature; transfer stops. |

Phantom cannot sign Privy or agent keys. Do not expect a Phantom popup to move funds from `7Mr5…` or an agent address.

---

## 5. Unattended sends (no approval popup)

Preferred (developer-custody automation):

1. Sign in as `DEVELOPER_WALLET` → **Link Privy account** (approve agent + pipeline on aomi.chat while on Privy, then **I've approved both**).
2. Click **Ensure wallet** for an agent (or have a client do it). Backend tries:
   - `POST /v1/account/agent-wallets` (named `0aomi:{agent_id}`)
   - `PUT /v1/account/connections/portal/wallets` with `lane: instant`
   - bind the SVM address in our DB for that `(client, agent_id)`
3. Fund the assigned agent address.
4. `Send 0.001 SOL to <addr>` should complete without a Phantom popup when instant is live.

Fallback if create returns `portal_session_required`:

1. On aomi.chat (Privy), Settings → Account → **+ Add a wallet** (SVM).
2. Click Ensure / Sync again - we set instant via API when possible and auto-bind.

---

## 6. End-to-end checklist

1. Backend: `0_aomi_test/backend` → `./venv/bin/python main.py` (`:8766`).
2. Frontend: `0_aomi_test/frontend` → `npm run dev -- -p 3001`.
3. Connect Phantom → Sign in.
4. Link Privy account → approve agent + pipeline on aomi.chat (Privy session).
5. `Show my balance` → confirm Privy/agent address (not only Phantom).
6. Fund the spend address you intend to use.
7. For no-popup: create Agent wallet + Bypass, then fund that address.
8. `Send 0.001 SOL to <destination>`.
9. If Manual: open the returned `aomi.chat/sign/…` link on Privy and approve.

---

## 7. Bugs / pitfalls we hit

| Symptom | Cause | Fix |
| --- | --- | --- |
| Device OAuth yes, Privy wallets `0` | API calls used localhost Origin | Use Aomi API Origin for OAuth REST |
| Agent OAuth yes but spend = Phantom | Same Origin 401; empty wallet list | Same as above |
| `422` on `/v1/agent/chat` | Invalid `userState.svm.capabilities` | Use `can_sign_*` / `can_send_*` enums |
| `invalid_grant` / empty HTTP 500 on device token mint | Aomi burns device code after `/oauth2/token` 500 | Use **Link Privy account** browser PKCE (not device codes) |
| No Bypass in Settings → Account | Looking at Sign-in wallets | Create **Agent wallet**; ask mode is there |
| Transfer ready but not sent | Manual signing policy | Sign via `aomi.chat/sign/…` or enable Bypass on agent wallet |
| Funded Phantom, Privy balance `0` | Wrong key | Fund Privy/agent spend address |
| Widget SIWS ≠ Privy email account | Origin-bound sessions | Device OAuth while on Privy portal |

---

## 8. API surfaces used

| Call | Token | Role |
| --- | --- | --- |
| `GET /v1/account/wallets` | Agent (`aomi:*`) | List embedded/browser/agent wallets |
| `POST /v1/agent/chat` | Agent (`aomi:*`) | Natural-language transfer turn |
| `GET /v1/agent/chat/{session}` | Agent (`aomi:*`) | Poll events / commits |
| `POST /v1/pipeline/svm/stage` (+ simulate/commit) | Pipeline | Gate unsigned txs (Phantom path) |
| Device code + token | Per-resource OAuth client | Bind localhost app to Privy portal user |

---

## 9. Example addresses from this test account

These are examples from our session; yours may differ after re-provisioning.

| Role | Address |
| --- | --- |
| Connected Phantom (app session) | `6VZbKCdb5R2QFJEeY9uS6qGv3jeTBcGuEaHB8YPChfeV` |
| Privy SVM sign-in wallet | `7Mr5udsN6AgBPrRhmLY6CR78degTXf8G6ETXo53u4Xwn` |
| Agent wallet | Create via Settings → Account → + Add a wallet |

---

## 10. Developer-custody + per-client bindings (our DB)

Aomi wallets/threads are many-to-many. We assign unique spend addresses from the **developer** Aomi agent-wallet pool.

| Env | Meaning |
| --- | --- |
| `DEVELOPER_WALLET` | Phantom that may Link Privy and owns the agent-wallet pool |

| Column | Meaning |
| --- | --- |
| `owner_wallet` | Client (or developer) Phantom |
| `agent_id` | Marketplace agent (`dca`, `transfer`, `jupiter`) |
| `status` | `provisioning` \| `ready` |
| `aomi_wallet_address` | Unique spend address (null while provisioning) |

While `provisioning`, UI/API message: **Initialising (or provisioning) agent wallet**.  
`POST /agents/{agent_id}/ensure` tries API create + `instant` + DB bind.  
`POST /agents/sync` claims any **new unbound** Aomi agent wallet for the oldest pending `(client, agent_id)` and sets instant when possible.

API:

- `GET /agents` / `GET /wallet?agent_id=`
- `POST /agents/{agent_id}/ensure` (create + instant + bind)
- `POST /agents/sync`
- `POST /aomi/device/*` (developer only)
- `POST /chat` with `agent_id` (uses developer OAuth + assigned address)

## 11. Still open / next

- If hosted create keeps returning `portal_session_required` for device OAuth, need Aomi partner/session credential (local stack already works via `aomi_bridge`).
- Persist `aomi_thread_id` when starting agent chat for a bound agent.
- Surface `aomi.chat/sign/…` as a clickable action in the chat UI when Manual.
- Optional: embed Privy widget auth on localhost so product path A matches portal identity without Phantom as the only app login.
