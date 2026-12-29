import base64
import json
import os
import secrets
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agentline_bridge import signing
from agentline_bridge.config import Config


def new_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def make_config(tmpdir: str, **kw) -> Config:
    from cryptography.fernet import Fernet
    cfg = Config(db_path=os.path.join(tmpdir, "bridge.db"), bind_host="127.0.0.1", bind_port=0,
                 agentline_agent_id="agt_test", agentline_number="+12105550000",
                 dev_allow_local_callbacks=True, backoff_base_s=0, backoff_max_s=0,
                 database_url=os.environ.get("BRIDGE_TEST_DATABASE_URL", ""),
                 secret_key="s" * 48, data_key=Fernet.generate_key().decode(), cookie_secure=False,
                 quiet_hours_enabled=False)  # tests mustn't depend on the time of day; test_rules turns it on
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class FakeChatGPTReceiver:
    """Plays ChatGPT's callback endpoint: answers verification challenges and
    records verified event deliveries. `responses` queues status codes."""

    def __init__(self, secret: str):
        self.secret = secret
        self.secrets = [secret]
        self.events = []
        self.raw = []
        self.verifications = 0
        self.responses = []  # status codes to return for event deliveries
        self.fail_verification = False
        rec = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                hdrs = {k: v for k, v in self.headers.items()}
                rec.raw.append((hdrs, body))
                ok = any(signing.verify(s, hdrs, body) for s in rec.secrets)
                msg = json.loads(body)
                if msg.get("type") == "verification":
                    rec.verifications += 1
                    resp = {"challenge": "wrong" if rec.fail_verification else msg["challenge"]}
                    return self._reply(200 if ok else 401, json.dumps(resp).encode())
                if not ok:
                    return self._reply(401, b"{}")
                code = rec.responses.pop(0) if rec.responses else 200
                if 200 <= code < 300:
                    rec.events.append((hdrs, msg))
                return self._reply(code, b"{}")

            def _reply(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/callbacks/mcp-events"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _AppView:
    """Attribute names the original tests use (app.db, app.worker, app.cfg, ...)."""


class BridgeUnderTest:
    def __init__(self, cfg, reset: bool = True):
        from werkzeug.serving import make_server
        from agentline_bridge.db import Database
        from agentline_bridge.delivery import DeliveryWorker
        from agentline_bridge.netguard import SafeTransport
        from agentline_bridge.web import create_app
        db = Database(cfg.db_url)
        if cfg.database_url and reset:  # shared MySQL test database: start clean
            reset_database(db)
        transport = SafeTransport(timeout=cfg.callback_timeout_s, allowlist=cfg.callback_host_allowlist,
                                  dev_allow_local=cfg.dev_allow_local_callbacks)
        self.flask = create_app(cfg, db=db, transport=transport)
        self.app = _AppView()
        self.app.cfg, self.app.db, self.app.transport = cfg, db, transport
        self.app.worker = DeliveryWorker(cfg, db, transport)
        self.app.limiter = self.flask.extensions["bridge"]["limiter"]
        self.app.mcp_path = "/mcp"
        self.bearer = oauth_bearer(cfg, db)
        self.httpd = make_server("127.0.0.1", 0, self.flask, threaded=True)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        self.mcp_url = self.base + self.app.mcp_path
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self._id = 0

    def rpc(self, method, params=None, url=None):
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        status, body, _ = post_json(url or self.mcp_url, msg, headers=self.auth())
        return status, body

    def auth(self) -> dict:
        return {"Authorization": "Bearer " + self.bearer}

    def post_mcp(self, obj, raw: bytes | None = None):
        return post_json(self.mcp_url, obj, raw=raw, headers=self.auth())

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


_RESET_ORDER = ["crm_files", "crm_job_changes", "crm_jobs", "crm_fields", "crm_calls", "crm_money_changes", "crm_money", "crm_notes", "crm_followups", "crm_activity", "crm_not_same", "crm_passkeys", "crm_links", "contact_grants", "question_call_scripts", "deliveries", "events", "subscriptions", "verifications", "webhook_receipts", "call_hangups",
                "login_attempts", "audit_log", "admin_users", "worker_heartbeat", "email_outbox", "settings",
                "oauth_codes", "oauth_tokens", "oauth_clients", "contact_changes", "contact_points", "contacts",
                "approval_requests", "held_messages", "sms_outbox", "alerts", "send_pauses", "call_scripts", "call_questions", "live_calls",
                "outgoing_call_tries", "outgoing_calls", "outgoing_call_scripts"]


def reset_database(db):
    with db.transaction() as c:
        for t in _RESET_ORDER:
            c.execute(f"DELETE FROM {t}")


def oauth_bearer(cfg, db) -> str:
    """An OAuth access token for /mcp, as ChatGPT would hold after signing in (the only way in since v0.15.3)."""
    import time
    from agentline_bridge import auth, oauth
    if not db.one("SELECT id FROM admin_users WHERE username='mcp-test'"):
        auth.create_user(cfg, db, "mcp-test", "correct horse battery staple 42")
    uid = db.one("SELECT id FROM admin_users WHERE username='mcp-test'")["id"]
    cid = "dgwc_test_" + secrets.token_hex(6)
    now = int(time.time())
    db.execute("INSERT INTO oauth_clients(client_id, client_name, redirect_uris, token_auth_method, created_at) "
               "VALUES (?,?,?,?,?)", (cid, "test client", '["https://chatgpt.com/connector/oauth/x"]', "none", now))
    tok = oauth.ACCESS_PREFIX + secrets.token_urlsafe(32)
    db.execute("INSERT INTO oauth_tokens(token_hash, kind, family_id, client_id, user_id, scope, resource, created_at, "
               "expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
               (oauth._h(tok), "access", "fam_" + secrets.token_hex(6), cid, uid, oauth.SCOPE,
                oauth.resource_id(cfg), now, now + 86400))
    return tok


def post_json(url, obj, raw: bytes | None = None, headers: dict | None = None):
    data = raw if raw is not None else json.dumps(obj).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json, text/event-stream", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            b = r.read()
            return r.status, (json.loads(b) if b else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        b = e.read()
        try:
            return e.code, json.loads(b) if b else None, dict(e.headers)
        except ValueError:
            return e.code, None, dict(e.headers)
