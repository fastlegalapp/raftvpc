"""SQLite storage. One connection per thread, WAL mode."""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    max_pcs INTEGER,
    balance INTEGER NOT NULL DEFAULT 0,      -- millionths of the currency unit
    created_at INTEGER NOT NULL,
    plan TEXT NOT NULL DEFAULT '',           -- '', 'starter', 'pro' or 'max'
    plan_until INTEGER NOT NULL DEFAULT 0,   -- the plan holds until this Unix time
    plan_sub TEXT                            -- the payment provider's subscription id
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    prefix TEXT NOT NULL,
    hash TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,                      -- 'api' or 'session'
    expires_at INTEGER,
    last_used_at INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS email_tokens (
    hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                      -- 'verify' or 'reset'
    expires_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pcs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    handle TEXT UNIQUE,
    status TEXT NOT NULL,                    -- creating, running, stopped, deleted, failed
    cpu INTEGER NOT NULL,
    memory_gib INTEGER NOT NULL,
    ttl INTEGER NOT NULL,
    disposable INTEGER NOT NULL,
    vm INTEGER NOT NULL,
    error TEXT,
    expires_at INTEGER,                      -- when Raft stops it unless extended
    metered_at INTEGER,                      -- usage is charged up to this time
    cost INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'pc',         -- 'pc', or 'agent' (set up for agent clients)
    boat_id TEXT UNIQUE,                     -- bx_... id on the Boat-compatible API
    boat_name TEXT,
    boat_labels TEXT,                        -- JSON labels set through the Boat-compatible API
    next_proc INTEGER NOT NULL DEFAULT 1,
    bots_host TEXT UNIQUE,                   -- <name>.<bots_domain> of a PC with AI bots
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS boat_creates (
    user_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    pc_id TEXT,                              -- NULL while the first request runs
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, idem_key)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    pc_id TEXT NOT NULL REFERENCES pcs(id) ON DELETE CASCADE,
    raft_job TEXT NOT NULL,
    command TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    amount INTEGER NOT NULL,                 -- positive credit, negative charge
    kind TEXT NOT NULL,                      -- signup_bonus, topup, admin_grant, usage
    reference TEXT,
    at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ledger_topup ON ledger(reference) WHERE kind = 'topup';
CREATE TABLE IF NOT EXISTS usage_daily (
    user_id TEXT NOT NULL,
    pc_id TEXT NOT NULL,
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY (pc_id, day)
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,                     -- provider order id
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL,                    -- created, paid
    provider TEXT NOT NULL,
    payment_id TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_usage (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    month TEXT NOT NULL,                     -- 'YYYY-MM' in UTC; allowances reset on the 1st
    used INTEGER NOT NULL DEFAULT 0,         -- computer-hours from the plan, in millionths
    PRIMARY KEY (user_id, month)
);
CREATE TABLE IF NOT EXISTS servers (
    id TEXT PRIMARY KEY,                     -- srv_...: another server that runs Naav
    name TEXT NOT NULL,
    api TEXT NOT NULL,                       -- https://host/api/v1
    api_key TEXT NOT NULL,                   -- an API key of an account on that server
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS hubs (
    id TEXT PRIMARY KEY,                     -- each person's bot app on this server
    user_id TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL UNIQUE,
    port INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL,                    -- starting, running, failed, stopped
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,                    -- set by admins in the dashboard
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    at INTEGER NOT NULL,
    user_id TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        self.local = threading.local()
        self.migrate()
        self.db().executescript(SCHEMA)

    def db(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self.local.conn = conn
        return conn

    COLUMNS = {
        "pcs": [
            ("kind", "TEXT NOT NULL DEFAULT 'pc'"),
            ("boat_id", "TEXT"),
            ("boat_name", "TEXT"),
            ("boat_labels", "TEXT"),
            ("next_proc", "INTEGER NOT NULL DEFAULT 1"),
            ("bots_host", "TEXT"),
        ],
        "users": [
            ("plan", "TEXT NOT NULL DEFAULT ''"),
            ("plan_until", "INTEGER NOT NULL DEFAULT 0"),
            ("plan_sub", "TEXT"),
        ],
    }

    def migrate(self):
        """Add columns that newer versions need to a database an older version made."""
        db = self.db()
        for table, columns in self.COLUMNS.items():
            have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if not have:
                continue  # a fresh database: SCHEMA creates the table
            for name, kind in columns:
                if name not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        if {row[1] for row in db.execute("PRAGMA table_info(pcs)")}:
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS pcs_boat_id ON pcs(boat_id)")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS pcs_bots_host ON pcs(bots_host)")

    def close_thread(self):
        """Request threads are short-lived: close their connection when they finish."""
        conn = getattr(self.local, "conn", None)
        if conn is not None:
            conn.close()
            self.local.conn = None

    @contextmanager
    def tx(self):
        conn = self.db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def setting(self, key, default=None):
        row = self.one("SELECT value FROM settings WHERE key = ?", key)
        return row["value"] if row else default

    def set_setting(self, key, value):
        self.run(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            key, str(value),
        )  # fmt: skip

    def one(self, sql, *args):
        row = self.db().execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql, *args):
        return [dict(row) for row in self.db().execute(sql, args).fetchall()]

    def run(self, sql, *args):
        return self.db().execute(sql, args)

    def audit(self, user_id, action, detail=None):
        self.run(
            "INSERT INTO audit VALUES (?, ?, ?, ?)",
            int(time.time()),
            user_id,
            action,
            json.dumps(detail) if detail is not None else None,
        )
