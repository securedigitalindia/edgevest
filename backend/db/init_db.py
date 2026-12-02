# ============================================================
#  Drishti — db/init_db.py
#  Creates the SQLite database and all tables.
#  Safe to re-run — uses CREATE TABLE IF NOT EXISTS.
# ============================================================

import sqlite3
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from config import DB_PATH, TIMEFRAMES, SYMBOLS


def _open_connection() -> sqlite3.Connection:
    """Open a fresh SQLite connection with standard settings."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class _RequestScopedConn:
    """
    Proxy that delegates all sqlite3.Connection calls to the underlying
    connection but turns .close() into a no-op.  The real close happens
    via Flask's teardown_appcontext so the connection lives for the whole
    request and is shared by every DB function called during that request.
    """
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def close(self):
        pass  # intentional no-op — Flask teardown closes it

    def __getattr__(self, name):
        return getattr(self._conn, name)


def get_connection():
    """
    Return a SQLite connection.

    Inside a Flask request context  → returns a cached per-request connection
      (one connection shared by all DB calls in the same request).  Callers
      may safely call .close() on it — that call is silently ignored; Flask
      closes the real connection after the response is sent.

    Outside Flask (poller, CLI, bootstrap) → returns a plain new connection;
      the caller is responsible for closing it.
    """
    try:
        from flask import g
        if not hasattr(g, '_db'):
            g._db = _open_connection()
        return _RequestScopedConn(g._db)
    except RuntimeError:
        # No active Flask application/request context
        return _open_connection()


def table_name(tf_key: str) -> str:
    """Canonical table name for a timeframe key."""
    return f"candles_{tf_key.replace('1', 'tf1').replace('wk', 'wk').replace('mo', 'mo')}"


# Simpler, readable table names
TF_TABLE = {
    "1m":  "candles_1m",
    "5m":  "candles_5m",
    "15m": "candles_15m",
    "1h":  "candles_1h",
    "1d":  "candles_1d",
    "1wk": "candles_1wk",
    "1mo": "candles_1mo",
}


def _migrate_traders_to_users(conn, cur):
    traders_exists = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='traders'"
    ).fetchone()
    if not traders_exists:
        return

    print("  ⚙  Migrating traders → users…", flush=True)
    conn.execute("PRAGMA foreign_keys=OFF")

    users_cols = {row[1] for row in cur.execute("SELECT * FROM pragma_table_info('users')")}
    if "mobile" not in users_cols:
        cur.execute("ALTER TABLE users ADD COLUMN mobile TEXT")
    if "note" not in users_cols:
        cur.execute("ALTER TABLE users ADD COLUMN note TEXT")

    cur.execute("""
        UPDATE users SET
            mobile = (SELECT t.mobile FROM traders t WHERE t.id = users.trader_id),
            note   = (SELECT t.note   FROM traders t WHERE t.id = users.trader_id)
        WHERE trader_id IS NOT NULL
    """)

    cur.execute("SELECT * FROM pragma_table_info('accounts')")
    accounts_cols = {row[1] for row in cur.fetchall()}

    if "user_id" not in accounts_cols:
        cur.execute("""
            ALTER TABLE accounts RENAME TO accounts_old
        """)
        cur.execute("""
            CREATE TABLE accounts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER REFERENCES users(id),
                broker_id  INTEGER REFERENCES brokers(id),
                account_no TEXT,
                label      TEXT,
                active     INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            INSERT INTO accounts (id, user_id, broker_id, account_no, label, active)
            SELECT a.id,
                   (SELECT u.id FROM users u WHERE u.trader_id = a.trader_id LIMIT 1),
                   a.broker_id, a.account_no, a.label, a.active
            FROM accounts_old a
        """)
        cur.execute("DROP TABLE accounts_old")

    cur.execute("DROP INDEX IF EXISTS idx_accounts_trader_broker")
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_user_broker
        ON accounts (user_id, broker_id)
    """)

    cur.execute("SELECT * FROM pragma_table_info('users')")
    user_col_info = [(row[0], row[1], row[2], row[3], row[4], row[5]) for row in cur.fetchall()]
    has_trader_id = any(row[1] == "trader_id" for row in user_col_info)

    if has_trader_id:
        cur.execute("SELECT id,google_id,email,name,picture,role,mobile,note,active,created_at FROM users")
        user_rows = cur.fetchall()
        cur.execute("ALTER TABLE users RENAME TO users_old")
        cur.execute("""
            CREATE TABLE users (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                google_id   TEXT    NOT NULL UNIQUE,
                email       TEXT    NOT NULL UNIQUE,
                name        TEXT    NOT NULL,
                picture     TEXT,
                role        TEXT    NOT NULL DEFAULT 'client',
                mobile      TEXT,
                note        TEXT,
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL
            )
        """)
        cur.executemany("""
            INSERT INTO users (id,google_id,email,name,picture,role,mobile,note,active,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, user_rows)
        cur.execute("DROP TABLE users_old")
        # Rebuild accounts FK — SQLite updates the FK text to reference the renamed table
        acc_rows = cur.execute("SELECT id,user_id,broker_id,account_no,label,active FROM accounts").fetchall()
        cur.execute("ALTER TABLE accounts RENAME TO accounts_fk_fix")
        cur.execute("""
            CREATE TABLE accounts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER REFERENCES users(id),
                broker_id  INTEGER REFERENCES brokers(id),
                account_no TEXT,
                label      TEXT,
                active     INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.executemany("INSERT INTO accounts VALUES (?,?,?,?,?,?)", acc_rows)
        cur.execute("DROP TABLE accounts_fk_fix")

        # account_trades references accounts — rebuild to fix its FK text
        at_rows = cur.execute(
            "SELECT id,recommended_trade_id,account_id,status,entry_time,exit_time,note FROM account_trades"
        ).fetchall()
        cur.execute("ALTER TABLE account_trades RENAME TO account_trades_fk_fix")
        cur.execute("""
            CREATE TABLE account_trades (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                recommended_trade_id INTEGER REFERENCES recommended_trades(id),
                account_id           INTEGER NOT NULL REFERENCES accounts(id),
                status               TEXT    NOT NULL DEFAULT 'open',
                entry_time           TEXT    NOT NULL,
                exit_time            TEXT,
                note                 TEXT
            )
        """)
        if at_rows:
            cur.executemany("INSERT INTO account_trades VALUES (?,?,?,?,?,?,?)", at_rows)
        cur.execute("DROP TABLE account_trades_fk_fix")

        # account_trade_legs references account_trades — rebuild too
        atl_rows = cur.execute(
            "SELECT id,account_trade_id,action,side,instrument_type,instrument_key,"
            "strike,expiry_str,lots,lot_size,price,ts FROM account_trade_legs"
        ).fetchall()
        cur.execute("ALTER TABLE account_trade_legs RENAME TO account_trade_legs_fk_fix")
        cur.execute("""
            CREATE TABLE account_trade_legs (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                account_trade_id INTEGER NOT NULL REFERENCES account_trades(id),
                action           TEXT    NOT NULL,
                side             TEXT    NOT NULL,
                instrument_type  TEXT    NOT NULL,
                instrument_key   TEXT,
                strike           REAL,
                expiry_str       TEXT,
                lots             INTEGER NOT NULL DEFAULT 1,
                lot_size         INTEGER NOT NULL DEFAULT 0,
                price            REAL,
                ts               TEXT    NOT NULL
            )
        """)
        if atl_rows:
            cur.executemany("INSERT INTO account_trade_legs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", atl_rows)
        cur.execute("DROP TABLE account_trade_legs_fk_fix")

    cur.execute("DROP TABLE IF EXISTS traders")
    conn.execute("PRAGMA foreign_keys=ON")
    print("  ✓  Migration complete", flush=True)


def init_db():
    """Create all tables and indexes. Idempotent."""
    conn = get_connection()
    conn.execute("PRAGMA journal_mode=WAL")   # set once at creation/migration time
    cur = conn.cursor()

    _migrate_traders_to_users(conn, cur)

    for tf in TIMEFRAMES:
        tbl = TF_TABLE[tf["key"]]

        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {tbl} (
                symbol      TEXT    NOT NULL,
                ts          TEXT    NOT NULL,
                open        REAL,
                high        REAL,
                low         REAL,
                close       REAL,
                volume      REAL,
                oi          REAL,
                PRIMARY KEY (symbol, ts)
            )
        """)

        cur.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{tbl}_sym_ts
            ON {tbl} (symbol, ts DESC)
        """)

        # Migrate: add oi to candle tables that pre-date this column (Upstox
        # history switch — yfinance never provided open interest)
        existing_candle_cols = {row[1] for row in cur.execute(f"SELECT * FROM pragma_table_info('{tbl}')")}
        if "oi" not in existing_candle_cols:
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN oi REAL")

        print(f"  ✓  Table ready: {tbl}")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_log (
            symbol      TEXT NOT NULL,
            tf_key      TEXT NOT NULL,
            last_sync   TEXT NOT NULL,
            rows_added  INTEGER DEFAULT 0,
            PRIMARY KEY (symbol, tf_key)
        )
    """)
    print("  ✓  Table ready: sync_log")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticks (
            symbol  TEXT NOT NULL,
            ts      TEXT NOT NULL,
            ltp     REAL NOT NULL,
            PRIMARY KEY (symbol, ts)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_ticks_sym_ts
        ON ticks (symbol, ts DESC)
    """)
    print("  ✓  Table ready: ticks")

    # -------------------------------------------------------
    # option_chain_5m — full option-chain snapshots, every 1 min since
    # 2026-12-02 (5-min before; the name was kept). Analysis dataset
    # (calendar-spread research) + chain-trigger input. Retention: the 16:00
    # EOD tasks thin days older than 7 to the 5-min slots
    # (queries.thin_option_chain_snapshots) — nothing is ever fully deleted.
    # INSERT OR IGNORE only (idempotency guard against poller-restart
    # re-capture of the same 1-min slot), never OR REPLACE.
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS option_chain_5m (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            TEXT    NOT NULL,
            symbol        TEXT    NOT NULL,
            spot_ltp      REAL    NOT NULL,
            expiry_type   TEXT    NOT NULL,
            expiry_rank   INTEGER NOT NULL,
            expiry_date   TEXT    NOT NULL,
            strike        REAL    NOT NULL,
            opt_type      TEXT    NOT NULL,
            ltp           REAL,
            oi            REAL,
            iv            REAL,
            UNIQUE (ts, symbol, expiry_date, strike, opt_type)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_chain_5m_sym_ts
        ON option_chain_5m (symbol, ts DESC)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_chain_5m_strike_expiry
        ON option_chain_5m (symbol, expiry_date, strike, opt_type)
    """)
    # get_merged_cadence_dates()'s SELECT DISTINCT expiry_date WHERE symbol=? AND
    # expiry_type IN (...) had no index covering expiry_type, so SQLite fell back to
    # scanning every row for that symbol (confirmed 2026-09-22: ~4s/call on 1.95M rows,
    # ~29s/cycle across chain_triggers.py's 7 triggers before this index existed).
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_option_chain_5m_sym_type_expiry
        ON option_chain_5m (symbol, expiry_type, expiry_date)
    """)
    print("  ✓  Table ready: option_chain_5m")

    # -------------------------------------------------------
    # strategy_backtest_windows / strategy_configs —
    # backend/strategies/ admin-dashboard framework, see
    # docs/prd/admin-strategies-dashboard.md. Purely additive, no FK to
    # anything else. strategy_backtest_windows caches one settled window's
    # already-computed embed per (strategy, window_start) so repeated
    # requests for old windows never recompute; the newest/still-open
    # window is never written here (always recomputed live).
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_backtest_windows (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            strategy_id   TEXT    NOT NULL,
            window_start  TEXT    NOT NULL,
            payload_json  TEXT    NOT NULL,
            computed_at   TEXT    NOT NULL,
            UNIQUE (strategy_id, window_start)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS strategy_configs (
            strategy_id   TEXT PRIMARY KEY,
            start_date    TEXT NOT NULL,
            params_json   TEXT NOT NULL DEFAULT '{}',
            confirmed_by  TEXT,
            confirmed_at  TEXT NOT NULL
        )
    """)
    print("  ✓  Table ready: strategy_backtest_windows")
    print("  ✓  Table ready: strategy_configs")

    # chain_trigger_fires — one row per (option-chain trigger, side, IST day) that has
    # fired; the UNIQUE key is what enforces "one draft per side per day"
    # (live/chain_triggers.py claims the row BEFORE creating the draft).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chain_trigger_fires (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_name  TEXT    NOT NULL,
            side          TEXT    NOT NULL,
            ist_date      TEXT    NOT NULL,   -- "YYYY-MM-DD" (IST)
            trade_id      INTEGER,            -- the draft recommended_trades.id, NULL until created
            credit_pts    REAL,
            fired_at      TEXT    NOT NULL,   -- ISO-8601 UTC
            UNIQUE (trigger_name, side, ist_date)
        )
    """)
    print("  ✓  Table ready: chain_trigger_fires")

    # chain_trigger_signals — per (trigger, side, IST day, strike, conviction tier): the multi-fire successor used by the
    # vertical / diagonal conviction triggers (a new strike, or a higher conviction on the same strike, fires again).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chain_trigger_signals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_name  TEXT    NOT NULL,
            side          TEXT    NOT NULL,
            ist_date      TEXT    NOT NULL,
            strike_key    TEXT    NOT NULL,
            conviction    TEXT    NOT NULL,
            rank          INTEGER NOT NULL,
            trade_id      INTEGER,
            credit_pts    REAL,
            fired_at      TEXT    NOT NULL,
            UNIQUE (trigger_name, side, ist_date, strike_key, rank)
        )
    """)
    print("  ✓  Table ready: chain_trigger_signals")

    # -------------------------------------------------------
    # recommended_trades — one row per trade (header only)
    # All leg details live in trade_legs.
    # -------------------------------------------------------

    # Detect old schema (had pe_strike column) and migrate before (re)creating
    existing_cols = {row[1] for row in cur.execute(
        "SELECT * FROM pragma_table_info('recommended_trades')"
    )}
    if "pe_strike" in existing_cols:
        _migrate_trades_to_legs(conn, cur)
        existing_cols = set()   # table was recreated — skip migrations below

    # Strip stale account_id column that references accounts_old (breaks FK checks)
    if "account_id" in existing_cols:
        rt_sql = cur.execute(
            "SELECT sql FROM sqlite_master WHERE name='recommended_trades'"
        ).fetchone()
        if rt_sql and "accounts_old" in (rt_sql[0] or ""):
            keep_cols = ["id", "trigger_name", "symbol", "parent_trade_id",
                         "entry_level", "entry_ltp", "entry_time",
                         "exit_level", "status", "exit_ltp", "exit_time",
                         "margin_required", "margin_final"]
            conn.execute("PRAGMA foreign_keys=OFF")
            cur.execute("ALTER TABLE recommended_trades RENAME TO recommended_trades_acct_fix")
            cur.execute("""
                CREATE TABLE recommended_trades (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    trigger_name     TEXT    NOT NULL,
                    symbol           TEXT    NOT NULL,
                    parent_trade_id  INTEGER REFERENCES recommended_trades(id),
                    entry_level      REAL    NOT NULL,
                    entry_ltp        REAL    NOT NULL,
                    entry_time       TEXT    NOT NULL,
                    exit_level       REAL    NOT NULL,
                    status           TEXT    NOT NULL DEFAULT 'open',
                    exit_ltp         REAL,
                    exit_time        TEXT,
                    margin_required  REAL,
                    margin_final     REAL
                )
            """)
            cur.execute(f"""
                INSERT INTO recommended_trades
                SELECT {', '.join(keep_cols)} FROM recommended_trades_acct_fix
            """)
            cur.execute("DROP TABLE recommended_trades_acct_fix")
            conn.execute("PRAGMA foreign_keys=ON")
            existing_cols -= {"account_id"}
            print("  ⚙  Stripped stale account_id from recommended_trades")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS recommended_trades (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_name     TEXT    NOT NULL,
            symbol           TEXT    NOT NULL,
            parent_trade_id  INTEGER REFERENCES recommended_trades(id),

            entry_level      REAL    NOT NULL,
            entry_ltp        REAL    NOT NULL,
            entry_time       TEXT    NOT NULL,

            exit_level       REAL    NOT NULL,
            status           TEXT    NOT NULL DEFAULT 'open',
            exit_ltp         REAL,
            exit_time        TEXT,

            margin_required  REAL,
            margin_final     REAL,
            display_code     TEXT,
            note             TEXT,
            risk_level       TEXT
        )
    """)

    # Add margin/display_code/note/risk_level columns to existing DBs that pre-date this addition
    existing_cols = {row[1] for row in cur.execute(
        "SELECT * FROM pragma_table_info('recommended_trades')"
    )}
    for col, ddl in [
        ("margin_required", "ALTER TABLE recommended_trades ADD COLUMN margin_required REAL"),
        ("margin_final",    "ALTER TABLE recommended_trades ADD COLUMN margin_final    REAL"),
        ("display_code",    "ALTER TABLE recommended_trades ADD COLUMN display_code    TEXT"),
        ("note",            "ALTER TABLE recommended_trades ADD COLUMN note            TEXT"),
        ("risk_level",      "ALTER TABLE recommended_trades ADD COLUMN risk_level      TEXT"),
        ("margin_at_entry", "ALTER TABLE recommended_trades ADD COLUMN margin_at_entry REAL"),
    ]:
        if col not in existing_cols:
            cur.execute(ddl)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_recommended_trades_sym_level_status
        ON recommended_trades (symbol, entry_level, status)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_recommended_trades_parent
        ON recommended_trades (parent_trade_id)
    """)

    # -------------------------------------------------------
    # trade_adjustments — one row per adjustment event on a trade
    # adj_type : auto_roll | replace_legs | add_legs | partial_exit | exit
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_adjustments (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id  INTEGER NOT NULL REFERENCES recommended_trades(id),
            adj_type  TEXT    NOT NULL,
            note      TEXT,
            ts        TEXT    NOT NULL
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_trade_adjustments_trade_id
        ON trade_adjustments (trade_id)
    """)

    # -------------------------------------------------------
    # trade_legs — one row per leg per event
    # action       : entry | exit
    # side         : BUY | SELL
    # type         : FUT | PE | CE | EQ  (extensible)
    # adjustment_id: NULL = original entry; non-NULL = belongs to an adjustment
    # auto_adjust  : 1 = auto-roll this leg when its expiry arrives
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_legs (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id         INTEGER NOT NULL REFERENCES recommended_trades(id),
            action           TEXT    NOT NULL,
            side             TEXT    NOT NULL,
            instrument_type  TEXT    NOT NULL,
            instrument_key   TEXT,
            strike           REAL,
            expiry_str       TEXT,
            lots             INTEGER NOT NULL DEFAULT 1,
            lot_size         INTEGER NOT NULL DEFAULT 0,
            price            REAL,
            ts               TEXT    NOT NULL,
            adjustment_id    INTEGER REFERENCES trade_adjustments(id),
            auto_adjust      INTEGER NOT NULL DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_trade_legs_trade_id
        ON trade_legs (trade_id)
    """)

    # Add columns to existing DBs that pre-date this schema
    existing_leg_cols = {row[1] for row in cur.execute("SELECT * FROM pragma_table_info('trade_legs')")}
    for col, ddl in [
        ("adjustment_id", "ALTER TABLE trade_legs ADD COLUMN adjustment_id INTEGER REFERENCES trade_adjustments(id)"),
        ("auto_adjust",   "ALTER TABLE trade_legs ADD COLUMN auto_adjust INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col not in existing_leg_cols:
            cur.execute(ddl)

    # Migrate legacy rollover action values
    cur.execute("UPDATE trade_legs SET action='entry' WHERE action='rollover_in'")
    cur.execute("UPDATE trade_legs SET action='exit'  WHERE action='rollover_out'")
    # Migrate legacy 'rolled' trade status
    cur.execute("UPDATE recommended_trades SET status='exited' WHERE status='rolled'")

    print("  ✓  Table ready: recommended_trades + trade_legs + trade_adjustments")

    # -------------------------------------------------------
    # brokers / accounts / users
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS brokers (
            id    INTEGER PRIMARY KEY AUTOINCREMENT,
            name  TEXT    NOT NULL UNIQUE
        )
    """)
    print("  ✓  Table ready: brokers")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER REFERENCES users(id),
            broker_id  INTEGER REFERENCES brokers(id),
            account_no TEXT,
            label      TEXT,
            active     INTEGER NOT NULL DEFAULT 1
        )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_user_broker
        ON accounts (user_id, broker_id)
    """)
    print("  ✓  Table ready: accounts")

    # -------------------------------------------------------
    # users — Google OAuth login + roles
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            google_id   TEXT    NOT NULL UNIQUE,
            email       TEXT    NOT NULL UNIQUE,
            name        TEXT    NOT NULL,
            picture     TEXT,
            role        TEXT    NOT NULL DEFAULT 'client',
            mobile      TEXT,
            note        TEXT,
            active      INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT    NOT NULL
        )
    """)

    existing_user_cols = {row[1] for row in cur.execute("SELECT * FROM pragma_table_info('users')")}
    for col, ddl in [
        ("mobile",        "ALTER TABLE users ADD COLUMN mobile        TEXT"),
        ("note",          "ALTER TABLE users ADD COLUMN note          TEXT"),
        # SQLite rejects `ALTER TABLE ... ADD COLUMN ... UNIQUE` outright
        # ("Cannot add a UNIQUE column") — enforce uniqueness via a separate
        # index instead, same as idx_accounts_user_broker below. NULLs are
        # exempt from SQLite UNIQUE-index enforcement (each NULL is treated
        # as distinct), so pre-existing rows are unaffected until they first
        # lazily get a code via get_or_create_referral_code().
        ("referral_code", "ALTER TABLE users ADD COLUMN referral_code TEXT"),
    ]:
        if col not in existing_user_cols:
            cur.execute(ddl)

    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code
        ON users (referral_code)
    """)

    print("  ✓  Table ready: users")

    # user_profiles — trading preferences set during onboarding wizard
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_profiles (
            user_id      INTEGER PRIMARY KEY REFERENCES users(id),
            segment      TEXT,
            risk_type    TEXT,
            trader_type  TEXT,
            focus        TEXT,
            setup_done   INTEGER NOT NULL DEFAULT 0,
            updated_at   TEXT    NOT NULL
        )
    """)
    print("  ✓  Table ready: user_profiles")

    # subscription_plans — admin-managed plan catalogue
    cur.execute("""
        CREATE TABLE IF NOT EXISTS subscription_plans (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT    NOT NULL,
            description    TEXT,
            price          INTEGER NOT NULL DEFAULT 0,
            duration_days  INTEGER NOT NULL DEFAULT 30,
            active         INTEGER NOT NULL DEFAULT 1,
            created_at     TEXT    NOT NULL
        )
    """)
    # Seed the default free plan if no plans exist
    existing_plans = cur.execute("SELECT COUNT(*) FROM subscription_plans").fetchone()[0]
    if existing_plans == 0:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur.execute("""
            INSERT INTO subscription_plans (name, description, price, duration_days, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, ("Free", "Full access — introductory free plan", 0, 30, 1, now))
    print("  ✓  Table ready: subscription_plans")

    # subscriptions — one active row per client
    cur.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id),
            plan_id     INTEGER NOT NULL REFERENCES subscription_plans(id),
            status      TEXT    NOT NULL DEFAULT 'active',
            start_date  TEXT    NOT NULL,
            end_date    TEXT    NOT NULL,
            amount_paid INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT    NOT NULL
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_subscriptions_user
        ON subscriptions(user_id, status)
    """)
    print("  ✓  Table ready: subscriptions")

    # payment_orders — one row per Razorpay order, for signature-verification
    # idempotency and audit; amount is rupees, same unit as subscription_plans.price
    cur.execute("""
        CREATE TABLE IF NOT EXISTS payment_orders (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id             INTEGER NOT NULL REFERENCES users(id),
            plan_id             INTEGER NOT NULL REFERENCES subscription_plans(id),
            razorpay_order_id   TEXT    NOT NULL UNIQUE,
            razorpay_payment_id TEXT,
            amount              INTEGER NOT NULL,
            currency            TEXT    NOT NULL DEFAULT 'INR',
            status              TEXT    NOT NULL DEFAULT 'created',
            created_at          TEXT    NOT NULL,
            updated_at          TEXT
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_payment_orders_user
        ON payment_orders(user_id)
    """)
    print("  ✓  Table ready: payment_orders")

    # account_trades — one row per account per recommendation
    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_trades (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            recommended_trade_id INTEGER REFERENCES recommended_trades(id),
            account_id           INTEGER NOT NULL REFERENCES accounts(id),
            status               TEXT    NOT NULL DEFAULT 'open',
            entry_time           TEXT    NOT NULL,
            exit_time            TEXT,
            note                 TEXT
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_account_trades_account
        ON account_trades (account_id, status)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_account_trades_rec
        ON account_trades (recommended_trade_id)
    """)
    print("  ✓  Table ready: account_trades")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_trade_legs (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            account_trade_id INTEGER NOT NULL REFERENCES account_trades(id),
            action           TEXT    NOT NULL,
            side             TEXT    NOT NULL,
            instrument_type  TEXT    NOT NULL,
            instrument_key   TEXT,
            strike           REAL,
            expiry_str       TEXT,
            lots             INTEGER NOT NULL DEFAULT 1,
            lot_size         INTEGER NOT NULL DEFAULT 0,
            price            REAL,
            ts               TEXT    NOT NULL,
            adjustment_id    INTEGER REFERENCES trade_adjustments(id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_account_trade_legs_trade
        ON account_trade_legs (account_trade_id)
    """)
    existing_atl_cols = {row[1] for row in cur.execute("SELECT * FROM pragma_table_info('account_trade_legs')")}
    if "adjustment_id" not in existing_atl_cols:
        cur.execute("ALTER TABLE account_trade_legs ADD COLUMN adjustment_id INTEGER REFERENCES trade_adjustments(id)")
    print("  ✓  Table ready: account_trade_legs")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS price_cache (
            instrument_key  TEXT PRIMARY KEY,
            ltp             REAL NOT NULL,
            ts              TEXT NOT NULL,
            prev_close      REAL
        )
    """)
    # Migrate: add prev_close to existing price_cache rows
    existing_pc_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('price_cache')")}
    if "prev_close" not in existing_pc_cols:
        cur.execute("ALTER TABLE price_cache ADD COLUMN prev_close REAL")
    print("  ✓  Table ready: price_cache")

    # ── Schema migrations for older DBs ───────────────────────
    _acct_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('accounts')")}
    if "game_id" not in _acct_cols:
        cur.execute("ALTER TABLE accounts ADD COLUMN game_id INTEGER REFERENCES games(id)")
    if "capital" not in _acct_cols:
        cur.execute("ALTER TABLE accounts ADD COLUMN capital REAL NOT NULL DEFAULT 0")

    _at_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('account_trades')")}
    if "margin" not in _at_cols:
        cur.execute("ALTER TABLE account_trades ADD COLUMN margin REAL")

    _sp_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('subscription_plans')")}
    if "gem_cost" not in _sp_cols:
        cur.execute("ALTER TABLE subscription_plans ADD COLUMN gem_cost INTEGER NOT NULL DEFAULT 0")

    _atl_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('account_trade_legs')")}
    if "margin" not in _atl_cols:
        cur.execute("ALTER TABLE account_trade_legs ADD COLUMN margin REAL")

    _po_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('payment_orders')")}
    for col, ddl in [
        ("duplicate_of_order_id", "ALTER TABLE payment_orders ADD COLUMN duplicate_of_order_id TEXT"),
        ("refund_id",             "ALTER TABLE payment_orders ADD COLUMN refund_id             TEXT"),
        ("refunded_at",           "ALTER TABLE payment_orders ADD COLUMN refunded_at           TEXT"),
        ("reconciled_at",         "ALTER TABLE payment_orders ADD COLUMN reconciled_at         TEXT"),
    ]:
        if col not in _po_cols:
            cur.execute(ddl)

    print("  ✓  Schema migrations applied")

    # ── Games system ──────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS games (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT    NOT NULL,
            description   TEXT,
            game_type     TEXT    NOT NULL,
            symbol        TEXT,
            status        TEXT    NOT NULL DEFAULT 'draft',
            start_time    TEXT    NOT NULL,
            end_time      TEXT    NOT NULL,
            reward_pool   INTEGER NOT NULL DEFAULT 0,
            winner_count  INTEGER NOT NULL DEFAULT 1,
            result_value  TEXT,
            initial_cash  INTEGER NOT NULL DEFAULT 1000000,
            created_by    INTEGER NOT NULL REFERENCES users(id),
            created_at    TEXT    NOT NULL,
            resolved_at   TEXT
        )
    """)
    _games_cols = {r[1] for r in cur.execute("SELECT * FROM pragma_table_info('games')")}
    if "auto_kind" not in _games_cols:
        # Marks a game as owned by the daily NIFTY prediction automation
        # ('nifty_next_open' / 'nifty_today_close') so it can find and manage
        # its own games without touching any admin-created game of the same
        # game_type. NULL for every manually-created game (all of them, today).
        cur.execute("ALTER TABLE games ADD COLUMN auto_kind TEXT")
    print("  ✓  Table ready: games")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS game_questions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id      INTEGER NOT NULL REFERENCES games(id),
            order_num    INTEGER NOT NULL DEFAULT 0,
            question     TEXT    NOT NULL,
            option_a     TEXT    NOT NULL,
            option_b     TEXT    NOT NULL,
            option_c     TEXT    NOT NULL,
            option_d     TEXT    NOT NULL,
            correct_opt  TEXT    NOT NULL
        )
    """)
    print("  ✓  Table ready: game_questions")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS game_entries (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id      INTEGER NOT NULL REFERENCES games(id),
            user_id      INTEGER NOT NULL REFERENCES users(id),
            entry_data   TEXT    NOT NULL DEFAULT '{}',
            score        REAL,
            rank         INTEGER,
            credits_won  INTEGER NOT NULL DEFAULT 0,
            submitted_at TEXT    NOT NULL,
            UNIQUE(game_id, user_id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_game_entries_game ON game_entries(game_id)")
    print("  ✓  Table ready: game_entries")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS virtual_trades (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id      INTEGER NOT NULL REFERENCES games(id),
            user_id      INTEGER NOT NULL REFERENCES users(id),
            symbol       TEXT    NOT NULL,
            action       TEXT    NOT NULL,
            price        REAL    NOT NULL,
            quantity     INTEGER NOT NULL,
            traded_at    TEXT    NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_vtrades_game_user ON virtual_trades(game_id, user_id)")
    print("  ✓  Table ready: virtual_trades")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_credits (
            user_id      INTEGER PRIMARY KEY REFERENCES users(id),
            balance      INTEGER NOT NULL DEFAULT 0,
            updated_at   TEXT    NOT NULL
        )
    """)
    print("  ✓  Table ready: user_credits")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS credit_transactions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL REFERENCES users(id),
            amount       INTEGER NOT NULL,
            reason       TEXT    NOT NULL,
            ref_id       TEXT,
            note         TEXT,
            created_at   TEXT    NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_user ON credit_transactions(user_id)")
    print("  ✓  Table ready: credit_transactions")

    # -------------------------------------------------------
    # referrals — Refer & Earn (docs/prd/refer-and-earn.md)
    # One row per successful referral signup. status: pending → rewarded
    # (one-way transition, driven by upsert_user_trading_profile() when the
    # referee's setup_done first flips true).
    # -------------------------------------------------------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS referrals (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_user_id  INTEGER NOT NULL REFERENCES users(id),
            referee_user_id   INTEGER NOT NULL UNIQUE REFERENCES users(id),
            status            TEXT    NOT NULL DEFAULT 'pending',
            created_at        TEXT    NOT NULL,
            rewarded_at       TEXT
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_referrals_referrer
        ON referrals (referrer_user_id, status)
    """)
    print("  ✓  Table ready: referrals")

    conn.commit()
    conn.close()
    print("\nDatabase initialised →", DB_PATH)


# -------------------------------------------------------
# One-time migration: old flat schema → header + legs
# -------------------------------------------------------

def _migrate_trades_to_legs(conn, cur):
    """
    Migrate from the old schema (pe_strike, expiry_str, fut_lots, …
    columns on recommended_trades) to the new normalised schema where
    leg details live in trade_legs.

    Steps:
      1. Read all existing trade rows.
      2. Rename old table.
      3. Create new slim recommended_trades.
      4. Create trade_legs table.
      5. Copy header data; reconstruct legs from old columns.
      6. Drop old table.
    """
    print("  ⚙  Migrating recommended_trades to new schema…", flush=True)

    # 1. Read everything from the old table
    cur.execute("SELECT * FROM recommended_trades")
    col_names = [d[0] for d in cur.description]
    old_rows  = [dict(zip(col_names, r)) for r in cur.fetchall()]

    # 2. Rename old table out of the way
    cur.execute("ALTER TABLE recommended_trades RENAME TO recommended_trades_old")

    # 3. New slim header table
    cur.execute("""
        CREATE TABLE recommended_trades (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_name     TEXT    NOT NULL,
            symbol           TEXT    NOT NULL,
            parent_trade_id  INTEGER REFERENCES recommended_trades(id),
            entry_level      REAL    NOT NULL,
            entry_ltp        REAL    NOT NULL,
            entry_time       TEXT    NOT NULL,
            exit_level       REAL    NOT NULL,
            status           TEXT    NOT NULL DEFAULT 'open',
            exit_ltp         REAL,
            exit_time        TEXT,
            margin_required  REAL,
            margin_final     REAL
        )
    """)

    # 4. Legs table (may not exist yet)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trade_legs (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id         INTEGER NOT NULL REFERENCES recommended_trades(id),
            action           TEXT    NOT NULL,
            side             TEXT    NOT NULL,
            instrument_type  TEXT    NOT NULL,
            instrument_key   TEXT,
            strike           REAL,
            expiry_str       TEXT,
            lots             INTEGER NOT NULL DEFAULT 1,
            lot_size         INTEGER NOT NULL DEFAULT 0,
            price            REAL,
            ts               TEXT    NOT NULL
        )
    """)

    # 5. Copy header rows + reconstruct entry/exit legs
    for t in old_rows:
        cur.execute("""
            INSERT INTO recommended_trades
                (id, trigger_name, symbol, parent_trade_id,
                 entry_level, entry_ltp, entry_time,
                 exit_level, status, exit_ltp, exit_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            t["id"],
            t.get("trigger_name", ""),
            t["symbol"],
            t.get("parent_trade_id"),
            t["entry_level"],
            t["entry_ltp"],
            t["entry_time"],
            t["exit_level"],
            t["status"],
            t.get("exit_ltp"),
            t.get("exit_time"),
        ))

        exp_str    = t.get("expiry_str")
        pe_strike  = t.get("pe_strike")
        entry_time = t["entry_time"]

        if exp_str and pe_strike is not None:
            # Entry legs
            cur.execute("""
                INSERT INTO trade_legs
                    (trade_id, action, side, instrument_type, instrument_key,
                     strike, expiry_str, lots, lot_size, price, ts)
                VALUES (?, 'entry', 'SELL', 'FUT', NULL,
                        NULL, ?, ?, ?, ?, ?)
            """, (t["id"], exp_str,
                  t.get("fut_lots", 1), t.get("fut_lot_size", 0),
                  t.get("entry_fut_price"), entry_time))

            cur.execute("""
                INSERT INTO trade_legs
                    (trade_id, action, side, instrument_type, instrument_key,
                     strike, expiry_str, lots, lot_size, price, ts)
                VALUES (?, 'entry', 'SELL', 'PE', NULL,
                        ?, ?, ?, ?, ?, ?)
            """, (t["id"], pe_strike, exp_str,
                  t.get("pe_lots", 2), t.get("pe_lot_size", 0),
                  t.get("entry_pe_price"), entry_time))

        # Exit / rollover legs
        if t.get("status") in ("exited", "rolled") and t.get("exit_time") and exp_str:
            exit_action = "rollover_out" if t["status"] == "rolled" else "exit"
            exit_time   = t["exit_time"]

            cur.execute("""
                INSERT INTO trade_legs
                    (trade_id, action, side, instrument_type, instrument_key,
                     strike, expiry_str, lots, lot_size, price, ts)
                VALUES (?, ?, 'BUY', 'FUT', NULL,
                        NULL, ?, ?, ?, ?, ?)
            """, (t["id"], exit_action, exp_str,
                  t.get("fut_lots", 1), t.get("fut_lot_size", 0),
                  t.get("exit_fut_price"), exit_time))

            cur.execute("""
                INSERT INTO trade_legs
                    (trade_id, action, side, instrument_type, instrument_key,
                     strike, expiry_str, lots, lot_size, price, ts)
                VALUES (?, ?, 'BUY', 'PE', NULL,
                        ?, ?, ?, ?, ?, ?)
            """, (t["id"], exit_action, pe_strike, exp_str,
                  t.get("pe_lots", 2), t.get("pe_lot_size", 0),
                  t.get("exit_pe_price"), exit_time))

    # 6. Drop old table
    cur.execute("DROP TABLE recommended_trades_old")
    print(f"  ✓  Migrated {len(old_rows)} trade(s) → new schema", flush=True)


if __name__ == "__main__":
    print("Initialising Drishti database...\n")
    init_db()
