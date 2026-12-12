# Operations

All commands run on JLS8 as root from `/var/www/dante.jlssrv.com/html` unless noted.
`bridge` below means:

```bash
bridge() { sudo -u agentline-bridge env BRIDGE_ENV_FILE=/etc/agentline-bridge/bridge.env python3 -m agentline_bridge "$@"; }
```

## Deploy

```bash
deploy/install.sh              # service only (loopback 127.0.0.1:8791)
deploy/install.sh --apache     # also enable mod_proxy_http and proxy the site to the bridge
deploy/show-mcp-url.sh         # the URL to paste into ChatGPT (secret)
```

Apache: the site's `.htaccess` holds `RewriteRule ^(.*)$ http://127.0.0.1:8791/$1 [P,L]` (template `deploy/htaccess.proxy`). The vhost already has `AllowOverride All`, so JLSAdmin's vhost file is not edited. `deploy/apache-vhost-example.conf` shows the vhost alternative. TLS is terminated by Apache with the existing Let's Encrypt certificate.

## Configuration

`/etc/agentline-bridge/bridge.env` (template `deploy/bridge.env.example`). Change it, then `systemctl restart agentline-bridge`.
To rotate the MCP token: set a new `BRIDGE_MCP_PATH_TOKEN` (`python3 -m agentline_bridge gen-token`), restart, and update the URL in ChatGPT (Plugins > the plugin > edit). Then ask Dante to re-subscribe.

## Database

- Location: `/var/lib/agentline-bridge/bridge.db` (SQLite, WAL, 0600).
- Initialize or migrate: `bridge init-db` (also runs automatically before every service start). Migrations are forward-only, numbered in `agentline_bridge/db.py`, tracked by `PRAGMA user_version`.

## Health monitoring

- `GET https://dante.jlssrv.com/health`: liveness (process answers).
- `GET https://dante.jlssrv.com/ready`: database reachable and delivery worker loop ran in the last 60 s; 503 otherwise.
- `bridge subs`: subscriptions, expiry, last delivery, last error. If no active subscription exists, ChatGPT stopped refreshing; ask Dante to subscribe again.
- `bridge deliveries [--dead]`: delivery attempts and dead letters.
- Logs: `journalctl -u agentline-bridge`. They never contain secrets, tokens, full callback URLs, message bodies or full phone numbers.

Example external check (cron or an uptime monitor): `curl -fsS https://dante.jlssrv.com/ready`.

## Backup and restore

```bash
# Backup (online, consistent)
sqlite3 /var/lib/agentline-bridge/bridge.db ".backup '/root/agentline-bridge-$(date +%F).db'"
cp -p /etc/agentline-bridge/bridge.env /root/agentline-bridge-$(date +%F).env   # contains secrets
chmod 600 /root/agentline-bridge-*

# Restore
systemctl stop agentline-bridge
install -m 0600 -o agentline-bridge -g agentline-bridge /root/agentline-bridge-DATE.db /var/lib/agentline-bridge/bridge.db
rm -f /var/lib/agentline-bridge/bridge.db-wal /var/lib/agentline-bridge/bridge.db-shm
systemctl start agentline-bridge
```

Losing the database only loses subscriptions and history; ChatGPT can re-subscribe. Losing `bridge.env` changes the MCP URL, so the plugin must be updated in ChatGPT.

## Upgrade and rollback

The code is a git checkout; releases are tagged (`v0.1.0`, ...).

```bash
sqlite3 /var/lib/agentline-bridge/bridge.db ".backup '/root/agentline-bridge-pre-upgrade.db'"
git fetch && git checkout vX.Y.Z
python3 -m unittest discover -s tests -t .
systemctl restart agentline-bridge && curl -fsS http://127.0.0.1:8791/ready
```

Rollback: `git checkout <previous tag>`; if the upgrade ran a database migration, also restore the pre-upgrade backup (migrations are forward-only). After changing events, rescan the plugin in ChatGPT.

## Troubleshooting

| Symptom | Check |
|---|---|
| ChatGPT cannot connect | `curl https://dante.jlssrv.com/health`; `systemctl status agentline-bridge`; `apache2ctl -M \| grep proxy_http`; the token in the URL matches `bridge.env` (a wrong token returns 404 and logs `bad path token`). |
| `sms.received` not shown in ChatGPT | Rescan/refresh the plugin; journal should show `mcp events/list`. |
| Subscribe fails with `-32015` | `data.reason`: `blocked_address` (callback resolves to a private IP or is not in the allowlist), `timeout`, `unreachable`, `tls_error`, `challenge_failed`. |
| ChatGPT offers a schedule instead | You are not in a dot or Work chat. Delete the scheduled task and ask in Dante's dot. |
| Events not delivered | `bridge subs` (active? expired?), `bridge deliveries` (status and last error). `bridge retry-dead` requeues dead letters. |
| `/ready` returns 503 | Worker loop stalled or database locked; see the journal; restart the service. |

## AgentLine webhook (Phase 2/6)

Run as root; uses `BRIDGE_AGENTLINE_API_KEY` from the env file.

```bash
python3 -m agentline_bridge agentline-webhook show|test
python3 -m agentline_bridge agentline-webhook set --confirm      # only with John's authorization
python3 -m agentline_bridge agentline-webhook delete --confirm   # rollback
python3 -m agentline_bridge receipts [--raw]                     # what AgentLine sent
```

`set` generates a new signing secret, saves it, enables the receiver and restarts the bridge before registering the webhook, so no early events are rejected. AgentLine allows one webhook per agent: `set` replaces any existing one (it prints the current config first). After the payload format is confirmed, set `BRIDGE_STORE_RAW_WEBHOOKS=false`.

## Phone calls

- AgentLine's own voice answers calls and takes messages. Its greeting and instructions are agent settings in AgentLine (`initial_greeting`, `system_prompt`), not in this repo. Every change made from here saved the previous values to `/var/lib/agentline-bridge/agent-settings-before-*.json`.
- `call.completed` (with transcript) goes to Dante if he is subscribed (`subs`).
- The hang-up policy (`BRIDGE_HANGUP_INBOUND_CALLS=all`) exists but is off: AgentLine's hang-up endpoint did not disconnect callers. `python3 -m agentline_bridge calls` lists any hang-up attempts.
- `agentline-webhook call-wake on|off --confirm` toggles AgentLine's `call_wake` capability (currently off).

## Uninstall

`deploy/uninstall.sh` (prompts before deleting data; writes a final backup to /root first). See README.
