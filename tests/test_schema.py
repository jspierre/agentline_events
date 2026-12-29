"""schema.py must describe the database exactly as the migrations make it: backups copy only the tables it names.
(v0.35.0 and v0.36.0 went out with money and calls missing from the backups, 2026-12-28.)"""

import os
import tempfile
import unittest

from sqlalchemy import inspect

from agentline_bridge import backup
from agentline_bridge.db import Database
from agentline_bridge.schema import metadata


class Schema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = "sqlite:///" + os.path.join(self.tmp.name, "a.db")

    def test_every_table_column_and_index_is_known(self):
        look = inspect(Database(self.path).engine)
        self.assertEqual(set(look.get_table_names()) - {"alembic_version"}, set(metadata.tables))
        for name, t in metadata.tables.items():
            cols = {c["name"]: bool(c["nullable"]) for c in look.get_columns(name)}
            self.assertEqual(cols, {c.name: bool(c.nullable) for c in t.columns}, name)
            got = {i["name"]: list(i["column_names"]) for i in look.get_indexes(name)}
            self.assertEqual({k: v for k, v in got.items() if not k.startswith("sqlite_")},
                             {i.name: [c.name for c in i.columns] for i in t.indexes}, name)

    def test_money_and_calls_come_back_from_a_backup(self):
        db = Database(self.path)
        db.execute("INSERT INTO crm_money(contact_id, kind, cents, day, created_at, created_by) VALUES ('c','due',12345,'2026-12-28',1,'t')")
        db.execute("INSERT INTO crm_money_changes(money_id, at, by_whom, action, was_json) VALUES (1,2,'t','change','{}')")
        db.execute("INSERT INTO crm_calls(call_id, direction, at, transcript_json) VALUES ('k','inbound',3,'[]')")
        f = os.path.join(self.tmp.name, "backup-20261228-000000.json.gz")
        backup.dump(db, f)
        new = Database("sqlite:///" + os.path.join(self.tmp.name, "b.db"))
        backup.restore(new, f)
        self.assertEqual(new.one("SELECT cents FROM crm_money")["cents"], 12345)
        self.assertEqual(new.one("SELECT COUNT(*) n FROM crm_money_changes")["n"], 1)
        self.assertEqual(new.one("SELECT call_id FROM crm_calls")["call_id"], "k")


if __name__ == "__main__":
    unittest.main()
