"""CLI helpers for AgentLine webhook configuration (Phase 2/6).

Uses BRIDGE_AGENTLINE_API_KEY from the env file. Run as root, because `set`
and `delete` rewrite /etc/<instance>/bridge.env and restart the
service. Nothing here runs inside the service.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.agentline.cloud"


def _api(cfg_values: dict, method: str, path: str, body: dict | None = None) -> tuple[int, dict | str]:
    key = cfg_values.get("BRIDGE_AGENTLINE_API_KEY", "")
    if not key:
        raise SystemExit("BRIDGE_AGENTLINE_API_KEY is not set in the env file")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        "User-Agent": "agentline-events-bridge"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, raw.decode("utf-8", "replace")[:500]


def read_env(path: str) -> dict:
    from .config import _parse_env_file
    return _parse_env_file(path)


def update_env(path: str, updates: dict[str, str]) -> None:
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    seen = set()
    out = []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in updates:
            out.append(f"{k}={updates[k]}")
            seen.add(k)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    st = os.stat(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(tmp, st.st_mode & 0o777)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, path)


def _base(vals: dict) -> str:
    base = vals.get("BRIDGE_PUBLIC_BASE_URL", "")
    if not base.startswith("https://"):
        raise SystemExit("BRIDGE_PUBLIC_BASE_URL (the site's https address) is not set in the env file")
    return base


def _redact(obj):
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if k in ("secret", "push_token") else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    return obj


def _restart(service: str):
    """Restart the process that serves the webhook: the gateway's <instance>-web unit, or a v0.x unit."""
    web = f"{service}-web.service"
    probe = subprocess.run(["systemctl", "cat", web], capture_output=True)
    subprocess.run(["systemctl", "restart", web if probe.returncode == 0 else service], check=True)


def run(args, env_file: str) -> int:
    vals = read_env(env_file)
    agent = vals.get("BRIDGE_AGENTLINE_AGENT_ID", "")
    if not agent:
        raise SystemExit("BRIDGE_AGENTLINE_AGENT_ID is not set")
    q = "?agent_id=" + urllib.parse.quote(agent)
    service = args.service
    if args.action == "show":
        status, body = _api(vals, "GET", "/v1/webhooks" + q)
        print(status, json.dumps(_redact(body), indent=2))
        return 0 if status < 300 else 1
    if args.action == "test":
        status, body = _api(vals, "POST", "/v1/webhooks/test" + q)
        print(status, json.dumps(_redact(body), indent=2))
        return 0 if status < 300 else 1
    if not args.confirm:
        raise SystemExit(f"'{args.action}' changes the live AgentLine configuration; add --confirm "
                         "(only with the owner's authorization)")
    if args.action == "set":
        status, existing = _api(vals, "GET", "/v1/webhooks" + q)
        print("current webhook config:", status, json.dumps(_redact(existing)))
        secret = "alwh_" + secrets.token_urlsafe(32)
        update_env(env_file, {"BRIDGE_AGENTLINE_WEBHOOK_SECRET": secret, "BRIDGE_AGENTLINE_WEBHOOK_ENABLED": "true"})
        _restart(service)  # receiver ready with the new secret before AgentLine sends anything
        url = _base(vals).rstrip("/") + "/webhooks/agentline"
        body = {"url": url, "agent_id": agent, "secret": secret,
                "signature_header": vals.get("BRIDGE_AGENTLINE_SIGNATURE_HEADER", "X-Webhook-Signature")}
        status, resp = _api(vals, "POST", "/v1/webhooks", body)
        print("set webhook:", status, json.dumps(_redact(resp), indent=2))
        if status >= 300:
            update_env(env_file, {"BRIDGE_AGENTLINE_WEBHOOK_ENABLED": "false"})
            _restart(service)
            return 1
        return 0
    if args.action == "call-wake":
        # Re-register the same URL and secret, changing only the call_wake capability.
        secret = vals.get("BRIDGE_AGENTLINE_WEBHOOK_SECRET", "")
        if not secret:
            raise SystemExit("no webhook secret configured; run 'set' first")
        url = _base(vals).rstrip("/") + "/webhooks/agentline"
        on = args.value == "on"
        body = {"url": url, "agent_id": agent, "secret": secret,
                "signature_header": vals.get("BRIDGE_AGENTLINE_SIGNATURE_HEADER", "X-Webhook-Signature"),
                "capabilities": {"call_wake": on}}
        status, resp = _api(vals, "POST", "/v1/webhooks", body)
        print(f"call_wake {'on' if on else 'off'}:", status, json.dumps(_redact(resp), indent=2))
        return 0 if status < 300 else 1
    if args.action == "release-number":
        # Uninstall: permanently give the agent's number back (AgentLine stops charging for it).
        status, body = _api(vals, "GET", "/v1/numbers")
        nums = [n for n in (body if isinstance(body, list) else []) if n.get("agent_id") == agent
                and n.get("status") == "active"]
        if not nums:
            print("no active number on this agent")
            return 0
        rc = 0
        for n in nums:
            status, resp = _api(vals, "POST", f"/v1/numbers/{n['id']}/release")
            print("release", n.get("phone_number"), status, json.dumps(_redact(resp))[:300])
            rc |= status >= 300
        return rc
    if args.action == "delete-agent":
        status, resp = _api(vals, "DELETE", f"/v1/agents/{urllib.parse.quote(agent)}")
        print("delete agent:", status, json.dumps(_redact(resp))[:300])
        return 0 if status < 300 else 1
    if args.action == "delete":
        status, resp = _api(vals, "DELETE", "/v1/webhooks" + q)
        print("delete webhook:", status, json.dumps(_redact(resp)))
        update_env(env_file, {"BRIDGE_AGENTLINE_WEBHOOK_ENABLED": "false"})
        _restart(service)
        return 0 if status < 300 else 1
    return 2
