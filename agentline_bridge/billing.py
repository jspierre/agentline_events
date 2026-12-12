"""AgentLine account balance for the dashboard (John, 2026-12-12). Read-only, free: GET /v1/billing/balance.

Cached for balance_cache_s so the dashboard stays fast; a failure is shown, never raised.
"""

from __future__ import annotations

import logging
import threading
import time

from .config import Config

log = logging.getLogger("bridge")
_lock = threading.Lock()
_cache: dict = {}


def _date(s) -> str | None:
    return str(s)[:10] if s else None


def _minutes(seconds) -> int | None:
    return int(seconds) // 60 if isinstance(seconds, (int, float)) else None


def summarize(d: dict, cfg: Config) -> dict:
    """The parts of AgentLine's answer the dashboard shows."""
    from .contacts import format_phone
    bal = d.get("balance")
    aff = d.get("affordable") or {}
    out = {"balance": bal if isinstance(bal, (int, float)) else None, "currency": d.get("currency") or "USD",
           "afford_minutes": aff.get("call_minutes"), "afford_sms": aff.get("inbound_sms_messages")}
    out["low"] = out["balance"] is not None and out["balance"] < cfg.balance_warn_below
    plan = d.get("plan")
    if isinstance(plan, dict):
        a = plan.get("allowance") or {}
        out["plan"] = {"name": plan.get("name"), "status": plan.get("status"),
                       "next_payment": _date(plan.get("next_payment_at")), "ends": _date(plan.get("ends_at")),
                       "cancelling": bool(plan.get("cancel_at_period_end")),
                       "sms_remaining": a.get("sms_remaining"), "sms_included": a.get("sms_included"),
                       "minutes_remaining": _minutes(a.get("call_seconds_remaining")),
                       "minutes_included": _minutes(a.get("call_seconds_included")) or a.get("call_minutes_included"),
                       "resets": _date(a.get("resets_at"))}
    trial = d.get("trial")
    if isinstance(trial, dict) and trial.get("status") == "active":
        out["trial"] = {"ends": _date(trial.get("ends_at")), "sms_remaining": trial.get("sms_remaining"),
                        "sms_included": trial.get("sms_included"),
                        "minutes_remaining": _minutes(trial.get("call_seconds_remaining")),
                        "minutes_included": trial.get("call_minutes_included")}
    out["renewals"] = [{"number": format_phone(r["phone_number"]) if r.get("phone_number") else "?",
                        "renews": _date(r.get("renews_at")), "covered": bool(r.get("covered_by_plan")),
                        "fee": r.get("renewal_fee"), "release_due": _date(r.get("release_due_at"))}
                       for r in d.get("number_renewals") or [] if isinstance(r, dict)]
    return out


def account(cfg: Config, refresh: bool = False) -> dict:
    """{"ok": True, "data": {...}, "fetched_at": ts} or {"ok": False, "error": "..."}."""
    if not cfg.agentline_api_key:
        return {"ok": False, "error": "no AgentLine API key is set"}
    now = time.time()
    with _lock:
        hit = _cache.get("v")
        if hit and not refresh and now - hit["fetched_at"] < cfg.balance_cache_s:
            return hit
    from .history import HistoryError, agentline_get
    try:
        raw = agentline_get(cfg, "/v1/billing/balance")
        if not isinstance(raw, dict):
            raise HistoryError("unexpected answer")
        v = {"ok": True, "data": summarize(raw, cfg), "fetched_at": now}
    except HistoryError as e:
        log.warning("AgentLine balance not available: %s", e)
        v = {"ok": False, "error": str(e), "fetched_at": now}
    with _lock:
        _cache["v"] = v
    return v
