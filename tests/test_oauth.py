import base64
import hashlib
import json
import re
import secrets
import tempfile
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import pyotp

from agentline_bridge import auth, settings as S
from agentline_bridge.db import Database
from agentline_bridge.web import create_app
from tests.helpers import make_config, reset_database

PW = "correct horse battery"
CB = "https://chatgpt.com/connector_platform_oauth_redirect"
RES = "https://dante.jlssrv.com/mcp"


def csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


class OAuthFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name)
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        self.app = create_app(self.cfg, db=self.db)
        self.c = self.app.test_client()
        uri = auth.create_user(self.cfg, self.db, "john", PW)
        self.totp = pyotp.TOTP(re.search(r"secret=([A-Z2-7]+)", uri).group(1))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    # -- helpers --
    def register(self, **kw):
        body = {"client_name": "ChatGPT", "redirect_uris": [CB], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        body.update(kw)
        return self.c.post("/oauth/register", json=body)

    def sign_in(self):
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='john'", (int(time.time() // 30) - 2,))
        r = self.c.post("/admin/login", data={"csrf_token": csrf(self.c.get("/admin/login").get_data(as_text=True)),
                                              "username": "john", "password": PW})
        self.assertEqual(r.status_code, 302)
        return self.c.post("/admin/totp", data={"csrf_token": csrf(self.c.get("/admin/totp").get_data(as_text=True)),
                                                "code": self.totp.now()})

    def authorize_params(self, client_id, challenge, **kw):
        p = {"response_type": "code", "client_id": client_id, "redirect_uri": CB, "code_challenge": challenge,
             "code_challenge_method": "S256", "state": "st-123", "scope": "dante", "resource": RES}
        p.update(kw)
        return p

    def get_code(self, client_id, challenge):
        q = "/oauth/authorize?" + urlencode(self.authorize_params(client_id, challenge))
        r = self.c.get(q)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/admin/login?next=", r.headers["Location"])
        r = self.sign_in()  # comes back to the consent screen
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].startswith("/oauth/authorize?"))
        page = self.c.get(r.headers["Location"])
        self.assertIn("Allow", page.get_data(as_text=True))
        # Browsers apply form-action to the redirect after Allow (the 2026-12-12 "Allow does nothing" bug).
        self.assertIn("form-action 'self' https://chatgpt.com;", page.headers["Content-Security-Policy"])
        data = dict(self.authorize_params(client_id, challenge), csrf_token=csrf(page.get_data(as_text=True)),
                    decision="allow")
        r = self.c.post("/oauth/authorize", data=data)
        self.assertEqual(r.status_code, 302)
        self.assertIn("form-action 'self' https://chatgpt.com;", r.headers["Content-Security-Policy"])
        loc = urlsplit(r.headers["Location"])
        self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", CB)
        q = parse_qs(loc.query)
        self.assertEqual((q["state"][0], q["iss"][0]), ("st-123", "https://dante.jlssrv.com"))
        return q["code"][0]

    def token(self, **form):
        return self.c.post("/oauth/token", data=form)

    def mcp(self, access, method="tools/list"):
        return self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method},
                           headers={"Authorization": f"Bearer {access}"} if access else {})

    def full_flow(self):
        cid = self.register().get_json()["client_id"]
        verifier, challenge = pkce()
        code = self.get_code(cid, challenge)
        r = self.token(grant_type="authorization_code", code=code, code_verifier=verifier, client_id=cid,
                       redirect_uri=CB, resource=RES)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return cid, code, verifier, r.get_json()

    # -- tests --
    def test_discovery(self):
        prm = self.c.get("/.well-known/oauth-protected-resource").get_json()
        self.assertEqual(prm["resource"], RES)
        self.assertEqual(prm["authorization_servers"], ["https://dante.jlssrv.com"])
        self.assertEqual(self.c.get("/.well-known/oauth-protected-resource/mcp").get_json(), prm)
        md = self.c.get("/.well-known/oauth-authorization-server").get_json()
        self.assertEqual(md["issuer"], "https://dante.jlssrv.com")
        self.assertIn("S256", md["code_challenge_methods_supported"])
        self.assertTrue(md["authorization_response_iss_parameter_supported"])
        self.assertEqual(md["registration_endpoint"], "https://dante.jlssrv.com/oauth/register")
        self.assertNotIn("openid", md["scopes_supported"])

    def test_unauthenticated_mcp_gets_401_with_metadata_pointer(self):
        r = self.mcp(None)
        self.assertEqual(r.status_code, 401)
        self.assertIn('resource_metadata="https://dante.jlssrv.com/.well-known/oauth-protected-resource"',
                      r.headers["WWW-Authenticate"])
        r = self.mcp("dgw_at_bogus")
        self.assertIn('error="invalid_token"', r.headers["WWW-Authenticate"])

    def test_full_flow_then_mcp_works(self):
        _, _, _, tok = self.full_flow()
        self.assertEqual(tok["token_type"], "Bearer")
        r = self.mcp(tok["access_token"], "events/list")
        self.assertEqual(r.status_code, 200)
        self.assertIn("sms.received", r.get_data(as_text=True))
        stored = [row["token_hash"] for row in self.db.query("SELECT token_hash FROM oauth_tokens")]
        self.assertNotIn(tok["access_token"], json.dumps(stored))  # only hashes are stored

    def test_code_is_single_use_and_reuse_revokes_tokens(self):
        cid, code, verifier, tok = self.full_flow()
        r = self.token(grant_type="authorization_code", code=code, code_verifier=verifier, client_id=cid,
                       redirect_uri=CB, resource=RES)
        self.assertEqual(r.get_json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(tok["access_token"]).status_code, 401)

    def test_refresh_rotation_and_reuse_detection(self):
        cid, _, _, tok = self.full_flow()
        r1 = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=cid, resource=RES)
        new = r1.get_json()
        self.assertNotEqual(new["refresh_token"], tok["refresh_token"])
        self.assertEqual(self.mcp(new["access_token"]).status_code, 200)
        # The old refresh token is replayed (e.g. stolen): the whole family is revoked.
        r2 = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=cid)
        self.assertEqual(r2.get_json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(new["access_token"]).status_code, 401)
        r3 = self.token(grant_type="refresh_token", refresh_token=new["refresh_token"], client_id=cid)
        self.assertEqual(r3.get_json()["error"], "invalid_grant")

    def test_pkce_resource_and_redirect_checks(self):
        cid = self.register().get_json()["client_id"]
        verifier, challenge = pkce()
        code = self.get_code(cid, challenge)
        bad = self.token(grant_type="authorization_code", code=code, code_verifier="x" * 50, client_id=cid,
                         redirect_uri=CB)
        self.assertEqual(bad.get_json()["error"], "invalid_grant")
        # authorize without PKCE, with a foreign resource, or with an unregistered redirect
        self.assertIn("error=invalid_request", self.c.get("/oauth/authorize?" + urlencode(
            self.authorize_params(cid, challenge, code_challenge_method="plain"))).headers["Location"])
        self.assertIn("error=invalid_target", self.c.get("/oauth/authorize?" + urlencode(
            self.authorize_params(cid, challenge, resource="https://evil.example/mcp"))).headers["Location"])
        r = self.c.get("/oauth/authorize?" + urlencode(self.authorize_params(cid, challenge,
                                                                             redirect_uri="https://evil.example/cb")))
        self.assertEqual(r.status_code, 400)  # shown, never redirected to an unregistered address
        self.assertEqual(self.token(grant_type="authorization_code", code="nope", code_verifier=verifier,
                                    client_id=cid, resource="https://evil.example").get_json()["error"],
                         "invalid_target")

    def test_registration_rules(self):
        self.assertEqual(self.register(redirect_uris=["https://evil.example/cb"]).status_code, 400)
        self.assertEqual(self.register(redirect_uris=["http://chatgpt.com/connector/oauth/x"]).status_code, 400)
        self.assertEqual(self.register(redirect_uris=["https://chatgpt.com/connector/oauth/abc"]).status_code, 201)
        S.put(self.cfg, self.db, "oauth_registration_enabled", False, "test")
        self.assertEqual(self.register().status_code, 403)
        self.assertNotIn("registration_endpoint", self.c.get("/.well-known/oauth-authorization-server").get_json())

    def test_confidential_client_basic_auth(self):
        reg = self.register(token_endpoint_auth_method="client_secret_basic").get_json()
        verifier, challenge = pkce()
        code = self.get_code(reg["client_id"], challenge)
        form = dict(grant_type="authorization_code", code=code, code_verifier=verifier, redirect_uri=CB)
        self.assertEqual(self.c.post("/oauth/token", data=dict(form, client_id=reg["client_id"])).status_code, 401)
        basic = base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode()).decode()
        r = self.c.post("/oauth/token", data=form, headers={"Authorization": "Basic " + basic})
        self.assertEqual(r.status_code, 200)

    def test_deny_and_disconnect(self):
        cid = self.register().get_json()["client_id"]
        _, challenge = pkce()
        self.c.get("/oauth/authorize?" + urlencode(self.authorize_params(cid, challenge)))
        r = self.sign_in()
        page = self.c.get(r.headers["Location"]).get_data(as_text=True)
        r = self.c.post("/oauth/authorize", data=dict(self.authorize_params(cid, challenge), csrf_token=csrf(page),
                                                      decision="deny"))
        self.assertIn("error=access_denied", r.headers["Location"])
        # A connected app disconnected from the panel stops working at once.
        self.c = self.app.test_client()
        cid2, _, _, tok = self.full_flow()
        page = self.c.get("/admin/apps").get_data(as_text=True)
        self.assertIn(cid2, page)
        self.c.post(f"/admin/apps/{cid2}/revoke", data={"csrf_token": csrf(page)})
        self.assertEqual(self.mcp(tok["access_token"]).status_code, 401)
        self.assertIn("oauth.client_revoked", self.c.get("/admin/audit").get_data(as_text=True))

    def test_return_survives_a_browser_that_drops_the_session_cookie(self):
        # Real browsers don't send the SameSite=Strict session cookie on a redirect chain that began on
        # chatgpt.com, so the login page must not depend on the session (the 2026-12-12 bug).
        cid = self.register().get_json()["client_id"]
        verifier, challenge = pkce()
        login_url = self.c.get("/oauth/authorize?" + urlencode(self.authorize_params(cid, challenge))).headers["Location"]
        self.c = self.app.test_client()  # a fresh cookie jar: nothing stored at /oauth/authorize survives
        page = self.c.get(login_url).get_data(as_text=True)
        self.assertIn('name="next"', page)
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='john'", (int(time.time() // 30) - 2,))
        nxt = re.search(r'name="next" value="([^"]+)"', page).group(1).replace("&amp;", "&")
        self.c.post("/admin/login", data={"csrf_token": csrf(page), "username": "john", "password": PW, "next": nxt})
        r = self.c.post("/admin/totp", data={"csrf_token": csrf(self.c.get("/admin/totp").get_data(as_text=True)),
                                             "code": self.totp.now()})
        self.assertTrue(r.headers["Location"].startswith("/oauth/authorize?"))
        consent = self.c.get(r.headers["Location"]).get_data(as_text=True)
        self.assertIn("Allow", consent)

    def test_login_next_rejects_other_destinations(self):
        for bad in ("https://evil.example/", "//evil.example/x", "/admin/settings", "/oauth/authorize?\\x"):
            page = self.c.get("/admin/login?" + urlencode({"next": bad})).get_data(as_text=True)
            self.assertNotIn('name="next"', page)

    def test_consent_needs_csrf_and_login_next_is_restricted(self):
        cid = self.register().get_json()["client_id"]
        _, challenge = pkce()
        self.sign_in()
        r = self.c.post("/oauth/authorize", data=dict(self.authorize_params(cid, challenge), decision="allow"))
        self.assertEqual(r.status_code, 400)  # no CSRF token
        with self.c.session_transaction() as s:
            s.clear()
            s["oauth_next"] = "https://evil.example/"
        r = self.sign_in()
        self.assertTrue(r.headers["Location"].endswith("/admin/"))

    def test_other_pages_keep_strict_form_action(self):
        self.assertIn("form-action 'self';", self.c.get("/admin/login").headers["Content-Security-Policy"])

    def test_old_secret_url_is_gone(self):
        # Removed in v0.15.3: only OAuth reaches the MCP server.
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for url in ("/mcp/" + "t" * 40, "/mcp/anything"):
            self.assertEqual(self.c.post(url, json=body).status_code, 404)
        self.assertEqual(self.c.post("/mcp", json=body).status_code, 401)
        self.assertNotIn("legacy_token_url_enabled", S.BY_NAME)

    def test_expired_access_token(self):
        _, _, _, tok = self.full_flow()
        self.db.execute("UPDATE oauth_tokens SET expires_at=? WHERE kind='access'", (int(time.time()) - 1,))
        self.assertEqual(self.mcp(tok["access_token"]).status_code, 401)
