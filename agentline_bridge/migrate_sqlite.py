"""One-time import of a v0.x bridge SQLite database into the gateway database.

Idempotent: rows that already exist (same primary key, or same provider event
for webhook receipts) are skipped, so it can be re-run safely.
"""

from __future__ import annotations

import hashlib
import sqlite3

from .db import Database

TABLES = {
    # table: (primary key columns, columns to copy)
    "subscriptions": (["id"], ["id", "principal", "name", "arguments_json", "url", "secret", "prev_secret",
                               "prev_secret_until", "created_at", "refreshed_at", "expires_at", "status",
                               "last_delivery_at", "last_error", "failed_since"]),
    "events": (["event_id"], ["event_id", "source", "provider_event_id", "name", "occurred_at", "data_json",
                              "received_at"]),
    "deliveries": (["event_id", "subscription_id"], ["event_id", "subscription_id", "body", "status", "attempts",
                                                     "next_attempt_at", "last_status", "last_error", "created_at",
                                                     "delivered_at"]),
    # No natural key: a row counts as already imported only if every column matches.
    "webhook_receipts": (["received_at", "event_type", "provider_event_id", "signature_ok", "outcome", "remote",
                          "raw_body"],
                         ["received_at", "event_type", "provider_event_id", "signature_ok", "outcome", "remote",
                          "raw_body"]),
    "call_hangups": (["call_id", "received_at"], ["call_id", "caller", "received_at", "finished_at", "outcome",
                                                 "http_status", "error", "attempts"]),
}


def migrate(path: str, db: Database) -> dict:
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    report = {}
    with db.transaction() as c:
        for table, (keys, cols) in TABLES.items():
            if table not in have:
                report[table] = "absent"
                continue
            copied = skipped = 0
            for row in src.execute(f"SELECT * FROM {table}"):
                where = " AND ".join(f"{k} IS ?" if db.dialect == "sqlite" else f"{k} <=> ?" for k in keys)
                vals_k = [bool(row[k]) if k == "signature_ok" else row[k] for k in keys]
                n_src = sum(1 for _ in src.execute(
                    f"SELECT 1 FROM {table} WHERE " + " AND ".join(f"{k} IS ?" for k in keys), vals_k)) \
                    if table == "webhook_receipts" else 1
                n_dst = c.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", vals_k).fetchone()[0]
                if n_dst >= n_src:  # identical rows: import as many as the source has
                    skipped += 1
                    continue
                vals = [bool(row[k]) if k == "signature_ok" else row[k] for k in cols]
                c.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
                copied += 1
            report[table] = {"copied": copied, "skipped": skipped}
        if "verifications" in have:
            copied = 0
            for row in src.execute("SELECT principal, url, verified_at FROM verifications"):
                h = hashlib.sha256(row["url"].encode()).hexdigest()
                if not c.execute("SELECT 1 FROM verifications WHERE principal=? AND url_hash=?",
                                 (row["principal"], h)).fetchone():
                    c.execute("INSERT INTO verifications(principal,url_hash,url,verified_at) VALUES (?,?,?,?)",
                              (row["principal"], h, row["url"], row["verified_at"]))
                    copied += 1
            report["verifications"] = {"copied": copied}
    src.close()
    return report
