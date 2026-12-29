"""Photos and files in the CRM (v0.39.0), for a person and, if chosen, one of their jobs.

The files themselves are in <backup folder>/files under random names: a folder the services may write to, that the web
server never serves, and that the server's own nightly backup takes along. The gateway's daily backup holds the list of
files but not their contents. Only the signed-in owner can open them; the assistant can't.

Whether something is a photo is read from its first bytes, never from its name. Only photos are shown in the browser;
everything else can only be downloaded, so an uploaded web page can't run anything here.
"""
from __future__ import annotations

import logging
import os
import secrets
import shutil
import time

from . import contacts as C
from .backup import backup_dir
from .clients import _someone
from .config import Config
from .db import Database

log = logging.getLogger("bridge")
MOST = 25 * 1024 * 1024                # one file
REQUEST_MOST = 60 * 1024 * 1024        # one request: a few at once from a browser without scripts
THUMB_MOST = 300 * 1024
PER_PERSON = 1000
LEAVE_FREE = 2 * 1024 ** 3             # disk space that uploads never use up
KEEP_REMOVED_S = 30 * 86400


class FileError(C.ContactError):
    pass


def folder(cfg: Config) -> str:
    return os.path.join(backup_dir(cfg), "files")


def path(cfg: Config, f: dict, thumb: bool = False) -> str:
    return os.path.join(folder(cfg), f["disk_name"] + (".t" if thumb else ""))


def photo_type(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _name(raw) -> str:
    base = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = " ".join("".join(c for c in base if c.isprintable()).split()).strip(". ")
    if len(base) > 200:
        stem, dot, ext = base.rpartition(".")
        base = stem[:190 - len(ext)] + dot + ext if dot and len(ext) < 12 else base[:200]
    return base or "file"


def _caption(raw) -> str | None:
    return " ".join((C._clean_text(raw, "the description", 200) or "").split()) or None


def _job(db: Database, contact_id: str, job_id) -> int | None:
    if not job_id:
        return None
    if not db.one("SELECT 1 FROM crm_jobs WHERE id=? AND contact_id=? AND removed_at IS NULL", (job_id, contact_id)):
        raise FileError("no such job for this person")
    return int(job_id)


def _write(where: str, stream, most: int) -> int:
    n = 0
    with open(os.open(where, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        while chunk := stream.read(256 * 1024):
            n += len(chunk)
            if n > most:
                raise FileError(f"that file is larger than {most // 1024 ** 2} MB")
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    return n


def add(db: Database, cfg: Config, contact_id, stream, name, actor: str, *, job_id=None, thumb=None, once: str | None = None) -> dict:
    """thumb: a small JPEG of a photo, made on the phone. once: the upload's own number, so a retry is saved once."""
    c, once = _someone(db, contact_id), (once or "")[:32] or None
    if once and (was := db.one("SELECT id FROM crm_files WHERE once=?", (once,))):
        return get(db, was["id"])
    job = _job(db, c["id"], job_id)
    if db.one("SELECT COUNT(*) n FROM crm_files WHERE contact_id=?", (c["id"],))["n"] >= PER_PERSON:
        raise FileError("this person has too many files")
    d = folder(cfg)
    os.makedirs(d, mode=0o700, exist_ok=True)
    if shutil.disk_usage(d).free < LEAVE_FREE:
        log.error("upload refused: the disk is almost full")
        raise FileError("the server is almost out of space, so nothing was saved")
    f = {"disk_name": secrets.token_hex(20)}
    small = False
    try:
        size = _write(path(cfg, f), stream, MOST)
        if not size:
            raise FileError("that file is empty")
        with open(path(cfg, f), "rb") as h:
            mime = photo_type(h.read(16))
        if mime and thumb is not None:
            data = thumb.read(THUMB_MOST + 1)
            if len(data) <= THUMB_MOST and photo_type(data[:16]) == "image/jpeg":
                with open(os.open(path(cfg, f, True), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as h:
                    h.write(data)
                small = True
        db.execute("INSERT INTO crm_files(contact_id, job_id, disk_name, name, mime, size, thumb, once, created_at, created_by) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?)", (c["id"], job, f["disk_name"], _name(name), mime, size, small, once, int(time.time()), actor))
    except BaseException as e:
        _erase(cfg, f)
        if once and not isinstance(e, FileError) and (was := db.one("SELECT id FROM crm_files WHERE once=?", (once,))):
            return get(db, was["id"])                  # the same upload, twice at the same moment
        raise
    return get(db, db.one("SELECT id FROM crm_files WHERE disk_name=?", (f["disk_name"],))["id"])


def _erase(cfg: Config, f: dict) -> None:
    for thumb in (False, True):
        try:
            os.unlink(path(cfg, f, thumb))
        except FileNotFoundError:
            pass


def get(db: Database, fid) -> dict | None:
    r = db.one("SELECT f.*, c.name AS who, j.name AS job FROM crm_files f JOIN contacts c ON c.id=f.contact_id LEFT JOIN crm_jobs j "
               "ON j.id=f.job_id AND j.removed_at IS NULL WHERE f.id=?", (fid,))
    return dict(r) if r else None


def listed(db: Database, contact_id: str, job_id: int | None = None, removed: bool = False, limit: int = PER_PERSON) -> list[dict]:
    return [dict(r) for r in db.query(
        "SELECT * FROM crm_files WHERE contact_id=? AND removed_at IS " + ("NOT NULL" if removed else "NULL")
        + (" AND job_id=?" if job_id else "") + " ORDER BY created_at DESC, id DESC LIMIT ?",
        (contact_id, *((job_id,) if job_id else ()), limit))]


def count(db: Database, contact_id: str) -> int:
    return db.one("SELECT COUNT(*) n FROM crm_files WHERE contact_id=? AND removed_at IS NULL", (contact_id,))["n"]


def beside(db: Database, f: dict) -> tuple[int | None, int | None]:
    """The photos before and after this one, in the order they are shown."""
    ids = [x["id"] for x in listed(db, f["contact_id"]) if x["mime"]]
    if f["id"] not in ids:
        return None, None
    i = ids.index(f["id"])
    return ids[i - 1] if i else None, ids[i + 1] if i + 1 < len(ids) else None


def change(db: Database, fid, caption, job_id) -> dict:
    f = get(db, fid)
    if not f or f["removed_at"]:
        raise FileError("no such file")
    db.execute("UPDATE crm_files SET caption=?, job_id=? WHERE id=?", (_caption(caption), _job(db, f["contact_id"], job_id), f["id"]))
    return get(db, fid)


def remove(db: Database, fid, on: bool = True) -> None:
    db.execute("UPDATE crm_files SET removed_at=? WHERE id=?", (int(time.time()) if on else None, fid))


def clean_up(db: Database, cfg: Config) -> int:
    """Removed files can be brought back for 30 days; then they are really deleted."""
    rows = db.query("SELECT id, disk_name FROM crm_files WHERE removed_at<?", (int(time.time()) - KEEP_REMOVED_S,))
    for r in rows:
        _erase(cfg, dict(r))
        db.execute("DELETE FROM crm_files WHERE id=?", (r["id"],))
    return len(rows)


def activity(db: Database, contact_id: str, before: int, limit: int) -> list[dict]:
    """One line for everything added in one go."""
    out = []
    for r in db.query("SELECT * FROM crm_files WHERE contact_id=? AND removed_at IS NULL AND created_at<? ORDER BY created_at DESC, id DESC "
                      "LIMIT ?", (contact_id, before, limit)):
        g = out[-1] if out else None
        if not (g and g["job_id"] == r["job_id"] and g["first"] - r["created_at"] < 300):
            g = {"type": "file", "kind": "file", "at": r["created_at"], "text": None, "job_id": r["job_id"], "photos": 0, "others": 0,
                 "id": r["id"], "by": r["created_by"]}
            out.append(g)
        g["first"], g["photos" if r["mime"] else "others"] = r["created_at"], g["photos" if r["mime"] else "others"] + 1
    for g in out:
        g["title"] = " and ".join(f"{n} {w}{'s' if n != 1 else ''}" for n, w in ((g["photos"], "photo"), (g["others"], "file")) if n)
    return out
