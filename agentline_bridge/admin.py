"""Admin panel (/admin): password + TOTP login, read-mostly operations views."""

from __future__ import annotations

import json
import logging
import time
from functools import wraps

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for)

from . import auth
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

@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    cfg, db = _ctx()
    if request.method == "POST":
        if auth.throttled(cfg, db, _ip()):
            log.warning("admin login blocked from %s (too many failures)", _ip())
            return render_template("admin/login.html", error="Too many failed attempts. Try again later."), 429
        user = auth.check_password(cfg, db, request.form.get("username", "")[:64], request.form.get("password", ""),
                                   _ip())
        if not user:
            return render_template("admin/login.html", error="Wrong username or password."), 401
        session.clear()
        session["pending_uid"], session["pending_at"] = user["id"], time.time()
        return redirect(url_for("admin.totp"))
    return render_template("admin/login.html")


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
        session.clear()
        session.permanent = True
        now = time.time()
        session.update(uid=user["id"], ver=user["session_version"], login_at=now, seen=now)
        auth.audit(db, user["username"], "admin.login", {}, _ip())
        log.info("admin login ok user=%s from %s", user["username"], _ip())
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
    return render_template("admin/dashboard.html", user=user, subs=subs, counts=counts, receipts=receipts,
                           dead=dead, worker_ok=worker_alive(db), cfg=cfg)


@admin_bp.get("/subscriptions")
@login_required
def subscriptions(user):
    _, db = _ctx()
    rows = db.query("SELECT * FROM subscriptions ORDER BY created_at DESC LIMIT 200")
    return render_template("admin/subscriptions.html", user=user, rows=rows)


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


@admin_bp.get("/calls")
@login_required
def calls(user):
    _, db = _ctx()
    rows = db.query("SELECT * FROM call_hangups ORDER BY id DESC LIMIT 200")
    return render_template("admin/calls.html", user=user, rows=rows)


@admin_bp.get("/audit")
@login_required
def audit_log(user):
    _, db = _ctx()
    rows = db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300")
    return render_template("admin/audit.html", user=user, rows=rows)


@admin_bp.route("/account", methods=["GET", "POST"])
@login_required
def account(user):
    cfg, db = _ctx()
    if request.method == "POST":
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
                session.clear()
                flash("Password changed. Please sign in again.")
                return redirect(url_for("admin.login"))
    return render_template("admin/account.html", user=user)
