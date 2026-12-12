"""SQLite storage with numbered, forward-only migrations."""

from __future__ import annotations

import os
import sqlite3
import threading

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE subscriptions (
        id              TEXT PRIMARY KEY,
        principal       TEXT NOT NULL,
        name            TEXT NOT NULL,
        arguments_json  TEXT NOT NULL,          -- canonical JSON
        url             TEXT NOT NULL,
        secret          TEXT NOT NULL,          -- whsec_..., needed to sign
        prev_secret     TEXT,
        prev_secret_until INTEGER,
        created_at      INTEGER NOT NULL,
        refreshed_at    INTEGER NOT NULL,
        expires_at      INTEGER,                -- unix seconds; NULL = no expiry
        status          TEXT NOT NULL DEFAULT 'active',  -- active | unsubscribed | expired
        last_delivery_at INTEGER,
        last_error      TEXT,
        failed_since    INTEGER
    );
    CREATE INDEX subscriptions_name ON subscriptions(name, status);

    CREATE TABLE verifications (
        principal   TEXT NOT NULL,
        url         TEXT NOT NULL,
        verified_at INTEGER NOT NULL,
        PRIMARY KEY (principal, url)
    );

    -- Every event the bridge accepts, deduplicated by provider id.
    CREATE TABLE events (
        event_id        TEXT PRIMARY KEY,       -- evt_..., used as MCP eventId
        source          TEXT NOT NULL,          -- synthetic | agentline
        provider_event_id TEXT,
        name            TEXT NOT NULL,
        occurred_at     TEXT NOT NULL,          -- ISO 8601
        data_json       TEXT NOT NULL,
        received_at     INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX events_provider ON events(source, provider_event_id);

    -- One row per (event, subscription): the durable outbox.
    CREATE TABLE deliveries (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id        TEXT NOT NULL REFERENCES events(event_id),
        subscription_id TEXT NOT NULL REFERENCES subscriptions(id),
        body            BLOB NOT NULL,          -- exact bytes that get signed
        status          TEXT NOT NULL DEFAULT 'pending',  -- pending | delivered | dead | cancelled
        attempts        INTEGER NOT NULL DEFAULT 0,
        next_attempt_at INTEGER NOT NULL,
        last_status     INTEGER,
        last_error      TEXT,
        created_at      INTEGER NOT NULL,
        delivered_at    INTEGER,
        UNIQUE (event_id, subscription_id)
    );
    CREATE INDEX deliveries_due ON deliveries(status, next_attempt_at);
    """,
    # 2: AgentLine webhook receipts (audit trail; raw bodies pruned with retention)
    """
    CREATE TABLE webhook_receipts (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at       INTEGER NOT NULL,
        event_type        TEXT,
        provider_event_id TEXT,
        signature_ok      INTEGER NOT NULL,
        outcome           TEXT NOT NULL,
        remote            TEXT,
        raw_body          TEXT
    );
    CREATE INDEX webhook_receipts_time ON webhook_receipts(received_at);
    """,
    # 3: inbound calls the bridge hung up (call policy)
    """
    CREATE TABLE call_hangups (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        call_id     TEXT NOT NULL,
        caller      TEXT,
        received_at INTEGER NOT NULL,
        finished_at INTEGER NOT NULL,
        outcome     TEXT NOT NULL,      -- hung_up | failed
        http_status INTEGER,
        error       TEXT,
        attempts    INTEGER NOT NULL
    );
    CREATE INDEX call_hangups_time ON call_hangups(received_at);
    """,
]


def connect(path: str) -> sqlite3.Connection:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    new = not os.path.exists(path)
    old_umask = os.umask(0o077)
    try:
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    finally:
        os.umask(old_umask)
    if new:
        os.chmod(path, 0o600)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=FULL")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    current = schema_version(conn)
    for i, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        conn.execute("BEGIN IMMEDIATE")
        try:
            no_comments = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
            for stmt in [s for s in no_comments.split(";") if s.strip()]:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {i}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return schema_version(conn)


class Database:
    """Thread-safe wrapper: one connection guarded by a lock (low volume service)."""

    def __init__(self, path: str):
        self.path = path
        self.conn = connect(path)
        self.lock = threading.RLock()
        migrate(self.conn)

    def execute(self, sql: str, params=()):
        with self.lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params=()):
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def transaction(self):
        return _Tx(self)


class _Tx:
    def __init__(self, db: Database):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.db.conn.execute("BEGIN IMMEDIATE")
        return self.db.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            self.db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.db.lock.release()
        return False
