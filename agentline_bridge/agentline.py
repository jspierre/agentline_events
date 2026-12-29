"""AgentLine webhook receiver: verify, record, translate to MCP events.

Documented by AgentLine (2026-12): one webhook per agent; JSON POST signed
with HMAC-SHA256 over the raw body, hex digest, in X-Webhook-Signature
(configurable); event type also in X-AgentLine-Event; envelope fields
event_id, agent_id, event_type, payload, created_at.

NOT documented: the sms.received payload field names, any signature
prefix, timestamp/replay headers, and the retry policy. The translator is
therefore tolerant (it tries several field names) and every receipt is
recorded so the real format can be confirmed with POST /v1/webhooks/test.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone

from .config import Config
from .db import Database
from .delivery import enqueue_event
from .call_questions import RELAY_TYPES, sanitize_raw
from .logutil import mask_phone
from .subscriptions import iso

log = logging.getLogger("bridge")

# AgentLine event type -> MCP event name advertised by the bridge.
FORWARDED = {
    "sms.received": "sms.received",
    "call.received": "call.received",
    "call.completed": "call.completed",
    "call.failed": "call.failed",
}


def verify_signature(secret: str, raw: bytes, header_value: str | None) -> bool:
    if not secret or not header_value:
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    for candidate in header_value.replace(",", " ").split():
        c = candidate.strip()
        if c.lower().startswith("sha256="):  # tolerate GitHub-style prefix
            c = c[7:]
        if hmac.compare_digest(expected.encode(), c.lower().encode()):
            return True
    return False


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def _norm_time(v) -> str:
    if isinstance(v, (int, float)):
        return iso(v / 1000 if v > 1e12 else v)
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc) \
                .isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    return iso(time.time())


MAX_TRANSCRIPT_TURNS = 60
MAX_TRANSCRIPT_CHARS = 8000


def _transcript(raw, max_turns: int = MAX_TRANSCRIPT_TURNS, max_chars: int = MAX_TRANSCRIPT_CHARS) -> list[dict]:
    """Normalize AgentLine's transcript ([{role, text}, ...]) and cap its size."""
    MAX_TRANSCRIPT_CHARS = max_chars  # noqa: N806 (shadows the module default for this call)
    out, total = [], 0
    if not isinstance(raw, list):
        return out
    for turn in raw[:max_turns]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or turn.get("speaker") or "unknown")[:20]
        text = str(turn.get("text") or turn.get("content") or "")
        if total + len(text) > MAX_TRANSCRIPT_CHARS:
            out.append({"role": role, "text": text[:max(MAX_TRANSCRIPT_CHARS - total, 0)] + " [truncated]"})
            break
        total += len(text)
        out.append({"role": role, "text": text})
    return out


def translate(envelope: dict, cfg: Config) -> tuple[str, dict, str]:
    """Return (mcp_event_name, data, occurred_at) for a forwarded event type."""
    etype = envelope["event_type"]
    p = envelope.get("payload")
    p = p if isinstance(p, dict) else {}
    src = {**envelope, **p}  # payload fields win; also accept flat envelopes
    msg = src.get("message") if isinstance(src.get("message"), dict) else {}
    src_m = {**src, **msg}
    occurred = _norm_time(_first(src_m, "received_at", "created_at", "timestamp", "occurred_at"))
    agent = _first(src, "agent_id", default=cfg.agentline_agent_id)
    if etype == "sms.received":
        media = _first(src_m, "media_urls", "media", "media_url", default=[])
        if isinstance(media, str):
            media = [media]
        media = [m if isinstance(m, str) else str(_first(m, "url", default="")) for m in media if m]
        data = {
            "messageId": str(_first(src_m, "message_id", "id", default=envelope.get("event_id", ""))),
            "providerEventId": envelope.get("event_id"),
            "agentId": agent,
            "conversationId": _first(src_m, "conversation_id", "thread_id"),
            "from": str(_first(src_m, "from_number", "from", "sender", "caller", default="")),
            "to": str(_first(src_m, "to_number", "to", "recipient", default=cfg.agentline_number)),
            "body": str(_first(src_m, "body", "text", "message_text", "content",
                               default=src.get("message") if isinstance(src.get("message"), str) else "")),
            "mediaUrls": media,
            "receivedAt": occurred,
            "synthetic": False,
        }
        return "sms.received", data, occurred
    data = {
        "callId": str(_first(src, "call_id", "id", default="")),
        "providerEventId": envelope.get("event_id"),
        "agentId": agent,
        "eventType": etype,
        "from": _first(src, "from_number", "from", "caller"),
        "to": _first(src, "to_number", "to", "callee", "number"),
        "direction": _first(src, "direction"),
        "status": _first(src, "status", "outcome"),
        "durationSeconds": _first(src, "duration_seconds", "duration"),
        "isOwnerCall": bool(_first(src, "is_owner_call", default=False)),
        "summary": _first(src, "summary"),
        "failureReason": _first(src, "failure_reason", "error", "reason"),
        "occurredAt": occurred,
        "synthetic": False,
    }
    if etype == "call.completed":
        data["transcript"] = _transcript(src.get("transcript"))
    if isinstance(data["failureReason"], dict):
        data["failureReason"] = json.dumps(data["failureReason"])[:500]
    return FORWARDED[etype], data, occurred


def record_receipt(db: Database, cfg: Config, *, event_type, provider_event_id, sig_ok, outcome, raw: bytes | None,
                   remote: str, sender: str | None = None):
    raw_text = None
    if raw is not None and event_type in RELAY_TYPES:
        raw = sanitize_raw(raw)  # drop the one-time push token
    if raw is not None and cfg.store_raw_webhooks:
        raw_text = raw[:cfg.max_request_bytes].decode("utf-8", "replace")
    db.execute("INSERT INTO webhook_receipts(received_at,event_type,provider_event_id,signature_ok,outcome,"
               "remote,raw_body,sender) VALUES (?,?,?,?,?,?,?,?)",
               (int(time.time()), event_type, provider_event_id, 1 if sig_ok else 0, outcome, remote, raw_text,
                sender[:20] if isinstance(sender, str) else None))


EMAILED_CALL_TYPES = ("call.completed", "call.failed")


def route_call(db: Database, cfg: Config, env: dict, etype: str, eid: str, data: dict):
    """Apply the call-routing setting. Returns (send_to_dante, emailed) where emailed is
    True (queued now), False (already queued: duplicate) or None (no email for this event)."""
    from .mailer import EMAIL_MAX_CHARS, EMAIL_MAX_TURNS, build_call_email, queue
    routing = cfg.call_routing
    wants_email = routing in ("email", "both")
    if wants_email and not cfg.smtp_configured:
        log.warning("call routing is %r but email is not set up; sending the call to the assistant instead", routing)
        return True, None
    emailed = None
    if wants_email and etype in EMAILED_CALL_TYPES:
        p = env.get("payload") if isinstance(env.get("payload"), dict) else {}
        transcript = _transcript({**env, **p}.get("transcript"), EMAIL_MAX_TURNS, EMAIL_MAX_CHARS)
        subject, body = build_call_email(etype, data, transcript, cfg)
        emailed = queue(db, dedup_key=f"call:{eid}", kind=etype, to_addr=cfg.call_to,
                        subject=subject, body=body)
        if emailed:
            log.info("call email queued type=%s from=%s", etype, mask_phone(str(data.get("from") or "")))
    return routing in ("dante", "both"), emailed


def _sender_contact(db: Database, cfg: Config, phone):
    """Contact match for the event (G3). A lookup failure must never cost us the event."""
    if not getattr(cfg, "annotate_sender_contact", True):
        return None
    try:
        from . import contacts
        return contacts.sender_annotation(db, phone, getattr(cfg, "default_country_code", "1"))
    except Exception:
        log.exception("sender contact lookup failed")
        return None


def _mark_booking_only(db: Database, cfg: Config, data: dict) -> None:
    """Open booking: an event that reached the assistant only because anyone may book says so (2026-12-24)."""
    try:
        from . import contacts, gatekeeper
        from .scheduling import note_for
        frm = data.get("from")
        if not isinstance(frm, str) or not frm:
            return
        try:
            contact = gatekeeper.contact_for_number(db, cfg, contacts.normalize_phone(frm, cfg.default_country_code))
        except contacts.ContactError:
            return
        note = note_for(cfg, contact, contacts.normalize_phone(frm, cfg.default_country_code))
        if note:
            data["booking"] = note
    except Exception:
        log.exception("booking-only check failed")


def handle_webhook(db: Database, cfg: Config, headers: dict, raw: bytes, remote: str) -> tuple[int, dict]:
    """Returns (http_status, json_body). 2xx only after durable acceptance."""
    h = {k.lower(): v for k, v in headers.items()}
    if not cfg.agentline_webhook_secret:
        return 503, {"error": "receiver not configured"}
    sig_ok = verify_signature(cfg.agentline_webhook_secret, raw, h.get(cfg.agentline_signature_header.lower()))
    if not sig_ok:
        log.warning("agentline webhook: bad signature from %s", remote)
        try:
            record_receipt(db, cfg, event_type=h.get("x-agentline-event"), provider_event_id=None, sig_ok=False,
                           outcome="rejected_signature", raw=None, remote=remote)
        except Exception:
            pass
        return 401, {"error": "invalid signature"}
    try:
        env = json.loads(raw)
        if not isinstance(env, dict):
            raise ValueError
    except ValueError:
        record_receipt(db, cfg, event_type=None, provider_event_id=None, sig_ok=True, outcome="bad_json",
                       raw=raw, remote=remote)
        return 400, {"error": "invalid json"}
    etype = env.get("event_type") or env.get("type") or h.get("x-agentline-event") or ""
    env["event_type"] = etype
    eid = env.get("event_id") or env.get("id")
    eid = str(eid) if eid else None
    payload = env.get("payload") if isinstance(env.get("payload"), dict) else {}
    agent = env.get("agent_id") or payload.get("agent_id")
    if agent and cfg.agentline_agent_id and agent != cfg.agentline_agent_id:
        record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome="ignored_agent",
                       raw=None, remote=remote)
        log.warning("agentline webhook for another agent ignored type=%s", etype)
        return 200, {"ok": True, "ignored": "agent"}
    if etype.startswith("call."):
        from . import call_questions as Q
        src = {**env, **payload}
        call_id = src.get("call_id")
        if etype == "call.received":
            Q.remember_call(db, call_id, src.get("from_number") or src.get("from"), src.get("direction"))
        elif etype in ("call.completed", "call.failed", "call.no-answer", "call.busy"):
            Q.call_over(db, call_id, "call_ended")
        elif etype == "call.runtime_failed":
            Q.call_over(db, call_id, "runtime_failed")
        from . import outgoing_calls as OC
        if etype in OC.END_TYPES:  # the end of a call the assistant placed: results, retries (C3)
            outcome = OC.handle_end(db, cfg, etype, env)
            if outcome:
                record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome=outcome,
                               raw=raw, remote=remote)
                return 200, {"ok": True}
        if etype in RELAY_TYPES:
            outcome, _ = Q.handle_utterance(db, cfg, env)
            record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome=outcome,
                           raw=raw, remote=remote)
            return 200, {"ok": True}
    if etype not in FORWARDED:
        record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome="acknowledged",
                       raw=raw, remote=remote)
        log.info("agentline webhook type=%s acknowledged (not forwarded)", etype)
        return 200, {"ok": True}
    name, data, occurred = translate(env, cfg)
    if not eid:
        # No provider id: derive one from the body so retries still dedupe.
        eid = "sha256:" + hashlib.sha256(raw).hexdigest()
        data["providerEventId"] = None
    # G4 contact rules. A retried webhook must not run them twice (they change state and send texts).
    from . import gatekeeper, incoming
    prior = db.one("SELECT outcome FROM webhook_receipts WHERE provider_event_id=? AND outcome IN (" +
                   ",".join("?" * len(gatekeeper.POLICY_OUTCOMES)) + ")", (eid, *gatekeeper.POLICY_OUTCOMES))
    if prior and prior["outcome"] != "forwarded":
        record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome="duplicate",
                       raw=None, remote=remote)
        return 200, {"ok": True, "duplicate": True}
    sender = data.get("from") if etype == "sms.received" and isinstance(data.get("from"), str) else None
    # Any text or call from an existing contact restarts the introduction count, before Dante sees the event
    # (John, 2026-12-13: someone who texts us knows who we are). Contacts are looked up before the rules
    # run: a contact the rules create for an unknown number keeps the new-contact default (John, 2026-12-13).
    caller = data.get("from") if (etype == "call.received" and data.get("direction") != "outbound") else None
    known_before = []
    if not prior and (sender or caller) and not data.get("synthetic"):
        from . import contacts as C
        known_before = C.contact_ids_for_phone(db, sender or caller, cfg.default_country_code)
    if not prior:
        if etype == "sms.received":
            policy = gatekeeper.inbound_sms(db, cfg, name=name, data=data, eid=eid, occurred=occurred)
        elif etype.startswith("call."):
            policy = gatekeeper.inbound_call(db, cfg, etype=etype, data=data, eid=eid)
        else:
            policy = "forwarded"
        if policy == "forwarded" and sender and incoming.over_rate_limit(db, cfg, sender, eid):
            policy = "rate_limited"
        if policy == "forwarded" and sender:
            from . import contacts as C
            from .send_rules import paused
            try:
                num = C.normalize_phone(sender, cfg.default_country_code)
            except Exception:
                num = sender
            if paused(db, num):
                policy = "loop_paused"
        if known_before:
            C.record_conversation(db, known_before)
        if policy != "forwarded":
            record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome=policy,
                           raw=raw, remote=remote, sender=sender)
            log.info("agentline webhook type=%s provider_id=%s -> %s (not sent to the assistant)", etype, eid, policy)
            return 200, {"ok": True}
    if etype.startswith("call."):
        to_dante, emailed = route_call(db, cfg, env, etype, eid, data)
        if etype == "call.completed":          # the CRM's own record: whole, and whoever is told about the call
            from .clients import keep_call
            keep_call(db, {**env, **payload})
        if not to_dante:
            dup = emailed is False
            outcome = "duplicate" if dup else ("emailed" if emailed else "routed_email")
            record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome=outcome,
                           raw=raw, remote=remote)
            log.info("agentline webhook type=%s provider_id=%s -> %s", etype, eid, outcome)
            return 200, {"ok": True, "duplicate": dup}
    data["senderContact"] = _sender_contact(db, cfg, data.get("from"))
    if cfg.scheduling_open and data.get("direction") != "outbound":
        _mark_booking_only(db, cfg, data)
    if name in ("sms.received", "call.completed"):
        incoming.annotate(db, cfg, name, data)
        if not prior and incoming.handle_flagged(db, cfg, name=name, data=data, eid=eid, occurred=occurred):
            record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True, outcome="flag_held",
                           raw=raw, remote=remote, sender=sender)
            log.info("agentline webhook type=%s provider_id=%s -> flag_held (not sent to the assistant)", etype, eid)
            return 200, {"ok": True}
    res = enqueue_event(db, cfg, name=name, data=data, source="agentline", provider_event_id=eid,
                        occurred_at=occurred)
    record_receipt(db, cfg, event_type=etype, provider_event_id=eid, sig_ok=True,
                   outcome="duplicate" if res["duplicate"] else "accepted", raw=raw, remote=remote, sender=sender)
    who = mask_phone(data.get("from")) if isinstance(data.get("from"), str) else "-"
    log.info("agentline webhook type=%s provider_id=%s from=%s -> %s%s", etype, eid, who, res["eventId"],
             " (duplicate)" if res["duplicate"] else "")
    return 200, {"ok": True, "duplicate": res["duplicate"]}
