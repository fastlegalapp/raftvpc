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
    created_at INTEGER NOT NULL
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
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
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
