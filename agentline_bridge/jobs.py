"""Jobs in the CRM (v0.37.0): several projects for one client, each with a value and a status from Quoted to Done.

A job's value is a note of what it is worth, not a debt: what a client owes is in money.py. When a job is saved as Done the
CRM asks whether to add it there, and when a job that was added stops being Done, whether to take it off (John, 2026-12-28).
money_id is the entry made from the job; it counts as added while that entry isn't voided, so it can't be added twice. Values are private like the rest of the money: the assistant sees them only as far as assistant_money allows.
"""
from __future__ import annotations

import time

from . import contacts as C
from . import money
from .clients import _someone, today
from .config import Config
from .db import Database

STATUSES = {"quoted": "Quoted", "agreed": "Agreed", "in_progress": "In progress", "done": "Done", "not_going_ahead": "Not going ahead"}
OPEN = ("quoted", "agreed", "in_progress")
PER_PERSON = 500
FIELDS = ("name", "cents", "status", "due", "note")
_IS_OPEN = "j.removed_at IS NULL AND j.status IN ('quoted','agreed','in_progress')"


def _clean(cfg: Config, f: dict) -> dict:
    name = money._words(f.get("name"), "the job", 120)
    if not name:
        raise C.ContactError("say what the job is")
    status = f.get("status") or "quoted"
    if status not in STATUSES:
        raise C.ContactError("status must be one of: " + ", ".join(STATUSES))
    note = C._clean_text(f.get("note"), "the note", 2000, multiline=True)
    money._words(" ".join((note or "").split()), "the note", 2000, True)       # refuses card numbers
    amount = f.get("amount")
    return {"name": name, "status": status, "note": note,
            "cents": None if amount is None or str(amount).strip() == "" else money.cents(amount),
            "due": money._day(f["due"], cfg, "the job", ahead=3660) if f.get("due") else None}


def get(db: Database, jid) -> dict | None:
    """billed: the amount this job added to what they owe, or None."""
    r = db.one("SELECT j.*, c.name AS who, m.cents AS billed FROM crm_jobs j JOIN contacts c ON c.id=j.contact_id LEFT JOIN crm_money m "
               "ON m.id=j.money_id AND m.voided_at IS NULL WHERE j.id=?", (jid,))
    return dict(r) if r else None


def add(db: Database, cfg: Config, contact_id, fields: dict, actor: str, once: str | None = None) -> dict:
    c = _someone(db, contact_id)
    if c["is_owner"]:
        raise C.ContactError("that is {owner}, not a client")
    f, now, once = _clean(cfg, fields), int(time.time()), (once or "")[:32] or None
    with db.transaction() as t:
        was = t.execute("SELECT id FROM crm_jobs WHERE once=?", (once,)).fetchone() if once else None
        if was:
            jid = was["id"]
        else:
            if t.execute("SELECT COUNT(*) n FROM crm_jobs WHERE contact_id=?", (c["id"],)).fetchone()["n"] >= PER_PERSON:
                raise C.ContactError("this person has too many jobs")
            t.execute("INSERT INTO crm_jobs(contact_id, name, cents, status, due, note, once, created_at, created_by, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)", (c["id"], *(f[k] for k in FIELDS), once, now, actor, now))
            jid = t.execute("SELECT MAX(id) m FROM crm_jobs WHERE contact_id=?", (c["id"],)).fetchone()["m"]
            t.execute("INSERT INTO crm_job_changes(job_id, at, by_whom, status) VALUES (?,?,?,?)", (jid, now, actor, f["status"]))
    return get(db, jid)


def change(db: Database, cfg: Config, jid, fields: dict, actor: str) -> dict:
    """fields: only what changes (amount for the value)."""
    j = get(db, jid)
    if not j or j["removed_at"]:
        raise C.ContactError("no such job")
    now = int(time.time())
    was = {**j, "amount": f"{j['cents'] // 100}.{j['cents'] % 100:02d}" if j["cents"] is not None else None}
    f = _clean(cfg, {**was, **fields})
    with db.transaction() as t:
        t.execute(f"UPDATE crm_jobs SET {', '.join(k + '=?' for k in FIELDS)}, updated_at=? WHERE id=?", (*(f[k] for k in FIELDS), now, j["id"]))
        if f["status"] != j["status"]:
            t.execute("INSERT INTO crm_job_changes(job_id, at, by_whom, status) VALUES (?,?,?,?)", (j["id"], now, actor, f["status"]))
    return get(db, jid)


def link(db: Database, jid, money_id) -> None:
    db.execute("UPDATE crm_jobs SET money_id=? WHERE id=?", (money_id, jid))


def bill(db: Database, cfg: Config, jid, actor: str) -> dict:
    """Add the job's value to what they owe. A second tap finds the same entry; after a void it can be added again."""
    j = get(db, jid)
    if not j or j["removed_at"] or not j["cents"]:
        raise C.ContactError("say what the job is worth first")
    if j["billed"] is None:
        e = money.add(db, cfg, j["contact_id"], "due", {"amount": f"{j['cents'] // 100}.{j['cents'] % 100:02d}", "what": j["name"]},
                      actor, f"job:{j['id']}:{j['money_id'] or 0}")
        link(db, j["id"], e["id"])
    return get(db, jid)


def unbill(db: Database, jid, actor: str) -> dict:
    """Take it off what they owe. The entry is voided, so it stays in the history."""
    j = get(db, jid)
    if j and j["billed"] is not None:
        money.void(db, j["money_id"], actor)
    return get(db, jid)


def link_by_name(db: Database, contact_id: str, e: dict) -> None:
    """The assistant recorded an amount due named after a job that wasn't added yet: that is the job's."""
    for r in db.query("SELECT id, name FROM crm_jobs WHERE contact_id=? AND removed_at IS NULL ORDER BY id DESC", (contact_id,)):
        if r["name"].lower() == (e["what"] or "").lower() and get(db, r["id"])["billed"] is None:
            return link(db, r["id"], e["id"])


def remove(db: Database, jid, on: bool = True) -> None:
    db.execute("UPDATE crm_jobs SET removed_at=?, updated_at=? WHERE id=?", (int(time.time()) if on else None, int(time.time()), jid))


def listed(db: Database, contact_id: str | None = None, closed: bool = False, limit: int = 500) -> list[dict]:
    """Open jobs, the one with the nearest date first; or the finished ones, newest first."""
    where, args = _IS_OPEN if not closed else "j.removed_at IS NULL AND j.status IN ('done','not_going_ahead')", ()
    if contact_id:
        where, args = where + " AND j.contact_id=?", (contact_id,)
    order = "j.updated_at DESC, j.id DESC" if closed else "COALESCE(j.due,'9999'), j.id"
    return [dict(r) for r in db.query(f"SELECT j.*, c.name AS who FROM crm_jobs j JOIN contacts c ON c.id=j.contact_id WHERE {where} "
                                      f"ORDER BY {order} LIMIT ?", (*args, limit))]


def late(db: Database, cfg: Config) -> int:
    return db.one(f"SELECT COUNT(*) n FROM crm_jobs j WHERE {_IS_OPEN} AND j.due<?", (today(cfg).isoformat(),))["n"]


def history(db: Database, jid) -> list[dict]:
    return [dict(r) for r in db.query("SELECT * FROM crm_job_changes WHERE job_id=? ORDER BY at DESC, id DESC", (jid,))]
