"""OAuth 2.1 authorization server and resource checks for the MCP endpoint (G2).

What ChatGPT needs (OpenAI Apps SDK "Authentication" page and the MCP authorization
spec 2025-11-25, read 2026-12-12):
- RFC 9728 protected resource metadata, RFC 8414 authorization server metadata;
- Dynamic Client Registration (RFC 7591); ChatGPT registers once per connection;
- authorization code + PKCE S256 only; the `resource` parameter (RFC 8707) on both the
  authorize and token requests, and tokens accepted only for this resource;
- `iss` in the authorization response (RFC 9207), so ChatGPT uses its stable redirect URI;
- 401 + `WWW-Authenticate: Bearer resource_metadata="..."` when the token is missing or bad.

Single owner: the person signing in is an admin of this panel (password + TOTP), and
every token acts for the one principal the bridge serves. Tokens are opaque random
strings; only their SHA-256 is stored. Refresh tokens rotate on every use, and a reused
refresh token revokes its whole family.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from flask import Blueprint, g, current_app, jsonify, redirect, render_template, request, session, url_for

from . import auth

log = logging.getLogger("bridge")
oauth_bp = Blueprint("oauth", __name__, template_folder="templates")
SCOPE = "dante"
ACCESS_PREFIX, REFRESH_PREFIX = "dgw_at_", "dgw_rt_"


def _ctx():
    b = current_app.extensions["bridge"]
    return b["cfg"], b["db"], b["limiter"]


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issuer(cfg) -> str:
    return cfg.public_base_url.rstrip("/")


def resource_id(cfg) -> str:
    return issuer(cfg) + "/mcp"


def prm_url(cfg) -> str:
    return issuer(cfg) + "/.well-known/oauth-protected-resource"


def _same_resource(cfg, value: str | None) -> bool:
    return value is None or value.rstrip("/") == resource_id(cfg)


def _err(error: str, description: str, status: int = 400):
    resp = jsonify(error=error, error_description=description)
    resp.status_code = status
    return resp


# --- discovery ------------------------------------------------------------------

@oauth_bp.get("/.well-known/oauth-protected-resource")
@oauth_bp.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata():
    cfg, _, _ = _ctx()
    return jsonify(resource=resource_id(cfg), authorization_servers=[issuer(cfg)], scopes_supported=[SCOPE],
                   bearer_methods_supported=["header"], resource_name=f"{cfg.app_name} (AgentLine Events)")


@oauth_bp.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata():
    cfg, _, _ = _ctx()
    base = issuer(cfg)
    doc = dict(
        issuer=base,
        authorization_endpoint=base + "/oauth/authorize",
        token_endpoint=base + "/oauth/token",
        revocation_endpoint=base + "/oauth/revoke",
        response_types_supported=["code"],
        response_modes_supported=["query"],
        grant_types_supported=["authorization_code", "refresh_token"],
        code_challenge_methods_supported=["S256"],
        token_endpoint_auth_methods_supported=["none", "client_secret_post", "client_secret_basic"],
        revocation_endpoint_auth_methods_supported=["none", "client_secret_post", "client_secret_basic"],
        scopes_supported=[SCOPE],
        authorization_response_iss_parameter_supported=True,
    )
    if cfg.oauth_registration_enabled:
        doc["registration_endpoint"] = base + "/oauth/register"
    return jsonify(doc)


# --- dynamic client registration (RFC 7591) ---------------------------------------

def _redirect_allowed(cfg, uri: str) -> bool:
    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if u.scheme != "https" or u.fragment or not u.netloc or "\\" in uri:
        return False
    return any(uri.startswith(p) for p in cfg.oauth_redirect_prefixes)


@oauth_bp.post("/oauth/register")
def register():
    cfg, db, limiter = _ctx()
    ip = request.remote_addr or "?"
    if not cfg.oauth_registration_enabled:
        return _err("access_denied", "client registration is turned off", 403)
    if not limiter.allow("oauth-register:" + ip):
        return _err("temporarily_unavailable", "rate limited", 429)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _err("invalid_client_metadata", "expected a JSON object")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 5 or not all(isinstance(u, str) for u in uris):
        return _err("invalid_redirect_uri", "redirect_uris must be a list of 1-5 URLs")
    bad = [u for u in uris if not _redirect_allowed(cfg, u)]
    if bad:
        log.warning("oauth register refused redirect_uri host=%s from %s", urlsplit(bad[0]).netloc[:60], ip)
        return _err("invalid_redirect_uri", "redirect_uri is not on this server's allowlist")
    method = body.get("token_endpoint_auth_method", "client_secret_basic")
    if method not in ("none", "client_secret_post", "client_secret_basic"):
        return _err("invalid_client_metadata", "unsupported token_endpoint_auth_method")
    grants = body.get("grant_types", ["authorization_code"])
    if not isinstance(grants, list) or not set(grants) <= {"authorization_code", "refresh_token"}:
        return _err("invalid_client_metadata", "unsupported grant_types")
    rtypes = body.get("response_types", ["code"])
    if rtypes != ["code"]:
        return _err("invalid_client_metadata", "only response_types [\"code\"] is supported")
    name = str(body.get("client_name") or "Unnamed app")[:128]
    name = "".join(ch for ch in name if ch.isprintable())
    active = db.one("SELECT COUNT(*) c FROM oauth_clients WHERE revoked_at IS NULL")["c"]
    if active >= cfg.oauth_max_clients:
        return _err("access_denied", "too many registered apps; remove some on the Connected apps page", 403)
    client_id = "dgwc_" + secrets.token_urlsafe(18)
    secret = None if method == "none" else "dgws_" + secrets.token_urlsafe(32)
    now = int(time.time())
    db.execute("INSERT INTO oauth_clients(client_id, client_secret_hash, client_name, redirect_uris, "
               "token_auth_method, created_at, created_ip) VALUES (?,?,?,?,?,?,?)",
               (client_id, _h(secret) if secret else None, name, json.dumps(uris), method, now, ip))
    auth.audit(db, "oauth", "oauth.client_registered", {"client_id": client_id, "client_name": name,
                                                        "redirect_hosts": sorted({urlsplit(u).netloc for u in uris})}, ip)
    log.info("oauth client registered %s (%s) from %s", client_id, method, ip)
    out = dict(client_id=client_id, client_id_issued_at=now, client_name=name, redirect_uris=uris,
               token_endpoint_auth_method=method, grant_types=sorted(set(grants) | {"authorization_code"}),
               response_types=["code"], scope=SCOPE)
    if secret:
        out.update(client_secret=secret, client_secret_expires_at=0)
    resp = jsonify(out)
    resp.status_code = 201
    return resp


def _client(db, client_id):
    if not client_id:
        return None
    c = db.one("SELECT * FROM oauth_clients WHERE client_id=?", (str(client_id)[:64],))
    return c if c and not c["revoked_at"] else None


# --- authorization endpoint ---------------------------------------------------------

def _redirect_with(uri: str, params: dict) -> str:
    u = urlsplit(uri)
    q = parse_qsl(u.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), ""))


@oauth_bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    from .admin import current_user
    cfg, db, _ = _ctx()
    args = request.args if request.method == "GET" else request.form
    client = _client(db, args.get("client_id"))
    redirect_uri = args.get("redirect_uri")
    # Errors before the redirect URI is trusted are shown here, never redirected (RFC 6749 4.1.2.1).
    if not client:
        return render_template("oauth/error.html", message="Unknown or removed app."), 400
    registered = json.loads(client["redirect_uris"])
    if redirect_uri is None and len(registered) == 1:
        redirect_uri = registered[0]
    if redirect_uri not in registered:
        return render_template("oauth/error.html", message="The app's return address doesn't match its registration."), 400
    state = args.get("state")

    def fail(error, desc):
        return redirect(_redirect_with(redirect_uri, {"error": error, "error_description": desc, "state": state,
                                                      "iss": issuer(cfg)}))

    if args.get("response_type") != "code":
        return fail("unsupported_response_type", "only response_type=code is supported")
    challenge, method = args.get("code_challenge", ""), args.get("code_challenge_method")
    if method != "S256" or not (43 <= len(challenge) <= 128):
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
    resource = args.get("resource")
    if not _same_resource(cfg, resource):
        return fail("invalid_target", "unknown resource")
    scopes = set((args.get("scope") or SCOPE).split())
    if not scopes <= {SCOPE}:
        return fail("invalid_scope", f"the only scope is {SCOPE}")

    # The consent form's response redirects to the app; let the page's CSP allow that one origin.
    ru = urlsplit(redirect_uri)
    g.form_action_origin = f"{ru.scheme}://{ru.netloc}"

    user = current_user()
    if not user:
        # Back here after signing in (same-site navigation, so the session cookie is sent).
        if request.method != "GET":
            return render_template("oauth/error.html", message="Your sign-in expired. Start again from the app."), 400
        session["oauth_next"] = request.full_path
        return redirect(url_for("admin.login", next=request.full_path))

    if request.method == "GET":
        return render_template("oauth/consent.html", user=user, client=client,
                               redirect_host=urlsplit(redirect_uri).netloc, params=args)
    if request.form.get("decision") != "allow":
        auth.audit(db, user["username"], "oauth.denied", {"client_id": client["client_id"]}, request.remote_addr)
        return fail("access_denied", "the owner declined")
    code = secrets.token_urlsafe(32)
    db.execute("INSERT INTO oauth_codes(code_hash, client_id, user_id, redirect_uri, code_challenge, resource, scope, "
               "expires_at) VALUES (?,?,?,?,?,?,?,?)",
               (_h(code), client["client_id"], user["id"], redirect_uri, challenge, resource_id(cfg), SCOPE,
                int(time.time()) + cfg.oauth_code_ttl_s))
    auth.audit(db, user["username"], "oauth.approved", {"client_id": client["client_id"],
                                                        "client_name": client["client_name"]}, request.remote_addr)
    return redirect(_redirect_with(redirect_uri, {"code": code, "state": state, "iss": issuer(cfg)}))


# --- token endpoint ---------------------------------------------------------------------

def _client_auth(db):
    """Authenticate the client per its registered method. Returns (client, error_response)."""
    cid, secret = request.form.get("client_id"), request.form.get("client_secret")
    hdr = request.headers.get("Authorization", "")
    if hdr.lower().startswith("basic "):
        try:
            from urllib.parse import unquote
            raw = base64.b64decode(hdr[6:].strip()).decode()
            cid, secret = (unquote(x) for x in raw.split(":", 1))
        except Exception:
            return None, _err("invalid_client", "bad Basic credentials", 401)
    client = _client(db, cid)
    if not client:
        return None, _err("invalid_client", "unknown client", 401)
    if client["client_secret_hash"]:
        if not secret or not hmac.compare_digest(_h(secret), client["client_secret_hash"]):
            return None, _err("invalid_client", "client authentication failed", 401)
    return client, None


def _issue(db, cfg, client_id, user_id, family_id):
    now = int(time.time())
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    rows = [(_h(access), "access", now + cfg.oauth_access_ttl_s), (_h(refresh), "refresh", now + cfg.oauth_refresh_ttl_s)]
    with db.transaction() as c:
        for th, kind, exp in rows:
            c.execute("INSERT INTO oauth_tokens(token_hash, kind, family_id, client_id, user_id, scope, resource, "
                      "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      (th, kind, family_id, client_id, user_id, SCOPE, resource_id(cfg), now, exp))
        c.execute("UPDATE oauth_clients SET last_used_at=? WHERE client_id=?", (now, client_id))
    return jsonify(access_token=access, token_type="Bearer", expires_in=cfg.oauth_access_ttl_s,
                   refresh_token=refresh, scope=SCOPE)


def _revoke_family(db, family_id, why):
    n = db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL",
                   (int(time.time()), family_id)).rowcount
    log.warning("oauth token family revoked (%s): %s tokens", why, n)


@oauth_bp.post("/oauth/token")
def token():
    cfg, db, limiter = _ctx()
    if not limiter.allow("oauth-token:" + (request.remote_addr or "?")):
        return _err("temporarily_unavailable", "rate limited", 429)
    client, error = _client_auth(db)
    if error:
        return error
    grant = request.form.get("grant_type")
    now = int(time.time())
    if not _same_resource(cfg, request.form.get("resource")):
        return _err("invalid_target", "unknown resource")

    if grant == "authorization_code":
        code = request.form.get("code", "")
        with db.transaction() as c:
            row = c.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (_h(code),)).fetchone()
            if row and not row["used_at"]:
                c.execute("UPDATE oauth_codes SET used_at=? WHERE code_hash=?", (now, row["code_hash"]))
        if not row or row["client_id"] != client["client_id"]:
            return _err("invalid_grant", "unknown code")
        if row["used_at"]:
            # A code used twice: revoke what the first use produced (RFC 6749 4.1.2).
            fam = db.one("SELECT family_id FROM oauth_tokens WHERE family_id=?", (row["code_hash"],))
            if fam:
                _revoke_family(db, fam["family_id"], "authorization code reused")
            return _err("invalid_grant", "code already used")
        if row["expires_at"] < now:
            return _err("invalid_grant", "code expired")
        if request.form.get("redirect_uri", row["redirect_uri"]) != row["redirect_uri"]:
            return _err("invalid_grant", "redirect_uri mismatch")
        verifier = request.form.get("code_verifier", "")
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not (43 <= len(verifier) <= 128) or not hmac.compare_digest(expected, row["code_challenge"]):
            return _err("invalid_grant", "PKCE verification failed")
        user = db.one("SELECT * FROM admin_users WHERE id=?", (row["user_id"],))
        if not user or user["disabled"]:
            return _err("invalid_grant", "the approving account is disabled")
        log.info("oauth tokens issued to %s (authorization_code)", client["client_id"])
        return _issue(db, cfg, client["client_id"], row["user_id"], row["code_hash"])

    if grant == "refresh_token":
        presented = request.form.get("refresh_token", "")
        with db.transaction() as c:
            row = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'",
                            (_h(presented),)).fetchone()
            fresh = row and not row["used_at"] and not row["revoked_at"] and row["expires_at"] >= now
            if fresh:
                c.execute("UPDATE oauth_tokens SET used_at=? WHERE id=?", (now, row["id"]))
        if not row or row["client_id"] != client["client_id"]:
            return _err("invalid_grant", "unknown refresh token")
        if row["used_at"] and not row["revoked_at"]:
            _revoke_family(db, row["family_id"], "refresh token reused")
            return _err("invalid_grant", "refresh token already used")
        if not fresh:
            return _err("invalid_grant", "refresh token expired or revoked")
        user = db.one("SELECT * FROM admin_users WHERE id=?", (row["user_id"],))
        if not user or user["disabled"]:
            return _err("invalid_grant", "the approving account is disabled")
        return _issue(db, cfg, client["client_id"], row["user_id"], row["family_id"])

    return _err("unsupported_grant_type", "use authorization_code or refresh_token")


@oauth_bp.post("/oauth/revoke")
def revoke():
    _, db, _ = _ctx()
    client, error = _client_auth(db)
    if error:
        return error
    tok = request.form.get("token", "")
    row = db.one("SELECT family_id, client_id FROM oauth_tokens WHERE token_hash=?", (_h(tok),))
    if row and row["client_id"] == client["client_id"]:
        _revoke_family(db, row["family_id"], "revoked by the client")
    return "", 200  # RFC 7009: same answer whether or not the token existed


# --- resource server side -------------------------------------------------------------------

def check_bearer(cfg, db, header: str | None):
    """Return the token row for a valid access token for this resource, else None."""
    if not header or not header.lower().startswith("bearer "):
        return None
    tok = header[7:].strip()
    if not tok.startswith(ACCESS_PREFIX):
        return None
    now = int(time.time())
    row = db.one("SELECT t.*, u.disabled FROM oauth_tokens t JOIN admin_users u ON u.id=t.user_id "
                 "JOIN oauth_clients c ON c.client_id=t.client_id "
                 "WHERE t.token_hash=? AND t.kind='access' AND t.revoked_at IS NULL AND c.revoked_at IS NULL",
                 (_h(tok),))
    if not row or row["expires_at"] < now or row["disabled"] or row["resource"] != resource_id(cfg) \
            or SCOPE not in row["scope"].split():
        return None
    if not row["last_used_at"] or now - row["last_used_at"] > 60:
        db.execute("UPDATE oauth_tokens SET last_used_at=? WHERE id=?", (now, row["id"]))
        db.execute("UPDATE oauth_clients SET last_used_at=? WHERE client_id=?", (now, row["client_id"]))
    return row


def www_authenticate(cfg, error: str | None = None) -> str:
    parts = [f'Bearer resource_metadata="{prm_url(cfg)}"', f'scope="{SCOPE}"']
    if error:
        parts.append(f'error="{error}"')
    return ", ".join(parts)


def cleanup(db, now: int) -> int:
    with db.transaction() as c:
        n = c.execute("DELETE FROM oauth_codes WHERE expires_at<?", (now - 3600,)).rowcount
        n += c.execute("DELETE FROM oauth_tokens WHERE expires_at<?", (now - 86400,)).rowcount
    return n
