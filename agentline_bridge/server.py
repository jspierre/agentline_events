"""HTTP front end (behind Apache): /mcp/<token>, /health, /ready."""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import signal
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .agentline import handle_webhook
from .config import Config
from .db import Database
from .delivery import DeliveryWorker
from .mcp import McpHandler
from .netguard import SafeTransport
from .subscriptions import SubscriptionManager

log = logging.getLogger("bridge")


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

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


class App:
    def __init__(self, cfg: Config, transport: SafeTransport | None = None):
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.transport = transport or SafeTransport(timeout=cfg.callback_timeout_s,
                                                    allowlist=cfg.callback_host_allowlist,
                                                    dev_allow_local=cfg.dev_allow_local_callbacks)
        self.subs = SubscriptionManager(cfg, self.db, self.transport)
        self.mcp = McpHandler(cfg, self.db, self.subs)
        self.worker = DeliveryWorker(cfg, self.db, self.transport)
        self.limiter = RateLimiter(cfg.rate_limit_per_minute)
        self.mcp_path = "/mcp/" + cfg.mcp_path_token


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "agentline-events-bridge"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # access logs: path without the token
            pass

        def _client_ip(self) -> str:
            ip = self.client_address[0]
            if ip in ("127.0.0.1", "::1"):
                xff = self.headers.get("X-Forwarded-For")
                if xff:
                    return xff.split(",")[-1].strip()
            return ip

        def _send(self, status: int, obj=None, headers: dict | None = None, raw: bytes | None = None,
                  ctype: str = "application/json"):
            body = raw if raw is not None else (b"" if obj is None else json.dumps(obj).encode())
            self.send_response(status)
            if body:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _route(self) -> str:
            p = self.path.split("?", 1)[0]
            if p.startswith("/mcp/") and app.cfg.mcp_path_token:
                if hmac.compare_digest(p.rstrip("/").encode(), app.mcp_path.encode()):
                    return "mcp"
                return "mcp-bad-token"
            return p

        def do_GET(self):
            r = self._route()
            if r == "/health":
                return self._send(200, {"status": "ok", "version": __version__})
            if r == "/ready":
                try:
                    app.db.one("SELECT 1")
                    db_ok = True
                except Exception:
                    db_ok = False
                ok = db_ok and app.worker.alive()
                return self._send(200 if ok else 503, {"ready": ok, "db": db_ok, "worker": app.worker.alive()})
            if r == "mcp":
                return self._send(405, {"error": "use POST"}, {"Allow": "POST"})
            if r in ("/", "/index.html"):
                return self._send(200, raw=b"AgentLine Events Bridge: a private service that relays telephone "
                                  b"events to an assistant. There is nothing to see here.\n", ctype="text/plain")
            return self._send(404, {"error": "not found"})

        def do_DELETE(self):
            r = self._route()
            return self._send(405 if r == "mcp" else 404, None, {"Allow": "POST"} if r == "mcp" else None)

        def do_POST(self):
            ip = self._client_ip()
            if not app.limiter.allow(ip):
                return self._send(429, {"error": "rate limited"}, {"Retry-After": "60"})
            r = self._route()
            if r == "mcp-bad-token":
                log.warning("mcp request with bad path token from %s", ip)
                return self._send(404, {"error": "not found"})
            if r not in ("mcp", "/webhooks/agentline"):
                return self._send(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self._send(411, {"error": "length required"})
            if length > app.cfg.max_request_bytes:
                return self._send(413, {"error": "too large"})
            raw = self.rfile.read(length)
            if r == "/webhooks/agentline":
                if not app.cfg.agentline_webhook_enabled:
                    return self._send(404, {"error": "not found"})
                try:
                    status, body = handle_webhook(app.db, app.cfg, dict(self.headers.items()), raw, ip)
                except Exception:
                    log.exception("agentline webhook processing failed")
                    return self._send(500, {"error": "internal"})  # AgentLine should retry
                if status == 200:
                    app.worker.wake.set()
                return self._send(status, body)
            try:
                msg = json.loads(raw)
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "Parse error"}})
            extra = {}
            if isinstance(msg, list):
                results = [x for x in (app.mcp.handle(m) for m in msg) if x is not None]
                return self._send(200 if results else 202, results or None)
            result = app.mcp.handle(msg)
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                extra["Mcp-Session-Id"] = secrets.token_urlsafe(24)
            if result is None:
                return self._send(202, None, extra)
            return self._send(200, result, extra)

    return Handler


def serve(cfg: Config) -> None:
    problems = cfg.validate_for_serving()
    if problems:
        for p in problems:
            log.error("config: %s", p)
        raise SystemExit(2)
    if cfg.dev_allow_local_callbacks:
        log.warning("DEVELOPMENT MODE: http/loopback callbacks allowed. Never use in production.")
    app = App(cfg)
    app.worker.start()
    httpd = ThreadingHTTPServer((cfg.bind_host, cfg.bind_port), make_handler(app))
    httpd.daemon_threads = True

    def shutdown(signum, frame):
        log.info("signal %s: shutting down", signum)
        app.worker.stop.set()
        app.worker.wake.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info("listening on %s:%s (version %s)", cfg.bind_host, cfg.bind_port, __version__)
    httpd.serve_forever()
    if app.worker.thread:
        app.worker.thread.join(timeout=15)
