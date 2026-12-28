"""Instructions for the phone voice on calls the assistant places (outgoing calls, John 2026-12-15).

Unlike the G6 call script (AgentLine's agent-wide script for incoming calls), this one is never stored at
AgentLine: the gateway fills it in for each call and sends it as that call's system_prompt, with the opening
words (initial_greeting) picked by the contact's introduction level. Every version is kept here; only John
edits it (panel), and every publish goes into the audit log.

Quick-question calls (v0.27.0) have their own template and versions (question_call_scripts): no names at all,
the voice just asks the question ("Hi there. I was wondering what time you close today?").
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


# Quick-question calls (John, 2026-12-19): a business's hours, a price, whether something is in stock. Nobody's
# name or details: only the question and any details the assistant gave.
QUESTION_FIELDS = ("question", "brief", "max_minutes")
QUESTION_REQUIRED = ("question",)
DEFAULT_QUESTION_PROMPT = """You are an AI phone assistant making a short call to ask one quick question. Your opening words already greeted them and asked it. The question: {question}

Details for the question (if any):
{brief}

Rules:
- Don't give any name: not your own, not the name of anyone you are calling for, and no company name. Share no personal details, phone numbers or addresses. If they ask who is calling, say you're an AI assistant calling with a quick question.
- If they need a name, an account, a phone number or anything personal before they can answer, say thanks, that you'll pass that on, then say goodbye and hang up. Don't make anything up.
- If asked, say plainly that you are an AI assistant. Never claim to be a person.
- Listen to the answer. You may ask one or two short follow-up questions that help answer the question (such as which size or which location). If they ask you to choose between options you weren't told about, pass the question on for an answer.
- Never agree to buy, order, book or pay for anything.
- If you reach a recording or voicemail, don't leave a message unless it is needed; at most say you'll try another time.
- Keep replies short and natural. Finish within {max_minutes} minutes.
- When you have the answer, thank them, say goodbye and hang up."""

KINDS = {"person": {"table": "outgoing_call_scripts", "default": None, "fields": None, "required": None},
         "question": {"table": "question_call_scripts", "default": None, "fields": None, "required": None}}


def _kind(kind: str) -> dict:
    k = KINDS.get(kind)
    if k is None:
        raise ValueError(f"unknown script kind {kind!r}")
    if k["default"] is None:  # filled lazily: the constants are defined above
        k.update({"default": DEFAULT_PROMPT if kind == "person" else DEFAULT_QUESTION_PROMPT,
                  "fields": FIELDS if kind == "person" else QUESTION_FIELDS,
                  "required": REQUIRED if kind == "person" else QUESTION_REQUIRED})
    return k


class ScriptError(Exception):
    pass


def check(text: str, kind: str = "person") -> str:
    """Validate a template typed in the panel; returns it with line endings normalised."""
    k = _kind(kind)
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not t:
        raise ScriptError("the instructions can't be empty")
    if len(t) > LIMIT:
        raise ScriptError(f"keep the instructions to {LIMIT} characters")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in t):
        raise ScriptError("the instructions contain control characters")
    used = _PLACEHOLDER.findall(t)
    unknown = sorted({u for u in used if u not in k["fields"]})
    if unknown or t.count("{") != t.count("}"):
        if unknown and kind == "question":
            raise ScriptError("unknown placeholder " + ", ".join("{%s}" % u for u in unknown) +
                              ": quick-question calls give no names, so only " +
                              ", ".join("{%s}" % f for f in k["fields"]) + " can be used")
        raise ScriptError("unknown placeholder " + ", ".join("{%s}" % u for u in unknown) if unknown else
                          "a brace is not closed; placeholders look like {purpose}")
    missing = [f for f in k["required"] if f not in used]
    if missing:
        raise ScriptError("the instructions must include " + " and ".join("{%s}" % m for m in missing))
    return t


def versions(db: Database, kind: str = "person") -> list[dict]:
    ensure_default(db, kind)
    return [dict(r) for r in db.query(f"SELECT * FROM {_kind(kind)['table']} ORDER BY version DESC")]


def get_version(db: Database, version_id: int, kind: str = "person") -> dict | None:
    r = db.one(f"SELECT * FROM {_kind(kind)['table']} WHERE id=?", (version_id,))
    return dict(r) if r else None


def previous(db: Database, row: dict, kind: str = "person") -> dict | None:
    r = db.one(f"SELECT * FROM {_kind(kind)['table']} WHERE version<? ORDER BY version DESC", (row["version"],))
    return dict(r) if r else None


def current(db: Database, kind: str = "person") -> dict:
    ensure_default(db, kind)
    return dict(db.one(f"SELECT * FROM {_kind(kind)['table']} ORDER BY version DESC"))


def ensure_default(db: Database, kind: str = "person") -> None:
    k = _kind(kind)
    if db.one(f"SELECT id FROM {k['table']} ORDER BY version DESC"):
        return
    try:
        _store(db, k["default"], "The gateway's starting instructions", "system", "default", kind)
    except Exception:
        if not db.one(f"SELECT id FROM {k['table']}"):  # not a parallel insert of version 1
            raise


def _store(db: Database, text: str, note: str, actor: str, source: str, kind: str = "person") -> dict:
    table = _kind(kind)["table"]
    now = int(time.time())
    with db.transaction() as c:
        v = (c.execute(f"SELECT MAX(version) m FROM {table}").fetchone()["m"] or 0) + 1
        c.execute(f"INSERT INTO {table}(version, system_prompt, note, source, created_at, created_by) "
                  "VALUES (?,?,?,?,?,?)", (v, text, (note or "").strip()[:255] or None, source, now, actor))
    return dict(db.one(f"SELECT * FROM {table} WHERE version=?", (v,)))


def publish(db: Database, text: str, note: str, actor: str, source: str = "panel", kind: str = "person") -> dict:
    t = check(text, kind)
    cur = current(db, kind)
    if cur["system_prompt"] == t:
        raise ScriptError("nothing changed")
    row = _store(db, t, note, actor, source, kind)
    from .auth import audit
    audit(db, actor.replace("admin:", ""), "outgoing_script.publish" if kind == "person" else "question_script.publish",
          {"version": row["version"], "source": source})
    return row


def restore(db: Database, version_id: int, actor: str, kind: str = "person") -> dict:
    old = get_version(db, version_id, kind)
    if not old:
        raise ScriptError("no such version")
    return publish(db, old["system_prompt"], f"Restored version {old['version']}", actor, "rollback", kind)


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
    from .contacts import call_name
    first = (contact or {}).get("say_as") or call_name(contact)   # "Al", "Mr. Turner", or how it sounds
    words = _fill(getattr(cfg, "call_intro_" + level), {
        "first_name": first, "name": name if not name.startswith("+") else "", "assistant": cfg.assistant_name,
        "owner": owner_first_name(cfg), "owner_full": cfg.owner_full, "voice": cfg.voice_name})
    # "Hi , this is ..." when the name is unknown
    return re.sub(r"\s+([,.!?])", r"\1", " ".join(words.split()))


def render(cfg: Config, db: Database, script: dict, contact: dict | None, purpose: str, brief: str,
           voice_notes: str | None = None) -> str:
    """The system_prompt sent to AgentLine for one call."""
    name = ((contact or {}).get("name") or "").strip() or "the person you're calling"
    from .contacts import call_name
    c = contact or {}
    call = call_name(c)
    if call and (call != name.split()[0] or c.get("say_as")) and not c.get("is_company"):
        said = f', said "{c["say_as"]}"' if c.get("say_as") else ""
        name = f'{name} (address them as "{call}"{said})'
    text = _fill(script["system_prompt"], {
        "voice": cfg.voice_name, "assistant": cfg.assistant_name, "owner": owner_first_name(cfg), "owner_full": cfg.owner_full, "contact_name": name,
        "first_name": call or name, "purpose": purpose.strip(),
        "brief": brief.strip(), "voice_notes": (voice_notes or "").strip(), "max_minutes": cfg.call_out_max_minutes})
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def tidy_question(q: str) -> str:
    """The assistant's question as it follows "I was wondering": no leading "I was wondering", no final ? or ."""
    q = " ".join(str(q or "").split())
    q = re.sub(r"^(hi( there)?[,.!]?\s*)?(i was wondering|i'm wondering|i wonder)[,:]?\s+", "", q, flags=re.I)
    q = q.rstrip(" ?.!")
    if len(q) > 1 and q[0].isupper() and not q[1].isupper() and not q.startswith("I "):
        q = q[0].lower() + q[1:]  # "What time..." -> "what time..." (keeps "I", "IKEA", "iPhone")
    return q


def question_words(cfg: Config, question: str) -> str:
    """The opening words of a quick-question call."""
    words = _fill(cfg.call_intro_question, {"question": tidy_question(question)})
    words = re.sub(r"\s+([,.!?])", r"\1", " ".join(words.split()))
    return re.sub(r"\?\?+", "?", words)


def render_question(cfg: Config, script: dict, question: str, brief: str) -> str:
    """The system_prompt for a quick-question call: no names, only the question."""
    text = _fill(script["system_prompt"], {"question": tidy_question(question),
                                           "brief": (brief or "").strip() or "(none)",
                                           "max_minutes": cfg.quick_call_max_minutes})
    return re.sub(r"\n{3,}", "\n\n", text).strip()
