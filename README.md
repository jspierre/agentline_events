# AgentLine MCP Events Bridge

A small self-hosted service that lets Dante (a ChatGPT dot) react to incoming AgentLine
SMS and call events through OpenAI's native **MCP Events**, with no polling, no OpenAI API
key and no second AI assistant. Dante keeps using the existing AgentLine plugin to reply.

```
Incoming SMS ─► AgentLine ─(signed webhook, Phase 2)─► this bridge ─(signed MCP event)─► ChatGPT / Dante
                                                                                             │
                                                                     existing AgentLine MCP ◄┘ ─► reply SMS
```

Status (v0.4.0, 2026-12-12): **in production.** The AgentLine webhook is connected; a real text to
Dante's number activated his dot, and he replied by SMS about 40 seconds after it was sent. Calls are
answered by AgentLine's voice, which takes a message; the transcript is sent to Dante when the call ends.
Acceptance results: `docs/POC-TESTS.md`.

## Architecture

- `agentline_bridge/server.py`: HTTP front end on 127.0.0.1:8791, behind Apache (TLS).
  Routes: `POST /mcp/<token>` (MCP, Streamable HTTP), `GET /health`, `GET /ready`.
  `POST /webhooks/agentline` (AgentLine receiver; 404 until enabled).
- `mcp.py`: JSON-RPC `initialize`, `ping`, `tools/list|call` (one read-only `bridge_status` tool),
  `events/list`, `events/subscribe`, `events/unsubscribe`.
- `subscriptions.py`: validation, deterministic IDs, callback verification, TTL and secret rotation.
- `delivery.py`: durable outbox in SQLite; fan-out, dedup, Standard Webhooks signing,
  retries with exponential backoff, dead letters, cleanup and retention.
- `netguard.py`: callback URL rules and the SSRF-safe transport (public IPs only, pinned IP, no redirects).
- `signing.py`: Standard Webhooks HMAC-SHA256.
- `call_policy.py`: optional hang-up of inbound calls (off; AgentLine's hang-up did not disconnect callers).
- `agentline.py`: AgentLine signature check, dedup, translation to MCP events; `agentline_admin.py`: CLI to show/test/set/delete the AgentLine webhook.
- `__main__.py`: CLI for admin tasks and synthetic events. There are no admin HTTP endpoints.

Python 3.10+ standard library only; no third-party dependencies (`requirements.txt` is empty on purpose).

## Configuration

Copy `deploy/bridge.env.example` to `/etc/agentline-bridge/bridge.env` (the install script does
this and generates the MCP token). Every setting is documented in the example file.
Secrets live only there and in the database, never in the repository.

## Install and uninstall

```bash
sudo deploy/install.sh [--apache]     # creates user, dirs, config, DB, systemd unit; --apache also proxies the site
sudo deploy/show-mcp-url.sh           # URL to add in ChatGPT > Plugins > Add custom MCP server (auth: None)
sudo deploy/uninstall.sh              # removes all of it; asks before deleting data, writes a final backup first
```

What the install puts outside this folder, all removed by the uninstall:
system user `agentline-bridge`; `/etc/agentline-bridge/` (config, 0750/0640);
`/var/lib/agentline-bridge/` (database and install manifest, 0700);
`/etc/systemd/system/agentline-bridge.service`; with `--apache`, the Apache module `proxy_http`
(disabled again only if no other site uses proxying). No cron jobs, fail2ban files, logrotate files
(logs go to journald) or MySQL databases are used.
If the AgentLine webhook is connected, the uninstall offers to delete it first.
The uninstall leaves the vhost, certificate and site folder to JLSAdmin, and lists what to remove
in AgentLine (webhook) and ChatGPT (plugin).

## Testing

```bash
python3 -m unittest discover -s tests -t .
```

Synthetic event (after Dante has subscribed):

```bash
sudo -u agentline-bridge env BRIDGE_ENV_FILE=/etc/agentline-bridge/bridge.env \
  python3 -m agentline_bridge emit-test --from +15042501616 --body "PoC test, please reply OK"
```

## Security notes

- MCP access uses a 256-bit capability URL, because ChatGPT custom servers support only OAuth or no auth.
  Treat the URL as a password. OAuth 2.1 is planned for Phase 4.
- Message bodies are untrusted. The event description and server instructions tell ChatGPT so.
  The bridge never acts on message content and has no tools that send anything.
- The service runs as an unprivileged user under strict systemd sandboxing, with request size limits,
  per-IP rate limiting and redacted logs.

## Documents

- `docs/PLAN.md`: verified protocol requirements, discrepancies, design, and what is needed from John.
- `docs/POC-TESTS.md`: test procedure and recorded results.
- `docs/OPERATIONS.md`: deploy, monitoring, backup and restore, upgrade and rollback, troubleshooting.
- `docs/FUTURE-GATEWAY-PLAN.md`: plan for a future build (not started): Dante connects only to this server, with rules, contacts, admin panel, OAuth and MySQL.
