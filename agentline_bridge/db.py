"""Database access: SQLAlchemy engine for MySQL (production) or SQLite (dev/tests).

The service code writes plain SQL with `?` placeholders. This module turns
them into bound parameters and returns rows usable both as row["col"] and
row[0], so the same queries run on both databases. Schema lives in
schema.py; changes go through Alembic migrations (agentline_bridge/migrations).
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

_QMARK = re.compile(r"\?")
MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), "migrations")


class Row(dict):
    """dict row that also supports positional access (row[0])."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class Result:
    def __init__(self, res):
        self._res = res
        self.rowcount = res.rowcount if res is not None else 0
        self._rows = None
        if res is not None and res.returns_rows:
            self._rows = [Row(m) for m in res.mappings().all()]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows or [])


def _bind(sql: str, params) -> tuple:
    if isinstance(params, dict):
        return text(sql), params
    params = list(params or ())
    names = iter(range(len(params)))
    converted = _QMARK.sub(lambda m: f":p{next(names)}", sql)
    return text(converted), {f"p{i}": v for i, v in enumerate(params)}


class _Conn:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql: str, params=()):
        stmt, bound = _bind(sql, params)
        return Result(self.conn.execute(stmt, bound))


def sqlite_url(path: str) -> str:
    return "sqlite:///" + os.path.abspath(path)


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        path = url.split("///", 1)[1] if "///" in url else ""
        if path and path != ":memory:":
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path):
                old = os.umask(0o077)
                try:
                    open(path, "a").close()
                finally:
                    os.umask(old)
                os.chmod(path, 0o600)
        eng = create_engine(url, poolclass=NullPool, connect_args={"timeout": 30, "check_same_thread": False})

        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA synchronous=FULL")
            cur.close()

        @event.listens_for(eng, "begin")
        def _begin_immediate(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        # let SQLAlchemy emit our BEGIN IMMEDIATE instead of pysqlite's implicit BEGIN
        @event.listens_for(eng, "connect")
        def _no_implicit_begin(dbapi_conn, _):
            dbapi_conn.isolation_level = None

        return eng
    return create_engine(url, pool_pre_ping=True, pool_recycle=1800, pool_size=5, max_overflow=5,
                         isolation_level="READ COMMITTED")


class Database:
    def __init__(self, url: str, migrate: bool = True):
        self.url = url
        self.engine = make_engine(url)
        self.lock = threading.RLock()  # kept for callers that serialize work
        if migrate:
            upgrade(self.engine)

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    def execute(self, sql: str, params=()) -> Result:
        with self.engine.begin() as conn:
            return _Conn(conn).execute(sql, params)

    def query(self, sql: str, params=()) -> list[Row]:
        with self.engine.connect() as conn:
            return _Conn(conn).execute(sql, params).fetchall()

    def one(self, sql: str, params=()):
        with self.engine.connect() as conn:
            return _Conn(conn).execute(sql, params).fetchone()

    @contextmanager
    def transaction(self):
        with self.engine.begin() as conn:
            yield _Conn(conn)

    def close(self):
        self.engine.dispose()


# --- Alembic ---------------------------------------------------------------

def _alembic_config(engine: Engine, connection=None):
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", MIGRATIONS_DIR)
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    cfg.attributes["connection"] = connection
    return cfg


def upgrade(engine: Engine, revision: str = "head") -> None:
    from alembic import command
    with engine.begin() as conn:
        command.upgrade(_alembic_config(engine, conn), revision)


def current_revision(engine: Engine) -> str | None:
    from alembic.runtime.migration import MigrationContext
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()
