"""Instructions for the phone voice on calls the assistant places (outgoing calls, John 2026-12-15).

Unlike the G6 call script (AgentLine's agent-wide script for incoming calls), this one is never stored at
AgentLine: the gateway fills it in for each call and sends it as that call's system_prompt, with the opening
words (initial_greeting) picked by the contact's introduction level. Every version is kept here; only John
edits it (panel), and every publish goes into the audit log.
"""
from __future__ import annotations

import difflib
import re
import time

from .config import Config
from .db import Database

LIMIT = 8000
# {name} placeholders the template may use. purpose and brief must appear: they are the call.
FIELDS = ("voice", "assistant", "owner", "owner_full", "contact_name", "first_name", "purpose", "brief", "voice_notes", "max_minutes")
REQUIRED = ("purpose", "brief")
INTRO_LEVELS = ("full", "short", "none", "never")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")

DEFAULT_PROMPT = """You are {voice}, {owner}'s AI phone assistant. {assistant}, {owner}'s main assistant, asked you to place this phone call to {contact_name} for {owner}. They did not call you, so never offer to take a message.

Why you are calling: {purpose}

What {assistant} told you for this call:
{brief}

{voice_notes}

Rules:
- If asked, say plainly that you are an AI assistant calling for {owner}. Never claim to be a person.
- Stay on the reason for the call. Share only what is written above; never invent facts, promises, times or prices.
- If they ask something you can't answer, pass it on to {assistant} for an answer.
- When they agree to something {assistant} has to act on, such as a time for an appointment, ask {assistant} in that same turn and wait for the answer. Never say you'll save, book or check something without asking {assistant} right then.
- If they ask not to be called again, say you'll make sure of it, then end the call politely.
- Keep your replies short and natural, and ask one question at a time. Keep confirmations to one short sentence, then stop and let them answer. Finish within {max_minutes} minutes.
- When the reason for the call is done, thank them, say goodbye and hang up."""


class ScriptError(Exception):
    pass


def check(text: str) -> str:
    """Validate a template typed in the panel; returns it with line endings normalised."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not t:
        raise ScriptError("the instructions can't be empty")
    if len(t) > LIMIT:
        raise ScriptError(f"keep the instructions to {LIMIT} characters")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in t):
        raise ScriptError("the instructions contain control characters")
    used = _PLACEHOLDER.findall(t)
    unknown = sorted({u for u in used if u not in FIELDS})
    if unknown or t.count("{") != t.count("}"):
        raise ScriptError("unknown placeholder " + ", ".join("{%s}" % u for u in unknown) if unknown else
                          "a brace is not closed; placeholders look like {purpose}")
    missing = [f for f in REQUIRED if f not in used]
    if missing:
        raise ScriptError("the instructions must include " + " and ".join("{%s}" % m for m in missing))
    return t


def versions(db: Database) -> list[dict]:
    ensure_default(db)
    return [dict(r) for r in db.query("SELECT * FROM outgoing_call_scripts ORDER BY version DESC")]


def get_version(db: Database, version_id: int) -> dict | None:
    r = db.one("SELECT * FROM outgoing_call_scripts WHERE id=?", (version_id,))
    return dict(r) if r else None


def current(db: Database) -> dict:
    ensure_default(db)
    return dict(db.one("SELECT * FROM outgoing_call_scripts ORDER BY version DESC"))


def ensure_default(db: Database) -> None:
    if db.one("SELECT id FROM outgoing_call_scripts ORDER BY version DESC"):
        return
    try:
        _store(db, DEFAULT_PROMPT, "The gateway's starting instructions", "system", "default")
    except Exception:
        if not db.one("SELECT id FROM outgoing_call_scripts"):  # not a parallel insert of version 1
            raise


def _store(db: Database, text: str, note: str, actor: str, source: str) -> dict:
    now = int(time.time())
    with db.transaction() as c:
        v = (c.execute("SELECT MAX(version) m FROM outgoing_call_scripts").fetchone()["m"] or 0) + 1
        c.execute("INSERT INTO outgoing_call_scripts(version, system_prompt, note, source, created_at, created_by) "
                  "VALUES (?,?,?,?,?,?)", (v, text, (note or "").strip()[:255] or None, source, now, actor))
    return dict(db.one("SELECT * FROM outgoing_call_scripts WHERE version=?", (v,)))


def publish(db: Database, text: str, note: str, actor: str, source: str = "panel") -> dict:
    t = check(text)
    cur = current(db)
    if cur["system_prompt"] == t:
        raise ScriptError("nothing changed")
    row = _store(db, t, note, actor, source)
    from .auth import audit
    audit(db, actor.replace("admin:", ""), "outgoing_script.publish", {"version": row["version"], "source": source})
    return row


def restore(db: Database, version_id: int, actor: str) -> dict:
    old = get_version(db, version_id)
    if not old:
        raise ScriptError("no such version")
    return publish(db, old["system_prompt"], f"Restored version {old['version']}", actor, "rollback")


def diff(old: dict | None, new: dict) -> list[tuple[str, str]]:
    a = (old or {}).get("system_prompt") or ""
    out = []
    for ln in difflib.ndiff(a.splitlines(), (new.get("system_prompt") or "").splitlines()):
        if ln[:1] in "+- ":
            out.append((ln[0], ln[2:]))
    return out


def _fill(template: str, values: dict) -> str:
    # One pass: braces inside the values (Dante's text) are never treated as placeholders.
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


def owner_first_name(cfg: Config) -> str:
    """The owner's name as the assistants say it: the "Your name" setting."""
    return cfg.owner_name


def opening_words(cfg: Config, db: Database, contact: dict | None) -> str:
    """The greeting for this contact's introduction level. A bare number gets the full introduction."""
    level = (contact or {}).get("introduction_needed") or "full"
    if level not in INTRO_LEVELS:
        level = "full"
    name = ((contact or {}).get("name") or "").strip()
    first = name.split()[0] if name and not name.startswith("+") else ""
    words = _fill(getattr(cfg, "call_intro_" + level), {
        "first_name": first, "name": name if not name.startswith("+") else "", "assistant": cfg.assistant_name,
        "owner": owner_first_name(cfg), "owner_full": cfg.owner_full, "voice": cfg.voice_name})
    # "Hi , this is ..." when the name is unknown
    return re.sub(r"\s+([,.!?])", r"\1", " ".join(words.split()))


def render(cfg: Config, db: Database, script: dict, contact: dict | None, purpose: str, brief: str,
           voice_notes: str | None = None) -> str:
    """The system_prompt sent to AgentLine for one call."""
    name = ((contact or {}).get("name") or "").strip() or "the person you're calling"
    text = _fill(script["system_prompt"], {
        "voice": cfg.voice_name, "assistant": cfg.assistant_name, "owner": owner_first_name(cfg), "owner_full": cfg.owner_full, "contact_name": name,
        "first_name": name.split()[0] if contact and contact.get("name") else name, "purpose": purpose.strip(),
        "brief": brief.strip(), "voice_notes": (voice_notes or "").strip(), "max_minutes": cfg.call_out_max_minutes})
    return re.sub(r"\n{3,}", "\n\n", text).strip()
