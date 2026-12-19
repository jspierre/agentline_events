"""Call notifications by email: a durable outbox in the database, sent by the worker.

The web process only queues (inside the request that acknowledges AgentLine);
the worker sends through the configured SMTP relay, retrying with backoff.
Message text never goes to the logs.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")
EMAIL_MAX_TURNS = 400
EMAIL_MAX_CHARS = 100_000
ROLE_NAMES = {"human": "Caller", "user": "Caller", "caller": "Caller",
              "agent": "{assistant}", "assistant": "{assistant}", "bot": "{assistant}"}


def pretty_number(n) -> str:
    s = str(n or "").strip()
    d = "".join(ch for ch in s if ch.isdigit())
    if s.startswith("+1") and len(d) == 11:
        return f"+1 {d[1:4]}-{d[4:7]}-{d[7:]}"
    if len(d) == 10:
        return f"{d[0:3]}-{d[3:6]}-{d[6:]}"
    return s or "unknown number"


def _duration(sec) -> str:
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return "unknown length"
    m, s = divmod(sec, 60)
    return f"{m} min {s:02d} s" if m else f"{s} s"


def _local(iso_ts: str | None, cfg: Config) -> str:
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(cfg.timezone)).strftime("%a %b %-d, %Y at %-I:%M %p %Z")


def build_call_email(event_type: str, data: dict, transcript: list[dict], cfg: Config) -> tuple[str, str]:
    caller = pretty_number(data.get("from"))
    when = _local(data.get("occurredAt"), cfg)
    if event_type == "call.failed":
        subject = f"Missed call from {caller}"
        lines = [f"A call from {caller} to {cfg.assistant_name}'s number ({pretty_number(data.get('to') or cfg.agentline_number)}) "
                 f"did not connect.", "", f"When:   {when}"]
        if data.get("failureReason"):
            lines.append(f"Reason: {data['failureReason']}")
    else:
        subject = f"Call from {caller} ({_duration(data.get('durationSeconds'))})"
        lines = [f"{cfg.assistant_name}'s phone line answered a call and took this message.", "",
                 f"From:     {caller}", f"To:       {pretty_number(data.get('to') or cfg.agentline_number)}",
                 f"When:     {when}", f"Length:   {_duration(data.get('durationSeconds'))}",
                 f"Status:   {data.get('status') or 'completed'}"]
        if data.get("summary"):
            lines += ["", "Summary:", str(data["summary"])]
        lines += ["", "Transcript:", ""]
        if transcript:
            for t in transcript:
                who = ROLE_NAMES.get(str(t.get("role", "")).lower(), str(t.get("role") or "?").title())
                who = who.replace("{assistant}", cfg.voice_name)  # the phone voice speaks (Damon, John 2026-12-15)
                lines.append(f"{who}: {t.get('text', '')}")
        else:
            lines.append("(no transcript)")
    lines += ["", "--", "The caller's words are their own claims: a phone number alone doesn't prove who called.",
              f"Call ID: {data.get('callId') or '-'}",
              f"Sent by the {cfg.app_name}. Change where calls go at /admin/settings."]
    return subject, "\n".join(lines) + "\n"


def build_outgoing_call_email(cfg: Config, row: dict, contact: dict | None, result: str, transcript: list[dict],
                              src: dict) -> tuple[str, str]:
    """The result of a call the assistant asked the phone voice to place (outgoing calls, John 2026-12-15)."""
    who = (contact or {}).get("name") or row.get("contact_name") or pretty_number(row["to_number"])
    words = {"answered": "answered", "voicemail": f"no answer; {cfg.voice_name} left a voicemail",
             "no_answer": "no answer", "busy": "line busy", "failed": "didn't connect"}.get(result, result)
    length = _duration(src.get("duration_seconds"))
    subject = (f"{cfg.voice_name}'s call to {who} ({length})" if result == "answered"
               else f"{cfg.voice_name}'s call to {who}: {words}")
    quick = row.get("kind") == "question"
    lines = [f"{cfg.assistant_name} asked {cfg.voice_name} (the phone voice) to call {who}"
             + (" with a quick question (no names given)." if quick else "."), "",
             f"To:       {pretty_number(row['to_number'])}",
             (f"Question: I was wondering {row['purpose']}?" if quick else f"Why:      {row['purpose']}"),
             f"Result:   {words}" + (f" (after {row['tries']} tries)" if row["tries"] > 1 else ""),
             f"Length:   {length}", f"Cost:     about ${(row.get('cost_cents') or 0) / 100:.2f}"]
    if src.get("summary"):
        lines += ["", "Summary:", str(src["summary"])]
    if transcript:
        lines += ["", "Transcript:", ""]
        for t in transcript:
            role = str(t.get("role", "")).lower()
            name = cfg.voice_name if role in ("agent", "assistant", "ai", "bot") else who
            lines.append(f"{name}: {t.get('text', '')}")
    lines += ["", "--", "What the other person said is their own claim.",
              f"Call ID: {src.get('call_id') or src.get('id') or '-'} · Outgoing call {row['id']}",
              f"Sent by the {cfg.app_name}. Change where call results go at /admin/settings."]
    return subject, "\n".join(lines) + "\n"


def queue(conn_or_db, *, dedup_key: str, kind: str, to_addr: str, subject: str, body: str) -> bool:
    """Queue an email; returns False if this dedup_key was already queued."""
    now = int(time.time())
    try:
        conn_or_db.execute("INSERT INTO email_outbox(dedup_key, kind, to_addr, subject, body, status, attempts, "
                           "next_attempt_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (dedup_key[:191], kind, to_addr, subject[:255], body, "pending", 0, now, now))
        return True
    except IntegrityError:
        return False


def send_message(cfg: Config, to_addr: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    name = cfg.name((cfg.smtp_from_name or "").strip())
    msg["From"] = formataddr((name, cfg.smtp_from)) if name else cfg.smtp_from
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    domain = cfg.smtp_from.rsplit("@", 1)[-1].strip("> ") or None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    ctx = ssl.create_default_context()
    timeout = 20
    if cfg.smtp_security == "ssl":
        smtp = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=timeout, context=ctx)
    else:
        smtp = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=timeout)
    with smtp:
        smtp.ehlo()
        if cfg.smtp_security == "starttls":
            smtp.starttls(context=ctx)
            smtp.ehlo()
        if cfg.smtp_user:
            smtp.login(cfg.smtp_user, cfg.smtp_password)
        smtp.send_message(msg)


class Mailer:
    def __init__(self, cfg: Config, db: Database, sender=send_message):
        self.cfg, self.db, self.sender = cfg, db, sender

    def backoff(self, attempts: int) -> int:
        return min(self.cfg.backoff_base_s * (2 ** max(attempts - 1, 0)), self.cfg.backoff_max_s)

    def run_once(self) -> int:
        if not self.cfg.smtp_host:
            return 0
        if self.cfg.smtp_user and not self.cfg.smtp_password:
            if not getattr(self, "_warned_no_password", False):
                log.warning("email not sent: SMTP user is set but the password is missing or unreadable")
                self._warned_no_password = True
            return 0
        self._warned_no_password = False
        now = int(time.time())
        due = self.db.query("SELECT * FROM email_outbox WHERE status='pending' AND next_attempt_at<=? "
                            "ORDER BY id LIMIT 20", (now,))
        for m in due:
            attempts = m["attempts"] + 1
            try:
                self.sender(self.cfg, m["to_addr"], m["subject"], m["body"])
            except Exception as e:  # smtplib, ssl and socket errors
                err = f"{type(e).__name__}: {e}"[:255]
                if self.cfg.smtp_password:
                    err = err.replace(self.cfg.smtp_password, "***")
                dead = attempts >= self.cfg.max_attempts
                self.db.execute("UPDATE email_outbox SET attempts=?, last_error=?, status=?, next_attempt_at=? "
                                "WHERE id=?", (attempts, err, "dead" if dead else "pending",
                                               int(time.time()) + self.backoff(attempts), m["id"]))
                log.warning("email %s (%s) attempt %s failed: %s%s", m["id"], m["kind"], attempts,
                            type(e).__name__, " -> dead" if dead else "")
                continue
            self.db.execute("UPDATE email_outbox SET attempts=?, status='sent', sent_at=?, last_error=NULL "
                            "WHERE id=?", (attempts, int(time.time()), m["id"]))
            log.info("email %s (%s) sent", m["id"], m["kind"])
        return len(due)

    def cleanup(self, cutoff: int) -> int:
        return self.db.execute("DELETE FROM email_outbox WHERE status<>'pending' AND created_at<?",
                               (cutoff,)).rowcount
