"""G8 backups: a daily dump of every table, kept for backup_keep_days, and a restore command.

The format is gzip'd JSON, independent of the database type, so a MySQL production backup restores into a
SQLite scratch install for a restore drill. Files are written by the worker (umask 0077) to
<state dir>/backups. They contain message text, contact details and encrypted secrets: treat them like
the database itself.
"""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import json
import logging
import os
import re
import time
from zoneinfo import ZoneInfo

from sqlalchemy import insert, select

from . import __version__
from .config import Config
from .db import Database, current_revision
from .schema import metadata

log = logging.getLogger("bridge")
FORMAT = "dante-gateway-backup"
NAME_RE = re.compile(r"^backup-(\d{8})-(\d{6})\.json\.gz$")


class BackupError(Exception):
    pass


def backup_dir(cfg: Config) -> str:
    if cfg.backup_dir:  # set by install.sh, inside /var/www so the server's nightly S3 backup takes it
        return cfg.backup_dir
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "backups")


def _enc(v):
    return {"$b64": base64.b64encode(bytes(v)).decode()} if isinstance(v, (bytes, bytearray, memoryview)) else v


def _dec(v):
    return base64.b64decode(v["$b64"]) if isinstance(v, dict) and set(v) == {"$b64"} else v


def dump(db: Database, path: str) -> dict:
    """Write every table to path. Returns {"tables": n, "rows": n, "bytes": n}."""
    tables, rows = {}, 0
    revision = current_revision(db.engine)
    with db.engine.connect() as conn:
        for t in metadata.sorted_tables:
            data = [{k: _enc(v) for k, v in r._mapping.items()} for r in conn.execute(select(t))]
            tables[t.name] = data
            rows += len(data)
    doc = {"format": FORMAT, "version": 1, "app_version": __version__, "revision": revision,
           "created_at": int(time.time()), "tables": tables}
    tmp = path + ".part"
    old = os.umask(0o077)
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        os.umask(old)
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"tables": len(tables), "rows": rows, "bytes": os.path.getsize(path)}


def read(path: str) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise BackupError(f"can't read {path}: {e}") from None
    if doc.get("format") != FORMAT:
        raise BackupError("not a gateway backup")
    return doc


def neutralize(db: Database, cfg: Config) -> None:
    """For a restore drill: make the restored copy unable to reach the outside world. No email, no
    AgentLine, no deliveries to ChatGPT, no queued texts, no alerts. (A drill copy can't decrypt production's
    secrets anyway; with the mail username but no password it tried to log in and got this server banned
    by the mail server, 2026-12-12.)"""
    from . import settings as S
    db.execute("UPDATE admin_users SET email=NULL, email_pending=NULL, email_token_hash=NULL")  # no account email
    for name, value in (("smtp_host", ""), ("smtp_user", ""), ("call_email_to", ""), ("approval_email_to", ""),
                        ("alert_email_to", ""), ("alerts_enabled", False), ("agentline_webhook_enabled", False)):
        if name in S.BY_NAME:
            S.put(cfg, db, name, value, "restore-drill")
    db.execute("DELETE FROM settings WHERE name IN ('smtp_password', 'agentline_api_key')")
    db.execute("UPDATE subscriptions SET status='cancelled', last_error='restore drill' WHERE status='active'")
    db.execute("UPDATE deliveries SET status='dead', last_error='restore drill' WHERE status='pending'")
    db.execute("UPDATE sms_outbox SET status='failed', last_error='restore drill' WHERE status IN ('pending','sending')")
    db.execute("UPDATE email_outbox SET status='failed', last_error='restore drill' WHERE status='pending'")


def restore(db: Database, path: str, force: bool = False) -> dict:
    """Load a backup into this database. The database must be at the backup's schema revision and, unless
    force, have no contacts, events or settings yet (a fresh install)."""
    doc = read(path)
    here = current_revision(db.engine)
    if doc["revision"] != here:
        raise BackupError(f"backup is at schema {doc['revision']}, this database at {here}: restore with the "
                          f"app version that made it ({doc.get('app_version')}), then upgrade")
    if not force:
        for t in ("contacts", "events", "settings", "subscriptions"):
            if db.one(f"SELECT COUNT(*) n FROM {t}")["n"]:
                raise BackupError(f"this database already has data ({t}); use a fresh install or --force")
    counts = {}
    with db.engine.begin() as conn:
        for t in reversed(metadata.sorted_tables):
            conn.execute(t.delete())
        for t in metadata.sorted_tables:
            data = doc["tables"].get(t.name) or []
            cols = {c.name for c in t.columns}
            data = [{k: _dec(v) for k, v in r.items() if k in cols} for r in data]
            if data:
                conn.execute(insert(t), data)
            counts[t.name] = len(data)
    return {"revision": here, "rows": sum(counts.values()), "tables": counts}


def list_backups(cfg: Config) -> list[dict]:
    d = backup_dir(cfg)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out = []
    for n in names:
        if NAME_RE.match(n):
            p = os.path.join(d, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"name": n, "path": p, "bytes": st.st_size, "mtime": int(st.st_mtime)})
    return sorted(out, key=lambda b: b["name"], reverse=True)


class BackupScheduler:
    """Run from the worker loop: one backup a day at backup_hour (local time), then prune."""

    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self.next_check = 0.0
        self.last_error: str | None = None

    def run_once(self, now: float | None = None) -> str | None:
        now = now or time.time()
        if not self.cfg.backup_enabled or now < self.next_check:
            return None
        self.next_check = now + 60
        local = dt.datetime.fromtimestamp(now, ZoneInfo(self.cfg.timezone or "UTC"))
        today = local.strftime("%Y%m%d")
        if local.hour < self.cfg.backup_hour or any(b["name"][7:15] == today for b in list_backups(self.cfg)):
            return None
        d = backup_dir(self.cfg)
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            path = os.path.join(d, f"backup-{local.strftime('%Y%m%d-%H%M%S')}.json.gz")
            info = dump(self.db, path)
            self.last_error = None
            log.info("backup written: %s (%d rows, %d bytes)", os.path.basename(path), info["rows"], info["bytes"])
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            self.next_check = now + 3600  # try again in an hour
            log.exception("backup failed")
            return "failed"
        self.prune(now)
        return "written"

    def prune(self, now: float) -> int:
        keep_after = now - self.cfg.backup_keep_days * 86400
        removed = 0
        for b in list_backups(self.cfg)[3:]:  # always keep the 3 newest
            if b["mtime"] < keep_after:
                try:
                    os.unlink(b["path"])
                    removed += 1
                except OSError:
                    pass
        return removed
