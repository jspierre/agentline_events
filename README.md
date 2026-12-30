# AgentLine MCP Events Bridge

A small self-hosted service that lets Dante (a ChatGPT dot) react to incoming AgentLine
SMS and call events through OpenAI's native **MCP Events**, with no polling, no OpenAI API
key and no second AI assistant. Dante keeps using the existing AgentLine plugin to reply.

```
Incoming SMS ─► AgentLine ─(signed webhook, Phase 2)─► this bridge ─(signed MCP event)─► ChatGPT / Dante
                                                                                             │
                                                                     existing AgentLine MCP ◄┘ ─► reply SMS
```

Status (v0.5.0, 2026-12-12): **in production** as the **Dante Gateway**, phase G1 (Foundation) of
`docs/FUTURE-GATEWAY-PLAN.md`: a Flask web process and a separate delivery worker on MySQL, with an
admin panel at `/admin` (password + TOTP) and a call-to-email switch. It replaced the v0.4.0
single-process bridge on 2026-12-12 with the same MCP URL, so Dante's subscriptions carried over.
v0.4.0 acceptance results: `docs/POC-TESTS.md`. Operations: `docs/OPERATIONS.md`.

## Architecture

Two processes from one codebase, each its own systemd unit:

- **Web** (`agentline_bridge/web.py`, gunicorn, 1 worker x 8 threads on 127.0.0.1, behind Apache/TLS).
  Routes: `POST /mcp/<token>` (MCP, Streamable HTTP), `POST /webhooks/agentline` (404 until enabled),
  `GET /health`, `GET /ready` (database reachable and worker heartbeat under 60 s old), `/admin/...`.
  It only writes work to the database; it never calls ChatGPT itself.
- **Worker** (`worker.py`): delivers queued events, retries with backoff, dead-letters, cleans up, and
  writes a heartbeat every 10 s. Restarting the web process never interrupts a delivery.

Modules:
- `admin.py` + `templates/admin/`: the panel: dashboard, subscriptions, deliveries (retry dead letters),
  AgentLine webhooks (raw bodies viewable, each view audited), calls, audit log, account.
- `auth.py`: argon2id passwords, TOTP with the secret encrypted at rest (Fernet, `BRIDGE_DATA_KEY`) and
  single-use codes, per-IP login throttling, audit log.
- `db.py` + `schema.py` + `migrations/`: SQLAlchemy Core over MySQL 8 (production) or SQLite (development
  and tests); schema changes are Alembic revisions, applied by `init-db` (also run before the web starts).
- `mcp.py`, `subscriptions.py`, `delivery.py`, `netguard.py`, `signing.py`, `agentline.py`,
  `agentline_admin.py`, `call_policy.py`: unchanged in behaviour from v0.4.0.
- `migrate_sqlite.py`: one-time, re-runnable import of the v0.4.0 SQLite database (`migrate-from-sqlite`).
- `__main__.py`: CLI (`init-db`, `worker`, `admin ...`, `subs`, `deliveries`, `emit-test`, ...).

Dependencies are pinned in `requirements.txt` (Flask, SQLAlchemy, Alembic, PyMySQL, cryptography,
pyotp, argon2-cffi, gunicorn, Flask-WTF, segno); the install script builds a virtualenv for them.

## Settings and call email

Design rule (John, 2026-12-12): **everything that can be an option is an option in the admin panel**.
`/admin/settings` has the everyday settings up front and an **Advanced** section (delivery and retries,
subscriptions, data retention, security limits, AgentLine details). Changes apply to both processes
within a few seconds and go into the audit log; secrets (SMTP password, AgentLine API key) are stored
encrypted and never shown back. Values in the env file are only the defaults.

**Where incoming calls go** (Settings > Calls > Incoming calls): to Dante (default), by email to John only, or both.
Emails go through an SMTP relay (Settings > Connections > Email (SMTP); the install asks for the details). They are queued in
the database and sent by the worker with retries; the Email page shows each one, with retry for failures.
A call email has the caller, time, length and the full transcript; missed calls send a short notice.
If email is chosen but not set up, calls go to Dante so nothing is lost.

**Where email goes** (v0.25.0): the owner's **account email** (Account page) is the default for every
notification address. In System settings, "Email calls to", "Email approvals to" and "Email alerts to" each
have "Use the account email" ticked; untick it to show a box for a different address. Changing the account
email sends a confirmation link (valid 24 hours, single use) to the new address and a notice to the old
one; the change happens only when the link is opened and Confirm is pressed. Password and login-name changes
also send a notice there. From the server: `deploy/admin.sh set-email <login name> <address>` (no link).

From the server: `python -m agentline_bridge settings list|set|unset` (secrets are read from stdin).

## Configuration

`/etc/<instance>/bridge.env` (0640 root:<instance>). The install script creates it from
`deploy/bridge.env.example` and generates the MCP token, `BRIDGE_SECRET_KEY` (session signing),
`BRIDGE_DATA_KEY` (TOTP encryption) and the MySQL DSN. Every setting is documented in the example.
Only bootstrap values have to live there (database, keys, bind address, MCP token, AgentLine webhook
secret); everything else is a default the admin panel can override.
Secrets live only there and in the database, never in the repository.

## Install and uninstall

New owner? Follow **docs/INSTALL.md**: one guided command does everything, including the AgentLine
agent and phone number.

```bash
sudo deploy/install.sh        # guided install (in a terminal): checklist, server pieces, then setup.sh
sudo deploy/setup.sh          # the guided setup on its own; safe to run again, carries on where it stopped
sudo deploy/upgrade.sh        # backup, git pull, dependencies, restart, health check (keeps .htaccess)
sudo deploy/uninstall.sh      # removes all of it; final backup first, asks before dropping data
```

`install.sh` works out the site (`/var/www/<site>/html`), the instance name (`<first part of site>-gateway`)
and the first free port from 8791, and writes a guard `.htaccess` (placeholder page only) until the site is
connected. Options for scripted or development installs: `--instance NAME`, `--port PORT`, `--apache`,
`--no-setup` (server pieces only), `--yes` (skip the checklist questions), `--sqlite`, `--test-db`, `--dev`,
`--smtp`/`--no-smtp`, `--backup-dir DIR`. Without a terminal it builds the server pieces only, as before;
then `deploy/admin.sh create <username>` and `deploy/show-mcp-url.sh` still work by hand.

The guided setup (`python -m agentline_bridge setup`, module `setup_wizard.py`): names and time zone;
optionally copy general and email settings from another gateway on the server (never contacts, private
details, scheduling instructions or history; secrets re-encrypted with the new key); email and the account
email; the admin login with a QR code (and a code check); the owner's mobile number; the AgentLine API key
(checked), a funds check (the free trial can't buy a number), the agent (new or existing), the phone number
by area code (asks before buying; tries another area code when one has none); the webhook with a signed test
and call wake off; the built-in phone script published with the new names; then the ChatGPT steps, also
saved to `/var/lib/<instance>/setup-summary.txt` and (if email is set up, after asking) emailed to the owner's
address. Nothing secret is printed, saved or emailed.

`.htaccess` is per site and not in the repository (until v0.28.0 it was, and a second copy's port showed
as a local change). `upgrade.sh` keeps each site's own file through the switch.

The install does everything itself, so the same command sets up a new server:
- apt-installs only what is missing (Python venv support, SQLite and MySQL clients, fail2ban, curl);
- creates the MySQL database (and `<db>_test` with `--test-db`) and a MySQL user with a generated
  password, using `/root/.my.cnf` for admin access or asking for an admin login (never stored);
- builds the virtualenv in `/opt/<instance>/venv`, runs the migrations, and starts the units.

What it puts outside this folder (recorded in `/var/lib/<instance>/install-manifest.txt`), all removed
by the uninstall: system user `<instance>`; `/etc/<instance>/`; `/var/lib/<instance>/`;
`/opt/<instance>/`; `/etc/systemd/system/<instance>-web.service` and `-worker.service`;
`/etc/fail2ban/filter.d/<instance>-admin.conf` and `jail.d/<instance>-admin.local` (bans an IP after
6 failed or blocked admin logins in 15 minutes, for 1 hour); the MySQL database(s) and user; with
`--apache`, the site's `.htaccess` proxy rules and the module `proxy_http` (disabled again only if no
other site uses proxying). No cron jobs or logrotate files (logs go to journald). At AgentLine the setup
creates an agent, buys a phone number and sets the webhook.
The uninstall writes a final 0600 backup (mysqldump, config, saved AgentLine settings), offers to
delete the AgentLine webhook, offers to release the phone number and delete the agent (both permanent,
so each needs a typed "yes", and `--yes` never does them), asks before dropping each database and the
user, leaves shared apt packages installed (and lists the ones the install added), and lists what is
left for your server or website control panel (the website, its certificate, the site folder),
AgentLine and ChatGPT.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q tests                          # SQLite
BRIDGE_TEST_DATABASE_URL='mysql+pymysql://...' python -m pytest -q tests   # MySQL test database
```

The suite runs the real Flask app on a socket (MCP, webhooks, delivery, retries, restart recovery) and
the admin panel (login, TOTP replay, throttling, CSRF, timeouts, audit).

Synthetic event (after Dante has subscribed):

```bash
sudo -u dante-gateway env BRIDGE_ENV_FILE=/etc/dante-gateway/bridge.env \
  /opt/dante-gateway/venv/bin/python -m agentline_bridge emit-test --from +15042501616 --body "test, please reply OK"
```

## Security notes

- Hardening (G8, v0.12.0): daily database backups with restore command (portable between MySQL and SQLite),
  email alerts for failures (worker, web, subscriptions, deliveries, texts, signatures, balance, backups).
- Outgoing checks (v0.11.0): John's private-details lists (hold or never send), an always-on safety core
  (card numbers, SSNs, codes, passwords held for approval) and per-contact trust levels with real effects;
  held texts are approved one by one by text code or on the Approvals page.
- Incoming rules (G5, v0.10.0): warning flags (`flags`, `riskLevel`) on texts and call transcripts for
  manipulation attempts, requests for secrets or money, and owner impersonation; optional hold for John's
  review; per-sender rate limit.
- History (v0.9.0): `list_conversations`, `get_conversation`, `list_calls`, `get_call` let Dante read past
  texts and call transcripts through the gateway (Active contacts only by default), so the AgentLine plugin
  is no longer needed in ChatGPT.
- Contact status and approvals (G4, v0.8.0): each contact is Active, Pending, Reject, Drop or OPT OUT.
  Unknown senders and new numbers Dante wants to text are held as Pending until John approves (panel, or
  a text reply "APPROVED 1234" / "REJECT 1234" / "DROP 1234" from the OWNER number with the notice's
  code). Opt-out keywords (STOP and others) and opt-in keywords (JOIN, START and others) are honoured.
  Dante texts through `send_sms`, which applies these rules. See docs/FUTURE-GATEWAY-PLAN.md, "G4 design".
- Contacts (G3, v0.7.0): John's contacts live only in the gateway's database (never synced to AgentLine).
  Dante uses `search_contacts`, `get_contact`, `create_contact`, `update_contact` and `add_agent_note`;
  John manages them under Contacts in the panel. One contact can be the OWNER: texts and calls from its
  numbers reach Dante with `senderContact.isOwner: true` (a hint, not proof). Dante never writes John's
  User notes or Instructions, permissions or trust (unless allowed in Settings), or the owner contact.
- Introductions (v0.16.0): each contact carries `introduction_needed` (full, short, none or never), which
  tells Dante how to introduce himself when he texts them. The gateway works it out from the last text
  either way or call from the person; see docs/OPERATIONS.md, "Introductions".
- Outgoing calls, phase C1 (v0.17.0, switched off): settings under Settings > Calls (master switch, phone
  voice's name, limits, calling hours, tries, opening words per introduction level), the instructions for
  the calls under Outgoing calls in the panel (versions and restore; filled in per call, never stored at
  AgentLine), the `outgoing_calls` and `outgoing_call_tries` tables, and new contacts start with "may call"
  off. Plan: docs/FUTURE-GATEWAY-PLAN.md, "Outgoing calls design".
- Outgoing calls, phase C2 (v0.18.0, still switched off): Dante's `place_call` and `cancel_call` tools
  (`outgoing_calls.py`; listed only while outgoing calls are on). Active contacts with "may call" are dialled
  at once; everything else is held for John (APPROVED/REJECT code by text, or the Approvals page) and Dante
  hears the outcome through the `call.outgoing` event. Held calls expire after the setting's hours.
- Outgoing calls, phase C3 (v0.19.0): results from AgentLine's end webhooks (answered, voicemail, no answer,
  busy), retries inside calling hours, the longest-call hang-up, results to Dante and/or by email, mid-call
  questions on Dante's calls, and a return-call note on the number at AgentLine (contact fact `recent_call`).
- Outgoing calls, phase C4 (v0.20.0): dashboard figures (calls and spend against the limits, held, retrying,
  live), the Calls page list with Hang up / Cancel; go-live steps in docs/OPERATIONS.md.
- Always allow (v0.31.0): replying "ALWAYS 1234" to a held call's notice (or "Always allow and call" on the
  Approvals page) places the call and lets Dante call and text that contact without asking from then on.
- Automatic contacts (v0.32.0, `auto_contacts.py`, off by default): people John tells Dante to add, call or text are
  allowed at once; John gets a notice and can reply "NO 1234" (undo) or "AUTO OFF". Tool `allow_contact`.
- Names (v0.21.0): "Your name", "Chat assistant's name (ChatGPT)" and "Phone voice's name (AgentLine agent)" are
  settings (General > Your assistant). Text for Dante, callers, texts and events uses {owner}, {assistant}
  and {voice}, filled from the settings; no name is fixed in the code.
- Appointments (v0.22.0): "Allow Dante to schedule appointments for me" with private instructions, under
  Settings > Private details. Dante books with his own calendar connector for contacts allowed private
  details; tools get_scheduling_rules and appointment_booked; you're told of each booking.
- v0.22.1: the outgoing-call instructions tell the phone voice to ask Dante as soon as the person agrees
  (it had said "let me save that" and gone quiet). Published live as version 2 of those instructions.
- v0.22.2: the Call script page fills {owner}, {assistant} and {voice} with the names in Settings when it
  publishes to AgentLine (versions here keep the placeholders). Publish again after renaming.
- v0.22.3: when Dante is asked mid-call but doesn't answer in time, the voice is told he's still working and
  asks again once the caller answers (setting "Reply when Dante is still working"). Only once in a row; then the
  standard reply. A late answer tells Dante to answer the voice's next question.
- v0.22.4: replaces that: when Dante is slow, the voice says the "still working" reply as an AgentLine 'partial'
  (the question stays open) and waits once more, so Dante's answer is said without the caller speaking. Then the
  standard reply; an answer after that is given to the voice as a call fact (disposition facts).
- v0.22.5: split caller lines are joined in the transcript Dante sees, and long transcripts keep the newest
  lines; Dante's scheduling guidance says naming an offered time is agreement and rule conditions are his to
  check in the calendar, never to ask about; both call scripts ask one question at a time.
- v0.23.0: "Your full name" (Settings > General > Your assistant) for {owner_full}, next to {owner} for the
  short name. Works in the Call script, the instructions for Dante's calls, the opening words and everywhere
  {owner} is filled. Blank: the same as {owner}.
- v0.23.1: the two private-details switches sit together under Settings > Private details ("Dante may look up
  your private details" / "...and may say them on phone calls"). New installs get John's Call script (version 13),
  outgoing-call instructions and opening words as defaults, placeholders only; the Call script page can load
  the built-in script into the form.
- v0.23.2: site icon (a phone call inside a chat bubble). `agentline_bridge/static/favicon.svg` is the source;
  favicon.ico, apple-touch-icon.png and icon-192.png are rendered from it. The app serves them at the site root,
  so every install has them with no extra step.
- v0.23.3: password managers can save and fill the sign-in: the login, 2-step code and Account forms no
  longer set autocomplete="off" (the fields keep username / current-password / one-time-code / new-password).
- v0.23.4: the login form has a name and an explicit action, so Chrome computes a new form signature: Google's
  crowd-sourced predictions for the old one called the password a credit-card field and Chrome filled only the
  username.
- v0.24.0: the top bar is grouped. Dashboard, Contacts and Approvals stay at the top; **Logs** holds Texts sent,
  Calls, Email, Deliveries, AgentLine webhooks and the Audit log; **Settings** holds the Incoming call script,
  Outgoing call script, Connected apps, App subscriptions and System settings (the old Settings page);
  **Account** (right) holds Account and Sign out, and the login name is no longer shown in the bar. The menus
  are CSS only (the CSP allows no scripts): hover, click/tap or Tab opens one. Page addresses are unchanged.
  The owner can change their login name on the Account page (current password required; signs out everywhere;
  recorded as `admin.rename`), or from the server with `deploy/admin.sh rename OLD NEW`.
- v0.25.0: account email on the Account page, changed by a confirmation link with notices to the old address
  (see "Where email goes"). The three notification addresses in System settings default to "Use the account
  email". On upgrade, the call address becomes the account email and the settings that used it are ticked;
  where each email went is unchanged. A restore drill clears the account email too.
- v0.26.0: the contact page has four phone boxes and four email boxes, each with a label drop-down (phones:
  Mobile, Home, Work, Fax, Other; emails: Home, Work, Secondary, Other), in place of the "one per line | label"
  text. Address labels (Home, Work, Deliveries, Other) and date labels (Birthday, Anniversary, Spouse Birthday,
  Other) are drop-downs too, and dates are typed and shown as MM-DD-YYYY, MM-DD-YY or MM-DD (stored as before).
  Tags are off the form (kept in the database and still usable by Dante). "Organization"; "Nickname" is
  now "<phone voice's name> should address as". The same label lists and the 4-number / 4-email limit apply to
  Dante's contact tools: other labels are mapped (cell -> mobile, personal -> home ...) or become "other".
  Migration 0019 mapped the stored labels.
- v0.26.1: that field is labelled "Nickname (for internal use - not used by <phone voice's name>)", which is
  what it is: the phone voice doesn't receive it.
- v0.26.2: relabelled again to "Nickname (may be used by <chat assistant's name>)": Dante uses it in texts and
  when he sets up the calls he places.
- v0.26.3: the date box label is shortened to "Date (MM-DD-YYYY or MM-DD)" so it no longer wraps and pushes the
  box out of line; on narrow screens, where a label still wraps, the boxes in that row stay aligned.
- v0.27.0: **quick-question calls.** Dante's `place_call` takes `question` instead of a purpose for questions to a
  business that don't need John's name (hours, prices, stock): the voice gives no names and opens with "Hi there.
  I was wondering <question>?". New numbers are called at once (setting to hold them) and never added to
  contacts; one try; a shorter longest call (default 3 minutes); John's full name or private details are refused.
  Own versioned instructions (Settings > Outgoing call script > Quick questions), opening words and limits in
  Settings > Calls > Quick-question calls. Migration 0020 adds `outgoing_calls.kind` and `question_call_scripts`.
- v0.27.1: **call results reach Dante.** `call.outgoing` events carry the agent ID, so the delivery filter
  now sends them (none had ever been delivered). New read-only `check_call` tool (one call by `outgoingCallId`,
  or the last 5). `get_call` and `list_calls` include calls the gateway placed, so an answered quick call to a
  business that isn't a contact can be read. No migration.
- v0.27.2: **quick questions try again when nobody answers.** After 15, 30 and 60 minutes by default (up to 4
  tries, then it fails), set in Settings > Calls > Quick-question calls (0 stops there). A recording counts as no
  answer on these calls. Dante is told after each try. For every outgoing call, a second `place_call` to a number
  waiting for its next try is refused, and `cancel_call` can now stop the remaining tries. No migration.
- v0.28.0: **guided install.** `deploy/install.sh` in a terminal starts with a checklist (website with HTTPS in
  your control panel, an AgentLine account with money on it since the trial can't buy a number, the API key,
  the owner's details, an authenticator app, a ChatGPT plan with connectors), works out the site, instance and
  port, builds the server pieces and runs the new guided setup (`deploy/setup.sh`): names, copy settings from
  another gateway, email, admin login, owner's mobile, AgentLine key, agent and number, webhook test, greeting,
  ChatGPT steps. Safe to run again. New `deploy/upgrade.sh`. The uninstall can release the number and delete
  the agent. `.htaccess` leaves the repository (guard written on a fresh checkout); the example config no
  longer carries one install's address, agent and number. No migration.
- v0.28.1: the guided setup offers to email the next steps and the suggested instructions for the chat assistant
  to the owner's email address (when email is set up), instead of leaving them only in the terminal.
  Call4Me is no longer referenced (dropped from the lineup).
- v0.28.2: the dashboard shows the gateway's port beside the delivery worker's status ("Running on port
  8791"), so several gateways on one server are easy to tell apart. No migration.
- v0.28.3: the port sits on its own line under the worker's status, so the tile reads more easily.
- v0.29.0: during a call, the caller can be asked to hold more than once while Dante works on an answer
  (new setting "Times the caller is asked to hold", default 2; each hold waits the answer time again, within
  AgentLine's three minutes). Every question gets its holds, even after an earlier one ran out. Migration 0021
  (runs on start).
- v0.29.1: what the phone voice is given while the caller waits (a hold, an answer, a late answer) tells it to
  carry on from where it left off, without greeting the caller again or repeating itself. The built-in Call
  script drops its "say you're still looking every 10 seconds" step (AgentLine already does that) and adds:
  say each answer once, and read dates and times back exactly. No migration.
- v0.30.0: open booking for businesses. New setting "Anyone can make an appointment with me" (System settings >
  Appointments, a new section apart from Private details; off by default). When on, Dante may book for anyone
  who texts or calls, whatever their contact status and whether or not they're in the contacts; only Drop
  contacts can't (Drop is now labelled "Drop (blocked)"). Their texts reach Dante marked "booking only" instead of
  being held (new people still get an approval request), Dante's replies to them go out without approval for 24
  hours after they last got in touch ("Booking replies allowed for", Advanced), and their phone questions reach
  Dante. Someone not in the contacts is booked by phone number and becomes a Pending contact. Private-detail
  checks still apply. No migration.
- v0.30.1: fixes from Charles's first open-booking test calls. The "booking only" note names the caller's phone
  number (or contact ID) and says the assistant can book with it. Changing a name in Settings (assistant, voice
  or owner) republishes the phone voice's script to AgentLine with the new names; before, AgentLine kept the
  old names until the script was published again by hand. An answer the assistant gives after a call ended is
  kept on the call question (marked "[too late]") so it can be read later. No migration.
- v0.30.2: no more dead silence while the assistant works on a call. New settings "While the caller waits, say
  something every" (default 12 seconds; 0 = off) and "What the voice says while the caller waits": the voice
  tells the caller it's still checking until the answer comes (the wait itself isn't extended). The "still
  working" hold no longer tells the voice "don't say it's done", every answer tells the voice it replaces what it
  was told before, and the booking rules ask the assistant to answer calls with plain facts ("It's booked:
  Monday at 3 PM"). On Charles's test call the voice said "booked" and then "I don't have confirmation". No
  migration.
- v0.30.3: subscriptions last 30 days by default instead of 3 (when ChatGPT doesn't ask for a length), so
  the assistant has to renew them far less often. A new alert, "{assistant} isn't following outgoing calls",
  emails you when the outgoing-call subscription has lapsed for the alert grace period (30 minutes), once the
  assistant has used outgoing calls. Existing gateways: set "Default subscription lifetime" (System settings >
  Subscriptions) to 2592000 seconds; it takes effect when the assistant next subscribes. No migration.
- The CRM (v0.33.0, `crm.py`, `passkeys.py`, `tidy.py`; setting "CRM app", on by default): a phone-first app at `/crm`
  over the same contacts, with the same rules. Today (approvals, unnamed callers, names to check), People (search,
  Business / Personal), Add (also from the phone's own contacts, in Chrome on Android). A phone is set up on the
  dashboard's Account page (QR code or texted link, works once for 1 hour) and then opens the CRM by fingerprint or
  face (passkeys, `webauthn` package). That opens the CRM only, never the dashboard. The CRM is the only part of the
  site that runs JavaScript, all from `static/crm.js`. Nothing is installed outside the folder for it. See
  `docs/OPERATIONS.md`, "The CRM".
- v0.33.1: in the CRM, the bottom menu and the floating Save button get out of the way while the phone's keyboard is open.
- v0.33.2: the CRM asks "Leave without saving?" itself, only when something would be lost, also for the phone's back button;
  Block and Remove ask the same way.
- v0.34.0, CRM step 2 (`clients.py`, migration 0024): where a client stands (Lead to Past client, Supplier, Other), the
  owner's own labels, how they found the owner, website; dated notes with one pinned; follow-ups with one reminder a
  morning (text or email, as set for approvals); an activity list of calls, texts and appointments; "listed twice?"
  with merging, where the stricter permission stays; a button that has the phone voice call someone at once.
  Call and Text can open Google Voice (off, business contacts, everyone): set in the CRM. The CRM's own settings (Google Voice, reminders, fingerprint) are
  in the CRM under More > Settings since v0.34.2; only the CRM on/off switch is on the dashboard. Tools `get_activity`,
  `list_follow_ups`, `add_note`, `add_follow_up`, `update_follow_up`. There is no address checking (John, 2026-12-28).
- v0.35.0, CRM step 3, money (`money.py`, migration 0025): amounts due, payments and the balance per person; a Money screen
  (owed, overdue, collected this month and year, who owes most); entries are changed or voided, never deleted, with a
  history; a spreadsheet file (CSV) per year. Payments cover the oldest amounts first. It is a record: no invoices, no
  taking payments, no tax, and card or account numbers are refused. The assistant sees none of it unless allowed in the
  CRM's Settings (`assistant_money`: no / look / look and add; off at first), with the tools `get_money`, `record_money` and
  `void_money_entry` (its own entries only). 
- v0.35.1: the assistant's tool list no longer depends on settings. A tool that is switched off (money, contacts access,
  outgoing calls, private details, appointments, automatic contacts) refuses and says where to allow it, so changing a
  setting needs no connector refresh. Upgrades that add tools still do. While allowed, its texts that mention money wait for approval, and calls and
  mid-call answers that would tell the phone voice what someone owes are refused.
- v0.39.3: for the move to AgenticFlowz: `deploy/moved.sh` lets this address only show the way there, with one button that opens the
  new site in Chrome and sets up the phone (`--undo` puts everything back). Without it nothing changes.
- v0.39.2: a subscription's lease starts again whenever the assistant uses the gateway or takes a delivery, so it no longer
  ends while in use. Only the newest one for each event is renewed.
- v0.39.1: "More details" is open when adding someone in the CRM; it can still be collapsed.
- v0.39.0: photos and files in the CRM, for a person or one of their jobs. They are in `files/` inside the backup folder (outside
  the web root), not in the gateway's daily backup: see OPERATIONS.md, "Photos and files".
- v0.38.0: saving a job as Done asks whether to add it to what they owe; changing it from Done asks whether to take it off. The
  job and its amount due are linked, so it is never added twice.
- v0.37.0: CRM jobs (name, value, status from Quoted to Done, date, notes) and up to five fields the owner names; assistant tools
  `list_jobs` and `save_job`, and `own_fields` on contacts (one connector refresh). Values follow the money setting.
- v0.36.1: backups now include money entries, their changes and saved calls (left out since v0.35.0); a test guards it.
- v0.36.0: the words of texts and calls are kept for 3 years (CRM > More > Settings: 1, 3, 5 or 10 years) instead of 30 days;
  technical records (deliveries, emails, webhook records) still go after 30 days. The CRM keeps its own whole copy of each
  call (`crm_calls`, migration 0026), also when calls are only emailed to the owner. The assistant doesn't see those.
- Names (v0.33.0): contacts have title, first and last name, suffix, "a business, not a person", Business / Personal /
  both, what to call them (first name, Mr. Turner, or a nickname) and how the name sounds. The phone voice greets with
  that. Capitals are fixed for text typed all in lower case or all in capitals. Migration 0023 splits existing names;
  the CRM asks the owner to check them. Tool `add_contacts` adds up to 50 people with one notice and one undo code.
- MCP access (G2, v0.6.0): OAuth 2.1 at `https://dante.jlssrv.com/mcp`. ChatGPT discovers the server
  (RFC 9728 / RFC 8414 metadata), registers itself (RFC 7591, redirect URIs limited to an allowlist), and
  sends John to sign in (password + TOTP) and approve it; authorization code with PKCE S256 only, tokens
  bound to the `/mcp` resource, `iss` in the response (RFC 9207). Tokens are opaque and stored only as
  SHA-256 hashes; access tokens last 1 h, refresh tokens rotate on every use and a replayed one revokes
  the whole chain. Connected apps can be disconnected in the panel. The old capability URL
  `/mcp/<token>` works only while the "Allow the old secret-URL connection" setting is on.
- Message bodies are untrusted. The event description and server instructions tell ChatGPT so.
  The bridge never acts on message content and has no tools that send anything.
- The service runs as an unprivileged user under strict systemd sandboxing, with request size limits,
  per-IP rate limiting and redacted logs. Request paths (which contain the MCP token) are not logged by
  the gateway; Apache's access log for the site is 0640 root:adm.
- Admin panel: argon2id password, then a TOTP code (secret encrypted at rest; a code works once);
  `__Host-` session cookie (Secure, HttpOnly, SameSite=Strict) signed out after 30 min idle or 12 h;
  password change or `reset-totp` signs out every session; CSRF tokens on every form; 5 failures per IP
  in 15 min blocks logins in the app, and fail2ban bans the IP; strict Content-Security-Policy, no
  JavaScript in the panel; every admin action is in the audit log.

## Documents

- `docs/PLAN.md`: verified protocol requirements, discrepancies, design, and what is needed from John.
- `docs/POC-TESTS.md`: test procedure and recorded results.
- `docs/OPERATIONS.md`: deploy, monitoring, backup and restore, upgrade and rollback, troubleshooting.
- `docs/FUTURE-GATEWAY-PLAN.md`: plan for a future build (not started): Dante connects only to this server, with rules, contacts, admin panel, OAuth and MySQL.
