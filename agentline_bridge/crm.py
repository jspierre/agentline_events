"""The CRM (/crm): a phone-first app for the people in this gateway (John, 2026-12-28, v0.33.0).

The same contacts the assistant uses, with the same rules behind them; only the screens are different. The dashboard
(/admin) keeps the technical settings. Signed in by fingerprint (passkeys.py) with a cookie of its own, so a
dashboard sign-in ending doesn't end the CRM's. Someone signed in to the dashboard may open the CRM too, never the
reverse.

The CRM is the only part of the site that runs JavaScript, all of it from static/crm.js.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote, quote_plus
from zoneinfo import ZoneInfo

from flask import (Blueprint, abort, after_this_request, send_file, current_app, flash, g, jsonify, make_response, redirect,
                   render_template, request, session, url_for)
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import __version__, auth, clients, files, gatekeeper, incoming, jobs, money, outgoing, passkeys, tidy
from . import contacts as C
from . import outgoing_calls as OC

log = logging.getLogger("bridge")
crm_bp = Blueprint("crm", __name__, url_prefix="/crm", template_folder="templates", static_folder="static",
                   static_url_path="/static")
MAX_LOGIN_S = 90 * 86400          # the fingerprint is always asked for again after this
CHALLENGE_S = 300
PAGE = 100
IMPORT_MAX = 200
TITLES = ("Mr.", "Mrs.", "Ms.", "Miss", "Dr.", "Prof.", "Rev.")
KIND_LABELS = {"business": "Business", "personal": "Personal", "both": "Business and personal"}


# --- small helpers ----------------------------------------------------------------------------------------

def _ctx():
    b = current_app.extensions["bridge"]
    return b["cfg"], b["db"]


def _ip() -> str:
    return request.remote_addr or "?"


def nice_phone(e164: str | None) -> str:
    m = re.fullmatch(r"\+1(\d{3})(\d{3})(\d{4})", e164 or "")
    return f"({m[1]}) {m[2]}-{m[3]}" if m else (e164 or "")


def nice_name(name: str | None) -> str:
    """Somebody known only by number is named +1 504-555-0101: show (504) 555-0101."""
    return nice_phone("+" + re.sub(r"\D", "", name)) if name and tidy.looks_like_number(name) else (name or "")


def when(ts) -> str:
    if not ts:
        return ""
    cfg, _ = _ctx()
    tz = ZoneInfo(cfg.timezone)
    t, now = datetime.fromtimestamp(int(ts), tz), datetime.now(tz)
    clock = t.strftime("%-I:%M %p")
    days = (now.date() - t.date()).days
    if days == 0:
        return f"Today, {clock}"
    if days == 1:
        return f"Yesterday, {clock}"
    return t.strftime("%b %-d" if t.year == now.year else "%b %-d, %Y")


def initials(c: dict) -> str:
    if tidy.looks_like_number(c.get("name") or ""):
        return "#"
    words = [c.get("first_name"), c.get("last_name")] if not c.get("is_company") else (c.get("name") or "").split()[:2]
    letters = "".join(w[0] for w in words if w and w[0].isalnum())
    return (letters or (c.get("name") or "?")[0]).upper()[:2]


def one_line(a: dict) -> str:
    tail = " ".join(p for p in (a.get("region"), a.get("postal_code")) if p)
    return ", ".join(p for p in ((a.get("street") or "").replace("\n", ", "), a.get("city"), tail, a.get("country")) if p)


def google_voice(c: dict) -> bool:
    way = _ctx()[0].crm_google_voice
    return way == "everyone" or (way == "business" and c.get("kind") in ("business", "both"))


def tel_link(number: str, c: dict) -> str:
    """On Android the link names the Google Voice app; elsewhere, or without the app, it is Google's website.
    Texts have no link: on John's phone (2026-12-28) the app refused all five kinds tried and the website's showed an
    empty page, so the Text button copies the number instead (John's choice)."""
    if not google_voice(c):
        return f"tel:{number}"
    web = f"https://voice.google.com/u/0/calls?a=nc,{quote_plus(number)}"
    if "Android" not in request.headers.get("User-Agent", ""):
        return web
    return f"intent:{number}#Intent;scheme=tel;action=android.intent.action.DIAL;package=com.google.android.apps.googlevoice;" \
           f"S.browser_fallback_url={quote(web, safe='')};end"


def length_of(seconds) -> str:
    m = round((seconds or 0) / 60)
    return f"{m} min" if m else "under a minute"


def when_exact(ts) -> str:
    return datetime.fromtimestamp(int(ts), ZoneInfo(_ctx()[0].timezone)).strftime("%a, %b %-d at %-I:%M %p") if ts else ""


for _f, _n in ((tel_link, "tel_link"), (length_of, "length_of"), (when_exact, "when_exact"),
               (money.dollars, "usd"), (lambda d: clients.due_words(d, _ctx()[0]), "due"), (nice_phone, "nice_phone"), (nice_name, "nice_name"), (when, "when"), (initials, "initials"),
               (one_line, "one_line"), (lambda c: sum(map(ord, c.get("id") or "x")) % 6, "tone"),
               (lambda a: "https://www.google.com/maps/search/?api=1&query=" + quote_plus(one_line(a)), "maps")):
    crm_bp.add_app_template_filter(_f, _n)


# --- signing in ---------------------------------------------------------------------------------------------

def _signer(what: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="crm-" + what)


def _cookie(name: str) -> str:
    return ("__Host-" if current_app.config["SESSION_COOKIE_SECURE"] else "") + name


def _set_cookie(resp, name, value, max_age):
    resp.set_cookie(_cookie(name), value, max_age=max_age, httponly=True, samesite="Strict", path="/",
                    secure=current_app.config["SESSION_COOKIE_SECURE"])
    return resp


def _drop_cookie(resp, name):
    resp.delete_cookie(_cookie(name), path="/", httponly=True, samesite="Strict",
                       secure=current_app.config["SESSION_COOKIE_SECURE"])
    return resp


def _idle_s() -> int:
    return _ctx()[0].crm_idle_h * 3600


def _start(resp, user: dict, passkey_id: int):
    data = {"u": user["id"], "v": user["session_version"], "p": passkey_id, "s": secrets.token_urlsafe(12),
            "a": int(time.time())}
    return _set_cookie(resp, "crm", _signer("session").dumps(data), _idle_s())


def current():
    """Who is signed in, or None. Sets g.crm_sid, which the form tokens are tied to."""
    if "crm_user" in g:
        return g.crm_user
    g.crm_user, g.crm_sid = None, None
    cfg, db = _ctx()
    raw = request.cookies.get(_cookie("crm"))
    if raw:
        try:
            d, seen = _signer("session").loads(raw, max_age=_idle_s(), return_timestamp=True)
            user = db.one("SELECT * FROM admin_users WHERE id=?", (d["u"],))
            if user and not user["disabled"] and user["session_version"] == d["v"] and \
                    time.time() - d["a"] < MAX_LOGIN_S and passkeys.get(db, d["p"], user["id"]):
                g.crm_user, g.crm_sid, g.crm_phone = dict(user), "crm:" + d["s"], d["p"]
                if time.time() - seen.timestamp() > 300:       # still in use: the idle time starts again
                    fresh = _signer("session").dumps(d)
                    after_this_request(lambda r: r if g.get("crm_out") else _set_cookie(r, "crm", fresh, _idle_s()))
                return g.crm_user
        except (BadSignature, KeyError, TypeError):
            pass
    from .admin import current_user
    user = current_user()
    if user:
        g.crm_user, g.crm_sid = dict(user), f"admin:{user['id']}:{session.get('login_at')}"
    return g.crm_user


def form_token() -> str:
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"crm-form:{g.get('crm_sid')}".encode(), hashlib.sha256).hexdigest()


@crm_bp.before_request
def _guard():
    if request.endpoint == "crm.static":
        return None
    if not _ctx()[0].crm_enabled:
        abort(404)
    if request.method == "POST":
        if request.endpoint == "crm.file_add" and current():      # the only large request, and only from somebody signed in
            request.max_content_length = files.REQUEST_MOST
        origin = request.headers.get("Origin")
        same = origin == request.host_url.rstrip("/") if origin else \
            request.headers.get("Sec-Fetch-Site") == "same-origin"
        if not same:
            abort(403)
    return None


def signed_in(view):
    @wraps(view)
    def wrapper(*a, **kw):
        user = current()
        if not user:
            return redirect(url_for("crm.signin"))
        if request.method == "POST" and not hmac.compare_digest(request.form.get("token", ""), form_token()):
            flash("That page was too old. Please try again.")
            return redirect(url_for("crm.today"))
        return view(user, *a, **kw)
    return wrapper


def page(template: str, status: int = 200, **kw):
    return make_response(render_template(f"crm/{template}", user=current(), form_token=form_token(),
                                         version=__version__, kinds=KIND_LABELS, stages=C.STAGES, sources=C.SOURCES, job_words=jobs.STATUSES,
                                         today_iso=clients.today(_ctx()[0]).isoformat(), **kw), status)


def _challenge(resp, value: bytes):
    return _set_cookie(resp, "crmc", _signer("challenge").dumps(value.hex()), CHALLENGE_S)


def _asked() -> bytes | None:
    try:
        return bytes.fromhex(_signer("challenge").loads(request.cookies.get(_cookie("crmc"), ""), max_age=CHALLENGE_S))
    except (BadSignature, ValueError, TypeError):
        return None


def _too_many() -> bool:
    cfg, db = _ctx()
    limiter = current_app.extensions["bridge"]["limiter"]
    if auth.throttled(cfg, db, _ip()):
        log.warning("admin login blocked from %s (too many failures)", _ip())
        return True
    return not limiter.allow("crm:" + _ip())


def _json_error(message: str, status: int = 400):
    return jsonify(error=message), status


@crm_bp.get("/signin")
def signin():
    if current():
        return redirect(url_for("crm.today"))
    return page("signin.html")


@crm_bp.post("/signin/options")
def signin_options():
    if _too_many():
        return _json_error("Too many tries. Please wait a few minutes.", 429)
    challenge = secrets.token_bytes(32)
    resp = make_response(passkeys.signin_options(_ctx()[0], challenge))
    resp.mimetype = "application/json"
    return _challenge(resp, challenge)


@crm_bp.post("/signin/verify")
def signin_verify():
    cfg, db = _ctx()
    if _too_many():
        return _json_error("Too many tries. Please wait a few minutes.", 429)
    challenge = _asked()
    if not challenge:
        return _json_error("That took too long. Please try again.")
    try:
        user, pid = passkeys.sign_in(cfg, db, passkeys.parse(request.get_json(silent=True)), challenge, _ip())
    except (passkeys.PasskeyError, ValueError) as e:
        return _json_error(str(e) or "Please try again.", 401)
    auth.audit(db, user["username"], "crm.login", {"phone": pid}, _ip())
    return _drop_cookie(_start(jsonify(next=url_for("crm.today")), user, pid), "crmc")


def _setup_user():
    """(user, link token) allowed to add this phone: a one-time link, or signed in to the dashboard. Someone in the
    CRM by fingerprint alone can't add another phone."""
    token = request.args.get("key") or None
    if token:
        return passkeys.link_user(_ctx()[1], token), token
    from .admin import current_user
    user = current_user()
    return (dict(user) if user else None), None


@crm_bp.get("/setup")
def setup():
    user, token = _setup_user()
    if not user and not token:
        return redirect(url_for("admin.login", next="/crm/setup"))
    return page("setup.html", ok=bool(user), key=token), (200 if user else 410)


@crm_bp.post("/setup/options")
def setup_options():
    cfg, db = _ctx()
    if _too_many():
        return _json_error("Too many tries. Please wait a few minutes.", 429)
    user, _ = _setup_user()
    if not user:
        return _json_error("This link was already used or is too old. Ask for a new one.", 410)
    challenge = secrets.token_bytes(32)
    try:
        resp = make_response(passkeys.register_options(cfg, db, user, challenge))
    except passkeys.PasskeyError as e:
        return _json_error(str(e))
    resp.mimetype = "application/json"
    return _challenge(resp, challenge)


@crm_bp.post("/setup/verify")
def setup_verify():
    cfg, db = _ctx()
    if _too_many():
        return _json_error("Too many tries. Please wait a few minutes.", 429)
    user, token = _setup_user()
    challenge = _asked()
    if not user or not challenge:
        return _json_error("That took too long. Please start again.", 410)
    try:
        pid = passkeys.register(cfg, db, user, passkeys.parse(request.get_json(silent=True)), challenge,
                                name=passkeys.device_name(request.headers.get("User-Agent", "")), token=token, ip=_ip())
    except (passkeys.PasskeyError, ValueError) as e:
        return _json_error(str(e) or "Please try again.")
    return _drop_cookie(_start(jsonify(next=url_for("crm.today", welcome=1)), user, pid), "crmc")


@crm_bp.post("/signout")
@signed_in
def signout(user):
    g.crm_out = True
    session.clear()                            # a dashboard sign-in would open the CRM again at once
    return _drop_cookie(redirect(url_for("crm.signin")), "crm")


@crm_bp.get("/manifest.webmanifest")
def manifest():
    icon = lambda n, size, purpose: {"src": url_for("crm.static", filename=n, v=__version__), "sizes": size,
                                     "type": "image/png", "purpose": purpose}
    resp = jsonify(id="/crm/", name="CRM", short_name="CRM", start_url="/crm/", scope="/crm/", display="standalone",
                   background_color="#f7f5f0", theme_color="#f7f5f0", orientation="portrait",
                   icons=[icon("crm-192.png", "192x192", "any"), icon("crm-512.png", "512x512", "any"),
                          icon("crm-maskable-512.png", "512x512", "maskable")],
                   shortcuts=[{"name": "Add a person", "url": "/crm/people/new"}])
    resp.mimetype = "application/manifest+json"
    return resp


# --- what the assistant may do with someone ------------------------------------------------------------------

def reach_of(c: dict) -> str:
    """all | text | call | none, or opted_out | blocked | waiting."""
    if c["status"] == "opt_out":
        return "opted_out"
    if c["status"] in ("drop", "reject"):
        return "blocked"
    if c["status"] == "pending":
        return "waiting"
    return {(True, True): "all", (False, True): "text", (True, False): "call"}.get((c["may_call"], c["may_text"]), "none")


def set_reach(db, cfg, contact_id: str, value: str, actor: str) -> dict:
    c = C.get(db, contact_id, include_archived=True)
    if not c or c["is_owner"]:
        raise C.ContactError("no such contact")
    if c["status"] == "opt_out":
        raise C.ContactError("They asked not to be contacted. They have to text START first.")
    if value not in ("all", "text", "none"):
        raise C.ContactError("Please choose one.")
    if value != "none" and c["status"] != "active":
        gatekeeper.set_status(db, cfg, c["id"], "active", actor)      # also settles an open approval
        c = C.get(db, c["id"], include_archived=True)
    fields = {"may_text": value != "none", "may_call": value == "all"}
    if value == "all" and c["trust_level"] in outgoing.LOW_TRUST:
        fields["trust_level"] = "normal"
    return C.update(db, c["id"], fields, actor)


# --- today -----------------------------------------------------------------------------------------------------

def unknown_callers(db, cfg, days: int = 14, limit: int = 8) -> list[dict]:
    """People who called or texted lately and have no name yet: numbers only, newest first."""
    since = int(time.time()) - days * 86400
    found: dict[str, dict] = {}
    for r in db.query("SELECT id, last_conversation_at, created_at FROM contacts WHERE name LIKE '+%' AND archived_at "
                      "IS NULL AND status<>'drop' ORDER BY created_at DESC LIMIT 50"):
        c = C.get(db, r["id"])
        if c and c["phones"] and tidy.looks_like_number(c["name"]):
            found[c["phones"][0]["value"]] = {"phone": c["phones"][0]["value"], "id": c["id"],
                                              "at": c["last_conversation_at"] or c["created_at"]}
    for r in db.query("SELECT data_json, received_at FROM events WHERE name LIKE 'call.%' AND received_at>? "
                      "ORDER BY received_at DESC LIMIT 300", (since,)):
        try:
            d = json.loads(r["data_json"])
            if (d.get("direction") or "inbound").lower() != "inbound" or d.get("isOwnerCall") or d.get("synthetic"):
                continue
            number = C.normalize_phone(d.get("from") or "", cfg.default_country_code)
        except (ValueError, AttributeError):
            continue
        if number not in found and not C.contact_ids_for_phone(db, number, cfg.default_country_code):
            found[number] = {"phone": number, "id": None, "at": r["received_at"]}
    return sorted(found.values(), key=lambda x: -x["at"])[:limit]


PERSON_WHY = {"join": "Asked to be let in.", "inbound": "Texted {assistant} for the first time.",
              "outbound": "{assistant} wants to text them.", "booking": "Booked an appointment with {assistant}."}
NEW_PERSON = {"unknown_number", "pending", "may_call_off"}


def _plain_why(cfg, db, row: dict) -> str:
    """Why a call waits, without the dashboard's words for a contact's status and trust."""
    codes = [c for c in (row.get("hold_reasons") or "").split(",") if c]
    rest = OC.reasons_text(cfg, {**row, "hold_reasons": ",".join(c for c in codes if c not in NEW_PERSON)}, db)
    out = ["you haven't approved this person for calls yet"] if NEW_PERSON & set(codes) else []
    if out:
        rest = [w for w in rest if "trust" not in w]          # the same thing said twice
    return ". ".join(w[:1].upper() + w[1:] for w in out + rest) + ("." if out or rest else "")


NOT_CHECKED = "name_checked=? AND is_owner=? AND archived_at IS NULL AND name NOT LIKE '+%'"


@crm_bp.get("/")
@signed_in
def today(user):
    from .admin import _approval_view, waiting
    cfg, db = _ctx()
    w = waiting(cfg, db)
    people = []
    for r in w["rows"]:
        r["texts"] = [h["body"] for h in _approval_view(db, r["contact"]["id"])["held"]]
        people.append(r)
    flagged = [{"contact_id": f["contact_id"], "name": f["name"], **h} for f in w["flagged"]
               for h in _approval_view(db, f["contact_id"])["flagged"]]
    for c in w["calls_waiting"]:
        c["plain_why"] = _plain_why(cfg, db, c)
    recent = [C.get(db, r["id"]) for r in db.query(
        "SELECT id FROM contacts WHERE archived_at IS NULL AND is_owner=? AND status<>'drop' AND name NOT LIKE '+%' "
        "ORDER BY COALESCE(last_conversation_at, created_at) DESC LIMIT 6", (False,))]
    todo, t = clients.follow_ups(db), clients.today(cfg).isoformat()
    later = [f for f in todo if f["due"] > t]
    return page("today.html", tab="today", money=money.overview(db, cfg), late_jobs=jobs.late(db, cfg), due=[f for f in todo if f["due"] <= t], later=len(later),
                next_up=later[0] if later else None, dates=clients.coming_dates(db, cfg),
                doubles=len(clients.possible_duplicates(db)), people=people, texts=w["texts_waiting"], calls=w["calls_waiting"],
                flagged=flagged, recent=recent, unknown=unknown_callers(db, cfg),
                reasons={k: cfg.name(v) for k, v in PERSON_WHY.items()},
                unchecked=db.one(f"SELECT COUNT(*) n FROM contacts WHERE {NOT_CHECKED}", (False, False))["n"],
                welcome=request.args.get("welcome") == "1",
                hello=datetime.now(ZoneInfo(cfg.timezone)).strftime("%A, %B %-d"))


@crm_bp.post("/decide/<what>/<ref>/<action>")
@signed_in
def decide(user, what, ref, action):
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    done, said = None, ""
    if what == "person" and action in ("active", "reject", "drop"):
        c = C.get(db, ref, include_archived=True)
        if not c:
            abort(404)
        if gatekeeper.open_request(db, c["id"]):
            gatekeeper.set_status(db, cfg, c["id"], action, actor)
            done = True
            said = {"active": f"{nice_name(c['name'])} is allowed.", "reject": f"Declined {nice_name(c['name'])}.",
                    "drop": f"{nice_name(c['name'])} is blocked."}[action]
    elif not ref.isdigit():
        abort(404)
    elif what == "text" and action in ("send", "cancel"):
        done = (outgoing.approve_text(db, cfg, int(ref), actor) if action == "send"
                else outgoing.cancel_text(db, int(ref), actor))
        said = "The text is on its way." if action == "send" else "The text won't be sent."
    elif what == "call" and action in ("approve", "always", "decline"):
        if action == "decline":
            done, said = OC.decline(db, cfg, int(ref), actor), "The call won't be made."
        else:
            done = OC.approve(db, cfg, int(ref), actor, always=action == "always")
            said = f"{cfg.voice_name} is calling now." if done and done["status"] in ("in_call", "dialling") else \
                "Approved, but the call couldn't be placed."
    elif what == "flagged" and action in ("release", "discard"):
        done = incoming.release(db, cfg, int(ref), actor) if action == "release" else \
            incoming.discard(db, int(ref), actor)
        said = f"Passed on to {cfg.assistant_name}." if action == "release" else "Thrown away."
    else:
        abort(404)
    auth.audit(db, user["username"], f"crm.{what}.{action}", {"id": ref[:32]}, _ip())
    flash(said if done else "That was already taken care of.")
    return redirect(url_for("crm.today"))


# --- people ------------------------------------------------------------------------------------------------------

@crm_bp.get("/people")
@signed_in
def people(user):
    _, db = _ctx()
    q, kind = request.args.get("q", "")[:100], request.args.get("kind", "")
    kind = kind if kind in ("business", "personal") else ""
    start = max(0, request.args.get("from", 0, type=int) or 0)
    show = request.args.get("show", "")[:60]
    stage = show[2:] if show[:2] == "s:" and show[2:] in C.STAGES else None
    tag = show[2:].strip() if show[:2] == "t:" else None
    show = show if stage or tag else ""
    rows = C.search(db, q, limit=PAGE + 1, offset=start, kind=kind or None, stage=stage, tag=tag)
    kw = dict(rows=rows[:PAGE], q=q, kind=kind, show=show, more=start + PAGE if len(rows) > PAGE else None, start=start)
    if request.args.get("part"):
        return page("_people.html", **kw)
    used = {r["stage"] for r in db.query("SELECT DISTINCT stage FROM contacts WHERE archived_at IS NULL AND stage IS NOT NULL")}
    return page("people.html", tab="people", used_stages=[s for s in C.STAGES if s in used], all_tags=C.all_tags(db), **kw)


def _rows(form, kind):
    return [{"value": (form.get(f"{kind}{i}") or "").strip(), "label": form.get(f"{kind}{i}_label") or None}
            for i in range(C.MAX_POINTS)]


def _form_data(form) -> dict:
    """The person form as contact fields. Raises ContactError in words for the owner."""
    get = lambda k: " ".join((form.get(k) or "").split())
    first, last, org = get("first_name"), get("last_name"), get("organisation")
    if not (first or last or org):
        raise C.ContactError("Please add a name or a company.")
    company = not (first or last)
    kinds = [k for k in ("business", "personal") if form.get("is_" + k)]
    style = form.get("call_style") if form.get("call_style") in C.CALL_STYLES else "first"
    title = get("title")
    if style == "title" and not company and not (title and last):
        raise C.ContactError("To say “Mr. Turner”, pick Mr., Ms. or another title and add the last name.")
    if style == "custom" and not get("nickname"):
        style = "first"
    data = {"is_company": company, "organisation": org, "call_style": style, "nickname": get("nickname"),
            "say_as": get("say_as"), "kind": "both" if len(kinds) == 2 else (kinds[0] if kinds else None),
            "stage": get("stage") or None, "tags": [t for t in get("tags").split(",") if t.strip()],
            "source": get("source") or None, "source_note": get("source_note"), "website": get("website"),
            "relationship": get("relationship"), "preferred_channel": form.get("preferred_channel") or "any",
            "phones": [r for r in _rows(form, "phone") if r["value"]],
            "emails": [r for r in _rows(form, "email") if r["value"]],
            "user_notes": form.get("user_notes", ""), "voice_notes": form.get("voice_notes", ""),
            "instructions": form.get("instructions", ""), "keep_typed": not form.get("tidy"), "name_checked": True,
            "addresses": [], "dates": []}
    if company:
        data["name"] = org
    else:
        data.update(first_name=first, last_name=last, title=title, suffix=get("suffix"))
    for i in range(C.MAX_ADDRESSES):
        a = {k: form.get(f"addr{i}_{k}", "") for k in C.ADDRESS_KEYS}
        if any(v.strip() for k, v in a.items() if k != "label"):
            data["addresses"].append(a)
    for i in range(C.MAX_DATES):
        if form.get(f"date{i}", "").strip():
            data["dates"].append({"label": form.get(f"date{i}_label", ""), "note": form.get(f"date{i}_note", ""),
                                  "date": C.parse_us_date(form[f"date{i}"])})
    return data


def _form_view(c: dict | None) -> dict:
    """A stored person (or a few known fields) as form values."""
    c = dict(c or {})
    if c.get("name") and tidy.looks_like_number(c["name"]):
        c["first_name"] = c["last_name"] = None
    if c.get("is_company") and not c.get("organisation"):
        c["organisation"] = c["name"]
    c.setdefault("keep_typed", False)
    c["call_style"] = c.get("call_style") or ("custom" if c.get("nickname") else "first")
    pad = lambda rows: (rows + [{"value": "", "label": ""}] * C.MAX_POINTS)[:C.MAX_POINTS]
    c["phone_rows"] = pad([{"value": nice_phone(p["value"]), "label": p.get("label")} for p in c.get("phones") or []])
    c["email_rows"] = pad(list(c.get("emails") or []))
    c["addr_rows"] = ((c.get("addresses") or []) + [{}])[:C.MAX_ADDRESSES]
    c["date_rows"] = ([{**d, "date": C.format_us_date(d["date"])} for d in c.get("dates") or []] + [{}])[:C.MAX_DATES]
    c["tags_text"] = ", ".join(c.get("tags") or [])
    c["is_business"], c["is_personal"] = c.get("kind") in ("business", "both"), c.get("kind") in ("personal", "both")
    return c


def _posted(form) -> dict:
    """What was typed, to show again next to an error."""
    c = {k: form.get(k, "") for k in ("first_name", "last_name", "organisation", "title", "suffix", "nickname", "say_as",
                                      "call_style", "relationship", "preferred_channel", "user_notes", "voice_notes",
                                      "instructions", "stage", "source", "source_note", "website")}
    c.update(own={str(i): form.get(f"own{i}", "") for i in range(1, C.OWN_FIELDS + 1)}, tags_text=form.get("tags", ""), phone_rows=_rows(form, "phone"), email_rows=_rows(form, "email"), keep_typed=not form.get("tidy"),
             is_business=bool(form.get("is_business")), is_personal=bool(form.get("is_personal")),
             addr_rows=[{k: form.get(f"addr{i}_{k}", "") for k in C.ADDRESS_KEYS} for i in range(C.MAX_ADDRESSES)
                        if f"addr{i}_street" in form] or [{}],
             date_rows=[{"date": form.get(f"date{i}", ""), "label": form.get(f"date{i}_label"),
                         "note": form.get(f"date{i}_note", "")} for i in range(C.MAX_DATES) if f"date{i}" in form] or [{}])
    return c


def _same_person(db, cfg, data: dict, but: str | None = None) -> dict | None:
    """Someone already here with one of these phones or emails."""
    for p in data.get("phones") or []:
        for c in C.find_by_phone(db, p["value"], cfg.default_country_code):
            if c["id"] != but:
                return c
    for p in data.get("emails") or []:
        r = db.one("SELECT p.contact_id FROM contact_points p JOIN contacts c ON c.id=p.contact_id WHERE p.kind='email' "
                   "AND p.value=? AND c.archived_at IS NULL AND c.id<>?", (p["value"].lower(), but or ""))
        if r:
            return C.get(db, r["contact_id"])
    return None


def _default_reach(cfg) -> str:
    return "all" if cfg.new_contact_may_call or cfg.auto_contacts else "text"


def _render_form(c, *, cid=None, reach=None, error=None, same=None, status=200, back=None):
    return page("form.html", status, tab="people" if cid else "add", c=c, cid=cid, reach=reach, error=error, same=same,
                titles=TITLES, labels=C.LABELS, all_tags=C.all_tags(_ctx()[1]), own_names=C.own_names(_ctx()[1]), max_dates=C.MAX_DATES, back=back)


TYPED = ("first_name", "last_name", "organisation", "nickname")


def _remember_typed(data: dict, saved: dict) -> None:
    """If automatic capitals changed something, keep what was typed for the "Keep what I typed" button."""
    session.pop("crm_typed", None)
    if saved["keep_typed"]:
        return
    was = {k: data[k] for k in TYPED if data.get(k) and data[k] != saved[k] and not (k == "organisation" and saved["is_company"])}
    if saved["is_company"] and data.get("name") and data["name"] != saved["name"]:
        was["name"] = was["organisation"] = data["name"]
    norm = lambda a: [" ".join((a.get(k) or "").split()) for k in ("street", "city", "region")]
    if [norm(a) for a in data["addresses"]] != [norm(a) for a in saved["addresses"]] and \
            len(json.dumps(data["addresses"])) < 1500:           # it travels in a cookie
        was["addresses"] = data["addresses"]
    if was:
        now = [saved["name"]] if any(k in was for k in ("first_name", "last_name", "name")) else []
        now += [saved["organisation"]] if "organisation" in was and "name" not in was else []
        now += [saved["nickname"]] if "nickname" in was else []
        now += [one_line(a) for a in saved["addresses"]] if "addresses" in was else []
        session["crm_typed"] = {"id": saved["id"], "was": was, "now": [n for n in now if n][:3]}


def _save(user, cid=None):
    from .admin import _sync_voice_notes
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    before = C.get(db, cid, include_archived=True) if cid else None
    reach = request.form.get("reach")
    try:
        data = _form_data(request.form)
        same = _same_person(db, cfg, data, cid)
        if same and (data["phones"] or not request.form.get("anyway")):
            return _render_form(_posted(request.form), cid=cid, reach=reach, same=same, status=409,
                                error="That phone number or email already belongs to someone.")
        named = {s: request.form["own" + s] for s in C.own_names(db) if "own" + s in request.form}
        if named:                                      # what a field without a name holds stays as it is
            data["own"] = {**(before["own"] if before else {}), **named}
        if cid:
            c = C.update(db, cid, data, actor, country_code=cfg.default_country_code)
        else:
            c = C.create(db, data, actor, country_code=cfg.default_country_code,
                         introduction_default=cfg.introduction_default)
            c = set_reach(db, cfg, c["id"], reach if reach in ("all", "text", "none") else _default_reach(cfg), actor)
    except C.ContactError as e:
        msg = str(e)
        return _render_form(_posted(request.form), cid=cid, reach=reach, status=400,
                            error=msg[:1].upper() + msg[1:] + ("" if msg.endswith((".", "!")) else "."))
    auth.audit(db, user["username"], "contact.update" if cid else "contact.create", {"contact_id": c["id"]}, _ip())
    err = _sync_voice_notes(db, cfg, c, before)
    _remember_typed(data, c)
    flash("Saved." if not err else f"Saved, but the notes for {cfg.voice_name} didn't reach the phone service. "
                                   "Save again to retry.")
    return redirect(url_for("crm.person", contact_id=c["id"]))


@crm_bp.route("/people/new", methods=["GET", "POST"])
@signed_in
def person_new(user):
    cfg, _ = _ctx()
    if request.method == "POST":
        return _save(user)
    known = {}
    if request.args.get("phone"):
        try:
            known["phones"] = [{"value": C.normalize_phone(request.args["phone"], cfg.default_country_code), "label": "mobile"}]
        except C.ContactError:
            pass
    return _render_form(_form_view(known), reach=_default_reach(cfg))


def _find(contact_id) -> dict:
    c = C.get(_ctx()[1], contact_id, include_archived=True)
    if not c:
        abort(404)
    return c


@crm_bp.get("/people/<contact_id>")
@signed_in
def person(user, contact_id):
    from .admin import _approval_view
    cfg, db = _ctx()
    c = _find(contact_id)
    if c["merged_into"]:
        return redirect(url_for("crm.person", contact_id=c["merged_into"]))
    typed = session.get("crm_typed")
    asked = jobs.get(db, request.args.get("ask", 0, type=int))
    if asked and (asked["contact_id"] != c["id"] or asked["removed_at"] or
                  (asked["billed"] is not None if asked["status"] == "done" else asked["billed"] is None)):
        asked = None                                   # answered already, or an old link
    items = clients.activity(db, cfg, c, SHOWN + 2)
    pinned = next((n for n in clients.notes(db, c["id"]) if n["pinned"]), None)
    items = [a for a in items if not (pinned and a["type"] == "note" and a["id"] == pinned["id"])]
    return page("person.html", tab="people", c=c, reach=reach_of(c), call=C.call_name(c),
                items=items[:SHOWN], more_items=len(items) > SHOWN, pinned=pinned,
                follow_ups=clients.follow_ups(db, c["id"]), colleagues=_colleagues(db, c), can_voice=_can_voice(cfg, c),
                copy_text=google_voice(c), account=money.account(db, cfg, c["id"]),
                asked=asked, jobs=jobs.listed(db, c["id"]), old_jobs=jobs.listed(db, c["id"], True), own_names=C.own_names(db),
                files=files.listed(db, c["id"], limit=4), file_count=files.count(db, c["id"]),
                typed=typed if typed and typed.get("id") == c["id"] else None,
                waiting=_approval_view(db, c["id"])["approval"], address_date=C.format_us_date)


SHOWN = 6                          # notes and activity on a person's page; the rest is one tap away


def _colleagues(db, c: dict) -> list[dict]:
    """People with the same company."""
    name = c["name"] if c["is_company"] else c["organisation"]
    return [dict(r) for r in db.query(
        "SELECT id, name FROM contacts WHERE archived_at IS NULL AND id<>? AND (LOWER(organisation)=? OR (is_company=? AND "
        "LOWER(name)=?)) ORDER BY name LIMIT 12", (c["id"], name.lower(), True, name.lower()))] if name else []


def _can_voice(cfg, c: dict) -> bool:
    return bool(cfg.outgoing_calls_enabled and c["phones"] and not c["archived_at"] and c["status"] == "active")


def _sorry(e) -> str:
    """An error made for the assistant or a form, as a sentence for the owner."""
    msg = _ctx()[0].name(str(e))
    return msg[:1].upper() + msg[1:] + ("" if msg.endswith((".", "!")) else ".")


@crm_bp.get("/people/<contact_id>/activity")
@signed_in
def activity(user, contact_id):
    cfg, db = _ctx()
    c = _find(contact_id)
    before = request.args.get("before", type=int)
    items, older = clients.activity_page(db, cfg, c, before)
    return page("activity.html", tab="people", c=c, items=items, older=older, first=not before, kept=_kept(cfg.conversation_keep_days))


@crm_bp.post("/people/<contact_id>/note")
@signed_in
def note_new(user, contact_id):
    _, db = _ctx()
    c = _find(contact_id)
    try:
        clients.add_note(db, c["id"], request.form.get("body"), "admin:" + user["username"])
        flash("Note saved.")
    except C.ContactError as e:
        flash(_sorry(e))
    return redirect(url_for("crm.person", contact_id=c["id"]))


def _note(note_id) -> dict:
    n = clients.note(_ctx()[1], note_id)
    if not n:
        abort(404)
    return n


@crm_bp.route("/notes/<int:note_id>", methods=["GET", "POST"])
@signed_in
def note_edit(user, note_id):
    _, db = _ctx()
    n, error = _note(note_id), None
    if request.method == "POST":
        try:
            clients.edit_note(db, note_id, request.form.get("body"))
            if bool(request.form.get("pinned")) != n["pinned"]:
                clients.pin_note(db, n, not n["pinned"])
            flash("Saved.")
            return redirect(url_for("crm.person", contact_id=n["contact_id"]))
        except C.ContactError as e:
            error, n = _sorry(e), {**n, "body": request.form.get("body", ""), "pinned": bool(request.form.get("pinned"))}
    return page("note.html", 400 if error else 200, tab="people", n=n, who=_find(n["contact_id"])["name"], error=error)


@crm_bp.post("/notes/<int:note_id>/delete")
@signed_in
def note_delete(user, note_id):
    _, db = _ctx()
    n = _note(note_id)
    clients.delete_note(db, note_id)
    auth.audit(db, user["username"], "crm.note.delete", {"id": note_id}, _ip())
    flash("Note deleted.")
    return redirect(url_for("crm.person", contact_id=n["contact_id"]))


def _due(form, cfg) -> str:
    t = clients.today(cfg)
    days = {"today": 0, "tomorrow": 1, "week": 7}.get(form.get("when"))
    return form.get("due", "") if days is None else (t + timedelta(days=days)).isoformat()


@crm_bp.get("/follow-ups")
@signed_in
def follow_up_list(user):
    return page("followups.html", tab="today", rows=clients.follow_ups(_ctx()[1]))


@crm_bp.route("/people/<contact_id>/follow-up", methods=["GET", "POST"])
@signed_in
def follow_up_new(user, contact_id):
    return _follow_up_form(_find(contact_id), None, "admin:" + user["username"])


@crm_bp.route("/follow-ups/<int:fid>", methods=["GET", "POST"])
@signed_in
def follow_up_edit(user, fid):
    f = clients.follow_up(_ctx()[1], fid)
    if not f:
        abort(404)
    return _follow_up_form(_find(f["contact_id"]), f, "admin:" + user["username"])


def _follow_up_form(c, f, actor):
    cfg, db = _ctx()
    form, error = request.form, None
    if request.method == "POST":
        try:
            if f:
                clients.change_follow_up(db, cfg, f["id"], what=form.get("what", ""), due=_due(form, cfg))
            else:
                clients.add_follow_up(db, cfg, c["id"], form.get("what"), _due(form, cfg), actor)
            flash("Saved.")
            return redirect(url_for("crm.person", contact_id=c["id"]))
        except C.ContactError as e:
            error = _sorry(e)
    return page("followup.html", 400 if error else 200, tab="people", c=c, f=f, error=error,
                what=form.get("what", f["what"] if f else ""), due=form.get("due", f["due"] if f else ""),
                when_value=form.get("when", "date" if f else "tomorrow"))


@crm_bp.post("/follow-ups/<int:fid>/<action>")
@signed_in
def follow_up_action(user, fid, action):
    _, db = _ctx()
    f = clients.follow_up(db, fid)
    if not f or action not in ("done", "undo", "remove"):
        abort(404)
    if action == "remove":
        clients.remove_follow_up(db, fid)
    else:
        clients.finish(db, fid, "admin:" + user["username"], action == "done")
    flash({"done": "Done.", "undo": "Back on your list.", "remove": "Follow-up deleted."}[action])
    here = {url_for("crm.today"): "crm.today", url_for("crm.follow_up_list"): "crm.follow_up_list"}.get(request.args.get("back"))
    return redirect(url_for(here) if here else url_for("crm.person", contact_id=f["contact_id"]))


# --- money (v0.35.0) -----------------------------------------------------------------------------------------

@crm_bp.get("/money")
@signed_in
def money_page(user):
    cfg, db = _ctx()
    return page("money.html", tab="money", m=money.overview(db, cfg), methods=money.METHODS, years=money.years(db))


@crm_bp.get("/money/export")
@signed_in
def money_export(user):
    cfg, db = _ctx()
    year = request.args.get("year") or None
    if year and not re.fullmatch(r"20\d\d", year):
        abort(404)
    auth.audit(db, user["username"], "crm.money_export", {"year": year or "all"}, _ip())
    resp = make_response(money.export(db, cfg, year))
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="money-{year or "all"}.csv"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


@crm_bp.get("/people/<contact_id>/money")
@signed_in
def account(user, contact_id):
    cfg, db = _ctx()
    c = _find(contact_id)
    if c["merged_into"]:
        return redirect(url_for("crm.account", contact_id=c["merged_into"]))
    if c["is_owner"]:
        abort(404)
    rows = money.entries(db, c["id"])
    return page("account.html", tab="money", c=c, a=money.account(db, cfg, c["id"]), rows=[r for r in rows if not r["voided_at"]],
                voided=[r for r in rows if r["voided_at"]], methods=money.METHODS)


@crm_bp.route("/people/<contact_id>/money/<any(due, paid):kind>", methods=["GET", "POST"])
@signed_in
def money_new(user, contact_id, kind):
    c = _find(contact_id)
    if c["is_owner"] or c["merged_into"]:
        abort(404)
    return _money_form(user, c, kind, None)


@crm_bp.route("/money/<int:mid>", methods=["GET", "POST"])
@signed_in
def money_edit(user, mid):
    e = money.entry(_ctx()[1], mid)
    if not e:
        abort(404)
    return _money_form(user, _find(e["contact_id"]), e["kind"], e)


def _money_form(user, c, kind, e):
    cfg, db = _ctx()
    j = jobs.get(db, request.args.get("job", 0, type=int)) if kind == "due" and not e else None
    j = j if j and j["contact_id"] == c["id"] and not j["removed_at"] else None
    if j and j["billed"] is not None:                  # from an old page, or tapped twice
        flash("That job is already on what they owe.")
        return redirect(url_for("crm.account", contact_id=c["id"]))
    form, error = request.form, None
    t = clients.today(cfg)
    if request.method == "POST":
        fields = {k: form.get(k) for k in ("amount", "what", "day", "invoice", "method")}
        pick = form.get("when")
        fields["due"] = {"none": None, "today": t.isoformat(), "month": (t + timedelta(days=30)).isoformat()}.get(pick, form.get("due"))
        try:
            if pick == "date" and not form.get("due"):
                raise C.ContactError("pick the date it's due")
            if e:
                money.change(db, cfg, e["id"], fields, "admin:" + user["username"])
            else:
                e = money.add(db, cfg, c["id"], kind, fields, "admin:" + user["username"], form.get("once"))
                if j:
                    jobs.link(db, j["id"], e["id"])
            auth.audit(db, user["username"], "crm.money", {"id": e["id"], "contact_id": c["id"], "action": "save"}, _ip())
            flash("Saved.")
            return redirect(url_for("crm.account", contact_id=c["id"]))
        except C.ContactError as x:
            error = _sorry(x)
    v = {"amount": money.dollars(e["cents"]).lstrip("$"), **{k: e[k] or "" for k in ("what", "day", "due", "invoice", "method")},
         "when": "date" if e["due"] else "none"} if e else \
        {"amount": "", "what": "", "day": t.isoformat(), "due": "", "invoice": "", "method": "", "when": "none"}
    if j:                                              # from a job's page: its name and value are filled in
        v.update(what=j["name"], amount=money.dollars(j["cents"]).lstrip("$") if j["cents"] else "")
    if request.method == "POST":
        v = {k: form.get(k, "") for k in v}
    return page("money_entry.html", 400 if error else 200, tab="money", c=c, e=e, kind=kind, v=v, error=error, methods=money.METHODS,
                a=money.account(db, cfg, c["id"]), once=form.get("once") or secrets.token_hex(16),
                changes=money.history(db, e) if e else [])


@crm_bp.post("/money/<int:mid>/<any(void, unvoid):action>")
@signed_in
def money_void(user, mid, action):
    _, db = _ctx()
    e = money.entry(db, mid)
    if not e:
        abort(404)
    money.void(db, mid, "admin:" + user["username"], action == "void")
    auth.audit(db, user["username"], "crm.money", {"id": mid, "contact_id": e["contact_id"], "action": action}, _ip())
    flash("Voided. It no longer counts." if action == "void" else "It counts again.")
    return redirect(url_for("crm.account", contact_id=e["contact_id"]))


# --- jobs (v0.37.0) ------------------------------------------------------------------------------------------

@crm_bp.get("/jobs")
@signed_in
def job_list(user):
    _, db = _ctx()
    rows = jobs.listed(db)
    return page("jobs.html", tab="me", old=jobs.listed(db, closed=True, limit=50),
                groups=[(s, rs, sum(r["cents"] or 0 for r in rs)) for s in jobs.OPEN if (rs := [r for r in rows if r["status"] == s])])


@crm_bp.route("/people/<contact_id>/job", methods=["GET", "POST"])
@signed_in
def job_new(user, contact_id):
    c = _find(contact_id)
    if c["is_owner"] or c["merged_into"]:
        abort(404)
    return _job_form(user, c, None)


@crm_bp.route("/jobs/<int:jid>", methods=["GET", "POST"])
@signed_in
def job_edit(user, jid):
    j = jobs.get(_ctx()[1], jid)
    if not j:
        abort(404)
    return _job_form(user, _find(j["contact_id"]), j)


def _job_form(user, c, j):
    cfg, db = _ctx()
    form, error, keys = request.form, None, ("name", "amount", "status", "due", "note")
    if request.method == "POST":
        try:
            fields, actor, was = {k: form.get(k) for k in keys}, "admin:" + user["username"], j["status"] if j else None
            j = jobs.change(db, cfg, j["id"], fields, actor) if j else jobs.add(db, cfg, c["id"], fields, actor, form.get("once"))
            auth.audit(db, user["username"], "crm.job", {"id": j["id"], "contact_id": c["id"], "action": "save"}, _ip())
            # Asked each time a Done job that wasn't added is saved; and once, when one that was added stops being Done.
            question = j["billed"] is None and j["cents"] if j["status"] == "done" else j["billed"] and was == "done"
            flash("Saved." if j["status"] != "done" or j["cents"] or j["billed"] else "Saved. Add what it's worth to put it on what they owe.")
            return redirect(url_for("crm.person", contact_id=c["id"], ask=j["id"] if question else None))
        except C.ContactError as e:
            error = _sorry(e)
    v = {k: form.get(k, "") for k in keys} if error else \
        {**{k: j[k] or "" for k in ("name", "status", "due", "note")}, "amount": money.dollars(j["cents"]).lstrip("$") if j["cents"] else ""} \
        if j else {**dict.fromkeys(keys, ""), "status": "quoted"}
    return page("job.html", 400 if error else 200, tab="people", c=c, j=j, v=v, files=files.listed(db, c["id"], j["id"]) if j else [], error=error, once=form.get("once") or secrets.token_hex(16),
                changes=jobs.history(db, j["id"]) if j else [])


@crm_bp.post("/jobs/<int:jid>/<any(owed, notowed):action>")
@signed_in
def job_money(user, jid, action):
    cfg, db = _ctx()
    j, actor = jobs.get(db, jid), "admin:" + user["username"]
    if not j:
        abort(404)
    try:
        if action == "owed":
            j = jobs.bill(db, cfg, jid, actor)
            flash(f"{money.dollars(j['billed'])} added to what they owe.")
        else:
            off = j["billed"]
            jobs.unbill(db, jid, actor)
            flash(f"{money.dollars(off)} taken off what they owe." if off is not None else "It was already taken off.")
        auth.audit(db, user["username"], "crm.job", {"id": jid, "contact_id": j["contact_id"], "action": action}, _ip())
    except C.ContactError as e:
        flash(_sorry(e))
    return redirect(url_for("crm.person", contact_id=j["contact_id"]))


@crm_bp.post("/jobs/<int:jid>/<any(remove, restore):action>")
@signed_in
def job_remove(user, jid, action):
    _, db = _ctx()
    j = jobs.get(db, jid)
    if not j:
        abort(404)
    jobs.remove(db, jid, action == "remove")
    auth.audit(db, user["username"], "crm.job", {"id": jid, "contact_id": j["contact_id"], "action": action}, _ip())
    flash("Removed." if action == "remove" else "It's back.")
    return redirect(url_for("crm.person", contact_id=j["contact_id"]))


# --- photos and files (v0.39.0) -------------------------------------------------------------------------------

@crm_bp.get("/people/<contact_id>/files")
@signed_in
def file_list(user, contact_id):
    _, db = _ctx()
    c = _find(contact_id)
    if c["merged_into"]:
        return redirect(url_for("crm.file_list", contact_id=c["merged_into"]))
    j = jobs.get(db, request.args.get("job", 0, type=int))
    j = j if j and j["contact_id"] == c["id"] and not j["removed_at"] else None
    return page("files.html", tab="people", c=c, j=j, rows=files.listed(db, c["id"], j["id"] if j else None), most=files.MOST,
                gone=[] if j else files.listed(db, c["id"], removed=True))


@crm_bp.post("/people/<contact_id>/files")
@signed_in
def file_add(user, contact_id):
    """The page's script sends one at a time and wants JSON; without it the form sends them together."""
    cfg, db = _ctx()
    c, form, quiet = _find(contact_id), request.form, request.form.get("js") == "1"
    got = [f for f in request.files.getlist("files") if f.filename]
    saved, error = 0, None if got else "Choose a photo or file first."
    try:
        for f in got:
            files.add(db, cfg, c["id"], f.stream, f.filename, "admin:" + user["username"], job_id=form.get("job", type=int),
                      thumb=request.files.get("thumb") if quiet else None, once=form.get("once") if quiet else None)
            saved += 1
    except C.ContactError as e:
        error = _sorry(e)
    except OSError:
        log.exception("saving an upload failed")
        error = "The file couldn't be saved. Please try again."
    if saved:
        auth.audit(db, user["username"], "crm.file", {"contact_id": c["id"], "action": "add", "count": saved}, _ip())
    if quiet:
        return jsonify(ok=not error, error=error), (400 if error else 200)
    flash(error or "Saved.")
    return redirect(url_for("crm.file_list", contact_id=c["id"], job=form.get("job") or None))


def _file(fid) -> dict:
    f = files.get(_ctx()[1], fid)
    if not f:
        abort(404)
    return f


@crm_bp.route("/files/<int:fid>", methods=["GET", "POST"])
@signed_in
def file_page(user, fid):
    _, db = _ctx()
    f, error = _file(fid), None
    if request.method == "POST":
        try:
            files.change(db, fid, request.form.get("caption"), request.form.get("job", type=int))
            flash("Saved.")
            return redirect(url_for("crm.file_page", fid=fid))
        except C.ContactError as e:
            error = _sorry(e)
    newer, older = files.beside(db, f)
    return page("file.html", 400 if error else 200, tab="people", f=f, error=error, newer=newer, older=older,
                jobs=jobs.listed(db, f["contact_id"]) + jobs.listed(db, f["contact_id"], True))


@crm_bp.get("/files/<int:fid>/<any(show, small, download):how>")
@signed_in
def file_open(user, fid, how):
    cfg, _ = _ctx()
    f = _file(fid)
    if how != "download" and not f["mime"]:
        abort(404)
    small = how == "small" and f["thumb"]
    try:
        resp = send_file(files.path(cfg, f, small), mimetype="image/jpeg" if small else (f["mime"] if how != "download" else None) or
                         "application/octet-stream", as_attachment=how == "download", download_name=f["name"], max_age=0)
    except FileNotFoundError:
        log.error("crm file %s is missing on disk", fid)
        abort(404)
    resp.headers["Cache-Control"] = "no-store"         # nothing of a client stays on the phone
    return resp


@crm_bp.post("/files/<int:fid>/<any(remove, restore):action>")
@signed_in
def file_remove(user, fid, action):
    _, db = _ctx()
    f = _file(fid)
    files.remove(db, fid, action == "remove")
    auth.audit(db, user["username"], "crm.file", {"id": fid, "contact_id": f["contact_id"], "action": action}, _ip())
    flash("Removed. You can bring it back for 30 days." if action == "remove" else "It's back.")
    return redirect(url_for("crm.file_list", contact_id=f["contact_id"]))


@crm_bp.route("/fields", methods=["GET", "POST"])
@signed_in
def own_fields(user):
    """Up to five fields that the owner names."""
    _, db = _ctx()
    names, error = C.own_names(db), None
    if request.method == "POST":
        typed = [request.form.get(f"name{i}", "") for i in range(1, C.OWN_FIELDS + 1)]
        try:
            C.set_own_names(db, typed)
            auth.audit(db, user["username"], "crm.fields", {}, _ip())
            flash("Saved.")
            return redirect(url_for("crm.settings_page"))
        except C.ContactError as e:
            error, names = _sorry(e), {str(i): n for i, n in enumerate(typed, 1)}
    return page("fields.html", 400 if error else 200, tab="me", names=names, slots=range(1, C.OWN_FIELDS + 1), error=error)


@crm_bp.route("/people/<contact_id>/call", methods=["GET", "POST"])
@signed_in
def call(user, contact_id):
    """The owner has the phone voice call someone. Their tap is the approval."""
    cfg, db = _ctx()
    c, error = _find(contact_id), None
    if not _can_voice(cfg, c):
        flash(f"{cfg.voice_name} can't call this person.")
        return redirect(url_for("crm.person", contact_id=c["id"]))
    if request.method == "POST":
        f = request.form
        try:
            got = OC.place_call(db, cfg, contact_id=c["id"], to=f.get("to") or None, purpose=f.get("purpose"),
                                brief=f.get("brief"), owner="admin:" + user["username"])
            if got["status"] == "dialling":
                flash(f"{cfg.voice_name} is calling {C.call_name(c) or nice_name(c['name'])} now.")
                return redirect(url_for("crm.person", contact_id=c["id"]))
            error = _sorry("The call didn't go through: " + got["detail"])
        except OC.CallRefused as e:
            error = {"already_requested": "A call to this number is already waiting or in progress.",
                     "private_detail": "That contains one of your private details that may never go to this person. Leave it out."
                     }.get(e.code) or ("Say what the call is about." if not (f.get("purpose") or "").strip() else _sorry(e))
    return page("call.html", 400 if error else 200, tab="people", c=c, call=C.call_name(c), error=error,
                late=not OC.in_calling_hours(cfg, c), clock=clients.local_now(cfg).strftime("%-I:%M %p"))


@crm_bp.get("/duplicates")
@signed_in
def duplicates(user):
    return page("duplicates.html", tab="today", pairs=clients.possible_duplicates(_ctx()[1]))


@crm_bp.route("/people/<contact_id>/same", methods=["GET", "POST"])
@signed_in
def same(user, contact_id):
    from .admin import _sync_voice_notes
    cfg, db = _ctx()
    c, oid = _find(contact_id), request.args.get("other")
    other = C.get(db, oid) if oid else None
    if c["archived_at"] or (oid and (not other or other["id"] == c["id"])):
        abort(404)
    if request.method == "POST" and other:
        try:
            kept = clients.merge(db, cfg, c["id"], other["id"], "admin:" + user["username"])
        except C.ContactError as e:
            flash(_sorry(e))
            return redirect(url_for("crm.person", contact_id=c["id"]))
        auth.audit(db, user["username"], "crm.person.merge", {"contact_id": c["id"], "other": other["id"]}, _ip())
        _sync_voice_notes(db, cfg, kept, c)
        flash("Now one person.")
        return redirect(url_for("crm.person", contact_id=c["id"]))
    q = request.args.get("q", "")[:100]
    rows = [] if other else [p for p in C.search(db, q or c["last_name"] or "", limit=30) if p["id"] != c["id"]]
    return page("same.html", tab="people", c=c, other=other, q=q, rows=rows,
                number_only=bool(other) and tidy.looks_like_number(c["name"]))


@crm_bp.post("/people/<contact_id>/not-same")
@signed_in
def not_same(user, contact_id):
    _, db = _ctx()
    c, other = _find(contact_id), C.get(db, request.args.get("other", ""))
    if other:
        clients.not_same(db, c["id"], other["id"])
        flash("Kept as two people.")
    return redirect(url_for("crm.duplicates"))


@crm_bp.route("/people/<contact_id>/edit", methods=["GET", "POST"])
@signed_in
def person_edit(user, contact_id):
    c = _find(contact_id)
    if request.method == "POST":
        return _save(user, c["id"])
    return _render_form(_form_view(c), cid=c["id"])


@crm_bp.post("/people/<contact_id>/<action>")
@signed_in
def person_action(user, contact_id, action):
    from .admin import _sync_voice_notes
    cfg, db = _ctx()
    actor, before = "admin:" + user["username"], _find(contact_id)
    cid, back = before["id"], url_for("crm.person", contact_id=before["id"])
    try:
        if before["is_owner"] and action in ("reach", "block", "remove"):
            raise C.ContactError("That is you. It can't be limited, blocked or removed here.")
        if action == "reach":
            set_reach(db, cfg, cid, request.form.get("reach", ""), actor)
            flash("Saved.")
        elif action == "block":
            gatekeeper.set_status(db, cfg, cid, "drop", actor)
            flash("Blocked. Their calls and texts are dropped.")
        elif action == "remove":
            C.set_archived(db, cid, True, actor)
            flash(f"{nice_name(before['name'])} was removed.")
        elif action == "restore":
            C.set_archived(db, cid, False, actor)
            flash("Brought back.")
        elif action == "as-typed":
            typed = session.pop("crm_typed", None)
            if typed and typed.get("id") == cid:
                C.update(db, cid, {**typed["was"], "keep_typed": True}, actor, country_code=cfg.default_country_code)
                flash("Kept as you typed it.")
        else:
            abort(404)
    except C.ContactError as e:
        flash(cfg.name(str(e)))
        return redirect(back)
    if action in ("remove", "restore"):
        _sync_voice_notes(db, cfg, C.get(db, cid, include_archived=True), before)
    auth.audit(db, user["username"], f"crm.person.{action}", {"contact_id": cid}, _ip())
    return redirect(back)


# --- checking names, adding from the phone ---------------------------------------------------------------------

@crm_bp.route("/names", methods=["GET", "POST"])
@signed_in
def names(user):
    """Names split into first and last by the gateway: the owner looks once."""
    cfg, db = _ctx()
    if request.method == "POST":
        bad = 0
        for cid in request.form.getlist("id")[:50]:
            c, get = C.get(db, cid), lambda k: " ".join(request.form.get(f"{k}_{cid}", "").split())
            if not c:
                continue
            first, last = get("first"), get("last")
            data = {"name_checked": True}
            if request.form.get(f"company_{cid}"):
                if not c["is_company"]:
                    data.update(is_company=True, name=" ".join(p for p in (first, last) if p) or c["name"])
                elif first and first != c["name"]:
                    data["name"] = first
            elif (first, last) != (c["first_name"] or "", c["last_name"] or "") or c["is_company"]:
                data.update(is_company=False, first_name=first, last_name=last)
            try:
                C.update(db, cid, data, "admin:" + user["username"], country_code=cfg.default_country_code)
            except C.ContactError:
                bad += 1
        auth.audit(db, user["username"], "crm.names", {}, _ip())
        flash("Thanks, names saved." if not bad else "Saved, except where the name was empty.")
        return redirect(url_for("crm.names" if bad else "crm.today"))
    rows = [C.get(db, r["id"]) for r in db.query(f"SELECT id FROM contacts WHERE {NOT_CHECKED} ORDER BY name LIMIT 50",
                                                 (False, False))]
    return page("names.html", tab="today", rows=rows)


def _picked(raw: str, cfg, db) -> list[dict]:
    """People chosen in the phone's contact picker, cleaned up. Raises ValueError for anything else."""
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError
    out = []
    for it in items[:IMPORT_MAX]:
        if not isinstance(it, dict):
            raise ValueError
        texts = lambda k: [str(v) for v in (it.get(k) or []) if isinstance(v, (str, int))]
        name = tidy.name(next((n.strip() for n in texts("name") if n.strip()), ""))[:120]
        phones, emails = [], []
        for t in texts("tel"):
            try:
                n = C.normalize_phone(t, cfg.default_country_code)
            except C.ContactError:
                continue
            if n not in phones:
                phones.append(n)
        for e in texts("email"):
            e = e.strip().lower()
            if C.EMAIL_RE.match(e) and e not in emails:
                emails.append(e)
        company = tidy.looks_like_company(name)
        p = {"organisation": tidy.company(name)} if company else tidy.split(name)
        out.append({**p, "phones": phones[:C.MAX_POINTS], "emails": emails[:C.MAX_POINTS],
                    "same": _same_person(db, cfg, {"phones": [{"value": v} for v in phones],
                                                   "emails": [{"value": v} for v in emails]})})
    return out


@crm_bp.post("/import")
@signed_in
def import_review(user):
    cfg, db = _ctx()
    try:
        rows = _picked(request.form.get("people", ""), cfg, db)
    except ValueError:
        flash("Nobody was picked.")
        return redirect(url_for("crm.person_new"))
    if len(rows) == 1:
        r = rows[0]
        view = _form_view({**r, "phones": [{"value": v, "label": "mobile" if i == 0 else None} for i, v in enumerate(r["phones"])],
                           "emails": [{"value": v, "label": None} for v in r["emails"]]})
        return _render_form(view, reach=_default_reach(cfg), same=r["same"],
                            error="This person is already here." if r["same"] else None)
    return page("import.html", tab="add", rows=rows, reach=_default_reach(cfg))


@crm_bp.post("/import/save")
@signed_in
def import_save(user):
    cfg, db = _ctx()
    f, actor = request.form, "admin:" + user["username"]
    reach = f.get("reach") if f.get("reach") in ("all", "text", "none") else _default_reach(cfg)
    kinds = [k for k in ("business", "personal") if f.get("is_" + k)]
    added, skipped = 0, []
    for i in range(min(f.get("count", 0, type=int) or 0, IMPORT_MAX)):
        if not f.get(f"use{i}"):
            continue
        first, last, org = (" ".join(f.get(f"{k}{i}", "").split()) for k in ("first", "last", "org"))
        phones, emails = f.getlist(f"phone{i}"), f.getlist(f"email{i}")
        data = {"phones": [{"value": v, "label": "mobile" if j == 0 else None} for j, v in enumerate(phones)],
                "emails": [{"value": v, "label": None} for v in emails], "organisation": org, "name_checked": True,
                "kind": "both" if len(kinds) == 2 else (kinds[0] if kinds else None)}
        data.update({"first_name": first, "last_name": last} if first or last else {"is_company": True, "name": org})
        try:
            c = C.create(db, data, actor, country_code=cfg.default_country_code,
                         introduction_default=cfg.introduction_default)
            set_reach(db, cfg, c["id"], reach, actor)
            added += 1
        except C.ContactError:
            skipped.append(" ".join(p for p in (first, last) if p) or org or nice_phone(phones[0] if phones else ""))
    auth.audit(db, user["username"], "crm.import", {"added": added, "skipped": len(skipped)}, _ip())
    flash(f"Added {added} {'person' if added == 1 else 'people'}."
          + (f" Not added (no name, or already here): {', '.join(s or 'no name' for s in skipped[:5])}"
             + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "") + "." if skipped else ""))
    return redirect(url_for("crm.people"))


@crm_bp.get("/me")
@signed_in
def me(user):
    _, db = _ctx()
    return page("me.html", tab="me", phones=passkeys.phones(db, user["id"]), this=g.get("crm_phone"))


KEEP_CHOICES = {365: "1 year", 1095: "3 years", 1825: "5 years", 3650: "10 years"}


def _kept(days: int) -> str:
    return KEEP_CHOICES.get(days, f"{days} days")


IDLE_CHOICES = {1: "1 hour", 4: "4 hours", 12: "12 hours", 24: "1 day", 72: "3 days", 168: "1 week", 720: "30 days"}


@crm_bp.route("/settings", methods=["GET", "POST"])
@signed_in
def settings_page(user):
    """The settings that belong to the CRM (settings.IN_CRM), one form each, saved when tapped."""
    from . import settings
    cfg, db = _ctx()
    if request.method == "POST":
        name = request.form.get("name")
        if name not in settings.IN_CRM:
            abort(400)
        try:
            value = settings.parse(settings.BY_NAME[name], request.form.get("value", ""))
        except settings.SettingError:
            abort(400)
        settings.put(cfg, db, name, value, user["username"])
        auth.audit(db, user["username"], "crm.setting", {"name": name, "value": value}, _ip())
        flash("Saved.")
        return redirect(url_for("crm.settings_page"))
    idles = dict(sorted({**{cfg.crm_idle_h: f"{cfg.crm_idle_h} hours"}, **IDLE_CHOICES}.items()))
    keeps = sorted({**{cfg.conversation_keep_days: _kept(cfg.conversation_keep_days)}, **KEEP_CHOICES}.items())
    return page("settings.html", tab="me", s=cfg, idles=idles.items(), keeps=keeps,
                hours=[(h, f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}") for h in range(24)])


@crm_bp.post("/phones/<int:passkey_id>/remove")
@signed_in
def phone_remove(user, passkey_id):
    _, db = _ctx()
    if passkeys.remove(db, passkey_id, user, _ip()):
        flash("That phone can't open the CRM any more.")
    return redirect(url_for("crm.me"))
