"""G6 call scripts (John, 2026-12-12): the phone voice's greeting, instructions and voicemail message, with
versions and rollback, plus per-contact notes the voice sees only on calls with that number.

Uses only AgentLine's documented API (api.agentline.cloud/openapi.json, read 2026-12-12):
- PATCH /v1/agents/{id} with initial_greeting / system_prompt / voicemail_message. "Overwrites the fields
  you send ... the old values are not kept. Changes apply to the next inbound or outbound call." So the
  gateway keeps the versions itself.
- PUT /v1/agents/{id}/contact-facts {phone_number, key, value<=400} and DELETE ...?phone_number&key: "The
  hosted voice sees it only on calls with that number."
Only John edits these (panel). Every publish is in the audit log.
"""
from __future__ import annotations

import difflib
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config
from .db import Database

log = logging.getLogger("bridge")

API = "https://api.agentline.cloud"
FIELDS = ("initial_greeting", "system_prompt", "voicemail_message")
LABELS = {"initial_greeting": "Greeting", "system_prompt": "Instructions for the phone voice",
          "voicemail_message": "Voicemail message"}
LIMITS = {"initial_greeting": 600, "system_prompt": 20000, "voicemail_message": 1000}
FACT_KEY = "notes"
FACT_MAX = 400  # AgentLine's documented maximum for a contact fact


class ScriptError(Exception):
    pass


def agentline_call(cfg: Config, method: str, path: str, payload: dict | None = None, params: dict | None = None):
    """One write (or read) to AgentLine. Replaced in tests."""
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(API + path + q, data=data, method=method,
                                 headers={"Authorization": "Bearer " + cfg.agentline_api_key,
                                          "Content-Type": "application/json", "User-Agent": "dante-gateway"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("detail")
        except Exception:
            detail = None
        if e.code == 404 and method == "DELETE":
            return None  # nothing to delete
        msg = detail if isinstance(detail, str) else ""
        raise ScriptError(f"AgentLine answered HTTP {e.code}{': ' + msg[:200] if msg else ''}") from None
    except Exception as e:
        raise ScriptError(f"AgentLine unreachable ({type(e).__name__})") from None


def _ready(cfg: Config):
    if not (cfg.agentline_api_key and cfg.agentline_agent_id):
        raise ScriptError("AgentLine isn't set up on the gateway")


# -- the script ----------------------------------------------------------------------------------------

def live(cfg: Config) -> dict:
    _ready(cfg)
    a = agentline_call(cfg, "GET", f"/v1/agents/{cfg.agentline_agent_id}") or {}
    return {f: a.get(f) or "" for f in FIELDS}


def filled(cfg: Config, values: dict) -> dict:
    """What AgentLine gets: {owner}, {assistant} and {voice} replaced by the names in Settings (John,
    2026-12-15). Versions here keep the placeholders; AgentLine's copy has the names."""
    return {f: cfg.name(values.get(f) or "") for f in FIELDS}


def versions(db: Database) -> list[dict]:
    return [dict(r) for r in db.query("SELECT * FROM call_scripts ORDER BY version DESC")]


def get_version(db: Database, version_id: int) -> dict | None:
    r = db.one("SELECT * FROM call_scripts WHERE id=?", (version_id,))
    return dict(r) if r else None


def current(db: Database) -> dict | None:
    r = db.one("SELECT * FROM call_scripts ORDER BY version DESC")
    return dict(r) if r else None


def _store(db: Database, values: dict, note: str, actor: str, source: str) -> dict:
    now = int(time.time())
    with db.transaction() as c:
        v = (c.execute("SELECT MAX(version) m FROM call_scripts").fetchone()["m"] or 0) + 1
        c.execute("INSERT INTO call_scripts(version, initial_greeting, system_prompt, voicemail_message, note, "
                  "source, created_at, created_by) VALUES (?,?,?,?,?,?,?,?)",
                  (v, values["initial_greeting"], values["system_prompt"], values["voicemail_message"],
                   (note or "")[:255], source, now, actor[:64]))
    return current(db)


def import_live(db: Database, cfg: Config, actor: str, note: str = "") -> dict:
    """Save what AgentLine has now as a new version (first visit, or after a change made elsewhere)."""
    values = live(cfg)
    cur = current(db)
    if cur and filled(cfg, cur) == values:
        return cur
    row = _store(db, values, note or "Imported from AgentLine", actor, "imported")
    from .auth import audit
    audit(db, actor, "call_script.import", {"version": row["version"]})
    return row


def drift(db: Database, cfg: Config) -> list[str] | None:
    """Fields AgentLine has that differ from the latest version (changed outside the gateway), or None if
    AgentLine can't be read."""
    cur = current(db)
    try:
        now = live(cfg)
    except ScriptError:
        return None
    if not cur:
        return list(FIELDS)
    want = filled(cfg, cur)
    return [f for f in FIELDS if want[f] != now[f]]


def clean(values: dict) -> dict:
    out = {}
    for f in FIELDS:
        v = (values.get(f) or "").replace("\r\n", "\n").strip()
        if len(v) > LIMITS[f]:
            raise ScriptError(f"{LABELS[f]} is longer than {LIMITS[f]} characters")
        if any(ord(ch) < 32 and ch not in "\n\t" for ch in v):
            raise ScriptError(f"{LABELS[f]} contains control characters")
        out[f] = v
    if not out["initial_greeting"]:
        raise ScriptError("the greeting can't be empty")
    if not out["system_prompt"]:
        raise ScriptError("the instructions can't be empty")
    return out


def publish(db: Database, cfg: Config, values: dict, note: str, actor: str, source: str = "panel") -> dict:
    """Push to AgentLine, then record the new version. Nothing is recorded if AgentLine refuses."""
    _ready(cfg)
    values = clean(values)
    now = live(cfg)
    send = filled(cfg, values)
    changed = {f: send[f] for f in FIELDS if send[f] != now[f]}
    if "voicemail_message" in changed and not changed["voicemail_message"]:
        changed["voicemail_message"] = ""  # documented as a string; empty clears it
    if changed:
        agentline_call(cfg, "PATCH", f"/v1/agents/{cfg.agentline_agent_id}", changed)
    cur = current(db)
    if cur and not changed and all((cur[f] or "") == values[f] for f in FIELDS):
        return cur  # nothing new
    row = _store(db, values, note, actor, source)
    from .auth import audit
    audit(db, actor, "call_script.publish", {"version": row["version"], "fields": sorted(changed), "source": source})
    log.info("call script version %d published by %s (fields: %s)", row["version"], actor, ",".join(sorted(changed)))
    return row


def restore(db: Database, cfg: Config, version_id: int, actor: str) -> dict:
    old = get_version(db, version_id)
    if not old:
        raise ScriptError("no such version")
    return publish(db, cfg, {f: old[f] or "" for f in FIELDS}, f"Restored version {old['version']}", actor,
                   source="rollback")


def diff(old: dict | None, new: dict) -> list[dict]:
    """Per field: [{"field", "label", "lines": [(kind, text)]}] with kind '+', '-' or ' '."""
    out = []
    for f in FIELDS:
        a = ((old or {}).get(f) or "").splitlines()
        b = (new.get(f) or "").splitlines()
        if a == b:
            continue
        lines = []
        for ln in difflib.ndiff(a, b):
            if ln.startswith("? "):
                continue
            lines.append((ln[0], ln[2:]))
        out.append({"field": f, "label": LABELS[f], "lines": lines})
    return out


# -- per-contact notes for the voice -----------------------------------------------------------------

def sync_contact_notes(db: Database, cfg: Config, contact: dict, old_numbers: list[str] | None = None) -> str | None:
    """Make AgentLine's contact fact match the contact: the notes on each of its numbers while it's Active
    and not archived, nothing otherwise (and nothing on numbers it no longer has). Returns an error or None."""
    if not (cfg.agentline_api_key and cfg.agentline_agent_id):
        return None
    notes = (contact.get("voice_notes") or "").strip()
    numbers = [p["value"] for p in contact.get("phones", [])]
    keep = bool(notes) and contact.get("status") == "active" and not contact.get("archived_at")
    path = f"/v1/agents/{cfg.agentline_agent_id}/contact-facts"
    err = None
    for n in numbers:
        try:
            if keep:
                agentline_call(cfg, "PUT", path, {"phone_number": n, "key": FACT_KEY, "value": notes[:FACT_MAX]})
            else:
                agentline_call(cfg, "DELETE", path, params={"phone_number": n, "key": FACT_KEY})
        except ScriptError as e:
            err = str(e)
    for n in set(old_numbers or []) - set(numbers):
        try:
            agentline_call(cfg, "DELETE", path, params={"phone_number": n, "key": FACT_KEY})
        except ScriptError as e:
            err = str(e)
    db.execute("UPDATE contacts SET voice_notes_error=? WHERE id=?", (err[:255] if err else None, contact["id"]))
    if err:
        log.warning("voice notes sync failed for contact=%s", contact["id"])
    return err


def contact_facts(cfg: Config, number: str) -> list:
    _ready(cfg)
    data = agentline_call(cfg, "GET", f"/v1/agents/{cfg.agentline_agent_id}/contact-facts",
                          params={"phone_number": number})
    if isinstance(data, dict):
        for k in ("facts", "data", "items"):
            if isinstance(data.get(k), list):
                return data[k]
    return data if isinstance(data, list) else []
