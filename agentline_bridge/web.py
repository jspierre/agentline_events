"""Web process (gunicorn): MCP endpoint, AgentLine webhook, health, admin panel.

Event delivery runs in the separate worker process (worker.py); this process
only stores work in the database.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque

from flask import Flask, Response, abort, g, jsonify, render_template, request, send_from_directory
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from . import __version__
from .agentline import handle_webhook
from .config import Config
from .db import Database
from .mcp import McpHandler
from .netguard import SafeTransport
from .subscriptions import SubscriptionManager

log = logging.getLogger("bridge")
WORKER_STALE_S = 60


class RateLimiter:
    def __init__(self, per_minute, cfg: Config | None = None):
        self._per_minute = per_minute
        self.cfg = cfg  # when given, the limit follows the live admin setting
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    @property
    def per_minute(self) -> int:
        return self.cfg.rate_limit_per_minute if self.cfg else self._per_minute

    @per_minute.setter
    def per_minute(self, v):
        self._per_minute = v
        self.cfg = None

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            if len(self.hits) > 10000:
                self.hits.clear()
            return True


class PublicHost:
    """For requests that came through Apache, build absolute URLs (e.g. the /admin -> /admin/
    redirect) from the configured public address instead of the proxy's 127.0.0.1:port Host.
    Uses BRIDGE_PUBLIC_BASE_URL, not the forwarded headers, so a client can't choose the host."""

    def __init__(self, app, cfg: Config):
        self.app, self.cfg = app, cfg

    def __call__(self, environ, start_response):
        if environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_X_FORWARDED_FOR"):
            from urllib.parse import urlsplit
            u = urlsplit(self.cfg.public_base_url)
            if u.scheme and u.netloc:
                environ["HTTP_HOST"] = u.netloc
                environ["SERVER_NAME"] = u.hostname or u.netloc
                environ["SERVER_PORT"] = str(u.port or (443 if u.scheme == "https" else 80))
                environ["wsgi.url_scheme"] = u.scheme
        return self.app(environ, start_response)


def worker_alive(db: Database) -> bool:
    row = db.one("SELECT beat_at FROM worker_heartbeat WHERE name=?", ("delivery",))
    return bool(row and time.time() - row["beat_at"] < WORKER_STALE_S)


def create_app(cfg: Config, db: Database | None = None, transport: SafeTransport | None = None) -> Flask:
    app = Flask(__name__)
    app.wsgi_app = PublicHost(ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0), cfg)  # Apache is the only client
    secure = cfg.cookie_secure
    app.config.update(
        SECRET_KEY=cfg.secret_key or secrets.token_urlsafe(32),
        SESSION_COOKIE_NAME="__Host-dgw" if secure else "dgw",
        SESSION_COOKIE_SECURE=secure,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=cfg.admin_session_max_s,
        MAX_CONTENT_LENGTH=cfg.max_request_bytes,
        WTF_CSRF_TIME_LIMIT=None,  # bound to the session instead
        TEMPLATES_AUTO_RELOAD=False,
    )
    db = db or Database(cfg.db_url)
    transport = transport or SafeTransport(timeout=cfg.callback_timeout_s, allowlist=cfg.callback_host_allowlist,
                                           dev_allow_local=cfg.dev_allow_local_callbacks)
    subs = SubscriptionManager(cfg, db, transport)
    mcp = McpHandler(cfg, db, subs)
    limiter = RateLimiter(cfg.rate_limit_per_minute, cfg)
    app.extensions["bridge"] = {"cfg": cfg, "db": db, "transport": transport, "limiter": limiter}

    @app.context_processor
    def _names():  # the assistant's name is a setting (John, 2026-12-12)
        return {"assistant": cfg.assistant_name, "voice": cfg.voice_name, "app_name": cfg.app_name,
                "open_booking": cfg.scheduling_open, "crm_on": cfg.crm_enabled}
    app.jinja_env.filters["named"] = lambda text: cfg.name(text or "")
    csrf = CSRFProtect(app)
    from . import settings as settings_mod
    settings_mod.refresh(cfg, db, force=True)

    @app.before_request
    def apply_settings():
        if settings_mod.refresh(cfg, db):
            app.config["MAX_CONTENT_LENGTH"] = cfg.max_request_bytes
            app.config["PERMANENT_SESSION_LIFETIME"] = cfg.admin_session_max_s
            transport.timeout = cfg.callback_timeout_s
            transport.allowlist = cfg.callback_host_allowlist

    @app.before_request
    def after_the_move():
        from . import moved
        return moved.gate(cfg)

    def client_ip() -> str:
        return request.remote_addr or "?"

    @app.after_request
    def headers(resp: Response):
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"  # CSRF checks the Referer on HTTPS
        # form-action also governs where a form's response may redirect (Chrome enforces it), so the OAuth
        # consent page adds exactly one origin: the app's registered, allowlisted return address.
        extra = getattr(g, "form_action_origin", None)
        form_action = "'self'" + (f" {extra}" if extra else "")
        # Only the CRM runs scripts, and only its own file.
        app_src = ("script-src 'self'; connect-src 'self'; manifest-src 'self'; "
                   if request.path.startswith("/crm/") else "")
        resp.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'self'; img-src 'self' data:; "
                                                   f"{app_src}"
                                                   f"form-action {form_action}; frame-ancestors 'none'; base-uri 'none'")
        if secure:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        return resp

    @app.errorhandler(413)
    def too_large(_):
        if request.path.startswith("/crm/") and cfg.crm_enabled:
            return jsonify(error="That is too large. One file can be up to 25 MB."), 413
        return jsonify(error="too large"), 413

    @app.errorhandler(404)
    def not_found(_):
        if request.path.startswith("/crm/") and cfg.crm_enabled:
            return render_template("crm/notfound.html", version=__version__), 404
        return jsonify(error="not found"), 404

    # -- public ------------------------------------------------------------
    @app.get("/")
    def root():
        return Response("AgentLine Events Bridge: a private service that relays telephone events to an "
                        "assistant. There is nothing to see here.\n", mimetype="text/plain")

    app.add_url_rule("/index.html", view_func=root)

    # The site's icon (John, 2026-12-15): a phone call inside a chat bubble. Browsers ask for /favicon.ico at the
    # root; the files live with the app, so every install has them.
    icons_dir = os.path.join(os.path.dirname(__file__), "static")
    icons = {"favicon.ico": "image/x-icon", "favicon.svg": "image/svg+xml",
             "apple-touch-icon.png": "image/png", "icon-192.png": "image/png"}

    def icon(name):
        return send_from_directory(icons_dir, name, mimetype=icons[name], max_age=7 * 86400)

    for _name in icons:
        app.add_url_rule("/" + _name, endpoint="icon_" + _name.replace(".", "_").replace("-", "_"),
                         view_func=lambda _n=_name: icon(_n))

    @app.get("/health")
    def health():
        return jsonify(status="ok", version=__version__)

    @app.get("/ready")
    def ready():
        try:
            db.one("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False
        w = db_ok and worker_alive(db)
        ok = db_ok and w
        return jsonify(ready=ok, db=db_ok, worker=w), (200 if ok else 503)

    # -- MCP -------------------------------------------------------------------
    from . import oauth

    def handle_mcp():
        if request.method != "POST":
            return jsonify(error="use POST"), 405, {"Allow": "POST"}
        if not limiter.allow(client_ip()):
            return jsonify(error="rate limited"), 429, {"Retry-After": "60"}
        raw = request.get_data(cache=False)
        try:
            msg = json.loads(raw)
        except ValueError:
            return jsonify(jsonrpc="2.0", id=None, error={"code": -32700, "message": "Parse error"}), 400
        if isinstance(msg, list):
            results = [x for x in (mcp.handle(m) for m in msg) if x is not None]
            return (jsonify(results), 200) if results else ("", 202)
        result = mcp.handle(msg)
        extra = {}
        if isinstance(msg, dict) and msg.get("method") == "initialize":
            extra["Mcp-Session-Id"] = secrets.token_urlsafe(24)
        if result is None:
            return "", 202, extra
        return jsonify(result), 200, extra

    @app.route("/mcp", methods=["GET", "POST", "DELETE"])
    @csrf.exempt
    def mcp_oauth():
        """OAuth-protected MCP endpoint (G2): `Authorization: Bearer <access token>`."""
        if not oauth.check_bearer(cfg, db, request.headers.get("Authorization")):
            error = "invalid_token" if request.headers.get("Authorization") else None
            if request.method == "POST":
                log.info("mcp request without a valid token from %s", client_ip())
            resp = jsonify(error="unauthorized", error_description="sign in through ChatGPT's connector settings")
            return resp, 401, {"WWW-Authenticate": oauth.www_authenticate(cfg, error)}
        return handle_mcp()

    app.register_blueprint(oauth.oauth_bp)
    for view in (oauth.register, oauth.token, oauth.revoke):
        csrf.exempt(view)

    # -- AgentLine webhook ---------------------------------------------------
    @app.post("/webhooks/agentline")
    @csrf.exempt
    def agentline_webhook():
        if not cfg.agentline_webhook_enabled:
            abort(404)
        if not limiter.allow(client_ip()):
            return jsonify(error="rate limited"), 429, {"Retry-After": "60"}
        raw = request.get_data(cache=False)
        try:
            status, body = handle_webhook(db, cfg, dict(request.headers.items()), raw, client_ip())
        except Exception:
            log.exception("agentline webhook processing failed")
            return jsonify(error="internal"), 500  # AgentLine should retry
        return jsonify(body), status

    from .admin import admin_bp
    app.register_blueprint(admin_bp)
    from .crm import crm_bp
    app.register_blueprint(crm_bp)
    csrf.exempt(crm_bp)  # it checks its own form tokens and the request's origin (crm.py)
    return app


def wsgi_app():  # gunicorn entry point: agentline_bridge.web:wsgi_app()
    from .logutil import setup
    import os
    setup(os.environ.get("BRIDGE_LOG_LEVEL", "INFO"))
    cfg = Config.load()
    problems = cfg.validate_for_serving()
    if problems:
        for p in problems:
            log.error("config: %s", p)
        raise SystemExit(2)
    app = create_app(cfg)
    from .alerts import start_watchdog
    start_watchdog(cfg, app.extensions["bridge"]["db"])
    return app
