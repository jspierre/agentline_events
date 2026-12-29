"""Jobs and the owner's own fields in the CRM (v0.37.0)."""
import json

from agentline_bridge import clients as K, contacts as C, jobs as J, money as M, settings as S
from tests.test_clients import ME, Base


class Jobs(Base):
    def job(self, name="Walnut table", who=None, **kw):
        return J.add(self.db, self.cfg, (who or self.al)["id"], {"name": name, **kw}, ME)

    def test_screens(self):
        u = f"/crm/people/{self.al['id']}/job"
        form = dict(name="Walnut table", amount="1,200", status="quoted", due=self.day(-1), note="Matte\nfinish", once="b" * 32)
        for _ in range(2):                             # sent twice, saved once
            self.assertEqual(self.post(u, **form).status_code, 302)
        (j,) = J.listed(self.db)
        self.assertEqual((j["cents"], j["note"]), (120000, "Matte\nfinish"))
        p = self.page(self.al)
        for t in ("Walnut table", "$1,200", "was due Yesterday", "Job: quoted"):
            self.assertIn(t, p)
        self.assertIn("1 job past the date", self.text("/crm/"))
        self.assertIn("Al Turner", self.text("/crm/jobs"))
        due = self.text(f"/crm/people/{self.al['id']}/money/due?job={j['id']}")
        self.assertIn('value="1,200"', due); self.assertIn('value="Walnut table"', due)
        self.post(f"/crm/jobs/{j['id']}", **{**form, "status": "done", "amount": ""})
        self.assertEqual((J.listed(self.db), J.get(self.db, j["id"])["cents"]), ([], None))
        self.assertIn("1 finished", self.page(self.al))
        self.assertNotIn("past the date", self.text("/crm/"))
        self.assertEqual([h["status"] for h in J.history(self.db, j["id"])], ["done", "quoted"])
        self.post(f"/crm/jobs/{j['id']}/remove")
        self.assertNotIn("Walnut table", self.page(self.al))
        self.assertIn("Bring it back", self.text(f"/crm/jobs/{j['id']}"))
        self.post(f"/crm/jobs/{j['id']}/restore")
        self.assertIn("Walnut table", self.page(self.al))

    def test_refused_and_typed_text_kept(self):
        r = self.post(f"/crm/people/{self.al['id']}/job", name="Oak <b>shelf", amount="lots", status="agreed")
        t = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Oak &lt;b&gt;shelf", t); self.assertIn('value="lots"', t)
        for bad in ({"name": ""}, {"status": "won"}, {"due": "soon"}, {"note": "card 4111 1111 1111 1111"}, {"amount": "-5"}):
            with self.assertRaises(C.ContactError, msg=str(bad)):
                self.job(**bad)
        other = self.add("Bo Reed")
        j = self.job(amount="900", who=other)
        self.assertNotIn('value="900"', self.text(f"/crm/people/{self.al['id']}/money/due?job={j['id']}"))
        self.assertEqual(self.app_get(f"/crm/jobs/{j['id'] + 50}"), 404)

    def app_get(self, path):
        return self.c.get(path).status_code

    def test_assistant_and_private_values(self):
        self.job(amount="1200")
        self.assertNotIn("1200", json.dumps(self.tool("list_jobs")))
        got = self.tool("save_job", contact_id=self.al["id"], name="Oak shelf", amount=300)
        self.assertTrue(got["isError"]); self.assertIn("not allowed", json.dumps(got))
        j = self.tool("save_job", contact_id=self.al["id"], name="Oak shelf", status="agreed")["job"]
        self.assertTrue(self.tool("save_job", contact_id=self.al["id"], name="oak  Shelf")["isError"])          # said twice
        S.put(self.cfg, self.db, "assistant_money", "write", "t")
        self.assertEqual(self.tool("save_job", job_id=j["jobId"], amount=300.5, status="in_progress")["job"]["amount"], 300.5)
        self.tool("save_job", job_id=j["jobId"], due=self.day(3))
        self.assertEqual({k: J.get(self.db, j["jobId"])[k] for k in ("cents", "status", "due", "name")},
                         {"cents": 30050, "status": "in_progress", "due": self.day(3), "name": "Oak shelf"})
        self.assertEqual(self.tool("list_jobs", contact_id=self.al["id"])["jobs"][0]["amount"], 300.5)
        self.assertIn("in_progress", json.dumps(self.tool("get_activity", id=self.al["id"])))
        self.assertTrue(M.mentions(self.db, self.cfg, "It comes to $1,200"))
        self.assertFalse(M.mentions(self.db, self.cfg, "It comes to $77"))
        self.assertTrue(self.tool("save_job", job_id=999, status="done")["isError"])
        self.cfg.dante_contacts_access = "read"
        self.assertTrue(self.tool("save_job", job_id=j["jobId"], status="done")["isError"])

    def test_merge_brings_jobs_and_fields(self):
        C.set_own_names(self.db, ["Gate code", "Wood"])
        bo = self.add("Al Turner Jr", own={"1": "1234", "2": "Oak"})
        C.update(self.db, self.al["id"], {"own": {"2": "Walnut"}}, ME)
        self.job(who=bo)
        K.merge(self.db, self.cfg, self.al["id"], bo["id"], ME)
        self.assertEqual(len(J.listed(self.db, self.al["id"])), 1)
        self.assertEqual(self.get(self.al)["own"], {"1": "1234", "2": "Walnut"})


class OwnFields(Base):
    def test_named_filled_renamed_hidden(self):
        self.assertIn("Your own fields", self.text("/crm/settings"))
        self.post("/crm/fields", name1="Gate code", name2="Favorite wood")
        self.assertIn("Gate code", self.text(f"/crm/people/{self.al['id']}/edit"))
        edit = dict(first_name="Al", last_name="Turner", phone0="5045550111", is_business="1", tidy="1")
        self.post(f"/crm/people/{self.al['id']}/edit", own1="1234 #", own2="Walnut", **edit)
        self.assertIn("1234 #", self.page(self.al))
        self.assertIn("Al Turner", self.text("/crm/people?part=1&q=walnut"))
        self.post("/crm/fields", name1="", name2="Wood")
        p = self.page(self.al)
        self.assertNotIn("1234 #", p); self.assertIn("Wood", p); self.assertIn("Walnut", p)
        self.post(f"/crm/people/{self.al['id']}/edit", own2="Oak", **edit)
        self.assertEqual(self.get(self.al)["own"], {"1": "1234 #", "2": "Oak"})
        r = self.post("/crm/fields", name1="Wood", name2="wood")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(C.own_names(self.db), {"2": "Wood"})

    def test_assistant(self):
        self.assertTrue(self.tool("update_contact", id=self.al["id"], own_fields={"Wood": "Oak"})["isError"])
        C.set_own_names(self.db, ["Gate code", "Wood"])
        self.assertEqual(self.tool("get_contact", id=self.al["id"])["contact"]["own_fields"], {"Gate code": None, "Wood": None})
        self.tool("update_contact", id=self.al["id"], own_fields={"gate code": "99"})
        got = self.tool("update_contact", id=self.al["id"], own_fields={"Wood": "Oak"})["updated"]
        self.assertEqual(got["own_fields"], {"Gate code": "99", "Wood": "Oak"})
        self.assertNotIn("own", got)
        self.tool("update_contact", id=self.al["id"], own_fields={"Gate code": None})
        self.assertEqual(self.get(self.al)["own"], {"2": "Oak"})
        self.assertEqual(self.tool("create_contact", name="Cy Fox", own_fields={"Wood": "Ash"})["created"]["own_fields"]["Wood"], "Ash")
