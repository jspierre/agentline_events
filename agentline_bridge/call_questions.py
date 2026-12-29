"""Questions the phone voice asks during a live call (John, 2026-12-12).

When AgentLine's hosted voice is asked something it can't answer from its script (e.g. "does John have time
next week?"), AgentLine posts a call.utterance event to the agent's webhook and the voice waits, saying
"still looking...", for facts to come back. With nobody answering, the caller heard 45 seconds of filler
before AgentLine gave up (call.runtime_failed, reason no_response).

Documented by AgentLine (api.agentline.cloud/openapi.json, read 2026-12-12):
- WebhookConfig.protocol 'agentline-relay/1' (default): "one call.utterance POST per task, answer in the
  response body or via push". Follow-ups arrive as the same turn_id with a higher revision.
- POST /v1/calls/{call_id}/context?turn_id=...: body {disposition, context}. disposition progress (not
  spoken, task stays open), done (final facts, settles the task), failed, noop. "An AgentLine API key as
  Authorization: Bearer also works", so the event's one-time push token is never needed or kept.
  HTTP 409: the turn is stale or cancelled. HTTP 410: the call ended.

What the gateway does, per John's setting call_question_mode:
- reply: answer at once with John's fixed instruction (call_question_reply), e.g. "nothing can be looked up;
  offer to take a message".
- assistant: send the question to the assistant (MCP event call.question) and wait for answer_call_question,
  up to call_question_wait_s, then hold (call_question_holds times, each the same wait again); then fall
  back to the fixed instruction. Only for callers John allows
  (call_question_who), never for a flagged (high-risk) question, and only while ChatGPT is subscribed.

The caller's words are untrusted. Caller ID is easy to fake on calls, so the assistant's answer is checked
before the voice gets it: 'never send' private details, card numbers, codes and passwords are refused, and
John's 'hold for approval' private details only reach a call if he allows that (call_question_private) and
the contact may receive them. Nothing can wait for approval on a live call, so a refused answer becomes the
fixed instruction instead.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from sqlalchemy.exc import IntegrityError

from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")

API = "https://api.agentline.cloud"
CALL_ID = re.compile(r"^call_[A-Za-z0-9_-]{4,64}$")
TURN_ID = re.compile(r"^turn_[A-Za-z0-9_-]{4,64}$")
RELAY_TYPES = ("call.utterance",)
EVENT_NAME = "call.question"
ANSWER_MAX = 1000
PUSH_TIMEOUT_S = 6
MAX_PUSH_ATTEMPTS = 4
DEFAULT_EXPIRES_S = 180      # AgentLine: "This stays open for up to three minutes"
EVENT_STALE_S = 200          # a call.question delivery older than this is useless: cancel it
LIVE_CALL_KEEP_S = 6 * 3600
TRANSCRIPT_TURNS = 30
TRANSCRIPT_CHARS = 4000


def fixed_reply(cfg: Config, db: Database | None = None, call_id: str | None = None) -> str:
    """The standard reply; on a call the assistant placed, the outgoing-call version (never "take a message")."""
    if db is not None and call_id and is_outgoing(db, call_id):
        return cfg.name(cfg.call_out_question_reply or "")[:ANSWER_MAX]
    return cfg.name(cfg.call_question_reply or "")[:ANSWER_MAX]


HOLDS_DONE = 99  # no more holds for this question (AgentLine refused one)
LATE_AFTER_TIMEOUT = "you answered after the caller was given the standard reply"


def slow_reply(cfg: Config) -> str:
    """Said while the assistant is still working (a 'partial' push: the question stays open)."""
    return cfg.name(cfg.call_question_slow_reply or "")[:ANSWER_MAX]


# Added to what the voice is given while the caller waits (John, 2026-12-22: each push made the voice reply
# afresh to the caller's last words, so it greeted "Hi Minerva" again and repeated itself). Stored text and the
# Calls page keep the plain answer.
MID_CALL = ("(You're in the middle of this call: carry on from where you left off. Don't greet the caller "
            "again and don't repeat what you've already said. Say this once. This is the latest word on what the "
            "caller asked and replaces anything you were told before about it.)")


def mid_call(text: str) -> str:
    return f"{text}\n{MID_CALL}"


def is_outgoing(db: Database, call_id) -> bool:
    from .outgoing_calls import try_for_call
    return try_for_call(db, call_id) is not None


# --- AgentLine -------------------------------------------------------------------------------------------

def push_context(cfg: Config, call_id: str, turn_id: str | None, disposition: str, context: str | None) -> int | None:
    """POST /v1/calls/{call_id}/context. Returns the HTTP status (None: no answer). Replaced in tests.
    turn_id None only with disposition 'facts' (a briefing for the rest of the call)."""
    body = {"disposition": disposition}
    if context is not None:
        body["context"] = context
    q = ("?" + urllib.parse.urlencode({"turn_id": turn_id})) if turn_id else ""
    req = urllib.request.Request(
        f"{API}/v1/calls/{urllib.parse.quote(call_id)}/context" + q,
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + cfg.agentline_api_key, "Content-Type": "application/json",
                 "User-Agent": "dante-gateway"})
    try:
        with urllib.request.urlopen(req, timeout=PUSH_TIMEOUT_S) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        log.warning("call question push to AgentLine failed: %s", type(e).__name__)
        return None


def lookup_caller(cfg: Config, call_id: str) -> str | None:
    """GET /v1/calls/{call_id}: the caller's number when call.received hasn't arrived (yet). Replaced in tests."""
    req = urllib.request.Request(f"{API}/v1/calls/{urllib.parse.quote(call_id)}", method="GET",
                                 headers={"Authorization": "Bearer " + cfg.agentline_api_key,
                                          "User-Agent": "dante-gateway"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            d = json.loads(r.read() or b"{}")
    except Exception as e:
        log.warning("call lookup failed: %s", type(e).__name__)
        return None
    if not isinstance(d, dict):
        return None
    if (d.get("direction") or "inbound") != "inbound":
        return None
    v = d.get("from_number") or d.get("from") or d.get("caller")
    return v if isinstance(v, str) else None


# --- stored webhook bodies -------------------------------------------------------------------------------

def sanitize_raw(raw: bytes) -> bytes:
    """A call.utterance body carries a one-time push token (also inside context_instructions): keep neither."""
    try:
        d = json.loads(raw)
    except ValueError:
        return b'{"note": "unparseable relay body not kept"}'
    if not isinstance(d, dict):
        return b"{}"

    def clean(x):
        if isinstance(x, dict):
            return {k: ("[removed]" if k in ("push_token", "context_instructions", "token") else clean(v))
                    for k, v in x.items()}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x
    return json.dumps(clean(d), ensure_ascii=False).encode()


# --- live calls: who is calling ----------------------------------------------------------------------------

def remember_call(db: Database, call_id: str | None, caller, direction) -> None:
    if not (isinstance(call_id, str) and CALL_ID.match(call_id) and isinstance(caller, str)):
        return
    if (direction or "inbound").lower() != "inbound":
        return
    try:
        db.execute("INSERT INTO live_calls(call_id, from_number, started_at) VALUES (?,?,?)",
                   (call_id, caller[:20], int(time.time())))
    except IntegrityError:
        pass


def caller_of(db: Database, cfg: Config, call_id: str) -> str | None:
    """The other person's number: the caller on incoming calls, the person called on the assistant's calls."""
    from .outgoing_calls import number_for_call
    ours = number_for_call(db, call_id)
    if ours:
        return ours
    row = db.one("SELECT from_number FROM live_calls WHERE call_id=?", (call_id,))
    if row:
        return row["from_number"]
    num = lookup_caller(cfg, call_id) if cfg.agentline_api_key else None
    if num:
        remember_call(db, call_id, num, "inbound")
    return num


# --- the webhook ------------------------------------------------------------------------------------------

def _fields(env: dict) -> dict:
    p = env.get("payload") if isinstance(env.get("payload"), dict) else {}
    src = {**env, **p}
    try:
        rev = int(src.get("revision") or 1)
    except (TypeError, ValueError):
        rev = 1
    try:
        exp = int(src.get("expires_in_s") or DEFAULT_EXPIRES_S)
    except (TypeError, ValueError):
        exp = DEFAULT_EXPIRES_S
    turn = src.get("turn_id") or src.get("task_id")
    return {"call_id": src.get("call_id"), "turn_id": turn, "revision": max(rev, 1),
            "ask": str(src.get("ask") or "")[:2000], "transcript": src.get("transcript"),
            "expires_in": min(max(exp, 10), 600)}


def _subscribed(db: Database, cfg: Config) -> bool:
    now = int(time.time())
    from .delivery import _matches
    for s in db.query("SELECT arguments_json FROM subscriptions WHERE name=? AND status='active' "
                      "AND (expires_at IS NULL OR expires_at>?)", (EVENT_NAME, now)):
        if _matches(json.loads(s["arguments_json"]), {"agentId": cfg.agentline_agent_id}, cfg):
            return True
    return False


def _quick_question_call(db: Database, call_id: str) -> bool:
    from .outgoing_calls import get, try_for_call
    t = try_for_call(db, call_id)
    row = get(db, t["outgoing_call_id"]) if t else None
    return bool(row and row.get("kind") == "question")


def _route(db: Database, cfg: Config, call_id: str, number: str | None, contact, flags) -> str | None:
    """None: send it to the assistant. Otherwise the reason the fixed reply is used."""
    if cfg.call_question_mode != "assistant":
        return "reply"
    from .scheduling import open_to
    anyone_books = open_to(cfg, contact)  # open booking: any caller but Drop may book (2026-12-24)
    if cfg.call_question_who == "active" and not (contact and contact["status"] == "active") \
            and not _quick_question_call(db, call_id) and not anyone_books:  # quick question: v0.27.0
        return "not_allowed"
    if contact and (contact["status"] == "drop" or (contact["status"] == "reject" and not anyone_books)):
        return "not_allowed"
    if any(f.get("severity") == "high" for f in flags):
        return "flagged"
    n = db.one("SELECT COUNT(*) c FROM call_questions WHERE call_id=? AND mode='assistant'", (call_id,))
    if n and n["c"] >= cfg.call_question_max_per_call:
        return "too_many"
    if not _subscribed(db, cfg):
        return "no_subscription"
    return None


def handle_utterance(db: Database, cfg: Config, env: dict) -> tuple[str, int | None]:
    """Record the question durably and start answering it. Returns (receipt outcome, row id)."""
    f = _fields(env)
    call_id, turn_id = f["call_id"], f["turn_id"]
    if not (isinstance(call_id, str) and CALL_ID.match(call_id) and isinstance(turn_id, str)
            and TURN_ID.match(turn_id)):
        log.warning("call question without a usable call_id/turn_id: not answered")
        return "bad_question", None
    now = int(time.time())
    row = db.one("SELECT * FROM call_questions WHERE call_id=? AND turn_id=?", (call_id, turn_id))
    if row:
        return _amend(db, cfg, row, f), row["id"]
    from . import contacts as C
    from . import gatekeeper, incoming
    number = caller_of(db, cfg, call_id)
    contact = None
    if number:
        try:
            contact = gatekeeper.contact_for_number(db, cfg, C.normalize_phone(number, cfg.default_country_code))
        except Exception:
            contact = None
    said = "\n".join([t["text"] for t in _transcript(f["transcript"]) if t["role"] != "agent"] + [f["ask"]])
    flags = incoming.scan(said, sender=number, sender_is_owner=bool(contact and contact["is_owner"]),
                          names=incoming.owner_names(db), extra_words=cfg.flag_extra_words,
                          assistant=cfg.assistant_name, owner=cfg.owner_name)
    why = _route(db, cfg, call_id, number, contact, flags)
    mode = "assistant" if why is None else "reply"
    wait = max(5, min(int(cfg.call_question_wait_s), f["expires_in"] - 5))
    standard = fixed_reply(cfg, db, call_id)  # read before the write transaction opens
    try:
        with db.transaction() as c:
            c.execute(
                "INSERT INTO call_questions(call_id, turn_id, revision, created_at, deadline_at, expires_at, "
                "from_number, contact_id, mode, route_reason, status, outcome, ask, reply_text, risk, attempts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (call_id, turn_id, f["revision"], now, now + wait, now + f["expires_in"],
                 (number or "")[:20] or None, contact["id"] if contact else None, mode, why or "assistant",
                 "waiting" if mode == "assistant" else "ready", None if mode == "assistant" else "reply",
                 f["ask"], None if mode == "assistant" else standard, incoming.risk(flags)))
    except IntegrityError:  # a concurrent retry of the same turn won
        return "duplicate", None
    row = db.one("SELECT * FROM call_questions WHERE call_id=? AND turn_id=?", (call_id, turn_id))
    if mode == "assistant":
        try:
            eid = _send_to_assistant(db, cfg, row, f, number, flags)
            db.execute("UPDATE call_questions SET event_id=? WHERE id=?", (eid, row["id"]))
        except Exception:
            log.exception("call question could not be sent to the assistant; using the fixed reply")
            db.execute("UPDATE call_questions SET status='ready', outcome='reply', route_reason='error', "
                       "reply_text=? WHERE id=? AND status='waiting'", (fixed_reply(cfg, db, call_id), row["id"]))
            mode = "reply"
        else:
            _async(_progress, cfg, db, row["id"])
    if mode == "reply":
        _async(settle, cfg, db, row["id"])
    log.info("call question %s/%s from %s -> %s (%s)", call_id, turn_id, mask_phone(number), mode, why or "routed")
    return ("question_" + mode), row["id"]


def _amend(db: Database, cfg: Config, row, f: dict) -> str:
    if f["revision"] <= row["revision"]:
        return "duplicate"
    db.execute("UPDATE call_questions SET revision=?, ask=? WHERE id=?", (f["revision"], f["ask"], row["id"]))
    if row["status"] == "waiting":
        fresh = db.one("SELECT * FROM call_questions WHERE id=?", (row["id"],))
        try:
            _send_to_assistant(db, cfg, fresh, f, fresh["from_number"], [])
        except Exception:
            log.exception("call question amendment could not be sent to the assistant")
    return "question_amended"


def _transcript(raw) -> list[dict]:
    """The call so far for the assistant. AgentLine sometimes splits one sentence into several lines ("Three",
    "PM would work."; John, 2026-12-15), so back-to-back lines from the same side are joined. Over the size
    limit, the oldest lines go: the newest are the ones that matter."""
    merged = []
    for t in (raw if isinstance(raw, list) else []):
        if not isinstance(t, dict):
            continue
        role = "agent" if str(t.get("role") or "").lower() in ("agent", "assistant", "ai", "bot") else "caller"
        text = " ".join(str(t.get("text") or "").split())
        if not text:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["text"] = (merged[-1]["text"] + " " + text)[:1000]
        else:
            merged.append({"role": role, "text": text[:1000]})
    out, total = [], 0
    for t in reversed(merged[-TRANSCRIPT_TURNS:]):
        total += len(t["text"])
        if total > TRANSCRIPT_CHARS:
            break
        out.append(t)
    return out[::-1]


def _send_to_assistant(db: Database, cfg: Config, row, f: dict, number, flags) -> str:
    from .agentline import _sender_contact
    from .delivery import enqueue_event
    from .incoming import risk
    from .subscriptions import iso
    data = {
        "callId": row["call_id"], "turnId": row["turn_id"], "revision": f["revision"],
        "agentId": cfg.agentline_agent_id, "question": f["ask"], "transcript": _transcript(f["transcript"]),
        "from": number, "senderContact": _sender_contact(db, cfg, number),
        "flags": flags, "riskLevel": risk(flags),
        "answerBy": iso(row["deadline_at"]), "askedAt": iso(row["created_at"]), "synthetic": False,
    }
    from . import outgoing_calls as OC
    t = OC.try_for_call(db, row["call_id"])
    if t:  # a call the assistant placed: "from" is the person called
        oc = OC.get(db, t["outgoing_call_id"])
        data["direction"] = "outbound"
        data["outgoingCall"] = {"outgoingCallId": oc["id"], "kind": oc.get("kind") or "person",
                                "purpose": oc["purpose"], "brief": oc["brief"] or ""}
        if oc.get("kind") == "question":
            data["outgoingCall"]["note"] = (f"A quick-question call: the voice gives no names. Answer without "
                                            f"{cfg.owner_name}'s name or any personal details.")
    else:
        data["direction"] = "inbound"
        from .scheduling import note_for
        from . import contacts as C
        contact = C.get(db, row["contact_id"]) if row["contact_id"] else None
        booking = note_for(cfg, contact, number)
        if booking:  # open booking: the caller isn't an approved contact
            data["booking"] = booking
        recent = OC.recent_for_dante(db, cfg, number)
        if recent:  # maybe returning one of the assistant's calls (John, 2026-12-15)
            data["recentOutgoingCalls"] = recent
    res = enqueue_event(db, cfg, name=EVENT_NAME, data=data, source="agentline",
                        provider_event_id=f"q:{row['call_id']}:{row['turn_id']}:{f['revision']}",
                        occurred_at=data["askedAt"])
    return res["eventId"]


def _async(fn, *args) -> None:
    threading.Thread(target=_guard, args=(fn, *args), daemon=True, name="call-question").start()


def _guard(fn, *args):
    try:
        fn(*args)
    except Exception:
        log.exception("call question job failed")


def _progress(cfg: Config, db: Database, row_id: int) -> None:
    row = db.one("SELECT call_id, turn_id, status FROM call_questions WHERE id=?", (row_id,))
    if row and row["status"] == "waiting":
        st = push_context(cfg, row["call_id"], row["turn_id"], "progress",
                          cfg.name("Checking with {assistant}, {owner}'s assistant."))
        log.info("call question %s progress note: HTTP %s", row["turn_id"], st)


def update_reply(cfg: Config) -> str:
    """Said every call_question_update_s seconds while the caller waits ('partial': the question stays open)."""
    return cfg.name(cfg.call_question_update_reply or "")[:ANSWER_MAX]


def _update(cfg: Config, db: Database, row_id: int) -> None:
    """Fill the silence while the assistant works (Charles, 2026-12-24). Doesn't move the deadline."""
    row = db.one("SELECT call_id, turn_id, status FROM call_questions WHERE id=?", (row_id,))
    if not row or row["status"] != "waiting":
        return
    st = push_context(cfg, row["call_id"], row["turn_id"], "partial", mid_call(update_reply(cfg)))
    log.info("call question %s still-checking update (partial): HTTP %s", row["turn_id"], st)


def _hold(cfg: Config, db: Database, row_id: int) -> None:
    """Say the "still working" reply now and keep the question open ('partial')."""
    row = db.one("SELECT call_id, turn_id, status, outcome FROM call_questions WHERE id=?", (row_id,))
    if not row or row["status"] != "waiting":
        return
    st = push_context(cfg, row["call_id"], row["turn_id"], "partial", mid_call(slow_reply(cfg)))
    log.info("call question %s hold (partial): HTTP %s", row["turn_id"], st)
    if st is not None and 200 <= st < 300:
        return
    if st in (409, 410):
        # 409: AgentLine already closed the question; 'timeout' lets a later answer still reach the voice as a
        # call fact. 410: the call ended.
        db.execute("UPDATE call_questions SET status='done', outcome=?, http_status=?, settled_at=? "
                   "WHERE id=? AND status='waiting' AND outcome='holding'",
                   ("timeout" if st == 409 else "call_ended", st, int(time.time()), row_id))
    else:  # AgentLine didn't take the hold: give the standard reply now rather than leave the caller waiting
        db.execute("UPDATE call_questions SET deadline_at=?, holds=? WHERE id=? AND status='waiting' "
                   "AND outcome='holding'", (int(time.time()), HOLDS_DONE, row_id))


def _late_fact(db: Database, cfg: Config, row, text: str) -> dict:
    """An answer that came after the caller got the standard reply: the call may still be on, so give it to
    the voice as a fact for the rest of the call ('facts' needs no open question). Checked like any answer."""
    why = check_answer(db, cfg, row, text)
    if why:
        raise AnswerRefused("refused", "not said to the caller (" + "; ".join(why) + "). Caller ID can be faked, "
                                       "so this can't be said on a call.")
    st = push_context(cfg, row["call_id"], None, "facts", mid_call(text))
    if st == 410:
        raise AnswerRefused("too_late", "not delivered: the call has ended")
    if st is None or not 200 <= st < 300:
        raise AnswerRefused("too_late", f"not delivered: {LATE_AFTER_TIMEOUT}, and AgentLine didn't take it "
                                        f"as a call fact (HTTP {st})")
    db.execute("UPDATE call_questions SET outcome='late_fact', answer=?, answered_at=? WHERE id=?",
               (text, int(time.time()), row["id"]))
    from .auth import audit
    audit(db, "dante", "call_question.late_fact", {"call_id": row["call_id"], "turn_id": row["turn_id"],
                                                   "contact_id": row["contact_id"]}, None)
    log.info("call question %s: late answer given to the voice as a call fact", row["turn_id"])
    return {"status": "delivered_late",
            "detail": LATE_AFTER_TIMEOUT + "; it was given to the phone voice as a fact for the rest of the call, "
                      "so it uses it from its next reply (don't answer again)"}


# --- settling a question -----------------------------------------------------------------------------------

def settle(cfg: Config, db: Database, row_id: int) -> str | None:
    """Push the row's reply_text if it is ready and nobody else is pushing it. Returns the new status."""
    now = int(time.time())
    n = db.execute("UPDATE call_questions SET status='pushing', claimed_at=? WHERE id=? AND "
                   "(status='ready' OR (status='pushing' AND claimed_at<?))", (now, row_id, now - 30)).rowcount
    if not n:
        return None
    row = db.one("SELECT * FROM call_questions WHERE id=?", (row_id,))
    status = None
    for attempt in range(2):
        status = push_context(cfg, row["call_id"], row["turn_id"], "done",
                              mid_call(row["reply_text"] or fixed_reply(cfg, db, row["call_id"])))
        if status is not None and (200 <= status < 300 or status in (400, 401, 403, 404, 409, 410, 422)):
            break
        time.sleep(0.5 * (attempt + 1))
    attempts = row["attempts"] + 1
    done_at = int(time.time())
    if status is not None and 200 <= status < 300:
        new, outcome = "done", row["outcome"]
    elif status in (409, 410):
        new, outcome = "done", "stale" if status == 409 else "call_ended"
    elif attempts >= MAX_PUSH_ATTEMPTS or done_at >= row["expires_at"] or status in (400, 401, 403, 404, 422):
        new, outcome = "failed", row["outcome"]
    else:
        new, outcome = "ready", row["outcome"]
    db.execute("UPDATE call_questions SET status=?, outcome=?, attempts=?, http_status=?, settled_at=? "
               "WHERE id=?", (new, outcome, attempts, status, done_at if new != "ready" else None, row_id))
    (log.info if new == "done" else log.warning)(
        "call question %s: %s %s (HTTP %s, %d ms after it was asked)", row["turn_id"], new, outcome, status,
        int((time.time() - row["created_at"]) * 1000))
    return new


def answer(db: Database, cfg: Config, call_id, turn_id, text, decline: bool = False) -> dict:
    """The assistant's answer_call_question tool."""
    if not (isinstance(call_id, str) and isinstance(turn_id, str)):
        raise AnswerRefused("invalid", "give call_id and turn_id from the call.question event")
    row = db.one("SELECT * FROM call_questions WHERE call_id=? AND turn_id=?", (call_id, turn_id))
    if not row or row["mode"] != "assistant":
        raise AnswerRefused("no_question", "no open question with that call_id and turn_id")
    if row["status"] != "waiting" and row["outcome"] == "timeout" and not decline \
            and isinstance(text, str) and text.strip():
        clean = " ".join(text.split())
        if len(clean) > ANSWER_MAX:
            raise AnswerRefused("invalid", f"answer is longer than {ANSWER_MAX} characters; give short facts")
        return _late_fact(db, cfg, row, clean)
    if row["status"] != "waiting":
        heard = {"timeout": LATE_AFTER_TIMEOUT, "late_fact": "your late answer was already given to the voice",
                 "declined": "you already declined it", "answer": "you already answered it",
                 "refused": "your earlier answer was refused", "call_ended": "the call has ended",
                 "stale": "AgentLine withdrew the question",
                 "superseded": "AgentLine replaced it with a newer question and your earlier answer went "
                               "to that one"}.get(row["outcome"] or "", "it is already settled")
        if not row["answer"] and isinstance(text, str) and text.strip():  # kept so a late answer can be read
            db.execute("UPDATE call_questions SET answer=? WHERE id=? AND answer IS NULL",
                       ("[too late] " + " ".join(text.split())[:ANSWER_MAX], row["id"]))
        raise AnswerRefused("too_late", f"not delivered: {heard}")
    if decline:
        text, outcome, why = fixed_reply(cfg, db, call_id), "declined", None
    else:
        if not isinstance(text, str) or not text.strip():
            raise AnswerRefused("invalid", "answer is empty (use decline to let the caller get the standard reply)")
        text = " ".join(text.split())
        if len(text) > ANSWER_MAX:
            raise AnswerRefused("invalid", f"answer is longer than {ANSWER_MAX} characters; give short facts")
        why = check_answer(db, cfg, row, text)
        outcome = "refused" if why else "answer"
        if why:
            text = fixed_reply(cfg, db, call_id)
    n = db.execute("UPDATE call_questions SET status='ready', outcome=?, reply_text=?, answer=?, answered_at=? "
                   "WHERE id=? AND status='waiting'",
                   (outcome, text, None if decline else (text if not why else "[refused]"), int(time.time()),
                    row["id"])).rowcount
    if not n:
        o = db.one("SELECT * FROM call_questions WHERE id=?", (row["id"],))
        if o and o["outcome"] == "timeout" and not decline and not why:
            return _late_fact(db, cfg, o, text)  # the standard reply won the race by a moment
        raise AnswerRefused("too_late", "not delivered: the caller was just given the standard reply")
    from .auth import audit
    audit(db, "dante", "call_question." + outcome, {"call_id": call_id, "turn_id": turn_id,
                                                    "contact_id": row["contact_id"], "reasons": why or []}, None)
    status = settle(cfg, db, row["id"])
    fresh = db.one("SELECT status, outcome FROM call_questions WHERE id=?", (row["id"],))
    moved = False
    for _ in range(3):
        # Seen 2026-12-12: when the caller keeps talking, AgentLine withdraws the open question and asks a new
        # one (new turn_id, not the documented higher revision). The answer to the withdrawn one is meant for
        # the caller still on the line: give it to the newest open question on the same call.
        if fresh["outcome"] != "stale":
            break
        newer = db.one("SELECT * FROM call_questions WHERE call_id=? AND id>? AND mode='assistant' "
                       "AND status='waiting' ORDER BY id DESC", (row["call_id"], row["id"]))
        if not newer:
            break
        if not why and not decline and check_answer(db, cfg, newer, text):
            why = check_answer(db, cfg, newer, text)
            outcome, text = "refused", fixed_reply(cfg, db, call_id)
        n = db.execute("UPDATE call_questions SET status='ready', outcome=?, reply_text=?, answer=?, "
                       "answered_at=? WHERE id=? AND status='waiting'",
                       (outcome, text, None if decline else (text if not why else "[refused]"), int(time.time()),
                        newer["id"])).rowcount
        if not n:
            break
        db.execute("UPDATE call_questions SET outcome='superseded' WHERE id=?", (row["id"],))
        log.info("call question %s was withdrawn by AgentLine; answer moved to %s", row["turn_id"],
                 newer["turn_id"])
        row, moved = newer, True
        status = settle(cfg, db, row["id"])
        fresh = db.one("SELECT status, outcome FROM call_questions WHERE id=?", (row["id"],))
    if why:
        raise AnswerRefused("refused", "not said to the caller (" + "; ".join(why) + "). The caller was given "
                                       "the standard reply instead. Caller ID can be faked, so this can't be "
                                       "said on a call.")
    if fresh["status"] == "done" and fresh["outcome"] in ("answer", "declined"):
        res = {"status": "delivered" if not decline else "declined",
               "detail": "the phone voice has it and will say it in its own words" if not decline else
                         "the caller is given the standard reply"}
        if moved:
            res["turnId"] = row["turn_id"]
            res["detail"] += ("; the caller kept talking, so AgentLine replaced the question with a newer one "
                              "and your answer went to that one (don't answer it again)")
        return res
    if fresh["outcome"] in ("call_ended", "stale"):
        return {"status": "too_late", "detail": "the call ended or AgentLine withdrew the question"}
    return {"status": "queued" if status == "ready" else "failed",
            "detail": "AgentLine didn't accept it yet; the gateway keeps trying while the caller waits"
                      if status == "ready" else "AgentLine didn't accept it"}


class AnswerRefused(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def check_answer(db: Database, cfg: Config, row, text: str) -> list[str]:
    """Reasons the answer can't be said on this call (empty: fine). Labels only, never the values."""
    from . import contacts as C
    from . import outgoing
    contact = C.get(db, row["contact_id"]) if row["contact_id"] else None
    why = []
    blocked = outgoing.private_matches(text, cfg.private_block)
    if blocked:
        why.append("contains something you must never share: " + ", ".join(blocked))
    why += [f"contains {k}" for k in outgoing.core_findings(text)]
    held = outgoing.private_matches(text, cfg.private_hold)
    if held:
        allowed = cfg.call_question_private and contact and (contact["may_share_private"] or contact["is_owner"])
        if not allowed:
            why.append("contains {owner}'s private detail: " + ", ".join(held))
    from . import money
    if not (contact and contact["is_owner"]) and money.mentions(db, cfg, text, voice=True):
        why.append("mentions what a client owes or paid, which the phone voice never says; offer that {owner} gets back to them")
    from .scheduling import open_to
    if cfg.trust_hold_outgoing and (not contact or contact["trust_level"] in outgoing.LOW_TRUST) \
            and not (contact and contact["is_owner"]) and not open_to(cfg, contact):
        why.append("the caller is unknown or has low trust")  # open booking: they may hear booking times
    return why


# --- worker ------------------------------------------------------------------------------------------------

class CallQuestionTimer:
    """Falls back to the fixed reply when the assistant doesn't answer in time, retries pushes, expires old
    questions. Runs on its own thread in the worker so slow deliveries or email never delay a live caller."""

    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self.stop = threading.Event()
        self._last_cleanup = 0.0
        self._spoken: dict[int, float] = {}   # question id -> when the voice last said something while waiting

    def _updates(self, now: float) -> None:
        """Every call_question_update_s seconds of waiting, the voice says it's still checking."""
        every = int(self.cfg.call_question_update_s or 0)
        if every <= 0 or not update_reply(self.cfg):
            self._spoken.clear()
            return
        waiting = self.db.query("SELECT id, created_at, deadline_at FROM call_questions WHERE status='waiting' "
                                "AND mode='assistant'")
        ids = {r["id"] for r in waiting}
        for k in [k for k in self._spoken if k not in ids]:
            del self._spoken[k]
        for r in waiting:
            last = self._spoken.get(r["id"], r["created_at"])
            # not right before a hold or the standard reply: that push speaks anyway
            if now - last >= every and r["deadline_at"] - now > 4:
                self._spoken[r["id"]] = now
                _async(_update, self.cfg, self.db, r["id"])

    def run_once(self) -> int:
        cfg, db = self.cfg, self.db
        now = int(time.time())
        # Only questions sent to the assistant wait, so a timeout means it's still working (John, 2026-12-15:
        # a booking took 41-50 s). At each deadline, while holds remain: the voice says the "still working"
        # reply as a 'partial' push, which keeps the question open, and waits once more; an answer in that time
        # settles the same question, so the voice confirms without the caller having to speak. Holds run out,
        # or AgentLine is about to stop listening: the standard reply. John, 2026-12-22: holds are a setting
        # (call_question_holds, ChatGPT took 104 s), and every question gets them, even after an earlier
        # question on the call ran out.
        for r in db.query("SELECT id, call_id, outcome, holds, expires_at FROM call_questions "
                          "WHERE status='waiting' AND deadline_at<=?", (now,)):
            if r["outcome"] in (None, "holding") and slow_reply(cfg) and r["holds"] < int(cfg.call_question_holds):
                until = min(now + max(5, int(cfg.call_question_wait_s)), r["expires_at"] - 5)
                if until > now and db.execute(
                        "UPDATE call_questions SET outcome='holding', deadline_at=?, holds=holds+1 WHERE id=? "
                        "AND status='waiting' AND holds=?", (until, r["id"], r["holds"])).rowcount:
                    self._spoken[r["id"]] = now  # the hold is spoken: the next update counts from here
                    _async(_hold, cfg, db, r["id"])
                    continue
            db.execute("UPDATE call_questions SET status='ready', outcome='timeout', reply_text=? "
                       "WHERE id=? AND status='waiting'", (fixed_reply(cfg, db, r["call_id"]), r["id"]))
        db.execute("UPDATE call_questions SET status='failed', outcome='expired', settled_at=? "
                   "WHERE status IN ('waiting','ready') AND expires_at<=?", (now, now))
        self._updates(time.time())
        due = db.query("SELECT id FROM call_questions WHERE status='ready' OR (status='pushing' AND claimed_at<?) "
                       "ORDER BY id LIMIT 20", (now - 30,))
        for r in due:
            settle(cfg, db, r["id"])
        if time.time() - self._last_cleanup > 60:
            self._last_cleanup = time.time()
            db.execute("UPDATE deliveries SET status='cancelled', last_error='call question expired' "
                       "WHERE status='pending' AND event_id IN (SELECT event_id FROM events WHERE name=? "
                       "AND received_at<?)", (EVENT_NAME, now - EVENT_STALE_S))
            db.execute("DELETE FROM live_calls WHERE started_at<?", (now - LIVE_CALL_KEEP_S,))
        return len(due)

    def loop(self) -> None:
        while not self.stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("call question timer error")
            self.stop.wait(0.5)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.loop, name="call-questions", daemon=True)
        t.start()
        return t


def call_over(db: Database, call_id, how: str) -> None:
    """call.completed / call.failed / call.runtime_failed: stop working on that call's questions."""
    if not isinstance(call_id, str):
        return
    db.execute("UPDATE call_questions SET status='done', outcome=?, settled_at=? "
               "WHERE call_id=? AND status IN ('waiting','ready')", (how, int(time.time()), call_id))
