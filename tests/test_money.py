"""Money in the CRM (v0.35.0): amounts due, payments, balances, changes, export, and keeping it private."""
import csv
import io
from unittest import mock

from agentline_bridge import call_questions as Q, contacts as C, gatekeeper as G, money as M, outgoing_calls as OC, settings as S
from agentline_bridge import clients as K
from agentline_bridge.mcp import McpHandler
from tests.test_clients import ME, Base


class MoneyBase(Base):
    def due(self, amount, due=None, who=None, **kw):
        return M.add(self.db, self.cfg, (who or self.al)["id"], "due", {"amount": amount, "due": due, **kw}, ME)

    def paid(self, amount, who=None, **kw):
        return M.add(self.db, self.cfg, (who or self.al)["id"], "paid", {"amount": amount, **kw}, ME)

    def acc(self, who=None):
        return M.account(self.db, self.cfg, (who or self.al)["id"])

    def tools(self):
        return {t["name"] for t in McpHandler(self.cfg, self.db, None).tools()}


class Amounts(MoneyBase):
    def test_reading_amounts(self):
        for raw, want in (("250", 25000), ("$1,250.50", 125050), (" 0.5 ", None), ("0.05", 5), (19.99, 1999), (1200, 120000), ("1200.5", 120050)):
            if want:
                self.assertEqual(M.cents(raw), want, raw)
        for bad in ("", None, "0", "-5", "abc", "1,20", "12.345", "1e5", True, "99999999999", "20 dollars", float("nan")):
            with self.assertRaises(C.ContactError, msg=repr(bad)):
                M.cents(bad)
        self.assertEqual([M.dollars(n) for n in (5, 120000, 125050, -300)], ["$0.05", "$1,200", "$1,250.50", "$3"])

    def test_balance_and_overdue(self):
        self.due("600", self.day(-10)); self.due("400", self.day(5)); self.due("100")
        self.assertEqual({k: self.acc()[k] for k in ("balance", "overdue", "since", "next_due")},
                         {"balance": 110000, "overdue": 60000, "since": self.day(-10), "next_due": self.day(5)})
        self.paid("250")                              # covers the oldest first
        self.assertEqual((self.acc()["balance"], self.acc()["overdue"]), (85000, 35000))
        self.paid("350")
        self.assertEqual((self.acc()["overdue"], self.acc()["since"]), (0, None))
        self.paid("600")
        self.assertEqual(self.acc()["balance"], -10000)
        self.assertIn("Paid $100 ahead", self.page(self.al))

    def test_due_today_is_not_overdue(self):
        self.due("50", self.day(0))
        self.assertEqual(self.acc()["overdue"], 0)

    def test_refused(self):
        for kind, f in (("due", {"amount": "5", "due": "soon"}), ("paid", {"amount": "5", "day": self.day(1)}), ("paid", {"amount": "5", "method": "bitcoin"}),
                        ("paid", {"amount": "5", "what": "card 4111 1111 1111 1111"}), ("paid", {"amount": "5", "what": "acct 000123456789"}),
                        ("due", {"amount": "5", "invoice": "4111111111111111"}), ("gift", {"amount": "5"})):
            with self.assertRaises(C.ContactError, msg=str(f)):
                M.add(self.db, self.cfg, self.al["id"], kind, f, ME)
        self.assertEqual(self.paid("5", what="check 10442")["what"], "check 10442")
        self.assertEqual(self.due("5", invoice="INV-2026122801")["invoice"], "INV-2026122801")

    def test_changes_are_kept(self):
        e = self.paid("200", method="check")
        M.change(self.db, self.cfg, e["id"], {"amount": "250", "day": e["day"], "method": "check"}, ME)
        M.change(self.db, self.cfg, e["id"], {"amount": "250", "day": e["day"], "method": "check"}, ME)   # nothing changed
        M.void(self.db, e["id"], ME)
        self.assertEqual(self.acc()["count"], 0)
        with self.assertRaises(C.ContactError):
            M.change(self.db, self.cfg, e["id"], {"amount": "1"}, ME)
        M.void(self.db, e["id"], ME, False)
        self.assertEqual(self.acc()["paid"], 25000)
        h = M.history(self.db, M.entry(self.db, e["id"]))
        self.assertEqual([x["action"] for x in h], ["unvoid", "void", "change"])
        self.assertEqual([x["was"] for x in h], [{}, {}, {"cents": 20000}])
        self.assertIn("amount $200", self.text(f"/crm/money/{e['id']}"))


class Screens(MoneyBase):
    def test_add_change_void(self):
        u = f"/crm/people/{self.al['id']}/money"
        form = dict(amount="1,200", what="Walnut table", when="date", due=self.day(-3), day=self.day(-20), once="a" * 32)
        for _ in range(2):                            # sent twice, saved once
            self.assertEqual(self.post(u + "/due", **form).status_code, 302)
        self.assertEqual(self.acc()["balance"], 120000)
        self.post(u + "/paid", amount="200", method="cash", day=self.day())
        p = self.text(u)
        for t in ("$1,000", "overdue", "Walnut table", "Cash", "−$200"):
            self.assertIn(t, p)
        self.assertIn("Owes $1,000", self.page(self.al))
        self.assertIn("$1,000 overdue", self.text("/crm/"))
        for t in ("Payment: $200", "Amount due: $1,200"):
            self.assertIn(t, self.page(self.al, "/activity"))
        e = M.entries(self.db, self.al["id"])[0]
        self.assertIn("All of it: $1,000", self.text(u + "/paid"))
        self.post(f"/crm/money/{e['id']}", amount="300", method="zelle", day=self.day())
        self.assertEqual(self.acc()["balance"], 90000)
        self.post(f"/crm/money/{e['id']}/void")
        self.assertEqual(self.acc()["balance"], 120000)
        self.assertIn("1 voided", self.text(u))
        self.assertIn("Count it again", self.text(f"/crm/money/{e['id']}"))
        self.post(f"/crm/money/{e['id']}/unvoid")
        self.assertEqual(self.acc()["balance"], 90000)

    def test_mistakes_keep_what_was_typed(self):
        u = f"/crm/people/{self.al['id']}/money/due"
        for f in (dict(amount="lots", what="Table <b>", when="none"), dict(amount="5", what="Table <b>", when="date", due="")):
            r = self.post(u, day=self.day(), **f)
            self.assertEqual(r.status_code, 400)
            self.assertIn("Table &lt;b&gt;", r.get_data(as_text=True))
        self.assertEqual(self.acc()["count"], 0)

    def test_money_screen_and_removed_people(self):
        self.assertIn("Keep track", self.text("/crm/money"))
        bo = self.add("Bo Reed", "+15045550112")
        self.due("50"); self.due("900", self.day(-1), bo); self.paid("20", bo)
        C.set_archived(self.db, bo["id"], True, ME)
        o = M.overview(self.db, self.cfg)
        self.assertEqual((o["total"], o["overdue"], o["month"], o["year"], [p["name"] for p in o["owing"]]), (93000, 88000, 2000, 2000, ["Bo Reed", "Al Turner"]))
        p = self.text("/crm/money")
        for t in ("$930", "$880 overdue", "Removed from your list", "Latest payments"):
            self.assertIn(t, p)

    def test_export(self):
        al = C.update(self.db, self.al["id"], {"organisation": "=Turner+Co"}, ME, country_code="1")
        self.due("1200.5", what="=1+1", day="2025-03-04"); gone = self.paid("77"); M.void(self.db, gone["id"], ME); self.paid("20", method="check")
        r = self.c.get("/crm/money/export")
        self.assertIn("attachment", r.headers["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(r.get_data().decode("utf-8-sig"))))
        self.assertEqual([(x["Type"], x["Amount due"], x["Payment"], x["How paid"]) for x in rows], [("Amount due", "1200.50", "", ""), ("Payment", "", "20.00", "Check")])
        self.assertEqual((rows[0]["For or note"], rows[0]["Company"]), ("'=1+1", "'=Turner+Co"))
        self.assertEqual(len(self.c.get("/crm/money/export?year=2025").get_data(as_text=True).strip().splitlines()), 2)
        self.assertEqual(self.c.get("/crm/money/export?year=x").status_code, 404)

    def test_signed_out(self):
        e, out = self.due("5"), self.browser()
        for u in ("/crm/money", "/crm/money/export", f"/crm/money/{e['id']}", f"/crm/people/{self.al['id']}/money"):
            self.assertEqual(out.get(u).status_code, 302, u)

    def test_personal_contacts(self):
        pal = self.add("Pat Pal", "+15045550131", kind="personal")
        self.assertNotIn("Amounts due and payments", self.page(pal))
        self.assertIn(f"/crm/people/{pal['id']}/money", self.page(pal))
        self.due("5", who=pal)
        self.assertIn("Owes $5", self.page(pal))

    def test_merging_brings_the_money(self):
        b = self.add("AL TURNER", "+15045550141")
        self.due("100"); self.due("50", who=b)
        K.merge(self.db, self.cfg, self.al["id"], b["id"], ME)
        self.assertEqual(self.acc()["balance"], 15000)


class Assistant(MoneyBase):
    MONEY = {"get_money", "record_money", "void_money_entry"}

    def test_off_until_the_owner_says_so(self):
        self.due("5")
        pay = dict(contact_id=self.al["id"], type="payment", amount=1)
        def allowed():
            """What each tool does now; the list of tools never changes, so no connector refresh is needed."""
            self.assertEqual(self.tools() & self.MONEY, self.MONEY)
            look, add = self.tool("get_money"), self.tool("record_money", **pay, again=True)
            return not look.get("isError"), not add.get("isError")
        self.assertNotIn("amount due", str(self.tool("get_activity", id=self.al["id"])))
        self.assertEqual(allowed(), (False, False))
        no = str(self.tool("get_money", contact_id=self.al["id"]))
        self.assertIn("More > Settings", no)
        self.assertNotIn("5.0", no)
        self.assertTrue(self.tool("void_money_entry", entry_id=1)["isError"])
        self.assertEqual(self.acc()["count"], 1)
        self.post("/crm/settings", name="assistant_money", value="read")
        self.assertEqual(allowed(), (True, False))
        self.assertIn("amount due", str(self.tool("get_activity", id=self.al["id"])))
        self.post("/crm/settings", name="assistant_money", value="write")
        self.assertEqual(allowed(), (True, True))
        self.cfg.dante_contacts_access = "read"
        self.assertEqual(allowed(), (True, False))
        self.cfg.dante_contacts_access = "off"
        self.assertEqual(allowed(), (False, False))
        self.assertIn("assistant_money", S.IN_CRM)

    def test_recording(self):
        self.cfg.assistant_money = "write"
        mine = self.due("600", self.day(-1))
        args = dict(contact_id=self.al["id"], type="payment", amount=200, method="check")
        r = self.tool("record_money", **args)
        self.assertEqual((r["status"], r["balance"], r["overdue"]), ("recorded", 400, 400))
        self.assertEqual(self.tool("record_money", **args)["status"], "already_recorded")
        self.assertEqual(self.tool("record_money", **args, again=True)["balance"], 200)
        self.assertIn("from Dante", self.text(f"/crm/people/{self.al['id']}/money"))
        self.assertEqual(self.tool("void_money_entry", entry_id=r["entry"]["entryId"])["balance"], 400)
        self.assertTrue(self.tool("void_money_entry", entry_id=mine["id"])["isError"])
        self.assertEqual(self.tool("get_money")["owing"][0]["balance"], 400)
        self.assertEqual(len(self.tool("get_money", contact_id=self.al["id"])["entries"]), 3)
        for bad in (dict(type="gift"), dict(amount="lots"), dict(contact_id="ct_no")):
            self.assertTrue(self.tool("record_money", **{**args, **bad})["isError"], bad)

    def test_what_counts_as_money(self):
        self.due("640"); self.paid("40")
        says = lambda t, **k: M.mentions(self.db, self.cfg, t, **k)
        self.assertFalse(says("You owe $600"))        # the assistant can't see money: nothing changes for its texts
        self.cfg.assistant_money = "read"
        for t in ("You owe us a bit", "It is $600.", "It's $ 640.00", "600 dollars please", "Your payment is late", "The balance is small"):
            self.assertTrue(says(t), t)
        for t in ("The table would be $950", "See you at 6:40", "Room 600", "Call me at 504-555-0600"):
            self.assertFalse(says(t), t)
        self.assertFalse(says("Can he send the invoice?", voice=True))
        self.assertTrue(says("He is overdue", voice=True))

    def test_texts_wait_and_the_voice_is_not_told(self):
        self.cfg.assistant_money, self.cfg.agentline_api_key, self.cfg.outgoing_calls_enabled = "read", "k", True
        C.update(self.db, self.al["id"], {"trust_level": "normal", "may_text": True}, ME)
        self.due("600")
        send = lambda b: G.dante_send(self.db, self.cfg, to=None, contact_id=self.al["id"], body=b)
        r = send("Hi Al, $600 is still open.")
        self.assertEqual(r["status"], "held")
        self.assertIn("mentions money", r["detail"])
        with mock.patch.object(G, "send_outbox_row", return_value="sent"):
            self.assertEqual(send("Hi Al, see you Friday.")["status"], "sent")
        with self.assertRaises(OC.CallRefused) as x:
            OC.place_call(self.db, self.cfg, contact_id=self.al["id"], purpose="ask for the $600")
        self.assertEqual(x.exception.code, "money")
        row = {"contact_id": self.al["id"]}
        self.assertTrue(any("owes" in w for w in Q.check_answer(self.db, self.cfg, row, "You owe $600")))
        self.assertFalse(any("owes" in w for w in Q.check_answer(self.db, self.cfg, row, "Yes, Friday works")))
