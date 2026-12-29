"""Photos and files in the CRM (v0.39.0)."""
import io
import json
import os
import time
from unittest import mock

from agentline_bridge import clients as K, files as F, jobs as J
from tests.test_clients import ME, Base

JPG = b"\xff\xd8\xff\xe0" + b"j" * 500


class Files(Base):
    def setUp(self):
        super().setUp()
        self.cfg.backup_dir = os.path.join(self.tmp.name, "b")
        self.u = f"/crm/people/{self.al['id']}/files"

    def send(self, data=JPG, name="IMG 1.jpg", **kw):
        return self.post(self.u, files=(io.BytesIO(data), name), content_type="multipart/form-data", **kw)

    def one(self, **kw):
        return F.add(self.db, self.cfg, self.al["id"], io.BytesIO(kw.pop("data", JPG)), kw.pop("name", "a.jpg"), ME, **kw)

    def disk(self):
        return sorted(os.listdir(F.folder(self.cfg))) if os.path.isdir(F.folder(self.cfg)) else []

    def test_photo_saved_shown_described_removed_erased(self):
        r = self.send(js="1", once="o" * 24, thumb=(io.BytesIO(JPG + b"small"), "t.jpg"))
        self.assertEqual((r.status_code, r.get_json()["ok"]), (200, True))
        self.send(js="1", once="o" * 24)               # a retry
        (f,) = F.listed(self.db, self.al["id"])
        self.assertEqual((f["mime"], f["thumb"], f["name"]), ("image/jpeg", True, "IMG 1.jpg"))
        self.assertEqual(len(self.disk()), 2)
        self.assertEqual(os.stat(F.path(self.cfg, f)).st_mode & 0o777, 0o600)
        show, small, down = (self.c.get(f"/crm/files/{f['id']}/{h}") for h in ("show", "small", "download"))
        self.assertEqual((show.data, small.data, down.data), (JPG, JPG + b"small", JPG))
        self.assertEqual((show.mimetype, show.headers["Cache-Control"]), ("image/jpeg", "no-store"))
        self.assertIn("attachment", down.headers["Content-Disposition"])
        for p in (self.page(self.al), self.text(self.u)):
            self.assertIn(f"/crm/files/{f['id']}/small", p)
        self.assertIn("1 photo", self.page(self.al, "/activity"))
        j = J.add(self.db, self.cfg, self.al["id"], {"name": "Table"}, ME)
        self.post(f"/crm/files/{f['id']}", caption="Before <sanding>", job=str(j["id"]))
        self.assertIn("Before &lt;sanding&gt;", self.c.get(f"/crm/files/{f['id']}").get_data(as_text=True))
        self.assertIn(f"/crm/files/{f['id']}/small", self.text(f"/crm/jobs/{j['id']}"))
        self.post(f"/crm/files/{f['id']}/remove")
        self.assertNotIn(f"/files/{f['id']}/small", self.page(self.al)); self.assertIn("1 removed", self.text(self.u))
        self.assertEqual(F.clean_up(self.db, self.cfg), 0)
        self.post(f"/crm/files/{f['id']}/restore")
        self.assertEqual(F.count(self.db, self.al["id"]), 1)
        F.remove(self.db, f["id"])
        self.db.execute("UPDATE crm_files SET removed_at=?", (int(time.time()) - 31 * 86400,))
        self.assertEqual((F.clean_up(self.db, self.cfg), self.disk()), (1, []))
        self.assertEqual(self.c.get(f"/crm/files/{f['id']}/show").status_code, 404)

    def test_anything_else_is_only_downloaded(self):
        for data, name in ((b"<script>alert(1)</script>", "x.jpg"), (b"<svg onload=alert(1)>", "../../etc/x.svg"), (b"%PDF-1.7", "quote.pdf")):
            self.assertEqual(self.send(data, name).status_code, 302)
        rows = F.listed(self.db, self.al["id"])
        self.assertEqual({r["name"] for r in rows}, {"x.jpg", "x.svg", "quote.pdf"})
        for r in rows:
            self.assertIsNone(r["mime"])
            self.assertEqual(self.c.get(f"/crm/files/{r['id']}/show").status_code, 404)
            d = self.c.get(f"/crm/files/{r['id']}/download")
            d.close()
            self.assertEqual((d.mimetype, d.headers["X-Content-Type-Options"]), ("application/octet-stream", "nosniff"))
            self.assertTrue(d.headers["Content-Disposition"].startswith("attachment"))

    def test_refused_leaves_nothing_behind(self):
        self.assertEqual(self.send(b"", js="1").status_code, 400)
        with mock.patch.object(F, "MOST", 1000):
            self.assertIn("larger", self.send(JPG * 3, js="1").get_json()["error"])
        with mock.patch.object(F.shutil, "disk_usage", return_value=mock.Mock(free=10)):
            self.assertIn("out of space", self.send(js="1").get_json()["error"])
        bo = self.add("Bo Reed")
        other = J.add(self.db, self.cfg, bo["id"], {"name": "Shelf"}, ME)
        self.assertEqual(self.send(js="1", job=str(other["id"])).status_code, 400)
        with mock.patch.object(self.db, "execute", side_effect=RuntimeError("db")), self.assertRaises(RuntimeError):
            self.one()
        self.assertEqual((self.disk(), F.count(self.db, self.al["id"])), ([], 0))

    def test_size_limit_is_only_raised_here_and_only_signed_in(self):
        big = b"\xff\xd8\xff" + b"x" * 400_000
        self.assertEqual(self.send(big, js="1").status_code, 200)
        self.assertEqual(self.post(f"/crm/people/{self.al['id']}/note", body="x" * 400_000).status_code, 413)
        f = F.listed(self.db, self.al["id"])[0]
        out = self.app.test_client()
        r = out.post(self.u, data={"files": (io.BytesIO(big), "a.jpg")}, headers={"Origin": "http://localhost"}, content_type="multipart/form-data")
        self.assertIn(r.status_code, (302, 413))
        for h in ("show", "small", "download"):
            self.assertEqual(out.get(f"/crm/files/{f['id']}/{h}").status_code, 302)
        self.assertEqual(F.count(self.db, self.al["id"]), 1)

    def test_assistant_only_hears_that_there_are_some(self):
        self.one(name="secret plan.pdf", data=b"%PDF"); self.one()
        got = json.dumps(self.tool("get_activity", id=self.al["id"]))
        self.assertIn("1 photo and 1 file", got); self.assertNotIn("secret plan", got)

    def test_merge_and_next(self):
        bo = self.add("Al Turner Jr")
        a, b = self.one(), F.add(self.db, self.cfg, bo["id"], io.BytesIO(JPG), "b.jpg", ME)
        K.merge(self.db, self.cfg, self.al["id"], bo["id"], ME)
        self.assertEqual(F.beside(self.db, F.get(self.db, a["id"])), (b["id"], None))
