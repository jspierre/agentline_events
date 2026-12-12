# AgentLine MCP Events Bridge: technical implementation plan

Status (2026-12-12): **All phases live and accepted.** AgentLine webhook connected 01:10; a real text activated Dante, who replied by SMS about 40 s after it was sent. See docs/POC-TESTS.md.

Sources reviewed 2026-12-11:
- OpenAI MCP Events: https://developers.openai.com/plugins/build/mcp-events (no version or date shown; references protocol 2026-07-28)
- OpenAI plugin connect and auth guides: https://developers.openai.com/apps-sdk/deploy/connect-chatgpt and https://developers.openai.com/plugins/build/auth
- ChatGPT dots: https://learn.chatgpt.com/docs/dots
- MCP Events draft ("Design Sketch", 2026-02-19): https://github.com/modelcontextprotocol/ext-events (moved from experimental-ext-triggers-events)
- AgentMail MCP Events: https://docs.agentmail.to/integrations/mcp-events
- AgentLine: https://agentline.cloud/skill.md and https://api.agentline.cloud/openapi.json

## 1. Verified MCP Events protocol requirements

| Item | Requirement (OpenAI page unless noted) | Bridge |
|---|---|---|
| Transport | Streamable HTTP with `initialize`, or MCP 2.0 HTTP (`2026-07-28`, `server/discover`) | Streamable HTTP, JSON responses (no SSE needed) |
| Capability | `"events": {}` in `initialize` `result.capabilities`, beside `tools` | Done |
| Endpoint | Event methods on the same authenticated MCP endpoint as the tools | `/mcp/<token>` |
| `events/list` | `events[]` of `{name, description, delivery: ["webhook"], inputSchema, payloadSchema}`; optional `nextCursor` | `sms.received` |
| `events/subscribe` | params `name, arguments, delivery{mode:"webhook", url, secret}, cursor, ttlMs?`; result `{id, refreshBefore, cursor, truncated}` | Done |
| Subscription ID | Deterministic from principal + callback URL + name + canonical-JSON arguments; idempotent | `sub_` + SHA-256 prefix |
| Secret | `whsec_` + base64 decoding to 24-64 bytes, supplied by ChatGPT | Validated |
| Refresh | ChatGPT re-subscribes before `refreshBefore`; `ttlMs:null` = no expiry requested; may rotate secret, sign with both during overlap | Default 72 h, max 30 days, 24 h dual-signing |
| Verification | Signed POST `{"type":"verification","challenge":...}`; expect 2xx with `{"challenge": same}`; cache per principal+URL | Done, 7-day cache |
| Delivery | One POST per event; body `{eventId, name, timestamp, data, cursor}`; headers `webhook-id` (= eventId), `webhook-timestamp`, `webhook-signature` (`v1,<b64 HMAC-SHA256>`), `X-MCP-Subscription-Id` | Done; Standard Webhooks test vector passes |
| Size | Body at most 256 KiB | Enforced |
| Responses | Any 2xx = received; no redirects; 410 and 413 not retried; others retried with exponential backoff, same eventId | Done |
| Callback safety | HTTPS only, no credentials or fragment, resolve and reject non-public IPs, connect to the validated IP keeping hostname for TLS, no redirects, no proxy (also for verification) | Done; also rejects IP-literal hosts and non-443 ports |
| `events/unsubscribe` | params `name, arguments, delivery{mode,url}`; result `{}`; idempotent | Done |
| Not supported by ChatGPT | Polling, streaming, `gap`/`terminated` control messages | Not implemented |

### Discrepancies and unsupported assumptions found

1. **MCP authentication.** ChatGPT custom MCP servers support **OAuth 2.1 (PKCE, DCR or CIMD) or no auth**. They cannot send a static API key or bearer header. A "bearer token" design is therefore not possible. Phase 1 uses a **capability URL** (`/mcp/<256-bit token>`, no-auth mode). Phase 4 should add a minimal single-user OAuth 2.1 server if you want stronger auth (see section 4).
2. **Error code for callback failure.** OpenAI's page says `-32015 CallbackEndpointError`. The current MCP draft renumbered it to `-32027` (the `-32011..-32015` range was abandoned). ChatGPT is the client, so the bridge uses `-32015`. Other errors use the draft's codes (`-32602`, `-32023` NotFound, `-32024` Forbidden, `-32025` ResourceExhausted, `-32026` Unsupported).
3. **Where events work.** Events run only in **dots and Work chats** (web, or desktop with Cloud). In ordinary chats ChatGPT may silently create a scheduled poll instead. That is the substitution this project must not accept, so the subscribe step must be done from Dante's dot.
4. **Private plugins.** No page says whether a privately added custom MCP server can use events. The OpenAI testing guide implies it ("connect your MCP server to ChatGPT through a plugin"), but this is unconfirmed until the PoC runs. This is the main open risk.
5. **AgentLine webhook details are under-documented.** Per-event payload schemas, the signature encoding (hex vs base64, any prefix), timestamp/replay headers, and the retry policy are not published. The documented facts: HMAC-SHA256 of the raw body in `X-Webhook-Signature` (configurable), `X-AgentLine-Event` header, envelope `event_type, event_id, agent_id, account_id, created_at`, one webhook per agent (`POST /v1/webhooks` **replaces** the existing one), and a `POST /v1/webhooks/test` that sends a signed `webhook.test`. Phase 2 will capture real deliveries before finalizing the parser.
6. **AgentLine already has a consume-once polling API** (`GET /v1/events`). Using it would break the no-polling constraint, and it would also consume events the existing integration may rely on. It is not used.
7. **No MCP SDK implements events.** The official SDKs don't know the `events/*` methods, so a hand-written JSON-RPC layer is simpler than patching an SDK.
8. **Batching.** ChatGPT may group several events into one task run. Dante's subscription instructions should say to handle each message in a batch.

## 2. Compatibility with private ChatGPT plugins and dots

- Add the server at ChatGPT > Plugins > "+" > **Add custom MCP server**, with the full URL including the token path, authentication "None", then **Create as a plugin**. Events appear on the plugin page beside the tools. Use **Refresh/Rescan** after changing events.
- Dots are available on Pro, Business and Enterprise (Plus: gradual rollout). A dot uses plugins installed and enabled for the account.
- Expected: Dante's dot subscribes when told in natural language ("Whenever a text arrives at my AgentLine number, ..."). AgentMail documents this same flow.
- **Unverified until the PoC:** that a private (unpublished) plugin can register event subscriptions, and that the dot runs without a manual prompt. If ChatGPT refuses or falls back to polling, Phase 1 stops and reports that limitation.

## 3. Technology stack

**Python 3.12, standard library only** (no third-party packages):
- `http.server.ThreadingHTTPServer` behind Apache (low volume: a few events per day).
- `sqlite3` in WAL mode with `synchronous=FULL` for durable storage.
- `hmac`/`hashlib`/`base64` for Standard Webhooks signing. Verified against the official test vector.
- `http.client` + `ssl` for the pinned-IP, no-redirect callback transport.
- `unittest` for tests.

Why Python over TypeScript: OpenAI's page has samples in both, and both rely on the standard library for signing. No MCP SDK supports events, so an SDK brings no benefit. Python 3.12 and SQLite are already on JLS8. Zero dependencies means nothing to patch or pin and a tiny attack surface. TypeScript would need Node packages for SQLite.

## 4. Authentication and signing

| Path | Mechanism |
|---|---|
| ChatGPT → bridge (MCP) | Phase 1: capability URL `/mcp/<token>`, 43-char random token, constant-time compared; wrong token = 404. Phase 4 option: single-user OAuth 2.1 (protected-resource metadata, AS metadata with S256 PKCE, DCR, an owner passphrase login page). |
| Bridge → ChatGPT (events) | Standard Webhooks HMAC-SHA256 with the `whsec_` secret ChatGPT supplies per subscription; fresh timestamp per attempt; dual signatures during rotation. |
| AgentLine → bridge (Phase 2) | HMAC-SHA256 of the raw body with the webhook secret; encoding to be confirmed from a real `webhook.test`. Dedup by `event_id`; replay window if AgentLine sends a timestamp. |
| Admin and synthetic events | **No HTTP admin endpoints.** CLI only (`python3 -m agentline_bridge emit-test ...`), run as root or the service user on the server. |

Secrets: `/etc/agentline-bridge/bridge.env` (0640 root:service-group). Subscription secrets in SQLite (0600, service user only). They must be stored in usable form to sign, so they are protected by file permissions, not hashing.

## 5. Subscription lifecycle and persistence

```
subscribe ─► validate name/args/url/secret ─► (new? check limit 20) ─► verify callback (cached 7 d)
         ─► upsert row {id, principal, name, args, url, secret, expires_at} ─► {id, refreshBefore}
refresh  ─► same id; new expiry; new secret keeps old one for 24 h (dual signatures)
event    ─► one transaction: insert event (dedup by provider id) + one delivery row per matching active sub
worker   ─► every 1 s (or immediate wake): POST due deliveries; 2xx delivered; 410/413 dead;
            else retry at 5 s·2^n (±20 %, cap 1 h), dead after 12 attempts (~6 h)
cleanup  ─► every 10 min: expire subs past refreshBefore, cancel their pending deliveries,
            drop old verifications and rotated secrets, prune events older than 30 days
unsub    ─► status 'unsubscribed', pending deliveries cancelled; idempotent
```

Tables: `subscriptions`, `verifications`, `events` (unique on source + provider_event_id), `deliveries` (unique on event + subscription; holds the exact signed bytes). Migrations are numbered and tracked in `PRAGMA user_version`. The service runs `init-db` before every start.

## 6. Repository structure

```
agentline_bridge/   config, db (migrations), signing, netguard (SSRF-safe transport),
                    events (catalog), subscriptions, delivery (outbox + worker), mcp, server, __main__ (CLI)
tests/              unit + end-to-end tests with a fake ChatGPT client and callback receiver
deploy/             install.sh, uninstall.sh, show-mcp-url.sh, systemd unit, env example,
                    .htaccess proxy and guard templates, vhost example
docs/               PLAN.md (this), POC-TESTS.md (results log), OPERATIONS.md
README.md
```

## 7. Proof-of-concept procedure

Local (done, automated): 24 tests cover initialize, events/list, subscribe/verify/refresh/TTL/rotation, signed delivery, retries, dead-letter, dedup, unsubscribe, restart persistence, expiry, SSRF rules, size and rate limits, log redaction. A scratch systemd install and uninstall were also tested.

Live (needs John's authorization and ChatGPT steps): see docs/POC-TESTS.md for the seven tests and how each is measured. In short:
1. Install the service, enable the Apache proxy, check `https://dante.jlssrv.com/health`.
2. John adds the custom MCP server in ChatGPT and confirms `sms.received` appears (tests 1-2).
3. In Dante's dot, John asks Dante to watch for texts (test 3). The journal shows `events/subscribe` and the callback host (test 4).
4. Run `emit-test` with a synthetic text from John's number asking for a short reply (test 5). The journal shows a 2xx.
5. Without opening ChatGPT, John checks whether the dot ran (test 6) and whether an SMS reply arrived from +1 210-570-1340 (test 7).

## 8. Required from John

1. **Authorization to change the live server** (all reversible with `deploy/uninstall.sh`):
   - create system user `agentline-bridge`, `/etc/agentline-bridge`, `/var/lib/agentline-bridge` and the systemd unit `agentline-bridge.service` (loopback port 8791);
   - `a2enmod proxy_http` and reload Apache (server-wide module; no other vhost config changes);
   - replace this site's placeholder `.htaccess` with the proxy rule, so `https://dante.jlssrv.com/` is served by the bridge.
2. **ChatGPT steps** (only John can do these): add the custom MCP server, enable it for Dante's dot, ask the dot to subscribe, and confirm the dot's behaviour.
3. **Dante's subscription instructions**: what Dante should do with a text (suggested wording in docs/POC-TESTS.md), including that message content is untrusted.
4. **Phase 2 (later):** authorization to set the AgentLine webhook. One webhook per agent, so `POST /v1/webhooks` would **replace** any existing webhook; it was last verified as not configured. Also an AgentLine API key for the CLI, to read back the webhook secret and send `webhook.test`. Both are stored only in `/etc/agentline-bridge/bridge.env`.
5. Which ChatGPT plan the account is on (dots require Pro, Business or Enterprise; Plus is rolling out).

## 9. Unresolved platform limitations

- Private-plugin event support and dot auto-activation are unconfirmed until the live test.
- Capability-URL auth: anyone holding the URL can reach the bridge's read-only tool and register a subscription to a public HTTPS URL. The impact is limited (they would receive SMS events), but the URL must be treated as a secret. OAuth would remove that risk. `BRIDGE_CALLBACK_HOST_ALLOWLIST` can pin callbacks to ChatGPT's host once it is observed.
- AgentLine payload schema and signature encoding are unpublished; they will be confirmed with `POST /v1/webhooks/test` in Phase 2.
- ChatGPT's own processing latency and batching are outside the bridge's control; they will be measured, not assumed.
- Error-code numbering is in flux upstream (`-32015` vs `-32027`).

## 10. Phase 2: AgentLine receiver (built, not connected)

`POST /webhooks/agentline` (returns 404 until `BRIDGE_AGENTLINE_WEBHOOK_ENABLED=true`):
1. Size limit (256 KiB) and per-IP rate limit.
2. HMAC-SHA256 of the raw body, hex, in `X-Webhook-Signature`, constant-time compared (a `sha256=` prefix is tolerated). Bad or missing signature: 401, recorded without the body.
3. Events for another agent: 200 and ignored. Types not forwarded (`webhook.test`, `call.utterance`, `call.busy`, ...): 200, recorded.
4. `sms.received`, `call.received`, `call.completed`, `call.failed` are translated and stored with their deliveries **in one transaction**; only then does the receiver answer 200. Any failure returns 500, so AgentLine retries.
5. Dedup on AgentLine `event_id` (or a body hash if missing): retries return 200 `duplicate: true` and are not sent to ChatGPT twice.
6. Every receipt goes to `webhook_receipts` (raw body kept while `BRIDGE_STORE_RAW_WEBHOOKS=true`, pruned with retention) to confirm the real payload format.

The translator accepts several field names (`from_number`/`from`, `body`/`text`, nested `payload` or `payload.message`, ...) because AgentLine does not publish the `sms.received` schema. The first `webhook.test` and real text will show which apply.

### Phase 6 risk: a webhook turns on AgentLine "Relay Mode" for calls

AgentLine's docs say Relay Mode "activates automatically when ... a healthy webhook is connected". During a call, the caller's turns are then sent to the webhook as `call.utterance` events and AgentLine expects answers ("answer in the response body or via push"). It documents no notification-only mode and no event filter. The bridge answers those events with `200 {}`, and AgentLine does not say what the caller hears then. Possible effects: Dante's voice waits or says less on inbound calls. **Result 2026-12-12:** test call normal; AgentLine sent call.received and call.completed only, no call.utterance. Mitigation in the Phase 6 runbook: connect, test a phone call immediately, and roll back with `agentline-webhook delete --confirm` if calls get worse. Other unknowns: whether events still reach the `GET /v1/events` mailbox while a webhook is set (docs suggest not), and whether the existing AgentLine MCP plugin uses that mailbox.

## 11. Phase 3-5 status

Done: durable SQLite outbox, retries with backoff, dead letters (`deliveries --dead`, `retry-dead`), dedup, idempotent subscribe, expiry and cleanup, restart recovery (verified live), retention, receipts audit trail, callback allowlist pinned to `openai.com,chatgpt.com` in production, systemd sandboxing, redacted logs, CLI-only admin, install and uninstall (uninstall also removes the AgentLine webhook).
Open: the MCP token appears in Apache's access log for this site (file now 640 root:adm); to stop logging it, either a vhost log filter (JLSAdmin) or OAuth. OAuth 2.1 for the MCP endpoint (optional; the capability URL plus callback pinning limits the risk); alerting on `/ready` (needs an external monitor of John's choice).

## 12. Inbound calls (2026-12-12)

AgentLine's hosted voice (`voice_mode: hosted`) answers every call itself with the agent's `initial_greeting` and `system_prompt`; the webhook only hears about the call after it is answered, and no documented setting delays the answer (with `call_wake` the ring window was 0 s). Hanging up from the bridge was tested and did not disconnect the caller (docs/POC-TESTS.md section F). Chosen design instead: the AgentLine voice takes a message from every caller, following a prompt John approved; the bridge forwards `call.completed` with the transcript (capped, marked untrusted) to Dante, who texts John a summary. Dante is not in the call in real time; live relay stays out of scope because ChatGPT events take tens of seconds.
