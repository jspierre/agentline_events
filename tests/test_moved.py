"""After the move to AgenticFlowz this address only shows the way there (moved.py, v0.39.3)."""
import tests.test_crm as TC

LINK = "https://new.example/crm/setup?key=abcdefghijklmnopqrstuvwx"
PHONE = {"User-Agent": "Mozilla/5.0 (Linux; Android 15)"}


class Moved(TC.CrmBase):
    def setUp(self):
        super().setUp()
        self.set_up()
        self.cfg.moved_to, self.cfg.moved_link = "https://new.example", LINK

    def test_signed_in_gets_one_button_into_chrome(self):
        for path in ("/crm/", "/crm/people", "/crm/money", "/crm/signin"):
            r = self.c.get(path, headers=PHONE)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("intent://new.example/crm/setup?key=abcdefghijklmnopqrstuvwx#Intent;scheme=https;package=com.android.chrome;", r.text)
            self.assertIn("here%3D1", r.text)
        self.assertIn(f'href="{LINK}"', self.c.get("/crm/").text)                 # not a phone: the link itself
        self.assertEqual(self.c.get("/admin/").headers["Location"], "/crm/")

    def test_nobody_else_gets_the_link(self):
        c = self.browser()
        for path in ("/crm/", "/crm/people", "/crm/signin", "/crm/setup"):
            r = c.get(path, headers=PHONE)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("setup?key", r.text)
        self.assertIn("Continue", c.get("/crm/").text)
        self.assertEqual(self.sign_in(c).status_code, 200)                         # the fingerprint still opens it
        self.assertIn(LINK, c.get("/crm/").text)

    def test_calls_texts_and_the_assistant_are_turned_away(self):
        for r in (self.c.post("/webhooks/agentline", json={}), self.c.post("/mcp", json={}), self.c.get("/mcp"), self.c.post("/oauth/token"),
                  self.c.post("/crm/people/new", data={"first_name": "x"}), self.c.get("/.well-known/oauth-protected-resource")):
            self.assertEqual(r.status_code, 503)
        self.assertEqual(self.c.get("/health").status_code, 200)

    def test_off_nothing_changes(self):
        self.cfg.moved_to = ""
        self.assertIn("Today", self.c.get("/crm/").text)
        self.assertNotEqual(self.c.post("/mcp", json={}).status_code, 503)
