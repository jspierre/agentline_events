"""After somebody moved to AgenticFlowz (John, 2026-12-29): this old address only shows the way there.

Off unless BRIDGE_MOVED_TO is set, which deploy/moved.sh does once everything was copied; the worker is stopped then. The CRM on their phone
shows one page with one button. It opens the new site in Chrome, whatever their own browser is, with a one-time link that signs them in and sets
up their fingerprint there. Only somebody signed in here is given that link. Calls, texts and the assistant get "not available": the new site
has them now."""
from __future__ import annotations

from urllib.parse import quote

from flask import g, jsonify, redirect, request, url_for

from .config import Config

OPEN = {"static", "health", "crm.static", "crm.manifest", "crm.signin_options", "crm.signin_verify"}


def chrome_link(url: str) -> str:
    """Opens in Chrome; without Chrome, in the browser they have (here=1: don't try Chrome again)."""
    scheme, rest = url.split("://", 1)
    back = url + ("&" if "?" in url else "?") + "here=1"
    return f"intent://{rest}#Intent;scheme={scheme};package=com.android.chrome;S.browser_fallback_url={quote(back, safe='')};end"


def gate(cfg: Config):
    """What to answer instead of the gateway's own page, or None to go on."""
    if not cfg.moved_to or request.endpoint in OPEN or (request.endpoint or "").startswith("icon_"):
        return None
    if request.method not in ("GET", "HEAD") or not (request.path == "/" or request.path.startswith(("/crm", "/admin"))):
        return jsonify(error="this gateway has moved"), 503
    if not request.path.startswith("/crm/"):
        return redirect(url_for("crm.today"))
    from . import crm
    user = crm.current()
    if request.endpoint == "crm.signin" and not user:
        return None                                          # their fingerprint opens it as always; the button comes after it
    plain = cfg.moved_to + "/crm/"
    link = cfg.moved_link if user and cfg.moved_link else None
    if link and "Android" in request.headers.get("User-Agent", ""):
        link = chrome_link(link)
    g.crm_user = None                                        # the page stands alone, like the sign-in page: no menu, in the middle
    return crm.page("moved.html", bare=True, link=link, plain=plain, signed=bool(user))
