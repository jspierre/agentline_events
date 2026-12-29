"""Money in the CRM (v0.35.0): what clients owe, what they paid, and the balance.

A record, not accounting software: it sends no invoices, takes no payments, works out no tax, and refuses card and bank
account numbers. Amounts are whole cents. Nothing is deleted: an entry can be changed or voided, and every change keeps
what it was before.

Payments aren't tied to one amount due. They cover the oldest amounts first, and that is how "overdue" is worked out.

Clients' money stays private: the assistant sees it only if the owner allows it (assistant_money, off at first). While it
may, its texts that mention money wait for approval, and the phone voice is never given any of it.
"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import date, timedelta
from decimal import Decimal

from . import contacts as C
from . import outgoing
from .clients import _someone, today
from .config import Config
from .db import Database

METHODS = {"cash": "Cash", "check": "Check", "card": "Card", "zelle": "Zelle", "other": "Other"}
ACCESS = {"off": "No", "read": "It may look", "write": "It may look and add"}
MOST = 10_000_000_00
PER_PERSON = 5000
AGAIN_S = 600                      # the assistant sending the very same entry twice in this time is a repeat
FIELDS = ("cents", "what", "day", "due", "invoice", "method")

_AMOUNT = re.compile(r"\$?\s*(\d{1,3}(?:,\d{3})+|\d{1,9})(\.\d{1,2})?")
_IN_TEXT = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)|(?<![\d.,])(\d[\d,]*(?:\.\d{1,2})?)\s?(?:dollars|bucks|usd)\b", re.I)
_PRIVATE = re.compile(r"\b(owes?|owed|owing|balance|overdue|past[ -]due|amount due|unpaid|outstanding)\b", re.I)
_ABOUT = re.compile(r"\b(invoices?|payments?)\b", re.I)


# --- reading what was typed -------------------------------------------------------------------------------

def cents(raw) -> int:
    if isinstance(raw, bool) or raw is None or str(raw).strip() == "":
        raise C.ContactError("enter an amount")
    m = _AMOUNT.fullmatch(str(raw).strip())
    if not m:
        raise C.ContactError("enter the amount like 250 or 1,250.50")
    n = int(Decimal(m[1].replace(",", "") + (m[2] or "")) * 100)
    if not 0 < n <= MOST:
        raise C.ContactError("the amount must be more than zero" if n <= 0 else "that amount is too large")
    return n


def dollars(n: int) -> str:
    n = abs(int(n))
    return f"${n // 100:,}" + (f".{n % 100:02d}" if n % 100 else "")


def _day(raw, cfg: Config, field: str, *, ahead: int) -> str:
    raw = str(raw or "").strip()
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        try:
            d = date.fromisoformat(C.parse_us_date(raw))
        except ValueError:
            raise C.ContactError(f"pick a date for {field}") from None
    if not date(2000, 1, 1) <= d <= today(cfg) + timedelta(days=ahead):
        raise C.ContactError(f"check the date for {field}: it is too far away" if ahead else f"{field} can't be in the future")
    return d.isoformat()


def _words(raw, field: str, most: int, numbers: bool = False) -> str | None:
    text = " ".join((C._clean_text(raw, field, most) or "").split()) or None
    if text and (outgoing.core_findings(text) or not numbers and re.search(r"(?<!\d)\d(?:[ -]?\d){8,}(?!\d)", text)):
        raise C.ContactError("that looks like a card or account number; the CRM doesn't keep those")
    return text


def _clean(cfg: Config, kind: str, f: dict) -> dict:
    out = {"cents": cents(f.get("amount")), "what": _words(f.get("what"), "what it is for" if kind == "due" else "note", 200),
           "day": _day(f.get("day") or today(cfg).isoformat(), cfg, "the entry" if kind == "due" else "the payment", ahead=0),
           "due": None, "invoice": None, "method": None}
    if kind == "due":
        out["due"] = _day(f["due"], cfg, "when it's due", ahead=3660) if f.get("due") else None
        out["invoice"] = _words(f.get("invoice"), "invoice number", 40, True)
    else:
        out["method"] = f.get("method") or None
        if out["method"] and out["method"] not in METHODS:
            raise C.ContactError("how it was paid must be one of: " + ", ".join(METHODS))
    return out


# --- entries ------------------------------------------------------------------------------------------------

def entry(db: Database, mid) -> dict | None:
    r = db.one("SELECT m.*, c.name FROM crm_money m JOIN contacts c ON c.id=m.contact_id WHERE m.id=?", (mid,))
    return dict(r) if r else None


def add(db: Database, cfg: Config, contact_id, kind: str, fields: dict, actor: str, once: str | None = None) -> dict:
    """once: a form's own number, so a form sent twice is saved once."""
    if kind not in ("due", "paid"):
        raise C.ContactError("type must be due or paid")
    c = _someone(db, contact_id)
    if c["is_owner"]:
        raise C.ContactError("that is {owner}, not a client")
    f, now = _clean(cfg, kind, fields), int(time.time())
    once = once[:32] if once else None
    with db.transaction() as t:
        was = t.execute("SELECT id FROM crm_money WHERE once=?", (once,)).fetchone() if once else None
        if was:
            mid = was["id"]
        else:
            if t.execute("SELECT COUNT(*) n FROM crm_money WHERE contact_id=?", (c["id"],)).fetchone()["n"] >= PER_PERSON:
                raise C.ContactError("this person has too many entries")
            t.execute("INSERT INTO crm_money(contact_id, kind, cents, what, day, due, invoice, method, once, created_at, "
                      "created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (c["id"], kind, *(f[k] for k in FIELDS), once, now, actor))
            mid = t.execute("SELECT MAX(id) m FROM crm_money WHERE contact_id=?", (c["id"],)).fetchone()["m"]
    return entry(db, mid)


def repeat_of(db: Database, cfg: Config, contact_id, kind: str, fields: dict) -> dict | None:
    """The same entry, added by the assistant a moment ago."""
    f = _clean(cfg, kind, fields)
    for r in db.query("SELECT * FROM crm_money WHERE contact_id=? AND kind=? AND cents=? AND day=? AND created_by='dante' AND "
                      "voided_at IS NULL AND created_at>?", (contact_id, kind, f["cents"], f["day"], int(time.time()) - AGAIN_S)):
        if all(r[k] == f[k] for k in FIELDS):
            return entry(db, r["id"])
    return None


def _log(t, e: dict, action: str, actor: str) -> None:
    t.execute("INSERT INTO crm_money_changes(money_id, at, by_whom, action, was_json) VALUES (?,?,?,?,?)",
              (e["id"], int(time.time()), actor, action, json.dumps({k: e[k] for k in FIELDS})))


def change(db: Database, cfg: Config, mid, fields: dict, actor: str) -> dict:
    e = entry(db, mid)
    if not e or e["voided_at"]:
        raise C.ContactError("no such entry")
    f = _clean(cfg, e["kind"], fields)
    if any(f[k] != e[k] for k in FIELDS):
        with db.transaction() as t:
            _log(t, e, "change", actor)
            t.execute(f"UPDATE crm_money SET {', '.join(k + '=?' for k in FIELDS)} WHERE id=?", (*(f[k] for k in FIELDS), e["id"]))
    return entry(db, mid)


def void(db: Database, mid, actor: str, on: bool = True) -> dict:
    e = entry(db, mid)
    if not e:
        raise C.ContactError("no such entry")
    if bool(e["voided_at"]) != on:
        with db.transaction() as t:
            _log(t, e, "void" if on else "unvoid", actor)
            t.execute("UPDATE crm_money SET voided_at=? WHERE id=?", (int(time.time()) if on else None, e["id"]))
    return entry(db, mid)


def history(db: Database, e: dict) -> list[dict]:
    """What was changed, newest first: each change with only the values it replaced."""
    rows = [dict(r) for r in db.query("SELECT * FROM crm_money_changes WHERE money_id=? ORDER BY id", (e["id"],))]
    after = {k: e[k] for k in FIELDS}
    for r in reversed(rows):
        was = json.loads(r["was_json"])
        r["was"] = {k: was.get(k) for k in FIELDS if was.get(k) != after[k]}
        after = {k: was.get(k) for k in FIELDS}
    return rows[::-1]


def entries(db: Database, contact_id: str, limit: int = PER_PERSON) -> list[dict]:
    return [dict(r) for r in db.query("SELECT * FROM crm_money WHERE contact_id=? ORDER BY day DESC, id DESC LIMIT ?",
                                      (contact_id, limit))]


# --- balances -----------------------------------------------------------------------------------------------

def _account(rows: list, t: str) -> dict:
    """rows: one person's entries that aren't voided. Payments cover the amounts that fell due first."""
    dues = sorted((r for r in rows if r["kind"] == "due"), key=lambda r: (r["due"] or "9999", r["day"], r["id"]))
    owed, paid = sum(r["cents"] for r in dues), sum(r["cents"] for r in rows if r["kind"] == "paid")
    left, overdue, since, next_due = paid, 0, None, None
    for r in dues:
        open_ = max(0, r["cents"] - left)
        left = max(0, left - r["cents"])
        if open_ and r["due"] and r["due"] < t:
            overdue, since = overdue + open_, since or r["due"]
        elif open_ and r["due"] and not next_due:
            next_due = r["due"]
    return {"balance": owed - paid, "owed": owed, "paid": paid, "overdue": overdue, "since": since, "next_due": next_due,
            "count": len(rows)}


def account(db: Database, cfg: Config, contact_id: str) -> dict:
    return _account([r for r in entries(db, contact_id) if not r["voided_at"]], today(cfg).isoformat())


def overview(db: Database, cfg: Config) -> dict:
    """Everybody, people who were removed from the list too: what they owe doesn't go away."""
    t, people = today(cfg).isoformat(), {}
    for r in db.query("SELECT m.*, c.name, c.archived_at FROM crm_money m JOIN contacts c ON c.id=m.contact_id WHERE "
                      "m.voided_at IS NULL"):
        people.setdefault(r["contact_id"], []).append(r)
    rows = [{"id": k, "name": v[0]["name"], "removed": bool(v[0]["archived_at"]), **_account(v, t)} for k, v in people.items()]
    paid = [r for v in people.values() for r in v if r["kind"] == "paid"]
    return {"owing": sorted((p for p in rows if p["balance"] > 0), key=lambda p: (-p["balance"], p["name"])),
            "ahead": sorted((p for p in rows if p["balance"] < 0), key=lambda p: (p["balance"], p["name"])),
            "total": sum(p["balance"] for p in rows if p["balance"] > 0), "overdue": sum(p["overdue"] for p in rows),
            "late": sum(1 for p in rows if p["overdue"]),
            "month": sum(r["cents"] for r in paid if r["day"][:7] == t[:7]),
            "year": sum(r["cents"] for r in paid if r["day"][:4] == t[:4]),
            "recent": sorted(paid, key=lambda r: (r["day"], r["id"]), reverse=True)[:5], "any": bool(rows)}


def years(db: Database) -> list[str]:
    return [r["y"] for r in db.query("SELECT DISTINCT SUBSTR(day,1,4) y FROM crm_money WHERE voided_at IS NULL ORDER BY y DESC")]


def export(db: Database, cfg: Config, year: str | None = None) -> str:
    """For the bookkeeper, oldest first. Voided entries are left out, so the columns add up."""
    def safe(v):                                       # a name such as =1+1 must stay text in a spreadsheet
        v = str(v or "")
        return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Name", "Company", "Type", "For or note", "Invoice", "Due date", "Amount due", "Payment", "How paid",
                "Added by"])
    for r in db.query("SELECT m.*, c.name, c.organisation FROM crm_money m JOIN contacts c ON c.id=m.contact_id WHERE m.voided_at "
                      "IS NULL" + (" AND SUBSTR(m.day,1,4)=?" if year else "") + " ORDER BY m.day, m.id", (year,) if year else ()):
        n = f"{r['cents'] // 100}.{r['cents'] % 100:02d}"
        due = r["kind"] == "due"
        w.writerow([r["day"], safe(r["name"]), safe(r["organisation"]), "Amount due" if due else "Payment", safe(r["what"]),
                    safe(r["invoice"]), r["due"] or "", n if due else "", "" if due else n, METHODS.get(r["method"], ""),
                    cfg.assistant_name if r["created_by"] == "dante" else r["created_by"].replace("admin:", "")])
    return "\ufeff" + out.getvalue()


# --- keeping it private --------------------------------------------------------------------------------------

def mentions(db: Database, cfg: Config, text: str, *, voice: bool = False) -> bool:
    """Does something the assistant wrote mention a client's money? Only asked while the assistant may see money.
    Ordinary prices are fine: an amount counts when it is one that is recorded for somebody, or somebody's balance."""
    if cfg.assistant_money == "off" or not text:
        return False
    if _PRIVATE.search(text) or (not voice and _ABOUT.search(text)):
        return True
    said = set()
    for m in _IN_TEXT.finditer(text):
        try:
            said.add(cents((m[1] or m[2]).rstrip(",")))
        except C.ContactError:
            continue
    if not said:
        return False
    these = f"cents IN ({','.join('?' * len(said))})"
    if db.one(f"SELECT 1 FROM crm_money WHERE voided_at IS NULL AND {these}", tuple(said)) or \
            db.one(f"SELECT 1 FROM crm_jobs WHERE removed_at IS NULL AND {these}", tuple(said)):
        return True
    o = overview(db, cfg)
    return bool(said & {o["total"], o["overdue"], *(abs(p["balance"]) for p in o["owing"] + o["ahead"]), *(p["overdue"] for p in o["owing"])})
