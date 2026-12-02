# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Drishti is a live NSE market signal agent. It polls Upstox every 5 seconds during market hours, detects technical indicator crossings (Supertrend, EMA, RSI), sends Telegram alerts with optional trade suggestions, and maintains a full OHLCV history via Upstox's History V3 API.

Feature PRDs (design docs written before/alongside a nontrivial new feature) live in `docs/prd/` at the repo root — check there for design context (schema decisions, non-goals, open questions) before building analysis or extensions on top of an existing feature.

## Setup

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python poller.py init        # create DB tables (includes ticks table)
python poller.py bootstrap   # seed full OHLCV history (~5–10 min)
```

## Commands

```bash
python poller.py live               # start live poller (market hours only, runs EOD tasks at 16:00)
python poller.py live --force       # skip holiday/hours check — for testing outside market hours
python poller.py bootstrap          # seed all symbols, all timeframes
python poller.py bootstrap RELIANCE # seed one symbol
python poller.py sync               # manual EOD sync (normally auto-triggered by poller at 16:00)
python poller.py verify             # check row counts and detect gaps
python poller.py init               # (re-)create all tables, idempotent
```

## Daily Lifecycle (live poller)

```
Startup      holiday check → expiry cache refresh → load triggers → wait for market open (no morning brief / pre-market analysis — removed 2026-09-22)
09:15–15:30  poll every 5s: store LTP ticks → run triggers → alert on crossing → build 1h candles at :15 boundary
15:30        stop polling
16:00        full Upstox sync + tick cleanup + expiry cache refresh → exit (no EOD brief — removed 2026-09-22)
```

## Architecture

### Config
**`config.py`** — single source of truth. `SYMBOLS`, `TIMEFRAMES`, `TRIGGERS`, `UPSTOX_INSTRUMENT_KEYS`, Telegram credentials, poll intervals, cooldown settings. To add a trigger: append to `TRIGGERS` list — no code change needed.

### Database (`db/`)
**`db/init_db.py`** — `get_connection()`, table creation, `TF_TABLE` mapping. Tables: `candles_1h/1d/1wk/1mo`, `sync_log`, `ticks`, `recommended_trades`.

**`db/queries.py`** — only file with SQL. Key functions:
- `upsert_candles(symbol, tf_key, df)` — write OHLCV, uses INSERT OR REPLACE
- `get_candles(symbol, tf_key, limit)` — returns ascending DataFrame with tz-aware timestamps
- `write_ticks(symbol_ltps: dict)` — write {symbol: ltp} at current UTC second to `ticks` table
- `get_ticks(symbol, start_utc, end_utc)` — read ticks in a time window
- `cleanup_ticks(days_to_keep=7)` — delete old ticks
- `open_recommended_trade(trigger_name, symbol, entry_level, entry_ltp, entry_time, exit_level, pe_strike, expiry_str, fut_lots, pe_lots, entry_fut_price, entry_pe_price, parent_trade_id)` — record a new open trade; lot sizes and leg prices snapshotted at entry
- `get_open_recommended_trade(symbol, entry_level)` — return the open trade at a given level, or None
- `get_all_open_recommended_trades(symbol)` — all open trades for a symbol (status='open')
- `get_trade_chain(trade_id)` — all trades in the rollover chain (root → latest), ordered by entry_time; walk parent_trade_id links
- `close_recommended_trade(trade_id, exit_ltp, exit_time, exit_fut_price, exit_pe_price)` — mark as exited; leg prices optional (NULL until fut/options polling added)
- `roll_recommended_trade(trade_id, exit_ltp, exit_time, new_expiry_str, new_pe_strike, ...)` — mark current as 'rolled', open replacement row with parent_trade_id linking back; use at monthly expiry

### Data Pipeline (`bootstrap/`, `sync/`)

Two separate Upstox APIs for two separate jobs, confirmed 2026-09-23 (their Historical Candle API is
documented to never include the current trading day, no matter how long after close you ask — not a
publish delay, by design):

**`bootstrap/upstox_loader.py`** — `fetch_historical()` (shared by bootstrap and sync, via Upstox's
History V3 API, `live/upstox_client.get_historical_candles`) backfills/corrects everything **older**
than today. Chunks requests per Upstox's per-timeframe lookback caps (30 days for 1m/5m/15m, 91 days
for 1h, ~10 years for 1d, no cap for 1wk/1mo), normalises to UTC, and drops an in-progress last candle
via `_is_incomplete_last_candle()` (fixed 2026-09-23 for `1d`: was dropping every same-day candle
regardless of time, not just while still genuinely mid-session — now only "incomplete" until
`MARKET_CLOSE_IST` on that same date). `fetch_intraday()` (new) fills in **today specifically**, via
the separate Intraday Candle Data V3 API (`live/upstox_client.get_intraday_candles`,
`UPSTOX_INTRADAY_TF_MAP`) — the one gap `fetch_historical()` structurally can never close. Covers
`1m`/`5m`/`15m`/`1h`/`1d` only (that endpoint has no `weeks`/`months` unit); `1wk`/`1mo` stay
historical-only.

**`sync/daily_sync.py`** — `sync_symbol()` calls both, back to back, per timeframe: `fetch_historical()`
for the gap-fill (from `get_latest_ts()` minus `SYNC_RECHECK_DAYS=2`, through today — never actually
returns today, that's expected), then `fetch_intraday()` for today's own data. Both upsert into the
same tables, so every downstream reader (games, monthly reports, strategies) just reads `candles_1d`
etc. normally and gets complete, correct same-day data. Called only at 16:00 by the poller (not at
startup — see `live/poller.py`'s `_run_startup_tasks()`).

**Known limitation**: `utils/verify_db.py`'s diff-based `check_gaps()` cannot detect a single missing ad-hoc special session sitting between two otherwise-normal trading days (a diff of ~3 days across a weekend still looks like a normal weekend gap even with a day silently missing inside it — this is exactly how NSE's one-off Sunday, 2026-02-01 Union Budget session went undetected under yfinance). Correctness here rests on the data provider actually having every session, not on `verify_db` catching gaps after the fact — one motivation for using Upstox (a direct exchange feed) over yfinance.

### Live Polling (`live/`)
**`live/poller.py`** — main loop. Orchestrates all startup/EOD tasks and the 5s poll cycle. Invoked via `backend/poller.py live` (the top-level CLI dispatcher — `bootstrap`/`sync`/`verify`/`init`/`live`/`analysis` — not to be confused with this file of the same base name).

**`live/upstox_client.py`** — `get_ltp(instrument_keys)` via Upstox Python SDK. Singleton API client. Returns `{instrument_key: float}`. Instrument keys use pipe format (`NSE_INDEX|Nifty 50`); equities use ISIN not trading symbol.

**`live/tick_store.py`** — writes LTP ticks to DB on every poll. Call `init(ikey_to_name)` once at startup, then `record(prices)` each cycle.

**`live/candle_builder.py`** — at each 1h candle close (:15 IST boundary), aggregates ticks in the window → OHLCV → upserts to `candles_1h`. Skips if fewer than 3 ticks or tick coverage < 50% of window (keeps existing candle data in that case).

**`live/intraday_sync.py`** — `HourlyCandleWatcher`: fires `should_sync()` once per hour at :15 IST. Still used for the watcher timing logic; the candle-provider startup sync has moved to `daily_sync`.

**`live/triggers.py`** — trigger classes. `build_trigger(cfg, symbol)` instantiates from config. All triggers inherit `BaseTrigger` which handles cooldown (`cooldown_minutes` in config) and trade suggestion dispatch. Types:
- `SupertrendCrossTrigger` — LTP crosses Supertrend line
- `EmaCrossTrigger` — LTP crosses EMA line (optional `direction: UP/DOWN` filter)
- `RsiThresholdTrigger` — RSI crosses below `below` or above `above`
- `ConfluenceCrossTrigger` — cross + multiple confirm conditions (AND-gated)
- `Nifty500MultipleTrigger` — LTP crosses UP through 500-multiple → entry signal; LTP drops `exit_distance` pts from entry → exit signal. Uses `recommended_trades` DB for dedup and exit tracking. `check()` can return a list of signals (entry + exit can fire same tick). Does NOT use `BaseTrigger._signal()` — builds signal dicts directly in `_make_signal()`.

**`live/signal_engine.py`** — pure indicator compute functions (`compute_supertrend`, `compute_ema`, `compute_rsi`). Each returns the indicator value plus last candle close (used to initialise crossing baseline so gap-down/up scenarios fire immediately on first tick).

**`live/alert.py`** — Telegram dispatcher. `send_alert(signal)` sends one signal message then one message per trade suggestion. Uses HTML parse mode.

**`live/expiry.py`** — `ExpiryCache` fetches NSE option expiry dates from Upstox `OptionsApi`, one live `get_option_contracts()` call per symbol. `expiry_cache.pick(symbol, type, index)` returns a `date`. Types: `"weekly"`, `"monthly"`, `"quarterly"`. On a failed call (confirmed 2026-10-02 prod: a Cloudflare 504 hit NIFTY50 only, leaving its chain capture silently dead for a day — see `docs/release-checklist.md`'s `v7.7.19`), falls back to `fo_instruments.get_expiry_buckets()` — the bulk instrument file's own expiry data — instead of caching empty buckets. `live/poller.py` loads `fo_instruments` before `expiry_cache` at both startup and EOD so that fallback always has fresh data.

**`live/trade_suggestions.py`** — trade suggestion templates. Each template function takes `(ltp, symbol, params)` and returns a trade dict with `title`, `legs`, `rationale`. Templates:
- `nifty_pe_cal_qtrly` / `nifty_pe_cal_monthly` / `nifty_pe_cal_weekly_to_monthly` — PE calendar spreads
- `nifty_500_short_entry` — entry trade for 500-multiple strategy: SELL fut + SELL PE. Returns private keys `_pe_strike`, `_expiry_str`, `_exit_level` that `Nifty500MultipleTrigger` extracts for DB storage before sending the signal.
- `nifty_500_short_exit` — exit trade: BUY fut + BUY PE back. Params come from the `recommended_trades` DB row merged with config params (so fut_lots/pe_lots are still config-driven).

**`live/chain_triggers.py`** — option-chain triggers (`config.CHAIN_TRIGGERS`). `run_chain_triggers()` is called by the poller right after each 1-min `option_chain_capture.run_capture()` (both in one background thread, `live/poller._run_chain_cycle_safe()`; 5-min until 2026-12-02 — table still named `option_chain_5m`; days older than 7 are thinned to 5-min snapshots at 16:00 by `queries.thin_option_chain_snapshots()`); on fire it creates a DRAFT trade (`add_manual_trade(status="draft")`, no margin until published) and sends a "🎯 Trigger Fired" Telegram alert (`alert.send_chain_trigger_alert`) stating whether a draft is linked (with its code) or not (with the error) — once per trigger/side/day. Type `calendar_ratio_credit`: BUY `near_lots` @ K1 on the nearest expiry with DTE > `min_dte` and SELL `far_lots` @ K2 on the next expiry, fires when `far_lots*far_ltp − near_lots*near_ltp > min_credit_pts` (or `max_debit_pts = N` for a "near − far×lots under N" debit rule — same as credit > −N). `itm_points` / `far_strike_offset` shape K1/K2. Futures price is read live from Upstox (`fo_instruments.nifty_front_fut()` + `get_ltp`), not from the DB. One draft per trigger per side per IST day via table `chain_trigger_fires`. Config: 6 `calendar_ratio_credit` triggers (`config._calendar_ratio_trigger(name, itm_points, ...)`) sweeping `itm_points` 400/300/200/100/0/-100 (ITM 400 down to OTM 100), each independent (`NIFTY_CE_ITM400_RATIO_DIAG_1X2` ... `NIFTY_CE_OTM100_RATIO_DIAG_1X2`); plus a second type, `pe_ratio_diagonal_credit` (`config._pe_ratio_diagonal_trigger()`) — the 4-leg 1:2:1:2 PE ratio diagonal (same shape as `analysis/nifty_pe_ratio_diagonal_*`, reuses its `resolve_expiry_triplet()`/`SIDE_CONFIG` directly), one entry `NIFTY_PE_RATIO_DIAG_4LEG_400`, fires on `credit > 5` (rarely — real data prices this ratio as a debit). Full design: `docs/prd/option-chain-calendar-ratio-trigger.md`. Third type, `vertical_ratio_credit` (added 2026-11-15, `config._vertical_ratio_trigger()`): same-expiry 1:2 vertical (BUY 1 @ E∓N, SELL 2 @ E∓(N+500), next calendar month's monthly expiry, E = 100-multiple nearest the snapshot's spot, not the future), fires at credit ≥ 15 with both legs' OI ≥ 50,000, conviction LOW/MEDIUM/HIGH at 15/20/25 stamped in the draft note and the Telegram alert; three triggers `NIFTY_VERT_1X2_{800_1300,900_1400,1000_1500}`, PE+CE each. Design + evidence: `docs/prd/vertical-ratio-credit-trigger.md`. Fourth type, `diagonal_debit_conviction` (`config._diagonal_debit_trigger()`, trigger `NIFTY_DIAG_1X3_1000`): the Month Diagonal 1:3 (SELL 1 @ S next month, BUY 3 @ S∓1000 month after) scanned over strikes ITM 200 … OTM 500 around spot, lowest liquid debit wins, fires if < 200 (HIGH < 120, MEDIUM < 180, LOW < 200), once per side per day — `docs/prd/diagonal-debit-conviction-trigger.md`. NOTE: it fires on nearly every day on both sides (replay over the stored chain). The same type (signed `near_qty`/`far_qty`, conviction as debit thresholds) also drives `NIFTY_B1S4_FAR_2000` (Buy 1 @ S, SELL 4 @ S∓2000; fires on credit > 25: LOW 25–50, MEDIUM 50–75, HIGH 75+). **Multi-fire (2026-11-17):** the vertical and diagonal conviction triggers fire for EVERY qualifying strike and again when a strike's conviction rises (`chain_trigger_signals`, `_fire_chain_signal()`); no once-per-side-per-day cap on those. **Draft hygiene (2026-11-15):** every trading morning, as the first step of the poller's 09:00 pre-market tasks (`_run_market_open_game_tasks()` → `live/poller._cleanup_old_chain_drafts()`, so it also runs on a late restart and in the pre-market wait loop's per-day recheck; trading days only; `queries.delete_stale_chain_drafts` — never touches hand-authored drafts or published trades); `GET /api/recommendations/drafts` rows carry `chain_trigger` + `conviction` for the Draft Strategies panel's filters. NOTE: `config.TRIGGERS` (per-tick alert triggers) is intentionally empty since 2026-09-22; `_build_all_triggers()` still polls every `SYMBOLS` entry so the poller keeps running.

**`live/holidays.py`** — `is_trading_day(date)` and `check_or_exit()` using BSE (XBOM) calendar from `exchange-calendars`. BSE and NSE share the same holiday schedule.

**Telegram messages sent today (2026-09-22):** only the recommendation-level alerts in `live/alert.py` — New Trade (on publish), New Adjustment, Trade Exited — plus the option-chain "Trigger Fired" alerts (`CHAIN_TRIGGERS`) and per-tick trigger alerts if any `TRIGGERS` entry is added back (currently none). The morning brief, 08:30 pre-market analysis, EOD brief (`live/briefing.py`, deleted) and the account-level entry/exit/auto-exit alerts were removed 2026-09-22. `live/daily_analysis.py` remains only for manual use (`python poller.py analysis [--print]`); the poller no longer runs it.

## Strategies (`backend/strategies/`)

Admin Strategies dashboard backend (Flask Blueprint via factory, same pattern as `payments/`): `registry.py` (provider registry — `pe_ce_ratio_diagonal`, `pe_ce_ratio_spread_1x2`), `service.py` (settle-once window cache in `strategy_backtest_windows`, per-strategy inputs in `strategy_configs`; bump the cache-key version when a provider's window computation changes so stale rows are never read), `routes.py` (`/api/strategies*`, admin-only). Compute lives in flat scripts in `backend/analysis/` (`nifty_pe_ratio_diagonal_*`, `nifty_ratio_spread_1x2_backtest.py`) that `registry.py` imports via a `sys.path` insert. Docs: `docs/prd/admin-strategies-dashboard.md`, `docs/prd/pe-ratio-diagonal-strategy.md`, `docs/prd/pe-ce-ratio-spread-1x2.md`; routes in `docs/apis.md`.

## Payments (`backend/payments/`)

Razorpay Standard Checkout for paid subscription plans — the one modular package in the backend (everywhere else is flat: `server.py` for routes, `db/queries.py` for all SQL). Registered into `server.py` as a Blueprint via a factory (`create_payments_blueprint`), not a module-level `Blueprint`, since `require_login`/`require_role`/`current_user` live in `server.py` and importing them at this package's module-load time would be circular — `server.py` passes them in at registration instead.

- `routes.py` — six routes: `POST /api/billing/create-order`, `POST /api/billing/verify-payment` (session auth), `POST /api/payments/reconcile` (cron-only, shared-secret `X-Cron-Secret` header instead of a session, sweeps every stale order), `POST /api/payments/<order_id>/reconcile` (admin, same check/activate/refund logic for one order — the Payments UI's per-row "Refresh" button), `GET /api/payments` (admin, all orders any status), `GET /api/payments/flagged` (admin, `duplicate_refunded` only).
- `service.py` — orchestration (`get_or_create_order`, `verify_and_activate`, `reconcile_pending_orders`, `reconcile_order_by_id`); no Flask/HTTP concerns. The cron sweep and the single-order admin check share one `_reconcile_order()` helper — the actual "ask Razorpay, then activate or refund" logic exists in exactly one place.
- `razorpay_client.py` — the only file that calls the `razorpay` SDK directly.
- SQL stays in `db/queries.py` per the project-wide convention — this package never touches SQL itself.

Unrelated to Drishti/the poller — this is billing for the client-facing product, sharing only the same Flask process and SQLite file. Full mechanics, schema, and decision history (including why `/api/payments/reconcile` uses a shared secret instead of a service account, and the renewal-vs-duplicate-payment dedup logic): `docs/prd/razorpay-subscription-billing.md`. Route/response shapes: `docs/apis.md`. Table schema: `docs/schema.md`.

## Games — daily NIFTY prediction automation (`live/poller.py`)

Two `price_prediction` games (existing `games` table/type, `/api/games*` routes, frontend UI — none of
that is games-automation-specific) run every trading day with zero admin interaction. Entries close
15min *before* the moment they're protecting, as a safety margin against a last-second sure-thing entry
— open-game at `GAME_NIFTY_OPEN_ENTRY_CUTOFF_IST` = 09:00 (15min before `MARKET_OPEN_IST`'s 09:15),
close-game at `GAME_NIFTY_CLOSE_ENTRY_CUTOFF_IST` = 15:00 (15min before NIFTY's real/effective close at
15:15, confirmed by the user — deliberately **not** `MARKET_CLOSE_IST`'s 15:30). The 09:00 cutoff is a
genuinely new hook point in `run_live()`: `_wait_until(9, 0)` (previously unused) fires before
`wait_for_market_open()`, so game tasks run ~15min earlier than market-open itself. That call only fires
once per process lifetime, so `wait_for_market_open()` **also** rechecks the 09:00 cutoff on every loop
iteration (2026-09-24 fix) — otherwise a process still sitting in that loop when a *new* day's own 09:00
arrives (e.g. after a late restart the previous evening correctly skipped a not-yet-due game) would never
get another chance to fire it, leaving that day's open-game stuck active. Same shape as that loop's
pre-existing `is_trading_day()` recheck. General principle for any future poller schedule logic: memory
`feedback_poller_recurring_schedule_design`. Neither game is
resolved until 16:00, after the Upstox EOD sync — `candles_1d`'s `open`/
`close` columns for today don't exist any earlier than that sync, so both games are graded from the
same one candle fetch for consistency, not an approximate live-LTP snapshot for the open. The EOD
resolve step verifies the fetched candle's date actually matches today before using it — a real bug
(`bootstrap/upstox_loader.py`'s `_is_incomplete_last_candle()` dropped every same-day 1d candle
regardless of time, not just games-specific, see its own docstring) meant `candles_1d` could be a full
day stale even right after the EOD sync ran; both games now correctly stay unresolved rather than
silently grading against stale data when that happens. Resolving both immediately creates the next
trading day's open-game. One winner per game,
paid only if within `GAME_NIFTY_{OPEN,CLOSE}_WIN_THRESHOLD` points of the actual value (`config.py`) —
`resolve_game()`'s new optional `win_threshold` param, `None` everywhere else so manual admin games are
unaffected. `games.auto_kind` (`nifty_next_open` / `nifty_today_close`) plus `get_active_auto_game()`
(still open for entries) / `get_closed_auto_game()` (entries locked, awaiting EOD resolve) let the
automation find its own pending game at each stage without touching an admin-created one. Runs inside
the poller's already-24/7 process (`Restart=always` + `wait_for_market_open()` idling) — no separate
cron/systemd unit; manual trigger for testing/recovery: `poller.py games open|cutoff|eod`. Full design:
`docs/prd/nifty-daily-prediction-games.md`.

## Key Conventions

- Symbols stored as `name` field (e.g. `"RELIANCE"`); Upstox instrument key resolved via `UPSTOX_INSTRUMENT_KEYS[name]`.
- All DB timestamps are ISO-8601 UTC strings; `get_candles()` returns tz-aware `pd.Timestamp`. Ticks stored as `"YYYY-MM-DDTHH:MM:SSZ"` — use this exact format for comparisons.
- `upsert_candles` uses INSERT OR REPLACE — safe to run multiple times.
- NSE 1h candles start/end at `:15` past each hour (09:15, 10:15, ... 15:15). The 15:15–15:30 partial window is not built into a candle.
- Instrument keys use pipe format (`NSE_INDEX|Nifty 50`) in config and code; Upstox SDK responses use colon format (`NSE_INDEX:Nifty 50`) — `upstox_client.py` normalises back to pipe.
- Trigger cooldown: `_signal()` in `BaseTrigger` returns `None` if within cooldown window — subclass `check()` methods already propagate this correctly.
- 1d indicators (EMA20, ST) use yesterday's closed candles during the trading day — this is correct behaviour. The EMA line is fixed intraday; live LTP is compared against it every 5s.
- Tick-built 1h candles have `volume=NULL`. The 16:00 Upstox sync overwrites them with official OHLCV including volume.
