import json
import logging
import re
import tempfile
import time
import unittest
from datetime import date

import pyotp

from agentline_bridge import agentline, auth, contacts as C, settings as S
from agentline_bridge.db import Database
from agentline_bridge.mcp import McpHandler
from agentline_bridge.subscriptions import SubscriptionManager
from agentline_bridge.web import create_app
from tests.helpers import make_config, reset_database
from tests.test_agentline_webhook import SECRET, sign, sms_envelope

PW = "correct horse battery"
HIST = {"list_conversations", "get_conversation", "list_calls", "get_call", "list_private_details", "get_private_detail"}


def csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_config(self.tmp.name, agentline_webhook_secret=SECRET, agentline_webhook_enabled=True)
        self.db = Database(self.cfg.db_url)
        if self.cfg.database_url:
            reset_database(self.db)
        self.mcp = McpHandler(self.cfg, self.db, SubscriptionManager(self.cfg, self.db, None))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def tool(self, _tool, **args):
        r = self.mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": _tool, "arguments": args}})
        if "error" in r:
            return r["error"]
        return r["result"]


class Normalize(unittest.TestCase):
    def test_phone_formats(self):
        for raw in ("504-555-0123", "(504) 555 0123", "15045550123", "+1 504 555 0123"):
            self.assertEqual(C.normalize_phone(raw), "+15045550123")
        self.assertEqual(C.normalize_phone("+44 20 7946 0958"), "+442079460958")
        for bad in ("555-0123", "hello", "+0123456789", ""):
            with self.assertRaises(C.ContactError):
                C.normalize_phone(bad)
        self.assertEqual(C.format_phone("+15045550123"), "+1 504-555-0123")

    def test_field_validation(self):
        with self.assertRaises(C.ContactError):
            C.clean_fields({"name": "X", "dates": [{"date": "2026-02-30"}]})
        with self.assertRaises(C.ContactError):
            C.clean_fields({"name": "X", "emails": ["not-an-email"]})
        with self.assertRaises(C.ContactError):
            C.clean_fields({"name": "X\x07"})
        with self.assertRaises(C.ContactError):
            C.clean_fields({"name": "X", "is_owner": True})  # never settable through fields
        ok = C.clean_fields({"name": " Ann ", "dates": [{"label": "birthday", "date": "--03-14"}],
                             "tags": "family, Family, golf"})
        self.assertEqual((ok["name"], ok["tags"]), ("Ann", ["family", "golf"]))

    def test_labels_and_limits(self):
        ok = C.clean_fields({"name": "X", "phones": [{"value": "504-555-0101", "label": "Cell"},
                                                     {"value": "504-555-0102", "label": "pager"},
                                                     {"value": "504-555-0103"}],
                             "emails": [{"value": "a@example.com", "label": "personal"}],
                             "addresses": [{"label": "Shipping", "street": "1 Main"}],
                             "dates": [{"date": "1980-01-02"}, {"label": "Spouse's birthday", "date": "--05-06"}]})
        self.assertEqual([p["label"] for p in ok["phones"]], ["mobile", "other", None])
        self.assertEqual(ok["emails"][0]["label"], "home")
        self.assertEqual(ok["addresses"][0]["label"], "deliveries")
        self.assertEqual([d["label"] for d in ok["dates"]], ["other", "spouse birthday"])
        with self.assertRaises(C.ContactError):
            C.clean_fields({"name": "X", "phones": [f"504-555-01{i:02d}" for i in range(5)]})
        self.assertEqual(C.parse_us_date("3/14/80", date(2026, 12, 17)), "1980-03-14")
        self.assertEqual(C.parse_us_date("12-25-26", date(2026, 12, 17)), "2026-12-25")
        self.assertEqual(C.parse_us_date("03-14"), "--03-14")
        self.assertEqual((C.format_us_date("1980-03-14"), C.format_us_date("--03-14")), ("03-14-1980", "03-14"))
        for bad in ("14-03-1980", "02-30-2000", "March 14"):
            with self.assertRaises(C.ContactError):
                C.parse_us_date(bad)


class DanteTools(Base):
    def test_create_search_get(self):
        r = self.tool("create_contact", name="Ann Lee", relationship="sister", phones=["504-555-0123"],
                      emails=[{"value": "Ann@Example.com", "label": "home"}],
                      addresses=[{"label": "home", "street": "1 Main St", "city": "New Orleans"}],
                      dates=[{"label": "birthday", "date": "1980-03-14"}], tags=["family"])
        self.assertFalse(r["isError"], r)
        c = r["structuredContent"]["created"]
        self.assertEqual((c["trust_level"], c["created_by"]), ("unknown", "dante"))
        self.assertEqual(c["emails"][0]["value"], "ann@example.com")
        for q in ("ann", "SISTER", "5550123", "example.com", "family"):
            found = self.tool("search_contacts", query=q)["structuredContent"]["contacts"]
            self.assertEqual([x["id"] for x in found], [c["id"]], q)
        got = self.tool("get_contact", phone="+1 (504) 555-0123")["structuredContent"]["contact"]
        self.assertEqual(got["addresses"][0]["city"], "New Orleans")
        self.assertIn("agent_notes", got["editable_by_you"])
        self.assertNotIn("user_notes", got["editable_by_you"])

    def test_search_wildcards_are_literal(self):
        C.create(self.db, {"name": "Ann"}, "admin:john")
        C.create(self.db, {"name": "100% Plumbing_Co!"}, "admin:john")
        for q, n in (("%", 1), ("_", 1), ("!", 1), ("100% p", 1), ("a_n", 0)):
            self.assertEqual(self.tool("search_contacts", query=q)["structuredContent"]["count"], n, q)

    def test_dante_limits(self):
        cid = self.tool("create_contact", name="Bob")["structuredContent"]["created"]["id"]
        for field, value in (("user_notes", "x"), ("instructions", "x"), ("trust_level", "high"),
                             ("may_share_private", True)):
            r = self.tool("update_contact", id=cid, **{field: value})
            self.assertTrue(r.get("isError") or "code" in r, field)
        r = self.tool("create_contact", name="Eve", trust_level="high")
        self.assertTrue(r.get("isError") or "code" in r)
        S.put(self.cfg, self.db, "dante_may_edit_permissions", True, "test")
        self.assertFalse(self.tool("update_contact", id=cid, trust_level="normal")["isError"])
        self.assertTrue(self.tool("update_contact", id=cid, user_notes="x")["isError"])  # still John's

    def test_duplicate_number_refused(self):
        self.tool("create_contact", name="Ann", phones=["+15045550123"])
        r = self.tool("create_contact", name="Imposter", phones=["504 555 0123"])
        self.assertTrue(r["isError"])
        self.assertIn("already belongs", r["content"][0]["text"])

    def test_agent_notes_and_history(self):
        cid = self.tool("create_contact", name="Bob")["structuredContent"]["created"]["id"]
        self.tool("add_agent_note", id=cid, note="Prefers texts after 6pm")
        self.tool("add_agent_note", id=cid, note="Has a dog named Rex")
        notes = C.get(self.db, cid)["agent_notes"]
        self.assertRegex(notes, r"^\[\d{4}-\d\d-\d\d \d\d:\d\d\] Prefers texts after 6pm\n\n\[.*\] Has a dog")
        self.tool("update_contact", id=cid, nickname="Bobby")
        acts = [h["action"] for h in C.history(self.db, cid)]
        self.assertEqual(sorted(acts), ["create", "note", "note", "update"])
        h = [h for h in C.history(self.db, cid) if h["action"] == "update"][0]
        self.assertEqual(h["changes"], {"nickname": [None, "Bobby"]})

    def test_owner_rules(self):
        own = C.create(self.db, {"name": "John", "phones": ["+15042501616"]}, "admin:john")
        C.set_owner(self.db, own["id"], "admin:john")
        self.assertTrue(C.owner(self.db)["is_owner"])
        # Dante can't move the owner's number, rename it, or take the number for another contact.
        self.assertTrue(self.tool("update_contact", id=own["id"], phones=["+15045559999"])["isError"])
        self.assertTrue(self.tool("update_contact", id=own["id"], name="X")["isError"])
        self.assertTrue(self.tool("create_contact", name="X", phones=["504-250-1616"])["isError"])
        self.assertFalse(self.tool("add_agent_note", id=own["id"], note="ok")["isError"])
        with self.assertRaises(C.ContactError):
            C.set_owner(self.db, own["id"], "dante")
        # Only one owner at a time.
        other = C.create(self.db, {"name": "Other"}, "admin:john")
        C.set_owner(self.db, other["id"], "admin:john")
        self.assertEqual([r["id"] for r in self.db.query("SELECT id FROM contacts WHERE is_owner=?", (True,))],
                         [other["id"]])
        with self.assertRaises(C.ContactError):
            C.set_archived(self.db, other["id"], True, "admin:john")

    def test_high_trust_numbers_locked(self):
        c = C.create(self.db, {"name": "Mom", "phones": ["+15045550001"], "trust_level": "high"}, "admin:john")
        self.assertTrue(self.tool("update_contact", id=c["id"], phones=["+15045550002"])["isError"])
        self.assertFalse(self.tool("update_contact", id=c["id"], nickname="Ma")["isError"])

    def test_archived_hidden_from_dante(self):
        c = C.create(self.db, {"name": "Gone", "phones": ["+15045550003"]}, "admin:john")
        C.set_archived(self.db, c["id"], True, "admin:john")
        self.assertEqual(self.tool("search_contacts", query="Gone")["structuredContent"]["count"], 0)
        self.assertTrue(self.tool("get_contact", id=c["id"])["isError"])
        self.assertTrue(self.tool("update_contact", id=c["id"], nickname="x")["isError"])

    def test_access_setting(self):
        names = lambda: {t["name"] for t in self.mcp.handle({"jsonrpc": "2.0", "id": 1,
                                                             "method": "tools/list"})["result"]["tools"]}
        all_of_them = names()
        self.assertIn("create_contact", all_of_them)
        S.put(self.cfg, self.db, "dante_contacts_access", "read", "test")
        self.assertEqual(names(), all_of_them)
        no = self.tool("create_contact", name="x")
        self.assertTrue(no["isError"])
        self.assertIn("not allowed", str(no))
        self.assertFalse(C.search(self.db, "x"))
        self.assertFalse(self.tool("search_contacts", query="x")["isError"])
        S.put(self.cfg, self.db, "dante_contacts_access", "off", "test")
        self.assertEqual(names(), all_of_them)
        for t in ("search_contacts", "get_contact", "get_activity", "list_follow_ups", "add_note", "update_contact"):
            self.assertIn("not allowed", str(self.tool(t, id="x")), t)

    def test_the_tool_list_never_changes(self):
        """ChatGPT keeps the list it was given: a setting that changed it would need a connector refresh."""
        listed = json.dumps(self.mcp.tools())
        for name, values in (("outgoing_calls_enabled", (True, False)), ("dante_private_details", (True, False)),
                             ("scheduling_enabled", (True, False)), ("scheduling_open", (True, False)), ("auto_contacts", (True, False)),
                             ("dante_contacts_access", ("off", "read", "read_write")), ("assistant_money", ("off", "read", "write"))):
            for v in values:
                setattr(self.cfg, name, v)
                self.assertEqual(json.dumps(self.mcp.tools()), listed, f"{name}={v}")

    def test_contact_data_stays_out_of_logs(self):
        with self.assertLogs("bridge", level="INFO") as cm:
            self.tool("create_contact", name="Secret Person", phones=["+15045550777"], user_notes="nope")
            self.tool("create_contact", name="Secret Person", phones=["+15045550777"])
            self.tool("search_contacts", query="Secret")
        text = "\n".join(cm.output)
        self.assertNotIn("Secret", text)
        self.assertNotIn("5550777", text)


class SenderAnnotation(Base):
    def webhook(self, frm):
        self.n = getattr(self, "n", 0) + 1
        eid = f"evt_{self.n}"
        raw = json.dumps(sms_envelope(eid=eid, agent="agt_test", from_number=frm)).encode()
        status, _ = agentline.handle_webhook(self.db, self.cfg, {"X-Webhook-Signature": sign(raw)}, raw, "127.0.0.1")
        self.assertEqual(status, 200)
        row = self.db.one("SELECT data_json FROM events WHERE provider_event_id=?", (eid,))
        return json.loads(row["data_json"]) if row else None

    def test_owner_and_contact_marks(self):
        own = C.create(self.db, {"name": "John", "phones": ["+15042501616"]}, "admin:john")
        C.set_owner(self.db, own["id"], "admin:john")
        C.create(self.db, {"name": "Ann", "relationship": "sister", "phones": ["+15045550123"]}, "admin:john")
        d = self.webhook("+15042501616")["senderContact"]
        self.assertEqual((d["isOwner"], d["verified"], d["name"]), (True, False, "John"))
        self.assertIn("spoofed", d["note"])
        d = self.webhook("+15045550123")["senderContact"]
        self.assertEqual((d["isOwner"], d["relationship"]), (False, "sister"))
        self.assertIsNone(self.webhook("+15045550999"))  # unknown sender: held for approval (G4), not sent
        S.put(self.cfg, self.db, "annotate_sender_contact", False, "test")
        self.assertIsNone(self.webhook("+15042501616").get("senderContact"))


class Panel(Base):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.cfg, db=self.db)
        self.c = self.app.test_client()
        uri = auth.create_user(self.cfg, self.db, "john", PW)
        totp = pyotp.TOTP(re.search(r"secret=([A-Z2-7]+)", uri).group(1))
        self.db.execute("UPDATE admin_users SET totp_last_step=? WHERE username='john'", (int(time.time() // 30) - 2,))
        self.c.post("/admin/login", data={"csrf_token": csrf(self.c.get("/admin/login").get_data(as_text=True)),
                                          "username": "john", "password": PW})
        self.c.post("/admin/totp", data={"csrf_token": csrf(self.c.get("/admin/totp").get_data(as_text=True)),
                                         "code": totp.now()})

    def form(self, **kw):
        page = self.c.get("/admin/contacts/new").get_data(as_text=True)
        data = {"csrf_token": csrf(page), "name": "Ann Lee", "phone0_value": "504-555-0123",
                "phone0_label": "mobile", "preferred_channel": "sms", "trust_level": "high", "may_text": "on",
                "user_notes": "Allergic to cats", "instructions": "Be brief", "agent_notes": "",
                "addr0_street": "1 Main St", "addr0_city": "New Orleans", "date0_label": "birthday",
                "date0_date": "03-14"}
        data.update(kw)
        return data

    def test_four_phones_and_emails_with_labels(self):
        form = self.form(phone1_value="504-555-0124", phone1_label="work", phone2_value="504-555-0125",
                         phone2_label="fax", phone3_value="504-555-0126", phone3_label="home",
                         email0_value="Ann@Example.com", email0_label="work", email3_value="ann2@example.com",
                         email3_label="secondary", addr0_label="deliveries", date0_label="spouse birthday",
                         date0_date="3/14/80", date1_label="anniversary", date1_date="06-20-2005")
        r = self.c.post("/admin/contacts/new", data=form)
        self.assertEqual(r.status_code, 302)
        c = C.get(self.db, r.headers["Location"].rsplit("/", 1)[1])
        self.assertEqual([(p["value"][-4:], p["label"]) for p in c["phones"]],
                         [("0123", "mobile"), ("0124", "work"), ("0125", "fax"), ("0126", "home")])
        self.assertEqual([(e["value"], e["label"]) for e in c["emails"]],
                         [("ann@example.com", "work"), ("ann2@example.com", "secondary")])
        self.assertEqual(c["addresses"][0]["label"], "deliveries")
        self.assertEqual([(d["label"], d["date"]) for d in c["dates"]],
                         [("spouse birthday", "1980-03-14"), ("anniversary", "2005-06-20")])
        page = self.c.get(f"/admin/contacts/{c['id']}").get_data(as_text=True)
        self.assertIn('value="03-14-1980"', page)  # shown the American way
        self.assertIn('<option value="spouse birthday" selected>Spouse Birthday</option>', page)
        for gone in ('name="tags"', 'name="phones"', "Organisation", "should address as", "one per line"):
            self.assertNotIn(gone, page)
        self.assertIn("Organization", page)
        self.assertIn("Nickname (may be used by Dante)", page)
        self.assertEqual(page.count('name="phone'), 8)  # four numbers, four labels: no more
        self.assertEqual(page.count('name="email'), 8)

    def test_bad_date_and_tags_kept(self):
        c = C.create(self.db, {"name": "Ann", "tags": ["golf"]}, "admin:john")
        r = self.c.post(f"/admin/contacts/{c['id']}", data=self.form(date0_date="14-03-1980"))
        self.assertEqual(r.status_code, 400)
        page = r.get_data(as_text=True)
        self.assertIn("is not a real date", page)
        self.assertIn('value="14-03-1980"', page)  # typed values kept
        self.assertIn('value="504-555-0123"', page)
        self.assertEqual(self.c.post(f"/admin/contacts/{c['id']}", data=self.form()).status_code, 302)
        self.assertEqual(C.get(self.db, c["id"])["tags"], ["golf"])  # the form no longer touches tags

    def test_create_edit_owner_archive(self):
        r = self.c.post("/admin/contacts/new", data=self.form())
        self.assertEqual(r.status_code, 302)
        cid = r.headers["Location"].rsplit("/", 1)[1]
        c = C.get(self.db, cid)
        self.assertEqual((c["phones"][0], c["trust_level"], c["may_call"], c["dates"][0]["date"]),
                         ({"value": "+15045550123", "label": "mobile"}, "high", False, "--03-14"))
        self.assertEqual(c["addresses"][0]["city"], "New Orleans")
        page = self.c.get(f"/admin/contacts/{cid}").get_data(as_text=True)
        self.assertIn("Allergic to cats", page)
        # John edits Dante's notes; bad input re-renders with the error and keeps the typed values.
        r = self.c.post(f"/admin/contacts/{cid}", data=self.form(agent_notes="edited by John"))
        self.assertEqual(C.get(self.db, cid)["agent_notes"], "edited by John")
        r = self.c.post(f"/admin/contacts/{cid}", data=self.form(phone0_value="12"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("is not a phone number", r.get_data(as_text=True))
        tok = csrf(self.c.get(f"/admin/contacts/{cid}").get_data(as_text=True))
        self.c.post(f"/admin/contacts/{cid}/owner", data={"csrf_token": tok})
        self.assertTrue(C.get(self.db, cid)["is_owner"])
        self.assertIn("OWNER", self.c.get("/admin/contacts").get_data(as_text=True))
        self.c.post(f"/admin/contacts/{cid}/archive", data={"csrf_token": tok})
        self.assertIsNone(C.get(self.db, cid)["archived_at"])  # owner can't be archived
        self.c.post(f"/admin/contacts/{cid}/unowner", data={"csrf_token": tok})
        self.c.post(f"/admin/contacts/{cid}/archive", data={"csrf_token": tok})
        self.assertIsNotNone(C.get(self.db, cid, include_archived=True)["archived_at"])
        self.assertIn("Ann Lee", self.c.get("/admin/contacts?archived=1").get_data(as_text=True))
        self.assertIn("contact.owner", self.c.get("/admin/audit").get_data(as_text=True))

    def test_csrf_required(self):
        r = self.c.post("/admin/contacts/new", data={k: v for k, v in self.form().items() if k != "csrf_token"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM contacts")["c"], 0)
