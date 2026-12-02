# EdgeVest — System Architecture

## 1. System overview

EdgeVest is a two-project monorepo: a React SPA frontend and a Python Flask backend, plus a fully independent long-running poller process. All three share one SQLite database file (`backend/data/drishti.db`) as the only integration point between the request-serving API and the live market-data agent.

```
Browser
  │
  ├─ static assets ──────► S3 + CloudFront (per-env bucket/distribution)
  │
  └─ /api/*, /auth/*, /logout ──► Flask API (server.py, gunicorn in prod)
                                        │
                                        ▼
                                  SQLite (drishti.db)
                                        ▲
                                        │
                            Drishti live poller (poller.py live)
                              — independent process, 5s loop —
                                        │
                          ┌─────────────┴─────────────┐
                          ▼                             ▼
                    Upstox API                    Telegram Bot API
              (LTP, candles, option chain)         (alerts)
```

The Flask API and the poller are **never the same process** and are deployed as two separate systemd units in prod. The API only reads/writes SQLite in response to HTTP requests; it never talks to Upstox or Telegram directly. The poller only talks to Upstox/Telegram and SQLite; it never serves HTTP. Neither knows the other exists beyond the shared DB file.

## 2. Backend architecture

### Two independent processes, one DB

- **`backend/server.py`** — Flask REST API, run via `gunicorn server:app` in prod (see `backend/gunicorn.conf.py`, `bind = "127.0.0.1:5555"`, 2 workers) or `python server.py` (Werkzeug dev server, also binds `127.0.0.1:5555`) locally. Both paths go through the `backend/edgevest-web` wrapper script, which picks Flask-dev-server vs gunicorn based on `FLASK_ENV`. Serves `/api/*`, `/auth/*`, `/login`, `/logout`. Google OAuth login, session-cookie auth (see §5).
- **`backend/poller.py live`** — the Drishti live NSE market signal agent. Polls Upstox every 5s during market hours (09:15–15:30 IST), detects Supertrend/EMA/RSI crossings, dispatches Telegram alerts with optional trade suggestions, and maintains OHLCV history via Upstox's History V3 API. Also `poller.py` doubles as a CLI dispatcher for one-off commands: `bootstrap` (seed history), `sync` (gap-fill), `verify` (row-count/gap check), `init` (create tables).

### Config

`backend/config.py` is the single source of truth: `SYMBOLS` (currently `NIFTY50`, `BANKNIFTY`, `RELIANCE`), `TIMEFRAMES` (`1m`/`5m`/`15m`/`1h`/`1d`/`1wk`/`1mo`, each with its own bootstrap lookback), `TRIGGERS` (per-tick alert triggers — **emptied 2026-09-22**; the old Supertrend/RSI/EMA/500-multiple definitions are in git history at `0912c0c` and the trigger machinery in `live/triggers.py` still works if an entry is re-added), `CHAIN_TRIGGERS` (option-chain triggers that create **draft** trades — see below), `UPSTOX_INSTRUMENT_KEYS`, `SPOT_IKEYS`/`SPOT_DISPLAY` (header-bar indices), Telegram credentials, poll intervals. Adding a per-tick trigger is a `TRIGGERS` list edit and an option-chain trigger a `CHAIN_TRIGGERS` edit — no code change for the existing types.

### Data pipeline

- **`backend/bootstrap/upstox_loader.py`** — `fetch_historical()`, shared by bootstrap and sync, via Upstox's History V3 API. Chunks per-timeframe lookback caps, normalizes to UTC, drops in-progress last candles. Only ever serves *completed* days, never today (Upstox's own API contract) — `fetch_intraday()` (new, 2026-09-23) covers today specifically, via Upstox's separate Intraday Candle Data V3 API, for `1m`/`5m`/`15m`/`1h`/`1d`.
- **`backend/sync/daily_sync.py`** — true gap-fill from `get_latest_ts()` through today via `fetch_historical()`, then `fetch_intraday()` for today's own data; runs once daily at 16:00, triggered by the poller's EOD task, not at startup.
- Historical data loading was migrated from yfinance to Upstox (this session's commit `0f9a56b`) — `backend/bootstrap/yfinance_loader.py` deleted, `upstox_loader.py` added. Motivation per `backend/CLAUDE.md`: yfinance silently missed at least one ad-hoc NSE special session (2026-02-01 Union Budget Sunday trading), which diff-based gap detection couldn't catch after the fact; Upstox is a direct exchange feed.

### Signal/trigger engine (`backend/live/`)

- **`triggers.py`** — trigger classes (`SupertrendCrossTrigger`, `EmaCrossTrigger`, `RsiThresholdTrigger`, `ConfluenceCrossTrigger`, `Nifty500MultipleTrigger`), all built from `config.TRIGGERS` via `build_trigger()`. `BaseTrigger` handles cooldown + trade-suggestion dispatch.
- **`signal_engine.py`** — pure indicator compute functions (`compute_supertrend`, `compute_ema`, `compute_rsi`).
- **`candle_builder.py`** — builds 1h candles from ticks at each `:15` IST boundary.
- **`chain_triggers.py`** — option-chain triggers (`config.CHAIN_TRIGGERS`), evaluated once per 1-min `option_chain_5m` snapshot (5-min until 2026-12-02) right after `option_chain_capture.run_capture()`, both in one background thread off the poller's main 5s loop; on fire they create a **draft** trade via `add_manual_trade(status="draft")` (no margin until published) and send a Telegram "Trigger Fired" alert saying whether a draft is linked. Two types today: `calendar_ratio_credit` (six triggers, one shared `config._calendar_ratio_trigger()` template swept across `itm_points` 400/300/200/100/0/-100, ITM 400 down to OTM 100) and `pe_ratio_diagonal_credit` (the 4-leg 1:2:1:2 PE ratio diagonal, `NIFTY_PE_RATIO_DIAG_4LEG_400` — reuses the existing backtested strategy's own expiry/strike resolution). Front-month NIFTY future price is read live from Upstox, not from the DB; one draft per trigger per side per IST day, enforced by the `chain_trigger_fires` table — design in `docs/prd/option-chain-calendar-ratio-trigger.md`. A third type, `vertical_ratio_credit` (`config._vertical_ratio_trigger()`, three triggers `NIFTY_VERT_1X2_800_1300` / `900_1400` / `1000_1500`), prices a same-expiry 1:2 vertical off the snapshot's own spot (no futures fetch), fires at credit ≥ 15 with a liquidity guard and stamps a LOW/MEDIUM/HIGH conviction in the draft note — `docs/prd/vertical-ratio-credit-trigger.md`. A fourth type, `diagonal_debit_conviction` (`NIFTY_DIAG_1X3_1000`), scans the Month Diagonal 1:3 over strikes ITM 200 … OTM 500 and fires on the lowest liquid debit < 200 with HIGH/MEDIUM/LOW conviction — `docs/prd/diagonal-debit-conviction-trigger.md`. **Multi-fire (2026-11-17):** the vertical and diagonal conviction triggers fire for EVERY qualifying strike and again when a strike's conviction rises (`chain_trigger_signals`, `_fire_chain_signal()`); no once-per-side-per-day cap on those. The same type also runs `NIFTY_B1S4_FAR_2000` (Buy 1 / Sell 4 Far, credit rule). Each trading morning, in the same 09:00 pre-market tasks as the games open/close step, the poller deletes unreviewed chain-trigger drafts from earlier days; the Draft Strategies panel can filter drafts by the trigger that staged them and by conviction. The poller polls every `SYMBOLS` entry even with no per-tick triggers (`_build_all_triggers()`), so an empty `TRIGGERS` does not stop ticks/candles/price cache/option-chain capture/EOD sync.
- **`trade_suggestions.py`** — trade-suggestion template functions (PE calendar spreads, the 500-multiple short entry/exit) attached to triggers via config.
- **`expiry.py`** — `ExpiryCache`, NSE option expiry dates from Upstox `OptionsApi`.
- **`alert.py`** — Telegram dispatch: the recommendation-level New Trade / New Adjustment / Trade Exited alerts, the option-chain "Trigger Fired" alert (states whether a draft trade is linked), and per-tick trigger alerts if a `TRIGGERS` entry exists. Morning brief, pre-market analysis, EOD brief and account-level alerts were removed 2026-09-22; `daily_analysis.py` is manual-only (`poller.py analysis`).
- **`holidays.py`** — BSE/NSE trading-day calendar via `exchange-calendars`.

### Strategies admin dashboard (`backend/strategies/`, `frontend/src/screens/profile/Strategies.jsx`)

Admin-only research/monitoring view of backtested strategies (not trading signals). A provider registry (`registry.py`) plus settle-once window caching (`service.py`, table `strategy_backtest_windows`) and per-strategy confirmed inputs (`strategy_configs`). Frontend: `/profile/strategies` is a list of strategy cards (no data pulled); `/profile/strategies/:id` is the detail page (inputs summary + "Edit inputs" form + per-window results). Two providers registered:

- `pe_ce_ratio_diagonal` — 4-leg PE/CE ratio diagonal with averaging entries (`docs/prd/pe-ratio-diagonal-strategy.md`, `docs/prd/admin-strategies-dashboard.md`).
- `pe_ce_ratio_spread_1x2` — weekly 1:2 calendar ratio on PE and CE, enter on a chosen weekday 09:30 IST, exit next Monday 15:00 IST (`docs/prd/pe-ce-ratio-spread-1x2.md`). Reuses the diagonal's window shape so the dashboard components render it unchanged.

Adding a strategy = a provider in `registry.py`, a cached path in `service.py` if it needs the settle-once cache, and (if its inputs differ) a branch in the config form. Per-provider design/assumptions live in each strategy's PRD.

### Payments (`backend/payments/`)

The only modular package in the backend — every other feature area is flat (`server.py` for routes, `db/queries.py` for all SQL). Handles Razorpay Standard Checkout for paid subscription plans: order creation, signature verification/activation, and a pull-based reconciliation cron. SQL still stays centralized in `db/queries.py`, matching the rest of the codebase — this package holds routes, business-logic orchestration, and the Razorpay SDK wrapper, nothing else.

Registered as a **Blueprint factory**, not a module-level `Blueprint`: `create_payments_blueprint(require_login, require_role, current_user)` takes those three as arguments because they're defined in `server.py` itself, and importing them at `payments/routes.py`'s module-load time would be a circular import. `server.py` passes its own already-defined versions in at registration (`app.register_blueprint(create_payments_blueprint(...))`); `payments/` never imports from `server.py`.

`POST /api/payments/reconcile` is the one route in this codebase that doesn't use session-cookie auth at all — it's called by an external cron (no browser, no session), so it checks a static shared-secret header (`X-Cron-Secret`) instead. See `docs/apis.md`'s Payments section and `docs/prd/razorpay-subscription-billing.md` for the full request/response shapes and the reasoning behind that decision (a service-account/session-based alternative was considered and rejected as equivalent trust with more machinery).

Full mechanics, schema, and decision history: `docs/prd/razorpay-subscription-billing.md`.

## 3. Frontend architecture

React 18 SPA, Vite + `vite-plugin-pwa` (auto service worker, `NetworkFirst` for `/api/*` with a 5s timeout fallback to cache). No CSS framework — colocated `.css` files.

- **State**: TanStack Query v5 for all server state (no manual fetch/`useEffect`); Zustand for auth (`store/authStore.js` — `{user, ready}`) and, as of this session, for cross-component price-key coordination (`store/priceKeysStore.js`, see §6).
- **API layer**: `src/api/client.js` — single axios instance, `baseURL = VITE_API_URL || '/api'`, `withCredentials: true`, error interceptor normalizes failures to `{ok: false, error}` instead of throwing. Per-domain modules (`auth.js`, `games.js`, `prices.js`, `trades.js`, `settings.js`) wrap individual endpoints.
- **Routing**: React Router v7 — `/` → `/dashboard`, `/dashboard`, `/trades`, `/games`, `/games/:id`, catch-all → `/dashboard`.
- **Auth gate** (`App.jsx` via `useMe`): `Landing` if not logged in → `SetupWizard` if `!user.setup_done` → full shell (nav + routes) otherwise. Subscription gate via `user.subscription_valid`.
- **Screens**: `Dashboard` (overview home — active-trades count, monthly report summary, refer-and-earn promo, games teaser), `Trades` (recommendations, P&L, instrument search — formerly the Dashboard screen), `Games` (paper-trading games list) + `GameDetail`, `Landing`, `SetupWizard`.
- **Key components**: `TickerStrip` (live index prices in the header, polls the shared price query), `MainNav` (top nav + `SettingsDrawer` trigger), `SettingsDrawer` (profile/broker/account tabs).

## 4. Environments & deployment

Three environments, each with its own dotenv file (`backend/.env.<FLASK_ENV>`, loaded via `load_dotenv(f".env.{FLASK_ENV}")`, `server.py:12-13`) and its own Vite mode (`frontend/.env.<mode>`). Full day-to-day detail is in root `CLAUDE.md`'s Environments section; this is the architectural summary.

| | production | staging | dev |
|---|---|---|---|
| `FLASK_ENV` | `production` | `staging` | `dev` |
| Frontend hosting | S3 `edgevest-frontend` + CloudFront `EN3ECQGE4B933` → `edgevest.in`/`www.edgevest.in` | S3 `edgevest-frontend-staging` + CloudFront `E3P4LNBWP838MK` → `staging.edgevest.in` | S3 `edgevest-frontend-dev` + CloudFront `E1JHFOPTMLOMJT` → `dev.edgevest.in` |
| Backend hosting | EC2 behind nginx (`api.edgevest.in`), systemd `edgevest-web.service` (gunicorn) + `edgevest-poller.service` | reserved, **not deployed** — intended as a true prod-replica once given a real backend server | the developer's own laptop, exposed as `dev-api.edgevest.in` (DNS A record → `127.0.0.1`) |
| Cookie security | strict — `Secure=True`, `SameSite=None`, `Domain=.edgevest.in` | strict (same) | relaxed — `Secure=False`, `SameSite=Lax`, `Domain=None` (`server.py:34`, `_PROD = FLASK_ENV != "dev"`) |

All AWS resources live in account `604048703942`, CLI profile `default` (a separate `Chalo-ReadOnlyAccess-*` SSO profile also exists on dev machines for an unrelated project). ACM certs for CloudFront are requested in `us-east-1` regardless of S3 bucket region (`ap-south-2`). No Route53 zone for `edgevest.in` exists in this AWS account — DNS is managed externally.

**Frontend deploys are versioned, not a flat overwrite** (`frontend/deploy/deploy.sh`, added `v5.0`): each deploy builds and uploads `dist/` to its own S3 prefix (`s3://<bucket>/releases/<release-id>/`, `release-id` defaulting to `git describe --tags --always --dirty`), then repoints that environment's CloudFront distribution's `OriginPath` at the new prefix and invalidates `/*`. Nothing previously deployed is ever overwritten, so rollback is just repointing `OriginPath` at an older release (`deploy.sh rollback <env> <release-id>`) — no rebuild, no reupload. All three buckets were migrated onto this pattern at `v5.0`; the old flat-root deploy layout (loose `index.html`/`assets/`/`icons/` at the bucket root) was retired and deleted from all three at the same time. See `docs/release-checklist.md` for the full release procedure.

Prod deployment topology (`backend/deploy/nginx.conf`): nginx reverse-proxies `api.edgevest.in` → `127.0.0.1:5555` (gunicorn), passing `X-Forwarded-Proto`/`X-Real-IP`, consumed by Flask's `ProxyFix` middleware so `url_for(_external=True)` generates correct `https://` URLs. `edgevest-web.service` and `edgevest-poller.service` both run as systemd units under user `ubuntu`, `WorkingDirectory=/home/ubuntu/edgevest/backend`, each loading `.env.production` via `EnvironmentFile=/home/ubuntu/edgevest/backend/.env.production` (fixed 2026-08-23 — `edgevest-web.service` previously pointed one directory too shallow, at `/home/ubuntu/edgevest/.env.production`; if the prod server's actual installed unit file still has the old path, it needs to be redeployed there too, not just fixed in this repo).

### `dev`-specific architecture notes

- `npm run dev` (Vite dev server, `localhost:5173`) routes API calls through Vite's own dev-server proxy (`vite.config.js`, `/api`,`/auth`,`/logout` → `http://localhost:5555`), same-origin from the browser's perspective — `vite.config.js` overrides `VITE_API_URL` to relative `/api` specifically when Vite's `command === 'serve'`. This is the only fully-working local login path.
- `npm run build:dev` (deployed to `dev.edgevest.in`) instead uses the absolute `VITE_API_URL=http://dev-api.edgevest.in:5555/api` from `.env.dev`, calling the laptop backend directly by its public DNS name. Must be accessed via `http://`, not `https://` — CloudFront's `ViewerProtocolPolicy` is `allow-all` specifically to permit this, since the backend has no TLS.
- That direct `dev.edgevest.in → dev-api.edgevest.in` path **cannot fully authenticate**: Chrome's Private Network Access (PNA) policy blocks any `fetch`/`XHR` from a public-address-space page into a loopback target unless the page itself is a secure context (HTTPS). It does not block top-level navigations, so the OAuth handshake itself completes, but every subsequent API call is blocked.
- Future plan (not started): deploy `dev` and `staging` to two separate real servers once the app grows further — off loopback, PNA/mixed-content/cross-site-cookie issues all disappear, and dev's relaxed cookie settings may no longer be needed.

## 5. Auth architecture

Google OAuth 2.0, **server-side authorization-code flow via Authlib** (`authlib.integrations.flask_client.OAuth`) — not Google's client-side JS SDK. The frontend's "Sign in with Google" control is a plain `<a href>` link to `/auth/google`; no JS ever talks to Google directly, so Google Cloud Console's "Authorized JavaScript origins" field is irrelevant here — only "Authorized redirect URIs" matters.

Flow: `/auth/google` → `google.authorize_redirect(redirect_uri, ...)` (redirect_uri built dynamically via `url_for("auth_callback", _external=True)`, reflecting whatever scheme/host/port the incoming request actually used) → Google consent → `/auth/callback` → `google.authorize_access_token()` → `upsert_user()` → `session["user"] = user`.

**Dynamic post-login/logout redirect** (added this session, `server.py`): rather than a single static `FRONTEND_URL`, the frontend's `authUrl(path)` helper (`client.js`) appends `?next=<current origin>` to every login/logout link. `/auth/google` validates `next` against `_CORS_ORIGINS` and stashes it in session; `/auth/callback` consumes it via `_post_auth_redirect()`. Falls back to the static `FRONTEND_URL` if `next` is missing/untrusted. This lets one backend process correctly serve multiple frontend origins (e.g. dev's Vite server and its CloudFront bundle) without hardcoding one.

Session cookie config (`server.py:34-38`) varies by `_PROD` flag (see §4's table) but always: `HTTPONLY=True`, 30-day `PERMANENT_SESSION_LIFETIME`.

## 6. Known architectural quirks / tradeoffs

- **`dev`'s relaxed cookies are a loopback-only workaround**, not a general pattern — `SameSite=Lax`/`Secure=False` only works because `npm run dev`'s proxy keeps everything on the same "site" (`localhost`, cookie matching ignores port). It would not be safe or sufficient once the backend moves to a real server.
- **`staging` has no backend yet, even though its frontend is now live** — `staging.edgevest.in` serves a real build (`releases/v5.0`, same pattern as prod/dev) as of `v5.0`, but there's still no backend server behind it — API calls there have nowhere to go until one is stood up.
- **PNA blocks `dev.edgevest.in`'s direct backend calls** — see §4; this is a browser platform restriction, not fixable via CORS/backend config, only by adding real TLS to the loopback-exposed backend.
- **Price polling was consolidated this session** — `TickerStrip`, `Trades` (formerly `Dashboard`, twice), and `GameDetail` (twice) each used to run independent `/api/prices` polls. Now all funnel through one shared TanStack Query in `hooks/usePrices.js`, keyed by the *union* of every mounted consumer's needed instrument keys (tracked in the new `store/priceKeysStore.js` Zustand store, updated via `useEffect` per consumer). `useRecPrices` in `hooks/useTrades.js` is now just an alias for `useTrackedPrices`, kept for call-site compatibility. Backend's `POST /api/prices` always returns `_spot` regardless of the `keys` payload, which is what makes the union-based single-query approach work — one request satisfies both the global ticker and any screen-specific instrument prices.
- **Prod backend has a hardcoded fallback secret in `config.py`** (`UPSTOX_ACCESS_TOKEN` default value, `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` are always hardcoded, not env-driven) — pre-existing, not touched this session, worth flagging for anyone doing a security pass.
- **The payments reconciliation cron (`POST /api/payments/reconcile`) has no scheduler wired up yet** — the endpoint exists and works, but no crontab entry, systemd timer, or other scheduled caller was found anywhere in this repo as of 2026-08-24. Confirm whether it's configured directly on the EC2 box outside version control before assuming reconciliation is actually running in prod.
- **Reconcile has no guard against concurrent self-overlap** — if two invocations of `POST /api/payments/reconcile` ever ran at the same time, two genuinely-duplicate stale orders for the same user+plan could both pass the "is this already covered?" check before either commits its subscription activation, resulting in both being activated instead of one activated and one refunded. No locking exists against this; it's a scheduling-discipline requirement (don't let the cron interval be shorter than a single run can take) rather than something enforced in code. See `docs/prd/razorpay-subscription-billing.md` Open questions.
