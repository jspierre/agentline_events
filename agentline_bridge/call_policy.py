"""Inbound call policy: hang up incoming calls via AgentLine's REST API.

John's decision (2026-12-12): hang up on every incoming call to Dante's
AgentLine number, his own included, and only log it (Dante is not told).

AgentLine documents POST /v1/calls/{call_id}/hangup ("Hang up an active
phone call"); there is no way to decline before answer and no webhook
response that hangs up, so the bridge calls the endpoint as soon as
call.received arrives. The webhook itself is answered first, without waiting.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config
from .db import Database
from .logutil import mask_phone

log = logging.getLogger("bridge")

API = "https://api.agentline.cloud"
CALL_ID = re.compile(r"^call_[A-Za-z0-9_-]{4,64}$")
NO_RETRY = {400, 401, 403, 404, 409, 410, 422}


def should_hang_up(cfg: Config, data: dict) -> bool:
    if cfg.hangup_inbound_calls != "all":
        return False
    direction = (data.get("direction") or "inbound").lower()
    return direction == "inbound" and bool(CALL_ID.match(data.get("callId") or ""))


def _post_hangup(cfg: Config, call_id: str) -> int:
    req = urllib.request.Request(
        f"{API}/v1/calls/{urllib.parse.quote(call_id)}/hangup", data=b"", method="POST",
        headers={"Authorization": "Bearer " + cfg.agentline_api_key, "User-Agent": "agentline-events-bridge"})
    try:
        with urllib.request.urlopen(req, timeout=cfg.hangup_timeout_s) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def hang_up(cfg: Config, db: Database, call_id: str, caller: str | None, received_at: float,
            sender=_post_hangup) -> str:
    """Try to hang up (with quick retries). Returns the final outcome."""
    outcome, status, err = "failed", None, None
    for attempt in range(1, cfg.hangup_attempts + 1):
        try:
            status = sender(cfg, call_id)
            err = None
        except Exception as e:  # network error, timeout
            status, err = None, type(e).__name__
        if status is not None and 200 <= status < 300:
            outcome = "hung_up"
            break
        if status in NO_RETRY:
            break
        if attempt < cfg.hangup_attempts:
            time.sleep(attempt)
    ms = int((time.time() - received_at) * 1000)
    db.execute("INSERT INTO call_hangups(call_id, caller, received_at, finished_at, outcome, http_status, error,"
               " attempts) VALUES (?,?,?,?,?,?,?,?)",
               (call_id, caller, int(received_at), int(time.time()), outcome, status, err, attempt))
    (log.info if outcome == "hung_up" else log.warning)(
        "inbound call %s from %s: %s (HTTP %s, attempts %d, %d ms after webhook)",
        call_id, mask_phone(caller), outcome, status if status is not None else err, attempt, ms)
    return outcome


def hang_up_async(cfg: Config, db: Database, call_id: str, caller: str | None) -> None:
    t = threading.Thread(target=hang_up, args=(cfg, db, call_id, caller, time.time()),
                         name=f"hangup-{call_id}", daemon=True)
    t.start()
