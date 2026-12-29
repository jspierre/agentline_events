"""Admin panel (/admin): password + TOTP login, read-mostly operations views."""

from __future__ import annotations

import json
import logging
import time
from functools import wraps

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for)

from . import auth
from . import contacts as contacts_mod
from . import alerts as alerts_mod
from . import backup as backup_mod
from . import billing, gatekeeper, incoming, outgoing, passkeys
from .logutil import mask_phone, url_host
from .subscriptions import iso
from .web import worker_alive

log = logging.getLogger("bridge")
admin_bp = Blueprint("admin", __name__, url_prefix="/admin", template_folder="templates",
                     static_folder="static", static_url_path="/static")
PENDING_TTL_S = 300


def _ctx():
    b = current_app.extensions["bridge"]
    return b["cfg"], b["db"]


def _ip() -> str:
    return request.remote_addr or "?"


@admin_bp.app_template_filter("ts")
def _ts(v):
    return iso(v).replace("T", " ").replace("Z", " UTC") if v else "-"


@admin_bp.app_template_filter("phone")
def _phone(v):
    return mask_phone(v)


@admin_bp.app_template_filter("host")
def _host(v):
    return url_host(v or "")


def current_user():
    cfg, db = _ctx()
    uid = session.get("uid")
    if not uid:
        return None
    now = time.time()
    if now - session.get("seen", 0) > cfg.admin_session_idle_s or now - session.get("login_at", 0) > cfg.admin_session_max_s:
        session.clear()
        return None
    user = db.one("SELECT * FROM admin_users WHERE id=?", (uid,))
    if not user or user["disabled"] or user["session_version"] != session.get("ver"):
        session.clear()
        return None
    session["seen"] = now
    return user


def login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return redirect(url_for("admin.login"))
        return view(user, *a, **kw)
    return wrapper


# --- login -------------------------------------------------------------------

def _safe_next(value):
    """Only the OAuth authorize screen and the CRM's phone setup may be a post-login destination."""
    if value == "/crm/setup":
        return value
    if isinstance(value, str) and value.startswith("/oauth/authorize?") and "\\" not in value and len(value) < 4096:
        return value
    return None


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    cfg, db = _ctx()
    # The return address travels in the URL and form, not only in the session: the session cookie is
    # SameSite=Strict, so a browser arriving through a redirect chain that began on another site
    # (ChatGPT) doesn't send it, and anything stored in the session then is lost.
    nxt = _safe_next(request.values.get("next")) or _safe_next(session.get("oauth_next"))
    if request.method == "POST":
        if auth.throttled(cfg, db, _ip()):
            log.warning("admin login blocked from %s (too many failures)", _ip())
            return render_template("admin/login.html", error="Too many failed attempts. Try again later.",
                                   next=nxt), 429
        user = auth.check_password(cfg, db, request.form.get("username", "")[:64], request.form.get("password", ""),
                                   _ip())
        if not user:
            return render_template("admin/login.html", error="Wrong username or password.", next=nxt), 401
        session.clear()
        session["pending_uid"], session["pending_at"] = user["id"], time.time()
        if nxt:
            session["oauth_next"] = nxt
        return redirect(url_for("admin.totp"))
    return render_template("admin/login.html", next=nxt)


@admin_bp.route("/totp", methods=["GET", "POST"])
def totp():
    cfg, db = _ctx()
    uid = session.get("pending_uid")
    if not uid or time.time() - session.get("pending_at", 0) > PENDING_TTL_S:
        session.clear()
        return redirect(url_for("admin.login"))
    if request.method == "POST":
        if auth.throttled(cfg, db, _ip()):
            log.warning("admin login blocked from %s (too many failures)", _ip())
            session.clear()
            return render_template("admin/login.html", error="Too many failed attempts. Try again later."), 429
        if not auth.check_totp(cfg, db, uid, request.form.get("code", "")[:10], _ip()):
            return render_template("admin/totp.html", error="That code didn't work."), 401
        user = db.one("SELECT * FROM admin_users WHERE id=?", (uid,))
        nxt = session.get("oauth_next")
        session.clear()
        session.permanent = True
        now = time.time()
        session.update(uid=user["id"], ver=user["session_version"], login_at=now, seen=now)
        auth.audit(db, user["username"], "admin.login", {}, _ip())
        log.info("admin login ok user=%s from %s", user["username"], _ip())
        if _safe_next(nxt):
            return redirect(nxt)  # back to the "connect ChatGPT" screen
        return redirect(url_for("admin.dashboard"))
    return render_template("admin/totp.html")


@admin_bp.post("/logout")
def logout():
    _, db = _ctx()
    user = current_user()
    if user:
        auth.audit(db, user["username"], "admin.logout", {}, _ip())
    session.clear()
    return redirect(url_for("admin.login"))


# --- pages -------------------------------------------------------------------

@admin_bp.get("/")
@login_required
def dashboard(user):
    cfg, db = _ctx()
    now = int(time.time())
    subs = db.query("SELECT * FROM subscriptions WHERE status='active' AND (expires_at IS NULL OR expires_at>?) "
                    "ORDER BY name", (now,))
    counts = {r["status"]: r["c"] for r in db.query(
        "SELECT status, COUNT(*) c FROM deliveries WHERE created_at>? GROUP BY status", (now - 86400,))}
    receipts = db.query("SELECT * FROM webhook_receipts ORDER BY id DESC LIMIT 10")
    dead = db.one("SELECT COUNT(*) c FROM deliveries WHERE status='dead'")["c"]
    if request.args.get("refresh_balance"):
        billing.account(cfg, refresh=True)
        return redirect(url_for("admin.dashboard"))
    return render_template("admin/dashboard.html", user=user, subs=subs, counts=counts, receipts=receipts,
                           dead=dead, worker_ok=worker_alive(db), cfg=cfg, acct=billing.account(cfg),
                           alerts=alerts_mod.active(db), backups=backup_mod.list_backups(cfg)[:1],
                           out=_outgoing_summary(cfg, db, now))


def _outgoing_summary(cfg, db, now):
    """Outgoing calls on the dashboard (John, 2026-12-15): use against the limits, waiting work."""
    from . import outgoing_calls as OC
    n = {r["status"]: r["c"] for r in db.query("SELECT status, COUNT(*) c FROM outgoing_calls WHERE status IN "
                                               "('held','retry_wait','in_call','dialling') GROUP BY status")}
    subscribed = bool(db.one("SELECT id FROM subscriptions WHERE name='call.outgoing' AND status='active' AND "
                             "(expires_at IS NULL OR expires_at>?)", (now,)))
    return {"calls": OC.calls_last_day(db, now), "spent": OC.spent_last_day_cents(db, now) / 100,
            "held": n.get("held", 0), "retrying": n.get("retry_wait", 0),
            "live": n.get("in_call", 0) + n.get("dialling", 0), "subscribed": subscribed}


@admin_bp.get("/subscriptions")
@login_required
def subscriptions(user):
    _, db = _ctx()
    rows = db.query("SELECT * FROM subscriptions ORDER BY created_at DESC LIMIT 200")
    return render_template("admin/subscriptions.html", user=user, rows=rows)


@admin_bp.post("/subscriptions/<sub_id>/end")
@login_required
def end_subscription(user, sub_id):
    _, db = _ctx()
    now = int(time.time())
    with db.transaction() as c:
        n = c.execute("UPDATE subscriptions SET status='cancelled', last_error='ended by admin' "
                      "WHERE id=? AND status='active'", (sub_id[:64],)).rowcount
        c.execute("UPDATE deliveries SET status='cancelled', last_error='subscription ended by admin' "
                  "WHERE subscription_id=? AND status='pending'", (sub_id[:64],))
    auth.audit(db, user["username"], "subscription.end", {"subscription_id": sub_id[:64], "ended": n}, _ip())
    flash("Subscription ended: no more events go to it." if n else "It wasn't active.")
    return redirect(url_for("admin.subscriptions"))


@admin_bp.get("/deliveries")
@login_required
def deliveries(user):
    _, db = _ctx()
    status = request.args.get("status")
    where, params = ("WHERE d.status=?", (status,)) if status in ("pending", "delivered", "dead", "cancelled") \
        else ("", ())
    rows = db.query(f"SELECT d.id, d.event_id, d.subscription_id, d.status, d.attempts, d.last_status, d.last_error, "
                    f"d.created_at, d.delivered_at, e.name FROM deliveries d JOIN events e ON e.event_id=d.event_id "
                    f"{where} ORDER BY d.id DESC LIMIT 200", params)
    return render_template("admin/deliveries.html", user=user, rows=rows, status=status)


@admin_bp.post("/deliveries/<int:did>/retry")
@login_required
def retry_delivery(user, did):
    _, db = _ctx()
    n = db.execute("UPDATE deliveries SET status='pending', attempts=0, next_attempt_at=? WHERE id=? AND status='dead'",
                   (int(time.time()), did)).rowcount
    auth.audit(db, user["username"], "delivery.retry", {"delivery_id": did, "requeued": n}, _ip())
    flash("Requeued." if n else "Nothing to requeue.")
    return redirect(url_for("admin.deliveries", status="dead"))


@admin_bp.get("/receipts")
@login_required
def receipts(user):
    _, db = _ctx()
    rows = db.query("SELECT id, received_at, event_type, provider_event_id, signature_ok, outcome, remote, "
                    "raw_body IS NOT NULL AS has_raw FROM webhook_receipts ORDER BY id DESC LIMIT 200")
    return render_template("admin/receipts.html", user=user, rows=rows)


@admin_bp.post("/receipts/<int:rid>/raw")
@login_required
def receipt_raw(user, rid):
    _, db = _ctx()
    row = db.one("SELECT id, event_type, raw_body FROM webhook_receipts WHERE id=?", (rid,))
    if not row or not row["raw_body"]:
        abort(404)
    auth.audit(db, user["username"], "receipt.view_raw", {"receipt_id": rid}, _ip())
    try:
        pretty = json.dumps(json.loads(row["raw_body"]), indent=2, ensure_ascii=False)
    except ValueError:
        pretty = row["raw_body"]
    return render_template("admin/receipt_raw.html", user=user, row=row, pretty=pretty)


# --- G6 call script ----------------------------------------------------------------------------------

@admin_bp.route("/calls/script", methods=["GET", "POST"])
@login_required
def call_script(user):
    from . import call_scripts as CS
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    error, form = None, None
    if request.method == "POST":
        form = {f: request.form.get(f, "") for f in CS.FIELDS}
        try:
            row = CS.publish(db, cfg, form, request.form.get("note", ""), actor)
            flash(f"Published as version {row['version']}. It applies from the next call.")
            return redirect(url_for("admin.call_script"))
        except CS.ScriptError as e:
            error = str(e)
    elif not CS.current(db):
        try:
            CS.import_live(db, cfg, actor, "AgentLine's script before the gateway managed it")
        except CS.ScriptError as e:
            error = f"Couldn't read the current script from AgentLine: {e}"
    cur = CS.current(db)
    if request.method == "GET" and request.args.get("default") == "1":
        form = dict(CS.DEFAULT)  # only fills the form; nothing changes until Publish
        flash("The built-in script is in the form below. Nothing has changed: press Publish to use it.")
    changed = CS.drift(db, cfg) if cur else None
    return render_template("admin/call_script.html", user=user, cur=cur, form=form or cur or {}, error=error,
                           versions=CS.versions(db), drift=changed, labels=CS.LABELS, limits=CS.LIMITS,
                           fields=CS.FIELDS, cfg_owner=cfg.owner_name, cfg_owner_full=cfg.owner_full, cfg_voice=cfg.voice_name), (400 if error and request.method == "POST" else 200)


@admin_bp.post("/calls/script/import")
@login_required
def call_script_import(user):
    from . import call_scripts as CS
    cfg, db = _ctx()
    try:
        row = CS.import_live(db, cfg, "admin:" + user["username"], "Changed outside the gateway; imported")
        flash(f"AgentLine's current script saved as version {row['version']}.")
    except CS.ScriptError as e:
        flash(f"Couldn't read AgentLine: {e}")
    return redirect(url_for("admin.call_script"))


@admin_bp.get("/calls/script/<int:version_id>")
@login_required
def call_script_version(user, version_id):
    from . import call_scripts as CS
    _, db = _ctx()
    row = CS.get_version(db, version_id)
    if not row:
        abort(404)
    prev = db.one("SELECT * FROM call_scripts WHERE version<? ORDER BY version DESC", (row["version"],))
    cur = CS.current(db)
    return render_template("admin/call_script_version.html", user=user, row=row, prev=dict(prev) if prev else None,
                           changes=CS.diff(dict(prev) if prev else None, row), is_current=cur["id"] == row["id"],
                           labels=CS.LABELS, fields=CS.FIELDS)


@admin_bp.post("/calls/script/<int:version_id>/restore")
@login_required
def call_script_restore(user, version_id):
    from . import call_scripts as CS
    cfg, db = _ctx()
    try:
        row = CS.restore(db, cfg, version_id, "admin:" + user["username"])
        flash(f"Restored: published as version {row['version']}. It applies from the next call.")
    except CS.ScriptError as e:
        flash(f"Not restored: {e}")
    return redirect(url_for("admin.call_script"))


# --- Outgoing calls: the instructions for calls the assistant places (John, 2026-12-15) ------------------
# Two templates, each with versions: calls to people ("person") and quick-question calls ("question", v0.27.0).

_SCRIPT_PAGES = {"person": ("admin.outgoing_script", "admin.outgoing_script_version", "admin.outgoing_script_restore"),
                 "question": ("admin.question_script", "admin.question_script_version", "admin.question_script_restore")}


def _outgoing_preview(cfg, db, text, kind="person"):
    """A filled-in example so John sees what the voice gets."""
    from . import outgoing_scripts as OS
    if kind == "question":
        q = "what time you close today"
        try:
            prompt = OS.render_question(cfg, {"system_prompt": text}, q, "The store on Main Street.")
        except Exception:
            prompt = ""
        return {"greeting": OS.question_words(cfg, q), "prompt": prompt}
    sample = {"name": "Alex Example", "introduction_needed": "short"}
    try:
        prompt = OS.render(cfg, db, {"system_prompt": text}, sample, "Ask whether Saturday at 2 pm still works.",
                           "Saturday 2 pm at the usual place. If it doesn't work, ask for another time this weekend.")
    except Exception:
        prompt = ""
    return {"greeting": OS.opening_words(cfg, db, sample), "prompt": prompt}


def _script_page(user, kind):
    from . import outgoing_scripts as OS
    cfg, db = _ctx()
    page, _, _ = _SCRIPT_PAGES[kind]
    error, text = None, None
    if request.method == "POST":
        text = request.form.get("system_prompt", "")
        try:
            row = OS.publish(db, text, request.form.get("note", ""), "admin:" + user["username"], kind=kind)
            flash(f"Published as version {row['version']}. It applies from the next "
                  f"{'quick-question call' if kind == 'question' else 'call'} {cfg.assistant_name} places.")
            return redirect(url_for(page))
        except OS.ScriptError as e:
            error = str(e)
    cur = OS.current(db, kind)
    shown = text if text is not None else cur["system_prompt"]
    return render_template("admin/outgoing_script.html", user=user, cur=cur, text=shown, error=error, kind=kind,
                           pages=_SCRIPT_PAGES[kind], versions=OS.versions(db, kind),
                           fields=OS.QUESTION_FIELDS if kind == "question" else OS.FIELDS, limit=OS.LIMIT,
                           preview=_outgoing_preview(cfg, db, cur["system_prompt"], kind),
                           enabled=cfg.outgoing_calls_enabled), (400 if error else 200)


def _script_version(user, version_id, kind):
    from . import outgoing_scripts as OS
    _, db = _ctx()
    row = OS.get_version(db, version_id, kind)
    if not row:
        abort(404)
    prev = OS.previous(db, row, kind)
    cur = OS.current(db, kind)
    return render_template("admin/outgoing_script_version.html", user=user, row=row, prev=prev, kind=kind,
                           pages=_SCRIPT_PAGES[kind], lines=OS.diff(prev, row), is_current=cur["id"] == row["id"])


def _script_restore(user, version_id, kind):
    from . import outgoing_scripts as OS
    _, db = _ctx()
    try:
        row = OS.restore(db, version_id, "admin:" + user["username"], kind)
        flash(f"Restored: published as version {row['version']}.")
    except OS.ScriptError as e:
        flash(f"Not restored: {e}")
    return redirect(url_for(_SCRIPT_PAGES[kind][0]))


@admin_bp.route("/calls/outgoing-script", methods=["GET", "POST"])
@login_required
def outgoing_script(user):
    return _script_page(user, "person")


@admin_bp.get("/calls/outgoing-script/<int:version_id>")
@login_required
def outgoing_script_version(user, version_id):
    return _script_version(user, version_id, "person")


@admin_bp.post("/calls/outgoing-script/<int:version_id>/restore")
@login_required
def outgoing_script_restore(user, version_id):
    return _script_restore(user, version_id, "person")


@admin_bp.route("/calls/question-script", methods=["GET", "POST"])
@login_required
def question_script(user):
    return _script_page(user, "question")


@admin_bp.get("/calls/question-script/<int:version_id>")
@login_required
def question_script_version(user, version_id):
    return _script_version(user, version_id, "question")


@admin_bp.post("/calls/question-script/<int:version_id>/restore")
@login_required
def question_script_restore(user, version_id):
    return _script_restore(user, version_id, "question")


@admin_bp.get("/calls")
@login_required
def calls(user):
    cfg, db = _ctx()
    from .call_questions import _subscribed
    rows = db.query("SELECT * FROM call_hangups ORDER BY id DESC LIMIT 200")
    questions = db.query("SELECT q.*, c.name AS contact_name FROM call_questions q LEFT JOIN contacts c "
                         "ON c.id=q.contact_id ORDER BY q.id DESC LIMIT 100")
    outgoing = db.query("SELECT o.*, c.name FROM outgoing_calls o LEFT JOIN contacts c ON c.id=o.contact_id "
                        "ORDER BY o.id DESC LIMIT 100")
    return render_template("admin/calls.html", user=user, rows=rows, questions=questions,
                           mode=cfg.call_question_mode, subscribed=_subscribed(db, cfg), outgoing=outgoing)


@admin_bp.post("/calls/outgoing/<int:oc_id>/hangup")
@login_required
def outgoing_hangup(user, oc_id):
    from . import outgoing_calls as OC
    cfg, db = _ctx()
    try:
        r = OC.cancel(db, cfg, oc_id, "admin:" + user["username"])
        flash("Hang-up requested from AgentLine." if r["status"] == "hangup_requested" else "Cancelled.")
    except OC.CallRefused as e:
        flash(f"Nothing to stop: {e}")
    auth.audit(db, user["username"], "outgoing_call.hangup", {"id": oc_id}, _ip())
    return redirect(url_for("admin.calls"))


@admin_bp.get("/audit")
@login_required
def audit_log(user):
    _, db = _ctx()
    rows = db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300")
    return render_template("admin/audit.html", user=user, rows=rows)


def _crm_link(user, by_text: bool):
    """A one-time link that sets up a phone for the CRM: shown as a QR code, or texted to the owner's own phone."""
    cfg, db = _ctx()
    if by_text:
        own, phone = gatekeeper._owner_phone(db)
        if not phone or not cfg.agentline_api_key:
            flash("There is no OWNER contact with a phone number to text. Use the QR code instead.")
            return redirect(url_for("admin.account"))
        link = passkeys.make_link(cfg, db, user["id"])
        with db.transaction() as c:
            gatekeeper.queue_sms(c, cfg=cfg, dedup_key=f"crmlink:{user['id']}:{time.time_ns()}", kind="admin_notice",
                                 to=phone, contact_id=own["id"],
                                 body=f"Set up the CRM on this phone (works once, for 1 hour): {link}")
        flash(f"Link texted to {contacts_mod.format_phone(phone)}. It works once, for 1 hour.")
    else:
        session["crm_link"] = passkeys.make_link(cfg, db, user["id"])      # shown once, by the account page
    auth.audit(db, user["username"], "crm.link_made", {"by_text": by_text}, _ip())
    return redirect(url_for("admin.account") + "#crm")


@admin_bp.route("/account", methods=["GET", "POST"])
@login_required
def account(user):
    cfg, db = _ctx()
    action = request.form.get("action") if request.method == "POST" else None
    if action == "email":
        if not auth.check_password(cfg, db, user["username"], request.form.get("current", ""), _ip()):
            flash("Current password is wrong.")
        else:
            try:
                auth.request_email_change(cfg, db, user["id"], request.form.get("new_email", "")[:300], ip=_ip())
            except auth.AuthError as e:
                flash(str(e))
            else:
                flash("Confirmation link sent to the new address. The change happens when you open it and press "
                      "Confirm (within 24 hours).")
                return redirect(url_for("admin.account"))
    elif action in ("crm_link", "crm_text") and cfg.crm_enabled:
        return _crm_link(user, by_text=action == "crm_text")
    elif action == "crm_remove":
        if passkeys.remove(db, request.form.get("id", 0, type=int), user, _ip()):
            flash("That phone can't open the CRM any more.")
        return redirect(url_for("admin.account"))
    elif action == "cancel_email":
        auth.cancel_email_change(db, user["id"], user["username"], _ip())
        flash("Email change cancelled. The link already sent no longer works.")
        return redirect(url_for("admin.account"))
    elif action == "rename":
        new_name = request.form.get("new_username", "")[:100].strip()
        if not auth.check_password(cfg, db, user["username"], request.form.get("current", ""), _ip()):
            flash("Current password is wrong.")
        else:
            try:
                auth.rename_user(db, user["username"], new_name, actor=user["username"], ip=_ip())
            except auth.AuthError as e:
                flash(str(e))
            else:
                log.info("admin login name changed (user id %s) from %s", user["id"], _ip())
                auth.notify_account_change(cfg, db, user["id"], "login name", _ip())
                session.clear()
                flash("Login name changed. Please sign in with the new name.")
                return redirect(url_for("admin.login"))
    elif action == "password":
        current = request.form.get("current", "")
        new, confirm = request.form.get("new", ""), request.form.get("confirm", "")
        if not auth.check_password(cfg, db, user["username"], current, _ip()):
            flash("Current password is wrong.")
        elif new != confirm:
            flash("New passwords don't match.")
        else:
            try:
                auth.set_password(db, user["username"], new, actor=user["username"], ip=_ip())
            except auth.AuthError as e:
                flash(str(e))
            else:
                auth.notify_account_change(cfg, db, user["id"], "password", _ip())
                session.clear()
                flash("Password changed. Please sign in again.")
                return redirect(url_for("admin.login"))
    acct = db.one("SELECT email, email_verified_at, email_pending, email_token_expires FROM admin_users WHERE id=?",
                  (user["id"],))
    from .settings import owner_row
    owner = owner_row(db)
    link, qr = session.pop("crm_link", None), None
    if link:
        import segno
        qr = segno.make(link, error="m").svg_data_uri(scale=5, border=2, light="white")
    return render_template("admin/account.html", user=user, acct=acct, smtp_ready=cfg.smtp_ready,
                           crm=cfg.crm_enabled, crm_phones=passkeys.phones(db, user["id"]), crm_link=link, crm_qr=qr,
                           is_owner=bool(owner and owner["id"] == user["id"]),
                           pending_live=bool(acct["email_pending"] and (acct["email_token_expires"] or 0) > time.time()))


@admin_bp.route("/confirm-email/<token>", methods=["GET", "POST"])
def confirm_email(token):
    """The link in the confirmation email. No sign-in needed: the token is random, single-use and expires,
    and only a signed-in user can ask for one. GET only shows a button, so mail scanners that open
    links don't confirm it."""
    cfg, db = _ctx()
    if request.method == "POST":
        try:
            done = auth.confirm_email_change(cfg, db, token, ip=_ip())
        except auth.AuthError as e:
            return render_template("admin/confirm_email.html", user=current_user(), error=str(e)), 400
        log.info("account email confirmed from %s", _ip())
        flash(f"Account email changed to {done['new']}.")
        return redirect(url_for("admin.account") if current_user() else url_for("admin.login"))
    row = auth.pending_email_change(db, token)
    return render_template("admin/confirm_email.html", user=current_user(), row=row,
                           error=None if row else "This link isn't valid any more: it was used, replaced by a "
                           "newer request, or is over 24 hours old. Ask for a new one on the Account page."), \
        (200 if row else 400)


# --- settings (design rule: every option is editable here) -------------------

@admin_bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings_page(user):
    from . import settings as S
    cfg, db = _ctx()
    errs: dict[str, str] = {}
    if request.method == "POST":
        changes = []
        pending = []
        for s in S.SETTINGS:
            if s.name in S.IN_CRM:
                continue
            if request.form.get(f"reset_{s.name}"):
                pending.append(("reset", s, None))
                continue
            if s.kind == "secret":
                raw = request.form.get(s.name, "")
                if raw:
                    pending.append(("put", s, raw))
                continue
            if s.kind == "bool":
                if f"present_{s.name}" not in request.form:
                    continue
                raw = "true" if request.form.get(s.name) else "false"
            elif s.kind == "recipient":  # "Use the account email" ticked = stored blank (v0.25.0)
                if f"present_{s.name}" not in request.form:
                    continue
                raw = "" if request.form.get(f"use_account_{s.name}") else request.form.get(s.name, "")
                if not raw.strip() and not request.form.get(f"use_account_{s.name}"):
                    errs[s.name] = "enter an address, or tick \"Use the account email\""
                    continue
            else:
                if s.name not in request.form:
                    continue
                raw = request.form.get(s.name, "")
            try:
                value = S.parse(s, raw)
            except S.SettingError as e:
                errs[s.name] = str(e)
                continue
            if value != getattr(cfg, s.name):
                pending.append(("put", s, value))
        # Cross-field check: email routing needs a working email setup after this save.
        if not errs:
            future = {s.name: getattr(cfg, s.name) for s in S.SETTINGS}
            base = S.defaults(cfg)
            for op, s, value in pending:
                future[s.name] = base[s.name] if op == "reset" else value
            if future["call_routing"] in ("email", "both") and not (
                    future["smtp_host"] and future["smtp_from"] and (future["call_email_to"] or cfg.account_email)):
                errs["call_routing"] = ("set the SMTP server and From address first, and an account email "
                                        "(Account page) or an 'Email calls to' address")
            if future["introduction_short_days"] >= future["introduction_full_days"]:
                errs["introduction_short_days"] = "must be fewer days than full introductions"
        if not errs:
            for op, s, value in pending:
                if op == "reset":
                    if S.reset(cfg, db, s.name, user["username"]):
                        changes.append(s.name)
                        auth.audit(db, user["username"], "setting.reset", {"name": s.name}, _ip())
                else:
                    S.put(cfg, db, s.name, value, user["username"])
                    changes.append(s.name)
                    shown = ("(secret)" if s.kind == "secret" else
                             f"(private: {len(value)} entries)" if s.private else S.to_text(s, value))
                    auth.audit(db, user["username"], "setting.change", {"name": s.name, "value": shown}, _ip())
            flash(f"Saved {len(changes)} change(s)." if changes else "Nothing changed.")
            from . import call_scripts as CS
            if any(n in changes for n in CS.NAME_SETTINGS):  # the voice's script carries the names
                msg = CS.refill_names(db, cfg, user["username"])
                if msg:
                    flash(msg)
            return redirect(url_for("admin.settings_page"))
        flash("Not saved: please fix the highlighted settings.")
    rows = S.overrides(db)
    base = S.defaults(cfg)
    stored_errors = S.errors(cfg)

    def view(s):
        cur = getattr(cfg, s.name)
        return {"s": s, "value": "" if s.kind == "secret" else S.to_text(s, cur),
                "is_set": bool(cur) if s.kind == "secret" else None,
                "default": "(hidden)" if s.kind == "secret" else (S.to_text(s, base[s.name]) or "(empty)"),
                "override": rows.get(s.name),
                "error": errs.get(s.name) or stored_errors.get(s.name),
                "posted": request.form.get(s.name) if request.method == "POST" and s.kind != "secret" else None,
                "use_account": (bool(request.form.get(f"use_account_{s.name}")) if request.method == "POST"
                                else not cur) if s.kind == "recipient" else None}

    groups = []
    for group, sections in S.LAYOUT:
        secs = []
        for title, names in sections:
            views = [view(S.BY_NAME[n]) for n in names]
            secs.append({"title": title, "id": S.slug(title),
                         "basic": [v for v in views if not v["s"].advanced],
                         "more": [v for v in views if v["s"].advanced],
                         "error": any(v["error"] for v in views),
                         "changed": sum(1 for v in views if v["override"])})
        groups.append({"title": group, "id": S.slug(group), "sections": secs,
                       "error": any(x["error"] for x in secs)})
    return render_template("admin/settings.html", user=user, groups=groups, account_email=cfg.account_email,
                           smtp_ok=cfg.smtp_configured, has_errors=bool(errs)), (400 if errs else 200)


@admin_bp.post("/settings/test-email")
@login_required
def test_email(user):
    from .mailer import queue
    cfg, db = _ctx()
    if not cfg.smtp_configured:
        flash("Set the SMTP server and From address first, and an account email (Account page).")
        return redirect(url_for("admin.settings_page"))
    queue(db, dedup_key=f"test:{time.time_ns()}", kind="test", to_addr=cfg.call_to,
          subject=f"{cfg.app_name}: test email",
          body=f"This is a test from the {cfg.app_name} admin panel. Email for calls is working.\n")
    auth.audit(db, user["username"], "email.test", {}, _ip())
    flash("Test email queued. Check the Email page for the result in a few seconds.")
    return redirect(url_for("admin.emails"))


@admin_bp.get("/emails")
@login_required
def emails(user):
    cfg, db = _ctx()
    rows = db.query("SELECT id, kind, to_addr, subject, status, attempts, last_error, created_at, sent_at "
                    "FROM email_outbox ORDER BY id DESC LIMIT 200")
    return render_template("admin/emails.html", user=user, rows=rows, smtp_ok=cfg.smtp_configured)


@admin_bp.post("/emails/<int:eid>/retry")
@login_required
def retry_email(user, eid):
    _, db = _ctx()
    n = db.execute("UPDATE email_outbox SET status='pending', attempts=0, next_attempt_at=? "
                   "WHERE id=? AND status='dead'", (int(time.time()), eid)).rowcount
    auth.audit(db, user["username"], "email.retry", {"email_id": eid, "requeued": n}, _ip())
    flash("Requeued." if n else "Nothing to requeue.")
    return redirect(url_for("admin.emails"))


# --- connected apps (OAuth clients and their tokens) -----------------------------

@admin_bp.get("/apps")
@login_required
def apps(user):
    cfg, db = _ctx()
    now = int(time.time())
    rows = db.query("SELECT c.client_id, c.client_name, c.redirect_uris, c.token_auth_method, c.created_at, "
                    "c.last_used_at, c.revoked_at, "
                    "(SELECT COUNT(*) FROM oauth_tokens t WHERE t.client_id=c.client_id AND t.kind='refresh' "
                    " AND t.revoked_at IS NULL AND t.used_at IS NULL AND t.expires_at>?) AS active "
                    "FROM oauth_clients c ORDER BY c.revoked_at IS NOT NULL, c.created_at DESC LIMIT 200", (now,))
    from urllib.parse import urlsplit
    view = []
    for r in rows:
        d = dict(r)
        d["hosts"] = ", ".join(sorted({urlsplit(u).netloc for u in json.loads(r["redirect_uris"])}))
        view.append(d)
    from .oauth import resource_id
    return render_template("admin/apps.html", user=user, rows=view,
                           mcp_url=resource_id(cfg))


@admin_bp.post("/apps/<client_id>/revoke")
@login_required
def revoke_app(user, client_id):
    _, db = _ctx()
    now = int(time.time())
    with db.transaction() as c:
        n = c.execute("UPDATE oauth_clients SET revoked_at=? WHERE client_id=? AND revoked_at IS NULL",
                      (now, client_id[:64])).rowcount
        c.execute("UPDATE oauth_tokens SET revoked_at=? WHERE client_id=? AND revoked_at IS NULL", (now, client_id[:64]))
    auth.audit(db, user["username"], "oauth.client_revoked", {"client_id": client_id[:64]}, _ip())
    flash("Disconnected. That app has to be added again in ChatGPT to reconnect." if n else "Already removed.")
    return redirect(url_for("admin.apps"))


# --- contacts (G3) -----------------------------------------------------------------

_CONTACT_TEXT = ("name", "nickname", "organisation", "relationship", "user_notes", "agent_notes", "instructions",
                 "voice_notes")


def _point_rows(form, kind):
    """The four phone or email boxes (v0.26.0), each with its label drop-down."""
    return [{"value": (form.get(f"{kind}{i}_value") or "").strip(), "label": form.get(f"{kind}{i}_label") or ""}
            for i in range(contacts_mod.MAX_POINTS)]


def _posted_addresses(form):
    out = []
    for i in range(contacts_mod.MAX_ADDRESSES):
        a = {k: form.get(f"addr{i}_{k}", "") for k in contacts_mod.ADDRESS_KEYS}
        if any(v.strip() for k, v in a.items() if k != "label"):
            out.append(a)
    return out


def _posted_dates(form):
    return [{"label": form.get(f"date{i}_label", ""), "date": form.get(f"date{i}_date", "").strip(),
             "note": form.get(f"date{i}_note", "")}
            for i in range(contacts_mod.MAX_DATES) if form.get(f"date{i}_date", "").strip()]


def _contact_form_data(form) -> dict:
    """Turn the panel form into contacts.clean_fields input. Raises ContactError for a date it can't read.
    Tags aren't on the form any more (John, 2026-12-17), so a save leaves them as they are."""
    dates = [{**d, "date": contacts_mod.parse_us_date(d["date"])} for d in _posted_dates(form)]
    data = {f: form.get(f, "") for f in _CONTACT_TEXT}
    data.update(preferred_channel=form.get("preferred_channel", "any"), trust_level=form.get("trust_level", "normal"),
                status=form.get("status", "active"),
                phones=[{"value": r["value"], "label": r["label"] or None} for r in _point_rows(form, "phone") if r["value"]],
                emails=[{"value": r["value"], "label": r["label"] or None} for r in _point_rows(form, "email") if r["value"]],
                addresses=_posted_addresses(form), dates=dates, may_text="may_text" in form,
                may_call="may_call" in form, may_share_private="may_share_private" in form)
    # Only a level John actually changed counts as set by hand: the form re-sends the level it showed,
    # which the gateway may have moved on since the page was opened.
    intro = form.get("introduction_needed")
    if intro and intro != form.get("introduction_was"):
        data["introduction_needed"] = intro
    return data


def _pad(rows, n):
    return (rows + [{"value": "", "label": ""}] * n)[:n]


def _contact_form_view(c: dict | None) -> dict:
    """Values for the form fields from a stored contact (or blanks)."""
    c = c or {}
    phones = [{"value": contacts_mod.format_phone(p["value"]), "label": p.get("label") or ""} for p in c.get("phones") or []]
    emails = [{"value": p["value"], "label": p.get("label") or ""} for p in c.get("emails") or []]
    return {**c, "phone_rows": _pad(phones, contacts_mod.MAX_POINTS), "email_rows": _pad(emails, contacts_mod.MAX_POINTS),
            "date_rows": [{**d, "date": contacts_mod.format_us_date(d.get("date"))} for d in c.get("dates") or []]}


def _posted_view(form, contact_id) -> dict:
    """The form as John filled it in, to show again with an error."""
    return {**{f: form.get(f, "") for f in _CONTACT_TEXT}, "id": contact_id,
            "preferred_channel": form.get("preferred_channel"), "trust_level": form.get("trust_level"),
            "status": form.get("status"), "may_text": "may_text" in form, "may_call": "may_call" in form,
            "may_share_private": "may_share_private" in form,
            "phone_rows": _point_rows(form, "phone"), "email_rows": _point_rows(form, "email"),
            "addresses": _posted_addresses(form), "date_rows": _posted_dates(form),
            "introduction_needed": form.get("introduction_needed"), "introduction_was": form.get("introduction_was")}


@admin_bp.get("/contacts")
@login_required
def contacts_list(user):
    cfg, db = _ctx()
    q = request.args.get("q", "")[:100]
    archived = request.args.get("archived") == "1"
    status = request.args.get("status", "")
    rows = contacts_mod.search(db, q, limit=500, include_archived=archived)
    if archived:
        rows = [r for r in rows if r["archived_at"]]
    if status in contacts_mod.STATUSES:
        rows = [r for r in rows if r["status"] == status]
    return render_template("admin/contacts.html", user=user, rows=rows, q=q, archived=archived, status=status,
                           statuses=list(contacts_mod.STATUSES), labels=contacts_mod.STATUS_LABELS,
                           fmt=contacts_mod.format_phone, owner=contacts_mod.owner(db))


def _sync_voice_notes(db, cfg, c: dict, before: dict | None):
    """Push the contact's notes for the phone voice to AgentLine when something that affects them changed."""
    from .call_scripts import sync_contact_notes
    old_numbers = [p["value"] for p in (before or {}).get("phones", [])]
    relevant = ("voice_notes", "phones", "status", "archived_at")
    if before is None and not c.get("voice_notes"):
        return None
    if before is not None and all(before.get(k) == c.get(k) for k in relevant) and not c.get("voice_notes_error"):
        return None
    return sync_contact_notes(db, cfg, c, old_numbers)


def _save_contact(user, contact_id=None):
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    before = contacts_mod.get(db, contact_id, include_archived=True) if contact_id else None
    try:
        data = _contact_form_data(request.form)
        if contact_id:
            status = data.pop("status")
            c = contacts_mod.update(db, contact_id, data, actor, country_code=cfg.default_country_code)
            if status != c["status"]:
                c = gatekeeper.set_status(db, cfg, contact_id, status, actor)  # resolves an open approval
        else:
            c = contacts_mod.create(db, data, actor, country_code=cfg.default_country_code,
                                    introduction_default=cfg.introduction_default,
                                    may_call_default=cfg.new_contact_may_call)
    except contacts_mod.ContactError as e:
        form = _posted_view(request.form, contact_id)
        existing = contacts_mod.get(db, contact_id, include_archived=True) if contact_id else None
        return render_template("admin/contact.html", user=user, c=form, existing=existing, error=str(e),
                               history=contacts_mod.history(db, contact_id) if contact_id else [],
                               fmt=contacts_mod.format_phone, mod=contacts_mod,
                               **(_approval_view(db, contact_id) if contact_id else {})), 400
    auth.audit(db, user["username"], "contact.update" if contact_id else "contact.create", {"contact_id": c["id"]},
               _ip())
    err = _sync_voice_notes(db, cfg, c, before)
    flash("Saved." if not err else f"Saved, but the notes for the phone voice didn't reach AgentLine ({err}). "
                                    "Save again to retry.")
    return redirect(url_for("admin.contact_page", contact_id=c["id"]))


@admin_bp.route("/contacts/new", methods=["GET", "POST"])
@login_required
def contact_new(user):
    if request.method == "POST":
        return _save_contact(user)
    blank = {"preferred_channel": "any", "trust_level": "normal", "may_text": True,
             "may_call": _ctx()[0].new_contact_may_call,
             "status": "active", "introduction_needed": _ctx()[0].introduction_default}
    return render_template("admin/contact.html", user=user, c=_contact_form_view(blank), existing=None, history=[],
                           fmt=contacts_mod.format_phone, mod=contacts_mod)


@admin_bp.route("/contacts/<contact_id>", methods=["GET", "POST"])
@login_required
def contact_page(user, contact_id):
    _, db = _ctx()
    existing = contacts_mod.get(db, contact_id, include_archived=True)
    if not existing:
        abort(404)
    if request.method == "POST":
        return _save_contact(user, existing["id"])
    return render_template("admin/contact.html", user=user, c=_contact_form_view(existing), existing=existing,
                           history=contacts_mod.history(db, existing["id"]), fmt=contacts_mod.format_phone,
                           mod=contacts_mod, **_approval_view(db, existing["id"]))


@admin_bp.post("/contacts/<contact_id>/<action>")
@login_required
def contact_action(user, contact_id, action):
    _, db = _ctx()
    actor = "admin:" + user["username"]
    try:
        before = contacts_mod.get(db, contact_id, include_archived=True)
        if action == "archive":
            contacts_mod.set_archived(db, contact_id, True, actor)
            _sync_voice_notes(db, _ctx()[0], contacts_mod.get(db, contact_id, include_archived=True), before)
            flash(f"Archived: {_ctx()[0].assistant_name} no longer sees this contact.")
        elif action == "restore":
            contacts_mod.set_archived(db, contact_id, False, actor)
            _sync_voice_notes(db, _ctx()[0], contacts_mod.get(db, contact_id, include_archived=True), before)
            flash("Restored.")
        elif action == "owner":
            contacts_mod.set_owner(db, contact_id, actor)
            flash("This is now the OWNER contact.")
        elif action == "unowner":
            contacts_mod.set_owner(db, None, actor)
            flash("No contact is marked as owner now.")
        else:
            abort(404)
    except contacts_mod.ContactError as e:
        flash(str(e))
    auth.audit(db, user["username"], f"contact.{action}", {"contact_id": contact_id[:32]}, _ip())
    return redirect(url_for("admin.contact_page", contact_id=contact_id))



# --- approvals and texts (G4) ----------------------------------------------------------

def _approval_view(db, contact_id) -> dict:
    req = gatekeeper.open_request(db, contact_id)
    held = db.query("SELECT id, direction, payload_json, created_at, reason FROM held_messages WHERE contact_id=? "
                    "AND released_at IS NULL AND discarded_at IS NULL ORDER BY id", (contact_id,))
    view, flagged = [], []
    for h in held:
        p = json.loads(h["payload_json"])
        d = p.get("data") or {}
        if h["reason"] == "flagged":
            flagged.append({"id": h["id"], "created_at": h["created_at"], "kind": "call" if p.get("name") != "sms.received"
                            else "text", "body": incoming.text_of(p.get("name"), d),
                            "flags": [f["meaning"] for f in d.get("flags") or [] if f.get("severity") == "high"]})
            continue
        view.append({"id": h["id"], "direction": h["direction"], "created_at": h["created_at"],
                     "body": d.get("body") if h["direction"] == "in" else p.get("body")})
    reqs = []
    for a in db.query("SELECT at, detail FROM audit_log WHERE action='private_detail.request' AND detail LIKE ? "
                      "ORDER BY id DESC LIMIT 20", (f'%"contact_id": "{contact_id[:32]}"%',)):
        try:
            d = json.loads(a["detail"])
        except ValueError:
            continue
        reqs.append({"at": a["at"], "label": d.get("label"), "granted": d.get("granted"), "refused": d.get("refused")})
    from .send_rules import paused
    c = contacts_mod.get(db, contact_id, include_archived=True) or {}
    pauses = [dict(p, phone=p["number"]) for p in (paused(db, ph["value"]) for ph in c.get("phones", [])) if p]
    return {"approval": dict(req) if req else None, "held": view, "flagged": flagged, "detail_requests": reqs,
            "pauses": pauses}


@admin_bp.post("/contacts/<contact_id>/held/<int:held_id>/<action>")
@login_required
def flagged_action(user, contact_id, held_id, action):
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    if action == "release":
        ok = incoming.release(db, cfg, held_id, actor)
        flash(f"Released to {cfg.assistant_name}, with its warning." if ok else "Already handled.")
    elif action == "discard":
        ok = incoming.discard(db, held_id, actor)
        flash(f"Discarded: {cfg.assistant_name} won't see it." if ok else "Already handled.")
    else:
        abort(404)
    auth.audit(db, user["username"], f"flagged.{action}", {"held_id": held_id}, _ip())
    return redirect(url_for("admin.contact_page", contact_id=contact_id))


@admin_bp.post("/contacts/<contact_id>/status")
@login_required
def contact_status(user, contact_id):
    cfg, db = _ctx()
    status = request.form.get("status", "")
    try:
        gatekeeper.set_status(db, cfg, contact_id[:32], status, "admin:" + user["username"])
        flash(f"Status set to {contacts_mod.STATUS_LABELS.get(status, status)}.")
    except contacts_mod.ContactError as e:
        flash(str(e))
    auth.audit(db, user["username"], "contact.status", {"contact_id": contact_id[:32], "status": status[:10]}, _ip())
    return redirect(request.form.get("back") if request.form.get("back") == url_for("admin.approvals")
                    else url_for("admin.contact_page", contact_id=contact_id))


@admin_bp.post("/approvals/texts/<int:held_id>/<action>")
@login_required
def held_text_action(user, held_id, action):
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    if action == "send":
        ok = outgoing.approve_text(db, cfg, held_id, actor)
        flash("Approved: the text is on its way." if ok else "Already handled.")
    elif action == "cancel":
        ok = outgoing.cancel_text(db, held_id, actor)
        flash("Cancelled: the text won't be sent." if ok else "Already handled.")
    else:
        abort(404)
    auth.audit(db, user["username"], f"heldtext.{action}", {"held_id": held_id}, _ip())
    return redirect(url_for("admin.approvals"))


@admin_bp.post("/approvals/calls/<int:oc_id>/<action>")
@login_required
def held_call_action(user, oc_id, action):
    from . import outgoing_calls as OC
    cfg, db = _ctx()
    actor = "admin:" + user["username"]
    if action in ("approve", "always"):
        row = OC.approve(db, cfg, oc_id, actor, always=action == "always")
        if not row:
            flash("Already handled.")
        elif row["status"] in ("in_call", "dialling"):
            flash(f"Approved: {cfg.voice_name} is calling now.")
        else:
            flash(f"Approved, but the call couldn't be placed (status: {row['status']}). {cfg.assistant_name} has been told.")
        who = contacts_mod.get(db, row["contact_id"]) if action == "always" and row and row["contact_id"] else None
        if who and who["status"] == "active" and who["may_call"]:
            flash(f"{cfg.assistant_name} may now call {'and text ' if who['may_text'] else ''}{who['name']} "
                  "without asking, inside your hours and limits.")
    elif action == "decline":
        ok = OC.decline(db, cfg, oc_id, actor)
        flash(f"Declined: {cfg.assistant_name} has been told." if ok else "Already handled.")
    else:
        abort(404)
    auth.audit(db, user["username"], f"heldcall.{action}", {"id": oc_id}, _ip())
    return redirect(url_for("admin.approvals"))


def waiting(cfg, db) -> dict:
    """Everything waiting for the owner's decision; the Approvals page and the CRM's Today both show it."""
    rows = []
    for r in db.query("SELECT * FROM approval_requests WHERE resolved_at IS NULL ORDER BY created_at"):
        c = contacts_mod.get(db, r["contact_id"], include_archived=True)
        if not c:
            continue
        held = db.one("SELECT COUNT(*) n FROM held_messages WHERE contact_id=? AND released_at IS NULL AND "
                      "discarded_at IS NULL AND reason IS NULL", (c["id"],))["n"]
        rows.append({**dict(r), "contact": c, "held": held})
    flagged = db.query("SELECT h.contact_id, COUNT(*) n, MIN(h.created_at) since, MAX(c.name) name FROM held_messages h "
                       "LEFT JOIN contacts c ON c.id=h.contact_id WHERE h.reason='flagged' AND h.released_at IS NULL "
                       "AND h.discarded_at IS NULL GROUP BY h.contact_id ORDER BY since")
    texts_waiting = []
    for h in db.query("SELECT h.*, c.name FROM held_messages h LEFT JOIN contacts c ON c.id=h.contact_id "
                      "WHERE h.reason='outgoing' AND h.released_at IS NULL AND h.discarded_at IS NULL ORDER BY h.id"):
        p = json.loads(h["payload_json"])
        texts_waiting.append({"id": h["id"], "name": h["name"], "contact_id": h["contact_id"], "to": p.get("to"),
                              "body": p.get("body"), "why": h["why"], "code": h["code"], "created_at": h["created_at"]})
    from . import outgoing_calls as OC
    calls_waiting = []
    for r in db.query("SELECT o.*, c.name FROM outgoing_calls o LEFT JOIN contacts c ON c.id=o.contact_id "
                      "WHERE o.status='held' ORDER BY o.id"):
        r = dict(r)
        r["why"] = "; ".join(OC.reasons_text(cfg, r, db))
        r["funds"] = any(x in OC.FUNDS for x in (r["hold_reasons"] or "").split(","))
        r["always"] = OC.always_helps(r, contacts_mod.get(db, r["contact_id"]) if r["contact_id"] else None)
        calls_waiting.append(r)
    return {"rows": rows, "flagged": flagged, "texts_waiting": texts_waiting, "calls_waiting": calls_waiting}


@admin_bp.get("/approvals")
@login_required
def approvals(user):
    cfg, db = _ctx()
    recent = db.query("SELECT a.*, c.name FROM approval_requests a LEFT JOIN contacts c ON c.id=a.contact_id "
                      "WHERE a.resolved_at IS NOT NULL ORDER BY a.resolved_at DESC LIMIT 30")
    return render_template("admin/approvals.html", user=user, recent=recent, **waiting(cfg, db),
                           agentline_url=cfg.agentline_dashboard_url,
                           fmt=contacts_mod.format_phone, reasons={k: cfg.name(v) for k, v in gatekeeper.REASON_TEXT.items()})


@admin_bp.get("/texts")
@login_required
def texts(user):
    _, db = _ctx()
    status = request.args.get("status", "")
    if status == "scheduled":
        rows = db.query("SELECT * FROM sms_outbox WHERE status='pending' AND attempts=0 AND next_attempt_at>? "
                        "ORDER BY next_attempt_at, id LIMIT 200", (int(time.time()),))
    else:
        sql = "SELECT * FROM sms_outbox" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT 200"
        rows = db.query(sql, (status,) if status else ())
    return render_template("admin/texts.html", user=user, rows=rows, status=status, fmt=contacts_mod.format_phone,
                           now=int(time.time()))


@admin_bp.post("/texts/<int:row_id>/cancel")
@login_required
def text_cancel(user, row_id):
    _, db = _ctx()
    row = db.one("SELECT * FROM sms_outbox WHERE id=? AND status='pending' AND attempts=0", (row_id,))
    if row:
        db.execute("UPDATE sms_outbox SET status='failed', last_error=? WHERE status='pending' AND (id=? OR "
                   "(group_key IS NOT NULL AND group_key=?))", (f"cancelled by {user['username']}", row_id,
                                                                row["group_key"]))
        auth.audit(db, user["username"], "text.cancel", {"id": row_id}, _ip())
    flash("Cancelled." if row else "Already sent or handled.")
    return redirect(url_for("admin.texts", status="scheduled"))


@admin_bp.post("/contacts/<contact_id>/lift-pause")
@login_required
def contact_lift_pause(user, contact_id):
    _, db = _ctx()
    from .send_rules import lift
    c = contacts_mod.get(db, contact_id, include_archived=True)
    n = sum(lift(db, p["value"], "admin:" + user["username"]) for p in (c or {}).get("phones", []))
    auth.audit(db, user["username"], "contact.lift_pause", {"contact_id": contact_id, "lifted": n}, _ip())
    flash("Pause lifted." if n else "Nothing was paused.")
    return redirect(url_for("admin.contact_page", contact_id=contact_id))
