"""Logging with redaction. Routine logs never contain secrets, tokens, full
callback URLs, message bodies or full telephone numbers."""

from __future__ import annotations

import logging
import re
import sys
from urllib.parse import urlsplit

_WHSEC = re.compile(r"whsec_[A-Za-z0-9+/=]+")
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_PHONE = re.compile(r"\+\d{7,15}\b|\b\d{10,11}\b")


def mask_phone(num: str | None) -> str:
    if not num:
        return "-"
    digits = re.sub(r"\D", "", num)
    return "***" + digits[-4:] if len(digits) >= 4 else "***"


def url_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except Exception:
        return "?"


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        msg = _WHSEC.sub("whsec_[REDACTED]", msg)
        msg = _BEARER.sub(r"\1[REDACTED]", msg)
        msg = _PHONE.sub(lambda m: mask_phone(m.group(0)), msg)
        record.msg, record.args = msg, None
        return True


def setup(level: str = "INFO") -> logging.Logger:
    log = logging.getLogger("bridge")
    if not log.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        h.addFilter(RedactingFilter())
        log.addHandler(h)
    log.setLevel(level)
    log.propagate = False
    return log
