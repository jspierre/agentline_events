"""The CRM (John, 2026-12-28, v0.33.0): sign-in by passkey, people, approvals, adding from the phone."""
import hashlib
import html
import json
import re
import struct
import time
import unittest

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import tests as T
import tests.test_gatekeeper as TG
from agentline_bridge import auth, contacts as C, crm, gatekeeper as G, outgoing_calls as OC, passkeys, settings as S
from agentline_bridge.web import create_app
from tests.test_outgoing_calls import NEW, CallBase
from webauthn.helpers import bytes_to_base64url as b64

SITE = "http://localhost"


class Phone:
    """A phone with a fingerprint reader, as far as the server can tell."""

    def __init__(self, host="localhost", origin=SITE):
        self.key, self.id, self.host, self.origin = ec.generate_private_key(ec.SECP256R1()), b"cred-" + b"x" * 20, host, origin
        self.verified = True

    def _client(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}).encode()

    def _auth(self, extra=b"", flag=0):
        flags = 0x01 | (0x04 if self.verified else 0) | flag
        return hashlib.sha256(self.host.encode()).digest() + bytes([flags]) + struct.pack(">I", 0) + extra

    def create(self, o):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        data = self._auth(bytes(16) + struct.pack(">H", len(self.id)) + self.id + cose, 0x40)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data})
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(self._client("webauthn.create", o["challenge"])),
                             "attestationObject": b64(att)}}

    def get(self, o):
        client, data = self._client("webauthn.get", o["challenge"]), self._auth()
        sig = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(client), "authenticatorData": b64(data), "signature": b64(sig),
                             "userHandle": None}}


class CrmBase(CallBase):
    def setUp(self):
        super().setUp()
        self.cfg.public_base_url = SITE
        self.app = create_app(self.cfg, db=self.db)
        self.app.extensions["bridge"]["limiter"].per_minute = 1000
        auth.create_user(self.cfg, self.db, "john", TG.PW)
        self.user = dict(self.db.one("SELECT * FROM admin_users WHERE username='john'"))
        self.phone = Phone()
        self.c = self.browser()

    def browser(self):
        c = self.app.test_client()
        c.environ_base["HTTP_ORIGIN"] = SITE
        return c

    def set_up(self, c=None, phone=None, link=None):
        c, phone = c or self.c, phone or self.phone
        link = (link or passkeys.make_link(self.cfg, self.db, self.user["id"])).split(SITE)[1]
        o = c.post(link.replace("/setup?", "/setup/options?"))
        if o.status_code != 200:
            return o
        return c.post(link.replace("/setup?", "/setup/verify?"), json=phone.create(o.get_json()))

    def sign_in(self, c, phone=None):
        o = c.post("/crm/signin/options").get_json()
        return c.post("/crm/signin/verify", json=(phone or self.phone).get(o))

    def text(self, url, c=None):
        r = (c or self.c).get(url, follow_redirects=True)
        return html.unescape(r.get_data(as_text=True))

    def post(self, url, c=None, **data):
        c = c or self.c
        token = re.search(r'name="token" value="([^"]+)"', c.get("/crm/me").get_data(as_text=True)).group(1)
        return c.post(url, data={"token": token, **data})


class SignIn(CrmBase):
    def test_closed_without_signing_in(self):
        for url in ("/crm/", "/crm/people", "/crm/people/new", "/crm/names", "/crm/me", "/crm/people/ct_x"):
            r = self.c.get(url)
            self.assertEqual((r.status_code, r.headers["Location"]), (302, "/crm/signin"), url)
        for url in ("/crm/people/new", "/crm/import", "/crm/decide/person/ct_x/active", "/crm/phones/1/remove"):
            self.assertEqual(self.c.post(url).headers["Location"], "/crm/signin", url)

    def test_set_up_by_link_then_fingerprint(self):
        self.assertEqual(self.set_up().status_code, 200)
        self.assertIn("You're in", self.text("/crm/?welcome=1"))
        other = self.browser()
        self.assertEqual(self.sign_in(other).status_code, 200)
        self.assertEqual(other.get("/crm/").status_code, 200)
        self.assertEqual(other.get("/admin/").status_code, 302)          # never the dashboard
        self.assertEqual(other.get("/admin/settings").status_code, 302)

    def test_link_works_once_and_looking_does_not_use_it(self):
        link = passkeys.make_link(self.cfg, self.db, self.user["id"])
        for _ in range(3):
            self.assertEqual(self.browser().get(link.split(SITE)[1]).status_code, 200)
        self.assertEqual(self.set_up(link=link).status_code, 200)
        self.assertEqual(self.browser().get(link.split(SITE)[1]).status_code, 410)
        second = Phone()
        second.id = b"other" * 5
        self.assertEqual(self.set_up(self.browser(), second, link).status_code, 410)

    def test_old_link(self):
        link = passkeys.make_link(self.cfg, self.db, self.user["id"])
        self.db.execute("UPDATE crm_links SET expires_at=?", (int(time.time()) - 1,))
        self.assertEqual(self.set_up(link=link).status_code, 410)

    def test_fingerprint_alone_cannot_add_a_phone(self):
        self.set_up()
        self.assertIn("/admin/login", self.c.get("/crm/setup").headers["Location"])
        self.assertEqual(self.c.post("/crm/setup/options").status_code, 410)

    def test_wrong_answers(self):
        self.set_up()
        self.cfg.login_max_failures = 50
        stranger = Phone()                                    # same id, another key
        self.assertEqual(self.sign_in(self.browser(), stranger).status_code, 401)
        for change in ({"origin": "https://evil.example"}, {"host": "evil.example"}, {"verified": False}):
            old = {k: getattr(self.phone, k) for k in change}
            for k, v in change.items():
                setattr(self.phone, k, v)
            self.assertEqual(self.sign_in(self.browser()).status_code, 401, change)
            for k, v in old.items():
                setattr(self.phone, k, v)
        b = self.browser()
        answer = self.phone.get(b.post("/crm/signin/options").get_json())
        b.post("/crm/signin/options")                        # a newer question: the old answer is no good
        self.assertEqual(b.post("/crm/signin/verify", json=answer).status_code, 401)
        self.assertEqual(self.browser().post("/crm/signin/verify", json=answer).status_code, 400)
        self.assertEqual(self.browser().post("/crm/signin/verify", json=[1]).status_code, 400)

    def test_too_many_wrong_answers(self):
        self.set_up()
        with self.assertLogs("bridge", "WARNING") as logs:
            for _ in range(self.cfg.login_max_failures):
                self.sign_in(self.browser(), Phone())
        self.assertIn("admin login failed from 127.0.0.1 stage=passkey", logs.output[0])
        self.assertEqual(self.browser().post("/crm/signin/options").status_code, 429)

    def test_removed_phone_new_password_and_disabled_user(self):
        self.set_up()
        b = self.browser()
        self.sign_in(b)
        auth.set_password(self.db, "john", "another-long-password")
        self.assertEqual(b.get("/crm/").status_code, 302)
        self.sign_in(b)
        self.assertEqual(b.get("/crm/").status_code, 200)
        pid = passkeys.phones(self.db, self.user["id"])[0]["id"]
        self.post(f"/crm/phones/{pid}/remove", b)
        self.assertEqual(b.get("/crm/").status_code, 302)
        self.assertEqual(self.sign_in(b).status_code, 401)
        self.set_up(b)
        auth.set_disabled(self.db, "john", True)
        self.assertEqual(b.get("/crm/").status_code, 302)
        self.assertEqual(self.sign_in(b).status_code, 401)

    def test_signed_out_after_idle(self):
        self.set_up()
        self.cfg.crm_idle_h = -1
        self.assertEqual(self.c.get("/crm/").status_code, 302)

    def test_sign_out(self):
        self.set_up()
        self.post("/crm/signout")
        self.assertEqual(self.c.get("/crm/").status_code, 302)

    def test_forms_need_token_and_origin(self):
        self.set_up()
        cid = C.create(self.db, {"name": "Al"}, "admin:john")["id"]
        self.c.post(f"/crm/people/{cid}/remove", data={"token": "x"})
        self.assertIsNone(C.get(self.db, cid)["archived_at"])
        self.c.environ_base["HTTP_ORIGIN"] = "https://evil.example"
        self.assertEqual(self.post(f"/crm/people/{cid}/remove").status_code, 403)
        del self.c.environ_base["HTTP_ORIGIN"]
        self.assertEqual(self.post(f"/crm/people/{cid}/remove").status_code, 403)

    def test_headers(self):
        self.set_up()
        self.assertIn("script-src 'self'", self.c.get("/crm/").headers["Content-Security-Policy"])
        self.assertNotIn("script-src", self.c.get("/admin/login").headers["Content-Security-Policy"])
        page = self.c.get("/crm/people/new").get_data(as_text=True)
        self.assertNotRegex(page, r"<script(?![^>]*src=)|\son\w+=|\sstyle=")
        cookie = self.set_up(self.browser(), Phone("localhost"))      # refused: already set up
        self.assertEqual(cookie.status_code, 400)
        m = self.c.get("/crm/manifest.webmanifest")
        self.assertEqual((m.mimetype, m.get_json()["name"]), ("application/manifest+json", "CRM"))
        for i in m.get_json()["icons"]:
            with self.c.get(i["src"]) as r:
                self.assertEqual(r.status_code, 200)

    def test_switched_off(self):
        self.set_up()
        self.cfg.crm_enabled = False
        self.assertEqual(self.c.get("/crm/").status_code, 404)
        self.assertEqual(self.c.get("/crm/signin").status_code, 404)

    def test_password_hashing_cost_unchanged(self):
        p = T.APP_HASHER
        self.assertGreaterEqual(p.memory_cost, 19 * 1024)
        self.assertGreaterEqual(p.time_cost, 2)


class People(CrmBase):
    def setUp(self):
        super().setUp()
        self.set_up()

    def add(self, **kw):
        r = self.post("/crm/people/new", **{"tidy": "on", **kw})
        return r, (r.headers.get("Location") or "").rsplit("/", 1)[-1]

    def test_add_tidied_then_keep_what_was_typed(self):
        r, cid = self.add(first_name="al", last_name="turner", organisation="turner woodworks llc", phone0="(504) 555-0188",
                          phone0_label="mobile", is_business="on", call_style="title", title="Mr.", reach="all",
                          addr0_street="12 e main st", addr0_city="austin", addr0_region="tx")
        self.assertEqual(r.status_code, 302)
        c = C.get(self.db, cid)
        self.assertEqual((c["name"], c["organisation"], c["kind"], C.call_name(c)),
                         ("Al Turner", "Turner Woodworks LLC", "business", "Mr. Turner"))
        self.assertEqual((c["status"], c["may_call"], c["may_text"], c["trust_level"]), ("active", True, True, "normal"))
        self.assertEqual(c["addresses"][0]["street"], "12 E Main St")
        self.assertIn("Tidied up to Al Turner", self.text(f"/crm/people/{cid}").replace("<b>", ""))
        self.post(f"/crm/people/{cid}/as-typed")
        c = C.get(self.db, cid)
        self.assertEqual((c["name"], c["organisation"], c["keep_typed"], c["addresses"][0]["city"]),
                         ("al turner", "turner woodworks llc", True, "austin"))

    def test_personal_and_both(self):
        _, a = self.add(first_name="Ann", is_personal="on")
        _, b = self.add(first_name="Bea", is_personal="on", is_business="on")
        _, c = self.add(first_name="Cy", is_business="on")
        self.assertEqual([C.get(self.db, x)["kind"] for x in (a, b, c)], ["personal", "both", "business"])
        seen = lambda k: re.findall(r"<b>(Ann|Bea|Cy)</b>", self.text(f"/crm/people?kind={k}&part=1"))
        self.assertEqual((seen("personal"), seen("business"), seen("")), (["Ann", "Bea"], ["Bea", "Cy"], ["Ann", "Bea", "Cy"]))

    def test_company_only_and_back_to_a_person(self):
        _, cid = self.add(organisation="bexar plumbing")
        c = C.get(self.db, cid)
        self.assertEqual((c["name"], c["is_company"]), ("Bexar Plumbing", True))
        self.post(f"/crm/people/{cid}/edit", first_name="Jo", organisation="Bexar Plumbing", tidy="on")
        c = C.get(self.db, cid)
        self.assertEqual((c["name"], c["is_company"], c["organisation"]), ("Jo", False, "Bexar Plumbing"))

    def test_errors_keep_what_was_typed(self):
        r, _ = self.add(phone0="504")
        self.assertEqual(r.status_code, 400)
        r, _ = self.add(first_name="Zed", phone0="504", user_notes="keep me")
        page = html.unescape(r.get_data(as_text=True))
        self.assertIn("is not a phone number", page)
        self.assertIn("keep me", page)
        r, _ = self.add(first_name="Zed", call_style="title")
        self.assertIn("pick Mr., Ms.", html.unescape(r.get_data(as_text=True)))

    def test_same_number_offers_the_person(self):
        _, cid = self.add(first_name="Al", phone0="5045550188", email0="al@example.com")
        for dup in ({"phone0": "+1 504 555 0188"}, {"email0": "AL@example.com"}):
            r, _ = self.add(first_name="Bo", **dup)
            self.assertEqual(r.status_code, 409)
            self.assertIn(f"/crm/people/{cid}", r.get_data(as_text=True))

    def test_edit_keeps_what_the_form_does_not_show(self):
        c = C.create(self.db, {"name": "Al Turner", "tags": ["vip"], "agent_notes": "likes tea", "may_share_private": True,
                               "phones": [{"value": "5045550188", "label": "work"}, "5045550189"], "trust_level": "high",
                               "dates": [{"label": "birthday", "date": "--05-06", "note": "cake"}]}, "admin:john")
        page = self.c.get(f"/crm/people/{c['id']}/edit").get_data(as_text=True)
        form = {n: html.unescape(v) for n, v in re.findall(r'<input type="(?:text|tel|email|hidden)" name="(\w+)" value="([^"]*)"', page)}
        for n, body in re.findall(r'<select name="(\w+)"[^>]*>(.*?)</select>', page, re.S):
            m = re.search(r'<option(?: value="([^"]*)")? selected>([^<]*)', body)
            form[n] = (m.group(1) if m.group(1) is not None else m.group(2)) if m else ""
        form.pop("token")
        self.post(f"/crm/people/{c['id']}/edit", **form, tidy="on", call_style="first")
        after = C.get(self.db, c["id"])
        for k in ("name", "tags", "agent_notes", "may_share_private", "phones", "trust_level", "dates", "may_text", "may_call"):
            self.assertEqual(after[k], c[k], k)

    def test_reach(self):
        c = C.create(self.db, {"name": "Al", "phones": [NEW]}, "dante")
        go = lambda v: (self.post(f"/crm/people/{c['id']}/reach", reach=v), C.get(self.db, c["id"]))[1]
        state = lambda x: (x["status"], x["may_call"], x["may_text"], x["trust_level"], crm.reach_of(x))
        self.assertEqual(state(go("all")), ("active", True, True, "normal", "all"))
        self.assertEqual(state(go("text")), ("active", False, True, "normal", "text"))
        self.assertEqual(state(go("none")), ("active", False, False, "normal", "none"))
        self.post(f"/crm/people/{c['id']}/block")
        self.assertEqual(crm.reach_of(C.get(self.db, c["id"])), "blocked")
        self.assertEqual(go("text")["status"], "active")
        C.update(self.db, c["id"], {"status": "opt_out"}, "system")
        self.assertEqual(go("all")["status"], "opt_out")          # only they can undo that

    def test_owner_cannot_be_limited_or_blocked(self):
        own = C.owner(self.db)["id"]
        self.post(f"/crm/people/{own}/reach", reach="none")
        self.assertTrue(C.get(self.db, own)["may_text"])
        self.post(f"/crm/people/{own}/block")
        self.assertEqual(C.get(self.db, own)["status"], "active")
        self.post(f"/crm/people/{own}/remove")
        self.assertIsNone(C.get(self.db, own)["archived_at"])

    def test_remove_and_bring_back(self):
        _, cid = self.add(first_name="Zed")
        self.post(f"/crm/people/{cid}/remove")
        self.assertIsNone(C.get(self.db, cid))
        self.assertIn("Bring back", self.text(f"/crm/people/{cid}"))
        self.post(f"/crm/people/{cid}/restore")
        self.assertTrue(C.get(self.db, cid))

    def test_text_is_escaped(self):
        _, cid = self.add(first_name="<script>x</script>", user_notes="<img src=x>")
        page = self.c.get(f"/crm/people/{cid}").get_data(as_text=True)
        self.assertNotIn("<script>x", page)
        self.assertNotIn("<img src=x", page)

    def test_check_names(self):
        a = C.create(self.db, {"name": "Miss Tina"}, "dante")["id"]
        b = C.create(self.db, {"name": "Acme Tool"}, "dante")["id"]
        self.assertIn("Check ", self.text("/crm/"))
        self.post("/crm/names", id=[a, b], **{f"first_{a}": "Tina", f"last_{a}": "Reyes", f"first_{b}": "Acme",
                                              f"last_{b}": "Tool", f"company_{b}": "on"})
        x, y = C.get(self.db, a), C.get(self.db, b)
        self.assertEqual((x["name"], x["title"], x["name_checked"]), ("Tina Reyes", "Miss", True))
        self.assertEqual((y["name"], y["is_company"], y["name_checked"]), ("Acme Tool", True, True))

    def test_unknown_page(self):
        r = self.c.get("/crm/people/ct_nobody")
        self.assertEqual(r.status_code, 404)
        self.assertIn("That isn't here", html.unescape(r.get_data(as_text=True)))

    def test_import(self):
        picked = [{"name": ["carla diaz"], "tel": ["(210) 555-0190"]}, {"name": [""], "tel": ["2105550191"]},
                  {"name": ["Owner"], "tel": [TG.OWNER]}]
        page = self.post("/crm/import", people=json.dumps(picked)).get_data(as_text=True)
        self.assertIn('value="Carla"', page)
        self.assertIn("Already here", page)
        self.post("/crm/import/save", count="3", reach="text", is_personal="on", use0="on", first0="Carla", last0="Diaz",
                  phone0="+12105550190", use1="on", phone1="+12105550191", use2="on", first2="X", phone2=TG.OWNER)
        self.assertIn("Added 1 person.", self.text("/crm/people"))
        c = self.contact("+12105550190")
        self.assertEqual((c["name"], c["kind"], c["may_call"]), ("Carla Diaz", "personal", False))
        for bad in ("", "[]", "{", '["x"]', '{"a":1}'):
            self.assertEqual(self.post("/crm/import", people=bad).status_code, 302, bad)
        one = self.post("/crm/import", people=json.dumps(picked[:1])).get_data(as_text=True)
        self.assertIn("(210) 555-0190", one)


class Today(CrmBase):
    def setUp(self):
        super().setUp()
        self.set_up()

    def test_allow_someone_who_texted(self):
        self.text_in(TG.STRANGER, "hello there")
        c = self.contact(TG.STRANGER)
        page = self.text("/crm/")
        self.assertIn("hello there", page)
        self.assertIn("Texted Dante for the first time.", page)
        self.assertIn("Who is this?", page)
        self.post(f"/crm/decide/person/{c['id']}/active")
        self.assertEqual(self.contact(TG.STRANGER)["status"], "active")
        self.assertEqual(len(self.events()), 1)
        self.post(f"/crm/decide/person/{c['id']}/drop")           # a second tap on an old page changes nothing
        self.assertEqual(self.contact(TG.STRANGER)["status"], "active")
        self.assertIn("already taken care of", self.text("/crm/"))

    def test_calls(self):
        c = C.create(self.db, {"name": "Bob Smith", "phones": [NEW]}, "dante")
        self.place(contact_id=c["id"])
        page = self.text("/crm/")
        self.assertIn("Call Bob Smith?", page)
        self.assertIn("You haven't approved this person for calls yet", page)
        self.assertNotIn("Pending", page)
        self.assertNotIn("unknown trust", page)
        oc = self.db.one("SELECT id FROM outgoing_calls WHERE status='held'")["id"]
        self.post(f"/crm/decide/call/{oc}/decline")
        self.assertNotEqual(OC.get(self.db, oc)["status"], "held")
        for bad in (f"/crm/decide/call/{oc}/explode", "/crm/decide/call/x/approve", "/crm/decide/what/1/approve"):
            self.assertEqual(self.post(bad).status_code, 404, bad)

    def test_unknown_caller_without_a_contact(self):
        self.db.execute("INSERT INTO events(event_id,source,provider_event_id,name,occurred_at,data_json,received_at) "
                        "VALUES (?,?,?,?,?,?,?)", ("e1", "a", "p1", "call.completed", "x",
                                                   json.dumps({"from": "+12105550177", "direction": "inbound"}), int(time.time())))
        self.assertIn("(210) 555-0177", self.text("/crm/"))
        self.assertIn('value="(210) 555-0177"', self.text("/crm/people/new?phone=%2B12105550177"))


class Dashboard(CrmBase):
    def setUp(self):
        super().setUp()
        with self.c.session_transaction() as s:
            s.update(uid=self.user["id"], ver=self.user["session_version"], login_at=time.time(), seen=time.time())

    def act(self, action, **kw):
        tok = re.search(r'name="csrf_token" value="([^"]+)"', self.c.get("/admin/account").get_data(as_text=True)).group(1)
        return self.c.post("/admin/account", data={"csrf_token": tok, "action": action, **kw}, follow_redirects=True)

    def test_opens_the_crm_and_sets_up_this_phone(self):
        self.assertEqual(self.c.get("/crm/").status_code, 200)
        self.assertEqual(self.c.get("/crm/setup").status_code, 200)
        o = self.c.post("/crm/setup/options").get_json()
        self.assertEqual(self.c.post("/crm/setup/verify", json=self.phone.create(o)).status_code, 200)
        self.post("/crm/signout")
        self.assertEqual(self.c.get("/crm/").status_code, 302)

    def test_link_by_qr_and_text(self):
        page = html.unescape(self.act("crm_link").get_data(as_text=True))
        link = re.search(r"http://localhost/crm/setup\?key=[\w-]+", page).group(0)
        self.assertIn("data:image/svg+xml", page)
        self.assertNotIn(link, self.c.get("/admin/account").get_data(as_text=True))     # shown once
        self.assertEqual(self.set_up(self.browser(), link=link).status_code, 200)
        self.act("crm_text")
        self.assertIn("/crm/setup?key=", self.outbox("admin_notice")[-1]["body"])
        pid = passkeys.phones(self.db, self.user["id"])[0]["id"]
        self.act("crm_remove", id=pid)
        self.assertEqual(passkeys.phones(self.db, self.user["id"]), [])


if __name__ == "__main__":
    unittest.main()
