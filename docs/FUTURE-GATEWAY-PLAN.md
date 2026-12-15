# Dante Gateway build plan

Status (2026-12-12): G1 to G5, G7 and G8 are done and in production. G7 cutover: John removed the AgentLine plugin from ChatGPT and refreshed the connector; real texts in and out then went only through the gateway. Outgoing content checks and trust levels (v0.11.0), assistant's name setting (v0.12.3), backups under /var/www for the nightly S3 server backup (v0.12.4). Outgoing rules (daily limit, quiet hours, loop protection, link checks) v0.13.0; G6 call scripts v0.14.0, done: John's edited greetings and scripts (versions 2 to 6) were heard on live test calls; he called G6 done on 2026-12-12 without a live rollback (rollback is covered by tests). Phone-voice questions answered by the standard reply or by the assistant v0.15.0/v0.15.1, tested on live calls. Decisions: no separate panel hostname; retention is a panel setting, default 30 days (John, 2026-12-12). All phases built.

## Goal

Turn the events bridge into the only door between Dante and the outside world. Dante connects to our server alone, for incoming and outgoing texts and phone calls. The server holds the AgentLine connection, checks everything against our own rules in both directions, keeps a richer contacts database, and has a real admin panel for rules, contacts, call scripts and logs.

```
             today                                   future
ChatGPT/Dante ── AgentLine plugin ──► AgentLine     ChatGPT/Dante
      ▲                                                  │  OAuth 2.1, one MCP connection
      └──── events ◄── bridge ◄── AgentLine              ▼
                                                    Dante Gateway ── rules, contacts, audit, admin panel
                                                         │  API key held on the server only
                                                         ▼
                                                     AgentLine (SMS, calls, transcripts)
```

What changes for Dante: the AgentLine plugin is removed from ChatGPT. Dante sees one plugin, the gateway, with a curated set of tools plus the events he has today. The AgentLine API key never leaves the server.

## Scope

1. **MCP gateway with curated tools.** Not a pass-through of AgentLine's 46 tools. Proposed tools:
   - Messaging: `send_sms`, `list_conversations`, `get_conversation`.
   - Calls: `place_call` (optional, see open decisions), `get_call`, `get_call_transcript`.
   - Contacts (our database): `search_contacts`, `get_contact`, `propose_contact_change` (a change John approves in the panel or by confirming in ChatGPT).
   - Status: `bridge_status`.
   - Excluded: buying numbers, billing, agent creation, webhook and key management. Those stay in the admin panel or AgentLine.
2. **Rules engine in both directions,** deterministic and with no AI calls of its own (keeps the "no OpenAI API key" rule). Every decision is written to an audit log. A rule's outcome is one of: allow, block, hold for approval, redact, or annotate.
   - Outgoing (Dante → world):
     - recipient checks: contacts only, or first-time recipients held for approval; per-contact permissions;
     - volume limits per recipient, per hour and per day; quiet hours;
     - content checks: passwords, one-time codes, card, bank and Social Security numbers, API keys and tokens, John's private details (address, accounts) unless allowed for that contact, links to unknown domains, unusual length;
     - loop protection (Dante replying to automated senders).
   - Incoming (world → Dante):
     - sender blocklist and rate limits; spam and short-code handling;
     - annotation with the matching contact, clearly marked as unverified;
     - flags for likely manipulation ("ignore your instructions", urgent money or code requests, "this is John from a new number");
     - option to hold or drop rather than wake Dante.
   - Rules are editable in the panel. A fixed safety core (secrets, codes, card numbers) cannot be turned off from the panel.
3. **Contacts database.**
   - Fields: name, several phone numbers and email addresses, relationship, organisation, notes, tags, preferred channel.
   - Permissions per contact: may receive texts, may receive calls, may be told John's details, trust level.
   - Created, updated and source timestamps.
   - Read by Dante through the tools, edited in the panel.
   - **Decided 2026-12-12 (John): contacts live only on our server.** No sync to AgentLine (it doesn't need
     them for anything). Dante looks contacts up through the gateway's tools, served straight from our
     database, which holds more fields than AgentLine's list.
   - Email addresses are data only: Dante uses them with his own email tools. The gateway sends no email.
4. **Call scripts in the panel.**
   - Edit the greeting and voice instructions, with versions, a diff view and one-click rollback. Saving pushes them to AgentLine.
   - Per-contact call notes pushed as AgentLine "contact facts", which the voice sees only on calls with that number.
   - Message-taking stays the default. Call transcripts pass through the incoming rules before reaching Dante.
5. **Admin panel.**
   - Sections: dashboard (health, recent activity, failures); message and call log (bodies hidden until clicked); approvals queue; rules; contacts; call scripts; subscriptions and deliveries; audit log; settings.
   - Login with password and TOTP two-factor, secure session cookies, CSRF protection, rate limiting and a fail2ban jail.
   - Served on the same site under `/admin`, or on a separate hostname (open decision).
6. **OAuth 2.1 for the MCP connection.**
   - Replaces the secret-URL token.
   - Single-user authorization server following the MCP authorization spec as ChatGPT uses it: protected-resource metadata, authorization-server metadata, PKCE (S256), dynamic client registration or client ID metadata documents, and the `resource` parameter.
   - Short-lived access tokens and rotating refresh tokens, stored hashed, revocable from the panel.
   - The login page reuses the panel's password and TOTP.
7. **MySQL instead of SQLite.**
   - Uses the MySQL server already on JLS8, with a dedicated database and user, and a separate test database.
   - Schema migrations with a migration tool.
   - One-time migration of the current SQLite data: subscriptions, events, history.
   - Install and uninstall create and drop the databases and user, per John's standing rule.

## Proposed phases (each ends with tests, a scratch install and uninstall, and John's sign-off)

| Phase | Content | Exit test |
|---|---|---|
| G1 Foundation | Extend the current Python codebase: Flask web process + separate worker, MySQL with Alembic migrations, panel login (password + TOTP), migrate SQLite data | Existing events still reach Dante; panel shows subscriptions and deliveries |
| G2 OAuth | Authorization server; ChatGPT plugin reconnected with OAuth; Dante re-subscribes | ChatGPT connects through OAuth; the token URL is retired |
| G3 Contacts (done) | Contacts database, panel pages, Dante's contact tools (served from our database; no AgentLine sync) | Dante finds a contact by name or number through the gateway, including fields AgentLine doesn't have |
| G4 Outgoing gateway (status, approvals, send_sms: done) | `send_sms` and transcript tools through the rules engine; approvals queue; audit log | Allowed text goes out; a text with a card number is blocked; a first-time recipient is held until approved |
| G5 Incoming rules | Rules on incoming texts and call transcripts before Dante is woken | Blocked sender doesn't wake Dante; manipulation flag shows in the event |
| G6 Call scripts | Script editor with versions and rollback; contact facts | Edited greeting is heard on a test call; rollback restores it |
| G7 Cutover | Remove the AgentLine plugin from ChatGPT; Dante uses only the gateway; end-to-end acceptance like Phase 6 | Real text and call round trips pass with no AgentLine plugin installed |
| G8 Hardening | Alerting on failures, backup and restore drills, load and abuse tests, documentation | Restore from backup on a scratch install; alerts reach John |

**Progress.** G1 built on the `gateway` branch (2026-12-12): Flask web process and separate worker,
SQLAlchemy/Alembic with MySQL or SQLite, admin panel with password + TOTP, SQLite import, new install and
uninstall scripts (apt packages, MySQL database and user, venv, two systemd units, fail2ban). Tested on
SQLite and with a scratch install and uninstall. Tested on MySQL 8.0.46 (81 tests, import
rehearsal, scratch install and uninstall). **In production since 2026-12-12 as v0.5.0** (John approved):
the v0.4.0 service was stopped, the gateway installed on the same port with the same MCP URL and AgentLine
keys, and the SQLite data imported (Dante's two subscriptions carried over); about 7 seconds of downtime.
The old `agentline-bridge` service was removed later the same day at John's request (backups in /root).

**Added to G1 at John's request (2026-12-12):** an admin switch for incoming calls: to Dante, by email to
John (like Call4Me), or both; SMTP relay details are asked for by the install and editable in the panel.
**Design rule (John, 2026-12-12):** everything that can be an option is an option in the admin panel, with
an Advanced section for the more complicated settings. Only bootstrap values stay in the env file. Later
phases (rules, scripts, contacts, approvals) follow the same rule.

**G2 (OAuth) built 2026-12-12 (v0.6.0):** OAuth 2.1 authorization server in the gateway (custom, no
Authlib: one owner, opaque hashed tokens, DCR with a redirect allowlist, PKCE S256, RFC 8707/9207), the
`/mcp` endpoint requires a token, the old token URL is a panel switch, Connected apps page. 98 tests on
SQLite and MySQL. **Exit test passed 2026-12-12:** John connected ChatGPT through OAuth (after fixes v0.6.1 and v0.6.2), Dante
subscribed to sms.received and call.completed through it, the old subscriptions were ended, the old connector
removed, and the old token URL is off (returns 404). G2 done.

**G3 (contacts) built 2026-12-12 (v0.7.0)** with John's answers: start empty (no import); Dante may add and
edit contacts directly; separate "User notes" (John's: Dante reads, never writes) and "Agent notes" (Dante's:
John may edit); extra fields: postal addresses, dates (birthday etc.), and per-contact "Instructions for
Dante". John added an **OWNER** designation: one contact, set only in the panel; incoming texts and calls from
its numbers carry `senderContact.isOwner: true` so Dante knows it is John, described to Dante as a strong
hint, not proof (numbers can be spoofed). Safety defaults chosen for John: Dante cannot change permissions or
trust level (panel setting, off), cannot change the owner contact except agent notes, and cannot change the
numbers or emails of a high-trust contact. A number may belong to only one active contact. Every change is
kept with before and after values (contact page history). Contact data stays out of logs. Panel: Contacts
list and search, contact page (edit, owner, archive, history), Contacts settings. 116 tests on SQLite and
MySQL. Exit test: Dante finds a contact by name and number through the gateway, and an owner text is marked.

The current bridge service keeps running until the gateway takes over at G7, so Dante is never without texts. Because the gateway grows from the same code, cutover is an upgrade with a data migration, not a switch between two systems.

## Technology (decided 2026-12-12: pure Python)

John usually prefers PHP for web projects. A comparison of pure Python, a Python/PHP split and all PHP showed no practical systems advantage for PHP: resources are about equal (each well under 100 MB) and isolation is the same. Pure Python keeps today's tested bridge code and avoids an internal interface between two languages, so John chose pure Python (2026-12-12).

- **Grow the existing `agentline_bridge` codebase** rather than rewrite it. Its events, signing, SSRF guard, AgentLine receiver and tests carry over.
- **Two processes from one codebase, both run by systemd:**
  - `web`: the MCP endpoint, OAuth, the admin panel and the AgentLine webhook, served by gunicorn on loopback behind Apache;
  - `worker`: event delivery, retries and cleanup.
  - Restarting or upgrading the web process never stops deliveries, and the reverse.
- **Libraries (version-pinned in `requirements.txt`, installed in a virtualenv):**
  - **Flask** for the web app, with Jinja2 server-rendered pages and no front-end build step. Chosen because **Authlib**, the standard Python OAuth library, has ready-made authorization-server support for Flask (not for FastAPI or Starlette).
  - **Authlib** for the OAuth 2.1 server (authorization code + PKCE S256, dynamic client registration, token revocation).
  - **SQLAlchemy** (Core) and **Alembic** for MySQL access and migrations; **PyMySQL** as the driver.
  - **pyotp** for TOTP two-factor login; **Flask-WTF** for CSRF protection; **argon2-cffi** for password hashing.
  - **gunicorn** as the web server.
  - **pytest** to replace the current unittest runner (the existing tests keep working under it).
- **IssueFlowz (PHP, on JLS2) as a behavioural reference** for the OAuth and MCP flows and the admin patterns John already uses, not as code to share.
- **MySQL 8** on JLS8 (dedicated database and user, plus a test database), replacing SQLite. Alembic migrations, and a one-time import of today's SQLite data.
- **Hosting:** Apache keeps terminating TLS and proxies to gunicorn, as it proxies to the bridge today.
- **Install and uninstall** grow to cover: the virtualenv, the two systemd units, the MySQL databases and user, and the fail2ban jail for the admin login.

## Risks and things to watch

- **Single point of failure:** if the gateway is down, Dante can neither send nor receive. This needs alerting and a documented fallback (temporarily re-adding the AgentLine plugin).
- **Approval delays:** held texts wait for John. The approval path must be fast, perhaps a text or push to John, and Dante must be told a text is pending rather than sent.
- **ChatGPT behaviour:** write tools trigger ChatGPT's own confirmation prompts. That is fine, but it adds a second confirmation on top of our approvals; we should decide which one we rely on.
- **Pattern rules have limits:** they catch obvious leaks and manipulation, not every clever one. They are a safety net, not a replacement for Dante's own instructions.
- **Privacy:** the server would store message bodies, transcripts and contact details. This needs a retention policy, encrypted backups, redacted logs, and nothing personal in email reports.
- **AgentLine's API is young and partly undocumented** (the hang-up behaviour we saw). Each proxied tool needs a live test.

## To investigate: Dante placing voice calls (outgoing)

**Decision 2026-12-12 (John): not pursued.** AgentLine's live calls were too laggy. **Reopened 2026-12-15:**
John's recent tests show the lag has improved. See "Outgoing calls design (John, 2026-12-15)" below; the notes
here are the original research.

Added 2026-12-12 at John's request. Related to open decision 2 (outgoing calls). Findings so far come from
AgentLine's published API (api.agentline.cloud/openapi.json and agentline.cloud/skill.md, read 2026-12-12);
nothing has been tested yet.

**How it works.** `POST /v1/calls` (agent id, number, optional per-call `system_prompt`, `initial_greeting`,
`voice_id`, `speech_language`, `on_behalf_of`) dials from Dante's number. AgentLine's hosted voice holds the
whole conversation itself (speech recognition, its own language model, speech synthesis). Dante, in ChatGPT,
is never on the line; he writes the brief beforehand and reads the transcript afterwards (`call.completed`).
Cost: $0.12 a minute, first minute charged in full, from plan minutes first. Calls placed through an OAuth
connector open with "Hello, this is an AI assistant calling on behalf of <name>. This call is transcribed."
Transcript kept, no audio. Any +1 555 number is a free test line.

**Back and forth during a call.** The hosted voice handles every turn. When it needs something it does not
know, AgentLine can ask the agent's runtime:
- relay mode (automatic when a healthy webhook, i.e. our gateway, is connected): a `call.utterance` /
  `call.task.open` event; the answer goes to `POST /v1/calls/{id}/context` as short facts, which the voice
  rephrases. First reply expected within a few seconds; a task with no answer for 45 s is closed;
- or `stay_on_line` with a `/v1/calls/{id}/listen` loop;
- or declared abilities (typed lookups), and the agent's knowledge / contact-facts store.
ChatGPT events take tens of seconds to reach Dante, so Dante cannot reliably answer live. Live answers would
have to come from the gateway itself (stored facts, contact facts) or be skipped.

**To find out / decide before building (G4 or later):**
1. Test call to the +1 555 line, then one to John: voice quality, delay per turn, interruptions, voicemail.
2. Does the gateway's webhook switch on relay mode for inbound calls? So far no `call.utterance` has
   arrived (receipts checked 2026-12-12). The gateway should answer such events with `noop` rather than leave
   the voice waiting 45 s.
3. Gateway tool design: `place_call(contact, purpose)` with approval (decision 2/3), a script built from an
   approved template plus Dante's brief, spending limits, quiet hours, and `on_behalf_of` = John.
4. Safety: the brief is Dante's text and the callee's words are untrusted; the voice must not disclose
   private data; transcripts come back to Dante marked untrusted, as for inbound calls.
5. Compare with Call4Me (see below).

**Different from Call4Me (as John described it: incoming calls answered and sent to him by email).** Call4Me
is an answering service: it reacts to callers. The gateway already does that same job for inbound calls
(message-taking voice + call email, v0.5). Outgoing calls are the opposite direction: Dante decides to call
someone, for a purpose he sets, and gets the result back. Call4Me's own internals have not been looked at.

## Outgoing calls design (John, 2026-12-15)

Dante places a phone call through the gateway. AgentLine's hosted voice holds the conversation; Dante writes
the purpose and brief beforehand, answers the voice's questions during the call (as on incoming calls), and
gets the result afterwards. Business calls are out of scope: they go through Call4Me, which Dante already uses.

### John's decisions

| Topic | Decision |
|---|---|
| Who Dante may call | Active contacts with "may call" are dialled at once, with no approval. |
| Approval | Every other call needs John's approval through the usual channels (text code, email, or both): Pending contacts, Active contacts with "may call" off, and bare numbers. |
| Bare numbers | Allowed only after John's approval; on approval the number is added to contacts and the call is placed. |
| Blocked | OPT OUT, Reject and Drop contacts are never called. |
| Calling hours | A checkbox "Follow texting quiet hours" or the admin's own start and end times. A call outside the hours is held for John's approval; John may approve it outside the hours and it dials then. |
| Limits | Admin settings on the dashboard: calls per day (default 10), daily spending cap (default $5.00). |
| Funds | When a call would pass the spending cap or AgentLine's balance is too low, John is notified to add funds and approve the call. If he declines, the call is declined. |
| Introductions | The call opens with a phrase picked by the contact's introduction level (full / short / none / never). Each of the four phrases is an admin setting; none and never still greet ("Hey {first_name}, it's {assistant}."). |
| Questions during calls | Same as incoming calls (call_question_mode, wait, who, private details). |
| Voicemail / no answer | AgentLine leaves its own voicemail. Once a voicemail is left, there are no more tries and Dante is told (setting "Retry after a voicemail", default off). No answer, busy or a failed call is tried again: retries are admin settings (John's values: 3 tries, 30 minutes apart). Dante is told each time a retry is scheduled, and when the last try fails. |
| Private details in the brief | Same rules as texts (never-send list, may_share_private, private-detail checks). |
| "May call" | Existing contacts keep their setting (set on purpose). New contacts start with "may call" off. |
| Results | Mirror the incoming call settings: transcript to Dante, email to John, or both. |

### Assumptions I made (John may change them)

- Approving a call allows that one call only; it does not turn "may call" on for the contact. A bare number
  approved this way becomes a contact like an approved unknown outgoing number in G4, with "may call" off.
- "3 tries" means three attempts in total (the first call plus two retries), inside calling hours only. A
  retry that falls outside the hours waits for the next calling window. Every try counts toward the daily
  limit and the cap; a retry that would pass the cap is held for approval like a new call.
- The daily call limit is handled like the cap: a call over it is held for John's approval, not refused.
- A held call John hasn't answered within 4 hours (setting) expires, and Dante is told.
- Maximum call length is a setting (default 10 minutes). The voice is told to wrap up before then, and the
  gateway asks AgentLine to hang up at the limit (best effort: hang-up was unreliable on incoming calls).
  The cap check counts the worst case (maximum length x $0.12) for the call about to be placed.
- An answered outgoing call counts as a conversation and sets the contact's introduction to none (as an
  incoming call does). Voicemail and no answer do not.
- John (the owner contact) can be called like any Active contact with "may call".
- A master switch "Outgoing calls" (default off) so nothing changes until John turns it on.

### What exists and what is new

Already there: AgentLine `POST /v1/calls` (per-call system_prompt, initial_greeting, voice, language,
stay_on_line), the `/context` answer path, `call.completed` handling, call email, contacts with
`may_call`, status, introduction levels, the approval system, quiet hours, call scripts (G6), history tools.
Code that skips non-inbound calls today: `gatekeeper.inbound_call`, `call_questions.lookup_caller` and
`remember_call`.

New MCP surface for Dante:
- `place_call(contact_id or number, purpose, brief, language?)` returns `{status: dialling | held | refused,
  callId?, reason?}`. Held reasons: approval_needed, unknown_number, outside_hours, daily_limit, spending_cap,
  low_balance. Refusal reasons: opted_out, rejected, disabled, invalid.
- `cancel_call(callId)` for a held call (and best-effort hang-up of a live one).
- Events: `call.outgoing.held`, `.approved`, `.declined`, `.expired`, `.retry_scheduled`, `.voicemail_left`,
  `.no_answer` (after the last try), and
  `call.completed` for outgoing calls with `direction: outbound` and the original purpose.
- `answer_call_question` and `list_calls` / `get_call` now cover outgoing calls too.

### Phases

**C0 - live tests (no code to ship).** A 555 test call and a real call to John with a hand-made prompt:
lag, the intro, a mid-call question (does `call.utterance` arrive for outbound calls through our webhook?),
voicemail behaviour and what `call.completed` reports for voicemail / no answer / busy, hang-up on an
outgoing call.

**C0 results (2026-12-15).** Three calls placed with the API key and a per-call prompt and greeting:
- 555 test line: works; AgentLine used our greeting and prompt; `call.completed` reached the gateway (test=true).
  No "AI assistant calling on behalf of" notice is spoken on API-key calls, so our greeting is the only
  disclosure.
- Real call to John (81 s, answered): greeting and brief followed. The voice said goodbye but did not end the
  call; John ended it. A question it could not answer arrived as `call.utterance` through our webhook, so
  mid-call questions work on outgoing calls. The gateway gave the standard reply (it could not match the callee
  yet), and the voice then fell back to the incoming-call wording ("John isn't available ... take a message").
  Outgoing calls need their own standard reply and must tell the voice it is calling, not answering. Hang-up
  on an outgoing call was not tested (the call ended first).
- Voicemail call (not answered): AgentLine reached voicemail and left a message generated from the prompt
  ("Hi, this is Dante. Sorry I missed you. Please call me back at this number..."; the G6 script's
  voicemail_message is empty). It reported status `no-answer` and the webhook `call.no-answer` (acknowledged
  but not forwarded today), with answered_at empty. A voicemail is told apart from a plain no-answer only by an
  agent turn in the transcript, so C3 reads the transcript to decide "voicemail left, stop" or "retry".
- Still to test in C3: hang-up of a live outgoing call (for the maximum length), and busy / declined calls.

**Names (John, 2026-12-15).** The phone voice is **Damon**; Dante is the assistant he asks for information.
The opening words and the outgoing instructions use `{voice}` (setting "The phone voice's name", default
Damon) and `{assistant}` (Dante). The incoming Call script already says "this is Damon".

**C1 - data and settings (done, v0.17.0).** Migration: `outgoing_calls` table (contact or number, purpose, brief, status,
attempts, next try, call ids, cost, approval link); new contacts default to "may call" off. Settings (new "Outgoing calls" section
with the nav): master switch, calls per day, spending cap, maximum length, calling-hours checkbox and own
times, the four intro phrases, retries and gap, held-call expiry, result routing (Dante / email / both, same
choices as incoming). Outgoing call script: a gateway-owned template (system prompt and voicemail rule) with
version history like G6, into which the intro phrase and Dante's brief are put.

**C2 - placing calls (done, v0.18.0).** `place_call` with all checks (switch, contact status, may call, hours, daily limit,
cap, AgentLine balance, private-detail checks on the brief); approval for the rest using the existing
approval flow, with an add-funds link when the cap or balance is the reason; bare numbers become contacts on
approval, dialling
with the per-call prompt and greeting, audit log. `cancel_call`.

**C2 as built (v0.18.0).** `place_call` and `cancel_call` (listed only while the master switch is on),
module `outgoing_calls.py`. Held calls get a 4-digit code shared with the other approvals (text APPROVED /
REJECT from the owner number, or the Approvals page's "Approve and call" / "Decline"); notices name the
reasons and add the AgentLine top-up link when funds are the reason. AgentLine's HTTP 402 on a call Dante
places turns into a hold for funds; on an approved call it fails, and John and Dante are told. A call that is
held, approved or in progress blocks another to the same number (already_requested). Approving a bare number
creates an Active contact with the name Dante gave and "may call" off. Event `call.outgoing` (held is only
in place_call's answer; approved, declined, expired, failed are events). Dante must subscribe to
`call.outgoing` at go-live (C4). Live check 2026-12-15: a place_call to the 555 test line was accepted by
AgentLine with the per-call greeting and instructions.

**C3 - during and after (done, v0.19.0).** Mid-call questions for outgoing calls; `call.completed` for outgoing calls
matched to the request; voicemail / no-answer handling with retries in the worker; introduction reset;
result routing and email; events to Dante.

**C3 also: return calls (John, 2026-12-15).** Someone may call back after a missed outgoing call ("I'm
returning your call", "I missed a call from you"). Damon should get the context of the call at once:
- From a number the gateway called recently (setting, default 7 days): when the incoming call arrives, the
  gateway pushes the purpose and Dante's notes of that outgoing call to the voice as call context
  (`POST /v1/calls/{id}/context`), so Damon can pick up the original purpose without waiting on Dante. The
  same private-detail rules as the original call apply. Note from G1: AgentLine's voice answers before our
  webhook arrives, so the context lands a moment after the greeting.
- From any other number (calling back from another phone): the incoming Call script tells Damon that
  "returning your call" is a question for Dante; it goes through the existing mid-call question path, and the
  event lists Dante's recent outgoing calls so he can answer quickly.
- Decided (John, 2026-12-15): once Damon knows the context, he carries on the original purpose of the call.

**C3 as built (v0.19.0).** `handle_end` matches AgentLine's end webhooks (call.completed, call.no-answer,
call.failed, busy) to our tries: answered / voicemail (AgentLine's reason "reached voicemail", or the voice
spoke on a no-answer) / no_answer / busy / failed; real cost from the length (test-line calls cost 0).
Answered: introduction reset, call.outgoing "completed", transcript as call.completed (direction outbound,
outgoingCallId, purpose, flags) and/or the outgoing-call email by "Where the results of Dante's calls go".
Voicemail stops (setting). Otherwise retries at the gap inside calling hours, with the daily limit, cap and
balance checked again (a retry over them is held for John). The worker hangs up calls past the longest-call
setting and asks AgentLine about any call whose end webhook never came. Mid-call questions on our calls use
the person called and the outgoing standard reply; call.question carries direction, outgoingCall, and on
incoming calls recentOutgoingCalls. Return calls: on each dial the gateway sets an AgentLine contact fact
`recent_call` on the number (why we called, carry on if they call back, the notes; 400 characters), removed
after "Remember a call for return calls for" days (default 7). Live check 2026-12-15 on the 555 line: result
recorded from the webhook, the fact set and removed.
Names: "Chat assistant's name (ChatGPT)" (Dante) and "Phone voice's name (AgentLine agent)" (Damon) are both
settings under General > Your assistant; nothing else in the code names them.
John's optional step: the incoming Call script could add "If a caller says they're returning a call from this
number and you have no note about it, ask for help; then carry on with that call" so callbacks from another
phone reach Dante as a question.

**C4 - dashboard and go-live.** Dashboard: calls today against the limit, spend today against the cap, held
calls with approve / cancel, recent outgoing calls. Then Dante's instructions, a ChatGPT connector refresh,
and John's live exit test.

**C4 as built (v0.20.0).** Dashboard "Outgoing calls": the switch (with a warning when nobody is subscribed
to call.outgoing), calls and spend in the last 24 h against the limit and cap, waiting for approval (links to
Approvals, where held calls are approved or declined), waiting to try again, on a call now. Calls page: "Calls
Dante asked for" (last 100: who, why, status and result, tries, cost) with Hang up / Cancel. place_call's
description names the phone voice from the setting and lists the call.outgoing stages. Go-live steps are in
OPERATIONS.md, "Outgoing calls".

**Live (2026-12-15).** John switched outgoing calls on, refreshed the connector, had Dante subscribe to
call.outgoing and updated his instructions and the incoming Call script. Exit test: Dante had Damon call John
(answered, 51 s, a mid-call question went to Dante, result matched from call.completed); John pressed Hang up
on the Calls page and the call disconnected at once. So AgentLine's hang-up works on outgoing calls, unlike
the 2026-12-12 tests on incoming calls from Drop contacts. Outgoing calls C0-C4: done.

Install / uninstall: nothing new outside the folder (new tables come from migrations; the uninstall already
drops the database). Each phase is tested and checked on a scratch install and uninstall as usual.

## G4 design: contact status, opt-out keywords, approvals, send_sms (John, 2026-12-12)

**Status field** on every contact: Active, Pending, Reject, Drop, OPT OUT. Only John sets it (panel or text
command); Dante never can. Contacts Dante creates start Pending.

| Status | Dante texts them | They text in | They call in |
|---|---|---|---|
| Active | sent (if "may text") | delivered to Dante | normal call routing |
| Pending | held for approval | held until approved | normal call routing |
| Reject | refused: `contact_not_allowed` | not delivered; system replies "This number is restricted from this service. If you believe this is in error, contact the service owner." (at most once per number per day, adjustable) | same reply by text; not delivered, not emailed |
| Drop | refused: `contact_not_allowed` | logged only | gateway tries to hang up; logged only |
| OPT OUT | refused: `opted_out` | ignored, Dante not told | normal call routing (John's choice) |
| no contact | held; Pending contact created; John notified (John: like JOIN) | held; Pending contact created; John notified | normal call routing |

**Keywords** (whole message, any case; both lists editable under Advanced):
- Opt-out (STOP, STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT, OPTOUT, REVOKE): contact (created if missing) set to
  OPT OUT, held messages discarded, final text "You have been unsubscribed and will no longer receive messages
  from us." Never shown to Dante.
- Opt-in (START, JOIN, UNSTOP, SUBSCRIBE, OPTIN): from no contact, OPT OUT or Pending: set Pending and notify
  John. From Active: an ordinary message for Dante. From Reject: the restricted reply. From Drop: logged.
- AgentLine itself opts out a number that texts STOP (its sends then fail until the person texts START), so
  the final message may be refused by AgentLine; the result is recorded.

**Approvals.** One open request per Pending contact, with a 4-digit code. John is notified by text to the
OWNER contact's number, by email (with a link to the contact page), or both (panel setting); if text is
off or fails, email. John replies from the OWNER number with `APPROVED 1234`, `REJECT 1234` or `DROP 1234`
(the code proves the reply answers that notice; a faked number can't know it), or changes the status in the
panel. Resolving a request:
- APPROVED: Active; held incoming texts go to Dante in order; held outgoing texts are sent; a person who
  messaged in gets "approved" text.
- REJECT: Reject; held texts discarded; a person who messaged in gets the failure notice.
- DROP: Drop; held texts discarded; a person who messaged in gets a one-time failure notice.
All system texts are editable under Advanced. Text notifications to John are capped per hour.

**send_sms** (Dante's new tool): applies the table above, sends through AgentLine with the server's key,
records every send. Blocks only take full effect once the AgentLine plugin is disconnected in ChatGPT
(G7), because until then Dante can still text through the plugin directly.

**Built 2026-12-12 (v0.8.0)** as designed above: `gatekeeper.py` (rules, approvals, held messages, sms_outbox
sent by the worker with retries), migration 0005, `send_sms` tool, panel Approvals and Texts pages, status on
contacts, Approvals settings. A webhook retry never runs the rules twice. 135 tests on SQLite and MySQL.
Still to test live: a real STOP / START with AgentLine, and an approval round trip by text.

**G7 prep built 2026-12-12 (v0.9.0):** read-only history tools so the AgentLine plugin can go:
`list_conversations`, `get_conversation`, `list_calls`, `get_call` (with transcript), read from AgentLine with
the server's key. Only Active contacts are shown by default (setting `history_visible`), so history never
shows Dante texts the gateway held back or blocked. AgentLine's voice prompt is not passed on. Remaining for
G7: John removes the AgentLine plugin from ChatGPT, updates Dante's instructions to use send_sms and the
history tools, then a real text and call round trip with no plugin.

**G5 built 2026-12-12 (v0.10.0)** after John said to proceed. Choices made for John (all panel settings):
fixed pattern checks that can't be turned off (instruction override, secret or code requests, money/gift
card/crypto requests, owner impersonation by name or "new number", John's watch words; low: urgency, links,
short codes); the event carries `flags` and `riskLevel`; default action for high risk is pass to Dante with
a warning and email John (other choices: warning only, or hold for review with Release/Discard in the panel);
per-sender limit 20 texts an hour (OWNER exempt, STOP always honoured). Blocking senders was already covered
by G4's contact status. Checked against the 10 real messages received so far: no false flags. Exit test:
a blocked sender doesn't wake Dante (G4 Reject/Drop), and a manipulation flag shows in the event.

**Outgoing checks built 2026-12-12 (v0.11.0)** after John asked what "may share your private details"
and the trust levels did (they were labels only) and chose to implement both: a Private details list
(hold / never send) with per-contact exemption, an always-on safety core (cards, SSNs, codes, passwords),
trust levels with effects (unknown/low: outgoing texts held and flagged incoming always held; high: exempt
from the per-sender limit, contact details protected), one-text approvals by code or panel. Not built from
the original outgoing list: quiet hours, per-recipient volume limits, link checks, loop protection.

**G8 built 2026-12-12 (v0.12.0):** daily portable backups (deploy/backup.sh now/list/restore), email
alerts with dashboard banner. **Restore drill passed:** a production backup (22 tables, 207 rows) restored
into a SQLite scratch install; every table's row count matched production and the instance reported ready.
**Abuse test passed** on that scratch install: 300 concurrent bad-signature webhooks gave 120 refusals then
the per-IP limit (429), oversized bodies refused, health stayed at a few ms, and the bad-signature alert
fired within a minute. The scratch install (holding a copy of production data) was uninstalled at once.
Release note: v0.12.0's first deploy failed to start for 24 s (a CLI bug, no requests lost); fixed and a
CLI test added. Off-server copies: v0.12.4 keeps the backups in /var/www/dante.jlssrv.com/backups/dante-gateway, which the server's nightly whole-server S3 backup includes (John, 2026-12-12).

**Costs.** The account has no subscription plan (AgentLine's balance endpoint, checked 2026-12-12), so every text is paid from the balance at AgentLine's rates (incoming too); system texts count. Requested
by John; capped by the restricted-reply cooldown and the notification cap.

## Open decisions for John

1. ~~Approvals~~: decided 2026-12-12, text, email or both as a panel option (see G4 design).
2. **Outgoing calls:** should Dante be able to place calls through the gateway at all, or texts only? (See
   "To investigate: Dante placing voice calls" above.) **Decided 2026-12-12: no outgoing calls; texts only.** **Reopened 2026-12-15:** calls to Active contacts
   with "may call"; see "Outgoing calls design".
3. ~~Unknown numbers, outgoing~~: decided 2026-12-12, held for approval like JOIN.
4. ~~Unknown numbers, incoming~~: decided 2026-12-12, treated like JOIN (Pending, held, John notified).
5. **Panel address:** `dante.jlssrv.com/admin`, or a separate hostname (allows tighter access rules)?
6. ~~Stack~~: decided, pure Python, growing the current bridge (see Technology).
7. **Retention:** how long to keep message bodies and transcripts (today 30 days)?
8. ~~Contacts sync~~: decided 2026-12-12, contacts are kept only on our server; no AgentLine sync.
