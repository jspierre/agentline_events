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


def test_config(tmpdir: str, **kw) -> Config:
    cfg = Config(db_path=os.path.join(tmpdir, "bridge.db"), bind_host="127.0.0.1", bind_port=0,
                 mcp_path_token="t" * 40, agentline_agent_id="agt_test", agentline_number="+12105550000",
                 dev_allow_local_callbacks=True, backoff_base_s=0, backoff_max_s=0)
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


class BridgeUnderTest:
    def __init__(self, cfg):
        from agentline_bridge.server import App, make_handler
        self.app = App(cfg)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.mcp_url = self.base + self.app.mcp_path
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self._id = 0

    def rpc(self, method, params=None, url=None):
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        status, body, _ = post_json(url or self.mcp_url, msg)
        return status, body

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def post_json(url, obj, raw: bytes | None = None):
    data = raw if raw is not None else json.dumps(obj).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json, text/event-stream"})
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
