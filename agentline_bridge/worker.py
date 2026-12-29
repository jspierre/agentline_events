"""Worker process: delivers queued events to ChatGPT, retries, and cleans up.

Runs separately from the web process (its own systemd unit) so web restarts
never interrupt deliveries. Exactly one worker should run per database.
"""

from __future__ import annotations

import logging
import os
import signal
import time

from .config import Config
from .db import Database
from . import settings as settings_mod
from .delivery import DeliveryWorker
from .mailer import Mailer
from .netguard import SafeTransport

log = logging.getLogger("bridge")
HEARTBEAT_EVERY_S = 10
INTRODUCTIONS_EVERY_S = 60  # how often contacts' introduction levels are recalculated


def heartbeat(db: Database, name: str = "delivery") -> None:
    now = int(time.time())
    with db.transaction() as c:
        n = c.execute("UPDATE worker_heartbeat SET beat_at=?, pid=? WHERE name=?", (now, os.getpid(), name)).rowcount
        if not n:
            c.execute("INSERT INTO worker_heartbeat(name, beat_at, pid) VALUES (?,?,?)", (name, now, os.getpid()))


def run(cfg: Config) -> None:
    db = Database(cfg.db_url)
    settings_mod.refresh(cfg, db, force=True)
    transport = SafeTransport(timeout=cfg.callback_timeout_s, allowlist=cfg.callback_host_allowlist,
                              dev_allow_local=cfg.dev_allow_local_callbacks)
    w = DeliveryWorker(cfg, db, transport)
    mailer = Mailer(cfg, db)
    from .gatekeeper import SmsSender
    sms = SmsSender(cfg, db)
    from .alerts import AlertChecker
    from .backup import BackupScheduler
    backups = BackupScheduler(cfg, db)
    checker = AlertChecker(cfg, db, backups)
    from .outgoing_calls import HeldCallTimer
    held_calls = HeldCallTimer(cfg, db)
    from .call_questions import CallQuestionTimer
    questions = CallQuestionTimer(cfg, db)
    from .clients import ClientJobs
    clients = ClientJobs(cfg, db)
    questions.start()  # own thread: a live caller must never wait behind deliveries or email

    def stop(signum, _frame):
        log.info("signal %s: worker stopping", signum)
        w.stop.set()
        w.wake.set()
        questions.stop.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("delivery worker started (pid %s)", os.getpid())
    last_beat = 0.0
    last_intro = 0.0
    while not w.stop.is_set():
        if time.time() - last_beat >= HEARTBEAT_EVERY_S:
            try:
                heartbeat(db)
                last_beat = time.time()
            except Exception:
                log.exception("heartbeat failed")
        try:
            if settings_mod.refresh(cfg, db):
                transport.timeout = cfg.callback_timeout_s
                transport.allowlist = cfg.callback_host_allowlist
            w.run_once()
            mailer.run_once()
            sms.run_once()
        except Exception:
            log.exception("delivery loop error")
        if time.time() - last_intro >= INTRODUCTIONS_EVERY_S:
            try:
                from .contacts import refresh_introductions
                n = refresh_introductions(db, cfg.introduction_full_days, cfg.introduction_short_days)
                if n:
                    log.info("introduction level updated on %d contact(s)", n)
            except Exception:
                log.exception("introduction refresh failed")
            last_intro = time.time()
        for job in (backups.run_once, checker.run_once, held_calls.run_once, clients.run_once):  # each guards its own errors
            try:
                job()
            except Exception:
                log.exception("worker job error")
        w.wake.wait(1.0)
        w.wake.clear()
    db.execute("DELETE FROM worker_heartbeat WHERE name=?", ("delivery",))
    db.close()
    log.info("delivery worker stopped")
