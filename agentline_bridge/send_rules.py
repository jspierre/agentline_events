"""The remaining outgoing rules (John, 2026-12-12): a daily limit per person, loop protection, quiet hours
and link checks. They apply to the assistant's texts only (send_sms), never to the gateway's own notices.

- Daily limit: at most `per_contact_per_day` texts to one person in 24 hours. Refused beyond it.
- Loop protection: when the assistant and one number have each sent `loop_texts` texts within
  `loop_window_min` minutes, that number is paused for `loop_pause_min` minutes: the assistant's texts to
  it are refused and its texts are logged without waking the assistant. John gets one email and can lift
  the pause on the contact page.
- Quiet hours: between `quiet_start` and `quiet_end` (the gateway's time zone) texts are scheduled for the
  end of quiet hours instead of sent, unless the person texted in the last `quiet_reply_window_min`
  minutes (a conversation in progress). Texts John approves go out at once.
- Links: link shorteners are refused (AgentLine refuses them anyway); suspicious links (raw IP addresses,
  look-alike "xn--" names, a user name before the host) are held for John's approval, and with
  `link_policy = unlisted` so is every link whose site isn't on John's list.

The OWNER contact is exempt from all but the shortener rule (and from quiet hours only while
`quiet_owner_exempt` is on).
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import re
import time
from zoneinfo import ZoneInfo

from .config import Config
from .db import Database

log = logging.getLogger("bridge")

SHORTENERS = {"bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly",
              "cutt.ly", "shorturl.at", "tiny.cc", "rb.gy", "t.ly", "s.id", "lnkd.in", "v.gd", "shorte.st",
              "bl.ink", "short.io", "tiny.one", "qr.ae", "trib.al", "dlvr.it", "x.gd"}
TLDS = ("com|net|org|io|co|us|info|biz|me|ly|gl|gd|app|dev|link|xyz|ru|cn|tk|top|site|online|club|shop|ai|"
        "edu|gov|uk|ca|de|fr|tv|cc|ws|to|in|at|id|ae|it|nl|es|au|ch|se|be|pl|br|mx|jp|kr")
URL_RE = re.compile(r"(?i)(?<![@\w.-])((?:https?://|www\.)[^\s<>\"']+|(?:[a-z0-9-]+\.)+(?:" + TLDS +
                    r")(?![\w-])(?::\d+)?(?:/[^\s<>\"']*)?)")


class Refused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# -- links ------------------------------------------------------------------------------------------

def links(body: str) -> list[dict]:
    """The links in a text: [{"url", "host", "userinfo"}]."""
    out = []
    for m in URL_RE.finditer(body or ""):
        url = m.group(1).rstrip(".,;:!?)]}")
        rest = re.sub(r"(?i)^https?://", "", url)
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        userinfo = "@" in authority
        host = authority.rsplit("@", 1)[-1]
        host = re.sub(r":\d+$", "", host.strip("[]")).lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if host:
            out.append({"url": url, "host": host, "userinfo": userinfo})
    return out


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _listed(host: str, allow: list[str]) -> bool:
    return any(host == a or host.endswith("." + a) for a in allow)


def shorteners(body: str) -> list[str]:
    return sorted({lk["host"] for lk in links(body) if lk["host"] in SHORTENERS})


def link_reasons(cfg: Config, body: str) -> list[str]:
    """Reasons to hold a text for John because of its links (empty: fine)."""
    if cfg.link_policy == "off":
        return []
    allow = [h.lower().lstrip(".") for h in cfg.link_allowlist]
    why = []
    for lk in links(body):
        host = lk["host"]
        if host in SHORTENERS:
            continue  # refused separately
        odd = (_is_ip(host) and "it points to a raw IP address") or \
              (any(p.startswith("xn--") for p in host.split(".")) and "it uses a look-alike (xn--) name") or \
              (lk["userinfo"] and "it hides the real site behind a user name (@)") or \
              (not host.isascii() and "it uses non-Latin letters in the site name")
        if odd:
            why.append(f"contains a suspicious link to {host} ({odd})")
        elif cfg.link_policy == "unlisted" and not _listed(host, allow):
            why.append(f"contains a link to {host}, which isn't on your list of sites")
    return list(dict.fromkeys(why))


# -- daily limit and loop protection ----------------------------------------------------------------

def _texts_to(db: Database, number: str, since: int) -> int:
    return db.one("SELECT COUNT(*) n FROM sms_outbox WHERE kind='dante' AND to_number=? AND created_at>? "
                  "AND (part IS NULL OR part=1)", (number, since))["n"]


def _texts_from(db: Database, number: str, since: int) -> int:
    return db.one("SELECT COUNT(*) n FROM webhook_receipts WHERE sender=? AND received_at>? AND "
                  "event_type='sms.received' AND outcome NOT IN ('duplicate','rejected_signature')",
                  (number, since))["n"]


def paused(db: Database, number: str | None) -> dict | None:
    if not number:
        return None
    return db.one("SELECT * FROM send_pauses WHERE number=? AND lifted_at IS NULL AND until_at>? ORDER BY id DESC",
                  (number, int(time.time())))


def lift(db: Database, number: str, actor: str) -> int:
    return db.execute("UPDATE send_pauses SET lifted_at=?, lifted_by=? WHERE number=? AND lifted_at IS NULL",
                      (int(time.time()), actor[:64], number)).rowcount


def _pause(db: Database, cfg: Config, contact: dict, number: str, n_out: int, n_in: int) -> None:
    from .incoming import _email, _who
    now = int(time.time())
    until = now + cfg.loop_pause_min * 60
    db.execute("INSERT INTO send_pauses(number, contact_id, reason, created_at, until_at) VALUES (?,?,?,?,?)",
               (number, contact.get("id"), "loop", now, until))
    log.warning("loop protection: paused texts with contact=%s for %d min", contact.get("id"), cfg.loop_pause_min)
    _email(db, cfg, f"loop:{number}:{now // 60}", "Texts paused: possible loop",
           f"{cfg.assistant_name} and {_who(db, cfg, number)} sent each other {n_out} and {n_in} texts within "
           f"{cfg.loop_window_min} minutes, which looks like two automated systems answering each other.\n\n"
           f"For the next {cfg.loop_pause_min} minutes {cfg.assistant_name} can't text them and their texts are "
           f"logged without waking {cfg.assistant_name}. You can lift the pause on their contact page.\n")


def check_refusals(db: Database, cfg: Config, contact: dict, number: str) -> None:
    """Raise Refused for the daily limit or a loop pause."""
    if contact.get("is_owner"):
        return
    now = int(time.time())
    if paused(db, number):
        raise Refused("loop_paused", "texts with this person are paused because it looked like a loop of "
                                     "automatic replies; {owner} can lift the pause. Don't retry now.")
    if cfg.loop_texts:
        since = now - cfg.loop_window_min * 60
        n_out, n_in = _texts_to(db, number, since), _texts_from(db, number, since)
        if n_out >= cfg.loop_texts and n_in >= cfg.loop_texts:
            _pause(db, cfg, contact, number, n_out, n_in)
            raise Refused("loop_paused", "too many texts back and forth with this person in a few minutes; "
                                         "texts with them are paused and {owner} has been told. Don't retry now.")
    if cfg.per_contact_per_day and _texts_to(db, number, now - 86400) >= cfg.per_contact_per_day:
        raise Refused("daily_limit", f"you already sent this person {cfg.per_contact_per_day} texts in the last "
                                     "24 hours ({owner}'s daily limit); try tomorrow or ask {owner}")


# -- quiet hours ------------------------------------------------------------------------------------

def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def quiet_until(cfg: Config, now: float | None = None) -> dt.datetime | None:
    """The end of the current quiet hours (aware datetime), or None if it isn't quiet now."""
    if not cfg.quiet_hours_enabled:
        return None
    tz = ZoneInfo(cfg.timezone)
    local = dt.datetime.fromtimestamp(now if now is not None else time.time(), tz)
    start, end = _hm(cfg.quiet_start), _hm(cfg.quiet_end)
    if start == end:
        return None
    t = local.time()
    inside = (start <= t < end) if start < end else (t >= start or t < end)
    if not inside:
        return None
    day = local.date() if t < end else local.date() + dt.timedelta(days=1)
    return dt.datetime.combine(day, end, tz)


def quiet_delay(db: Database, cfg: Config, contact: dict, number: str) -> dt.datetime | None:
    """When to send instead of now, or None to send now."""
    if contact.get("is_owner") and cfg.quiet_owner_exempt:
        return None
    until = quiet_until(cfg)
    if until is None:
        return None
    if cfg.quiet_reply_window_min and _texts_from(db, number, int(time.time()) - cfg.quiet_reply_window_min * 60):
        return None  # they texted recently: a conversation in progress
    return until
