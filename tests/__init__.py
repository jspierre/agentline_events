"""Test package. Building an empty SQLite test database runs the real migrations once per process and copies the
result for each test after that: about a third of the time for the whole suite. MySQL, older revisions and
databases that already hold something always run the migrations themselves."""
import os
import shutil
import tempfile

from agentline_bridge import db as _db

_upgrade = _db.upgrade
_template = None


def _fast_upgrade(engine, revision="head"):
    global _template
    path = engine.url.database
    if revision != "head" or engine.dialect.name != "sqlite" or not path or path == ":memory:" or \
            (os.path.exists(path) and os.path.getsize(path)):
        return _upgrade(engine, revision)
    if _template is None:
        tmp = tempfile.TemporaryDirectory(prefix="dgw-template-")
        made = _db.make_engine(_db.sqlite_url(os.path.join(tmp.name, "t.db")))
        _upgrade(made)
        made.dispose()                        # closing the last connection writes everything to the file
        _template = tmp                       # removed when the process ends
    shutil.copyfile(os.path.join(_template.name, "t.db"), path)


_db.upgrade = _fast_upgrade

# Password hashing is slow on purpose; the tests sign in hundreds of times. The app's own cost is checked in
# tests/test_crm.py (it is read before this line changes it).
from argon2 import PasswordHasher  # noqa: E402

from agentline_bridge import auth as _auth  # noqa: E402

APP_HASHER = _auth._ph
_auth._ph = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1)
_auth._DUMMY_HASH = _auth._ph.hash("not-a-real-password-dummy")
