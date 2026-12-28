"""Names, tidying and adding a list (John, 2026-12-28, v0.33.0)."""
import unittest

from agentline_bridge import contacts as C, outgoing_scripts as OS, settings as S, tidy as T
import tests.test_gatekeeper as TG
from tests.test_outgoing_calls import ANN, NEW, CallBase


class Tidy(unittest.TestCase):
    def test_names(self):
        for raw, want in (("al turner", "Al Turner"), ("MARY O'BRIEN-SMITH", "Mary O'Brien-Smith"), ("AL", "Al"),
                          ("DeShawn", "DeShawn"), ("mcdonald", "McDonald"), ("McDonald", "McDonald"), ("TJ", "TJ"),
                          ("john smith iii", "John Smith III"), ("  al   turner ", "Al Turner"), ("d'angelo", "D'Angelo"),
                          ("josé núñez", "José Núñez"), ("+1 504-555-0101", "+1 504-555-0101"), (None, None), ("", "")):
            self.assertEqual(T.name(raw), want)

    def test_companies(self):
        for raw, want in (("turner woodworks llc", "Turner Woodworks LLC"), ("WOODCRAFT OF SAN ANTONIO", "Woodcraft of San Antonio"),
                          ("eBay", "eBay"), ("IBM", "IBM"), ("the home depot", "The Home Depot"), ("bob's bbq", "Bob's BBQ")):
            self.assertEqual(T.company(raw), want)

    def test_addresses(self):
        a = T.address({"street": "123 n main st apt 4b", "city": "san antonio", "region": "texas", "postal_code": "782051234",
                       "country": None, "label": None})
        self.assertEqual((a["street"], a["city"], a["region"], a["postal_code"]),
                         ("123 N Main St Apt 4B", "San Antonio", "TX", "78205-1234"))
        self.assertEqual(T.street("PO BOX 12"), "PO Box 12")
        self.assertEqual(T.street("400 e 5th st"), "400 E 5th St")
        self.assertEqual(T.street("1604 FM 78"), "1604 FM 78")
        self.assertEqual(T.address({"region": "nl", "country": "canada"})["region"], "nl")

    def test_split(self):
        for raw, want in (("Al Turner", (None, "Al", "Turner", None)), ("Mr. Al Turner Jr", ("Mr.", "Al", "Turner", "Jr.")),
                          ("Turner, Al", (None, "Al", "Turner", None)), ("Miss Tina", ("Miss", "Tina", None, None)),
                          ("Mr. Turner", ("Mr.", None, "Turner", None)), ("Marissa", (None, "Marissa", None, None)),
                          ("Ana de la Cruz", (None, "Ana", "de la Cruz", None)), ("+1 504-555-0101", (None,) * 4),
                          ("Al Turner, Jr.", (None, "Al", "Turner", "Jr."))):
            p = T.split(raw)
            self.assertEqual((p["title"], p["first_name"], p["last_name"], p["suffix"]), want, raw)


class Names(CallBase):
    def make(self, **kw):
        return C.create(self.db, {"phones": [NEW], **kw}, "admin:john")

    def test_full_name_is_split_and_tidied(self):
        c = self.make(name="mr. al turner")
        self.assertEqual((c["name"], c["title"], c["first_name"], c["last_name"]), ("Al Turner", "Mr.", "Al", "Turner"))

    def test_parts_make_the_name(self):
        c = self.make(first_name="al", last_name="turner", organisation="turner woodworks llc")
        self.assertEqual((c["name"], c["organisation"]), ("Al Turner", "Turner Woodworks LLC"))
        c = C.update(self.db, c["id"], {"last_name": "Reed"}, "admin:john")
        self.assertEqual((c["name"], c["first_name"]), ("Al Reed", "Al"))
        c = C.update(self.db, c["id"], {"name": "Sam Hill"}, "dante")
        self.assertEqual((c["first_name"], c["last_name"]), ("Sam", "Hill"))
        c = C.update(self.db, c["id"], {"first_name": None}, "admin:john")
        self.assertEqual(c["name"], "Hill")
        with self.assertRaises(C.ContactError):
            C.update(self.db, c["id"], {"first_name": "", "last_name": ""}, "admin:john")

    def test_new_name_with_a_title(self):
        c = self.make(name="Al Turner")
        c = C.update(self.db, c["id"], {"name": "sam hill", "title": "dr"}, "admin:john")
        self.assertEqual((c["name"], c["title"], c["first_name"], c["last_name"]), ("Sam Hill", "Dr.", "Sam", "Hill"))
        c = C.update(self.db, c["id"], {"title": "Mr."}, "admin:john")
        self.assertEqual((c["name"], c["title"]), ("Sam Hill", "Mr."))
        c = C.update(self.db, c["id"], {"name": "Ann Shop", "is_company": False}, "admin:john")
        self.assertEqual((c["is_company"], c["first_name"]), (False, "Ann"))

    def test_same_name_again_keeps_the_parts(self):
        c = self.make(first_name="Mary Ann", last_name="Lee")
        c = C.update(self.db, c["id"], {"name": "Mary Ann Lee", "organisation": "X"}, "admin:john")
        self.assertEqual((c["first_name"], c["last_name"]), ("Mary Ann", "Lee"))

    def test_company(self):
        c = self.make(name="woodcraft of san antonio")
        self.assertEqual((c["name"], c["is_company"], c["first_name"]), ("Woodcraft of San Antonio", True, None))
        c = C.update(self.db, c["id"], {"is_company": False, "first_name": "Brian"}, "admin:john")
        self.assertEqual((c["name"], c["is_company"]), ("Brian", False))

    def test_keep_typed(self):
        c = self.make(first_name="danah", last_name="boyd", keep_typed=True)
        self.assertEqual(c["name"], "danah boyd")
        self.assertEqual(C.update(self.db, c["id"], {"last_name": "smith"}, "admin:john")["name"], "danah smith")

    def test_what_the_voice_says(self):
        c = self.make(first_name="Al", last_name="Turner", title="Mr.")
        hello = lambda: OS.opening_words(self.cfg, self.db, C.get(self.db, c["id"]))
        self.assertTrue(hello().startswith("Hi Al, "), hello())
        C.update(self.db, c["id"], {"call_style": "title"}, "admin:john")
        self.assertTrue(hello().startswith("Hi Mr. Turner, "), hello())
        C.update(self.db, c["id"], {"call_style": "custom", "nickname": "Big Al"}, "admin:john")
        self.assertTrue(hello().startswith("Hi Big Al, "))
        C.update(self.db, c["id"], {"call_style": "title", "say_as": "Mister Ternur"}, "admin:john")
        self.assertTrue(hello().startswith("Hi Mister Ternur, "))
        self.place(contact_id=c["id"])
        self.assertIn('Al Turner (address them as "Mr. Turner", said "Mister Ternur")',
                      OS.render(self.cfg, self.db, OS.current(self.db), C.get(self.db, c["id"]), "x", "y"))
        self.assertEqual(self.tool("get_contact", id=c["id"])["structuredContent"]["contact"]["call_them"], "Mr. Turner")

    def test_title_style_without_a_title(self):
        c = self.make(first_name="Al", last_name="Turner", call_style="title")
        self.assertEqual(C.call_name(c), "Al")

    def test_kind(self):
        self.assertEqual(self.make(name="Al", kind="personal")["kind"], "personal")
        with self.assertRaises(C.ContactError):
            C.create(self.db, {"name": "B", "kind": "friend"}, "admin:john")

    def test_owner_only_flags(self):
        c = self.make(name="Al")
        self.assertTrue(self.tool("update_contact", id=c["id"], name_checked=True)["isError"])


class AddList(CallBase):
    PEOPLE = [{"name": "bob smith", "phones": [NEW]}, {"first_name": "Cy", "phones": [TG.STRANGER], "kind": "business"},
              {"name": "Dup", "phones": [ANN]}, {"name": "Bad", "phones": ["12"]}, {"phones": []}]

    def add(self):
        return self.tool("add_contacts", contacts=self.PEOPLE)["structuredContent"]

    def notices(self):
        return " ".join(r["body"] for r in self.outbox("admin_notice"))

    def test_list_with_one_notice_and_one_undo(self):
        S.put(self.cfg, self.db, "auto_contacts", True, "test")
        r = self.add()
        self.assertEqual((r["added"], r["allowed"]), (2, 2), r)
        self.assertEqual([p["status"] for p in r["people"]], ["allowed", "allowed", "not_added", "not_added", "not_added"])
        self.assertEqual(self.contact(NEW)["name"], "Bob Smith")
        self.assertEqual(self.notices().count("Reply NO"), 1)
        self.assertIn("2 people were added", self.notices())
        code = self.db.one("SELECT code FROM contact_grants")["code"]
        self.text_in(TG.OWNER, f"NO {code}")
        for n in (NEW, TG.STRANGER):
            c = self.contact(n)
            self.assertEqual((c["status"], c["may_call"], c["may_text"]), ("pending", False, False))
        self.assertIn("2 people", " ".join(r["body"] for r in self.outbox("admin_reply")))
        self.text_in(TG.OWNER, f"NO {code}")
        self.assertIn("Already undone", self.outbox("admin_reply")[-1]["body"])

    def test_list_limit_is_its_own(self):
        S.put(self.cfg, self.db, "auto_contacts", True, "test")
        self.cfg.auto_contacts_per_day, self.cfg.auto_contacts_batch_per_day = 1, 1
        self.assertEqual(self.add()["allowed"], 1)
        self.assertEqual(self.tool("create_contact", name="Zed")["structuredContent"]["status"], "allowed")

    def test_off_waits_for_approval(self):
        r = self.add()
        self.assertEqual((r["added"], r["allowed"]), (2, 0))
        self.assertEqual(self.contact(NEW)["status"], "pending")
        self.assertEqual(self.notices(), "")

    def test_size(self):
        self.assertTrue(self.tool("add_contacts", contacts=[])["isError"])
        self.assertTrue(self.tool("add_contacts", contacts=[{"name": "x"}] * 51)["isError"])
