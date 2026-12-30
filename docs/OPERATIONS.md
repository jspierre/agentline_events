# Operations (Dante gateway, v0.5.0+)

All commands run on JLS8 as root from `/var/www/dante.jlssrv.com/html` unless noted.
`gw` below means:

```bash
gw() { sudo -u dante-gateway env BRIDGE_ENV_FILE=/etc/dante-gateway/bridge.env /opt/dante-gateway/venv/bin/python -m agentline_bridge "$@"; }
```

Two systemd services: `dante-gateway-web` (gunicorn on 127.0.0.1:8791, behind Apache) and
`dante-gateway-worker` (deliveries to ChatGPT, call emails, cleanup). Database: MySQL `dante_gateway`.

## Deploy

New gateway: follow docs/INSTALL.md (v0.28.0: one guided command, including the AgentLine agent and number).

```bash
deploy/install.sh                   # guided install in a terminal: checklist, server pieces, then setup.sh
deploy/setup.sh                     # guided setup on its own; safe to run again (carries on after a pause)
deploy/upgrade.sh                   # backup, pull, dependencies, restart, health check; keeps .htaccess
deploy/admin.sh create <username>   # extra admins (run in a real terminal: password prompt + QR code)
deploy/show-mcp-url.sh              # the URL to paste into ChatGPT (sign in with OAuth)
```

Apache: the site's `.htaccess` holds `RewriteRule ^(.*)$ http://127.0.0.1:<port>/$1 [P,L]` (template
`deploy/htaccess.proxy`; each copy has its own port, 8791 for Dante). It is per site and not in the repository
since v0.28.0. The control panel's vhost file is not edited. TLS is Apache's Let's Encrypt certificate.

## Settings

Almost everything is in the admin panel: `https://dante.jlssrv.com/admin/settings` (Advanced section for
the rest). From the server: `gw settings list`, `gw settings set NAME VALUE`, secrets with
`echo VALUE | gw settings set NAME`, and `gw settings unset NAME` (back to the env-file default).

The env file `/etc/dante-gateway/bridge.env` keeps only bootstrap values (database DSN, keys, bind
address, AgentLine webhook secret). Change it, then
`systemctl restart dante-gateway-web dante-gateway-worker`.
ChatGPT connects to `https://dante.jlssrv.com/mcp` with OAuth (the pre-OAuth secret URL `/mcp/<token>` was
removed in v0.15.3). Losing `BRIDGE_DATA_KEY` makes the encrypted settings (SMTP
password, AgentLine API key if set in the panel) and TOTP secrets unreadable: re-enter them and run
`deploy/admin.sh reset-totp <user>`.

## Backups and restore (v0.12.0+)

The worker writes a backup every day at 3:00 local time (Settings > General > Backups) to
`/var/www/<site>/backups/<instance>/backup-YYYYMMDD-HHMMSS.json.gz` (see "Where backups live"): every table, as compressed JSON, mode 0600,
readable only by the service user. Kept 14 days; the 3 newest are always kept. The format doesn't depend
on the database type: a MySQL backup restores into a SQLite scratch install.

- Back up now: `sudo deploy/backup.sh now`; list them: `sudo deploy/backup.sh list`.
- Restore (same app version as the backup, so the same schema revision):
  `sudo deploy/backup.sh restore /path/backup-....json.gz`. It stops both services, loads the file and
  starts them again. It refuses a database that already has data unless `--force` is added, which
  replaces everything. Add `--instance NAME` before the command for another instance.
- **Restore drill** (test a backup on a scratch install): always add `--drill`. It switches off email,
  AgentLine, deliveries to ChatGPT and queued texts in the copy. Without it, a copy holding production's
  settings tries to act as the gateway: on 2026-12-12 one tried to email with a password it couldn't
  decrypt, and the mail server (JLS2) banned this server for 10 minutes.
- The backups hold messages, contacts and the encrypted secrets; restoring needs the same
  `BRIDGE_DATA_KEY` (in bridge.env) to read the secrets. Keep a copy of bridge.env with the backups you
  keep elsewhere.
- They live on this server only: a disk failure takes both. Copying them off the server is an open item.

## Alerts (v0.12.0+)

Emailed to the alert address (default: the account email), shown on the dashboard,
repeated every 24 hours while they last, and followed by a "Resolved" email:
worker stopped (from the web process's watchdog, sent directly), web service not answering (3 minutes),
Dante with no sms.received subscription (30 minutes), events for Dante still retrying after 15 minutes or
given up, texts failing (opt-outs excluded), 5+ bad webhook signatures in an hour, AgentLine balance below
the warning level, backup failed or none in 30 hours. `python -m agentline_bridge alerts` lists open ones.

## AgentLine balance on the dashboard (v0.11.1+)

The dashboard shows the AgentLine wallet balance (red below the "Warn on the dashboard when the balance is
below" setting, $5 by default), what it covers at current rates, any plan or trial allowance, and each
number's renewal date and who pays it. Read from AgentLine's free `GET /v1/billing/balance`, cached for 5
minutes (Advanced setting); the Refresh link checks at once.

## Outgoing checks: private details, safety core, trust (v0.11.0+)

Every text Dante sends (except to the OWNER contact) is checked before it goes out:
- **Private details** (Settings > People and privacy > Private details): two lists, one entry per line, "the detail | a label",
  e.g. `123 Main St | home address`. "Hold for my approval": the text waits for John. "Never send": the
  text is refused and Dante is told the label so he can leave it out. Case, spacing and punctuation are
  ignored; numbers match with any separators. Contacts with "Dante may share your private details with
  them" skip both lists. The values never reach logs, the audit log (only a count), Dante or the text
  notices: only the labels do.
- **Looking up details for allowed contacts** (v0.12.2): Dante's `list_private_details` shows the labels
  of the "Hold for my approval" entries that have one (never values; "Never send" entries are never
  offered), and `get_private_detail(label, contact_id)` gives one value, only for an Active contact marked
  "may share private details" or the OWNER. Every request, given or refused, is in the audit log
  (label and contact, never the value) and on the contact's page. "Never send" now applies to allowed
  contacts too. Setting: "Dante may look up your private details" (Private details), with "...and may say them on phone calls" right below it.
- **Safety core** (always on, every contact but the OWNER): card numbers (checksum-valid), Social Security
  numbers, verification codes or PINs, and passwords are held for approval.
- **Trust level** per contact: *unknown* and *low*: Dante's texts to them wait for approval, and their
  flagged incoming texts are always held for review; *normal*: usual rules; *high*: Dante can't change
  their numbers or emails, and they're exempt from the per-sender text limit. Contacts Dante creates start
  at unknown; approving one raises it to normal. Each effect is a setting under Contacts.

A held text shows on the Approvals page (Send or Cancel) and John is notified by text and/or email (the
approval setting). By text: reply `APPROVED 1234` to send it or `REJECT 1234` to cancel. Approving a new
contact doesn't skip these checks: a held text to them that contains a private detail or code waits for
its own approval.

## Incoming rules (v0.10.0+)

Every incoming text, and the caller's side of every completed call, is checked before Dante sees it. The
checks are fixed patterns (no AI) and can't be turned off: attempts to change Dante's instructions, requests
for passwords, codes, PINs or account details, requests for money, gift cards or crypto, and someone claiming
to be John (the OWNER contact's first name or nickname) or "John on a new number" from another number. Your
watch words (Settings > Texts > Incoming texts) count too. Lower-level flags: urgency, links, short-code senders.

The event Dante gets carries `flags` and `riskLevel` (none, low, high). What happens to a high-risk message
is the setting "When a text or call looks like manipulation":
- pass it to Dante with a warning and email you (default);
- pass it to Dante with a warning only;
- hold it for your review and email you: it shows on the Approvals page and the contact page, where Release
  sends it to Dante (marked `heldForReview`) and Discard drops it.

Rate limit (Advanced): beyond 20 texts an hour from one sender, further texts that hour are logged but not
passed to Dante, and you get one email. The OWNER number is never limited; STOP is always honoured.

The patterns catch obvious attempts, not every clever one: they are a safety net beside Dante's own
instructions.

## Appointments (v0.22.0+)

System settings > Appointments (Private details before v0.30.0): "Allow Dante to schedule appointments for me" and "Instructions for scheduling"
(e.g. "Any weekday after 5pm; weekends in any open timeslot"). Off by default. Dante books in your calendar
with his own calendar connector in ChatGPT; the gateway holds the permission and the instructions.
- Who: Active contacts with "may share private details", and you. Anyone else is refused.
- Dante's tools (shown only while it's on): get_scheduling_rules (your instructions for one contact; each
  request is in the audit log, never the instructions themselves) and appointment_booked (he reports each
  booking; you get a text and/or email by "How to tell you about approvals"; repeated reports of the same
  booking tell you once).
- The instructions are private: Dante offers specific open times and never repeats the instructions. They
  stay out of the audit log, events and emails. The gateway can't check his texts for them; that rule is in
  his tool descriptions.
- On calls, the phone voice asks Dante (call.question); he answers with times and books once they agree.
Go-live: switch it on and write the instructions, refresh "Dante Bridge" in ChatGPT, and make sure Dante's
calendar connector is on.
Live (2026-12-15): switched on. Dry-run test on two calls, one Dante placed to the owner (outgoing call 4) and one the owner made in:
Dante fetched the instructions (scheduling.rules granted), offered three specific times without quoting
the rules, and noted the time chosen. As asked for a test, he booked nothing, so appointment_booked and
the owner's notice haven't run live yet. To check them: after a real booking, look for scheduling.booked
in the audit log and an "appt:" row in the SMS/email outbox.
Live booking (2026-12-15, outgoing call 5): booked in the owner's calendar; scheduling.booked logged, text and
email notice sent. But after the owner said yes, the voice said "let me save that" and went quiet for about a
minute and a half without asking Dante; it asked only when the owner said "did you save it?". v0.22.1 adds a rule
to the outgoing-call instructions (published as version 2): ask the assistant in the same turn as soon as they agree.
The incoming Call script needs the same line; the owner adds it there (it is pushed to AgentLine).
v0.22.2: the Call script page now fills {owner}, {assistant} and {voice} from Settings before publishing to
AgentLine (versions 8 and 9 had reached AgentLine with the braces left in, 17:06 to 17:12). Version 10 carries the
same "ask in that same turn" line for incoming calls. After renaming anyone in Settings, publish the Call script
again; until then the page reports that AgentLine's copy differs.
Second live booking (outgoing call 6): the voice asked Dante at once this time, but the booking took 41 s and
missed the 40 s wait (AgentLine itself stops waiting at about 45 s), so the voice got the standard reply ("nothing
can be looked up") and stalled until the owner asked again. v0.22.3: a question the assistant was asked but didn't
answer in time gets "Reply when {assistant} is still working" (Settings > Calls > Questions during calls): the
voice asks the caller to hold and asks again when they answer; the assistant answers that newer question. Only
once in a row: if the next question also times out, the caller gets the standard reply. Most questions per call
still applies.
Third live booking (outgoing call 7): the voice said "hang on just a sec" and waited, but so did the owner: the
voice only takes a turn when the caller speaks, so "ask again when they answer" can't work. Dante's answer came
9 s after the timeout and was refused. v0.22.4 (AgentLine's documented dispositions): at the deadline the gateway
pushes the "still working" reply as 'partial' (spoken now, the turn stays open; AgentLine keeps a turn open up
to three minutes) and waits call_question_wait_s once more; an answer then settles the same turn ('done'). After
that the standard reply. An answer that arrives after the standard reply is checked and pushed as 'facts' (no
turn_id; the voice keeps it for the rest of the call) and Dante gets status delivered_late. One hold per question,
none if the call's previous question ran out (changed in v0.29.0, below). Unverified until a live call: whether the voice keeps waiting
after a partial (if AgentLine drops the turn, the push gets 409 and the late answer still arrives as a fact).
v0.29.0 (John, 2026-12-22, call call_sSvw1Al7wqtklW9k): Dante's answers took 32, 64 and 104 s that morning
(11-22 s on Dec 15), all of it on ChatGPT's side; the 104 s answer missed the 80 s window and the next question
got no hold at all. Holds are now a setting, call_question_holds (default 2, 0-5): each hold says the "still
working" reply and waits call_question_wait_s again, never past AgentLine's three minutes (expires_at - 5 s).
Every question gets its holds, even after an earlier question on the call ran out. If AgentLine refuses a hold,
the standard reply is given at once and no more holds are tried. Unverified until a live call: a second
'partial' on the same turn (if AgentLine refuses it, the caller gets the standard reply then).
v0.29.1 (test call call_17_oZ84CJjcutW80, 2026-12-22): every push made the voice write a fresh reply to the
caller's last words, so after the hold and again after the answer it greeted the caller by name again ("Hi
Minerva, nice to hear from you" / "Hi Minerva, thanks for calling"). The "Still looking / Still on it / This is
taking a bit" lines are AgentLine's own waiting phrases. A question raised before the caller finished speaking
also led to the answer being said twice (once, then again covering the caller's last words). Every 'partial',
'done' and late 'facts' push now ends with call_questions.MID_CALL (carry on, don't greet again, don't repeat,
say it once); the Calls page keeps the plain answer. Call script version 14 (built-in default too): step 6 no
longer asks for "still looking" every 10 s, and two rules are added (say each answer once; read dates and times
back exactly). Published to John's and Charles's agents the same day.
Fourth live booking (outgoing call 8): all answers came within the wait, so the hold wasn't used. The owner's
"Three PM would work" reached Dante split into two lines; Dante judged it unclear, and also turned the
"out of town: no appointments" rule into a question about being in town. v0.22.5: back-to-back lines from the
same side are joined and long transcripts keep the newest lines; get_scheduling_rules' note says naming an
offered time is agreement and rule conditions are checked in the calendar, never asked; outgoing instructions
version 4 and Call script version 11 add "one question at a time, short confirmations".
Fifth live booking (outgoing call 9, 2026-12-15 18:05): the hold worked. Dante took 50 s to book; at 40 s the
gateway pushed the partial (HTTP 200), the voice said "give me just one more second, still working on it" and kept
waiting, and the answer settled the same turn at 50 s; the voice confirmed without the owner speaking. Confirmed:
AgentLine's voice keeps waiting after a partial. Dante booked on the owner's first "Yes".

### Open booking: anyone can book (v0.30.0)

For a business. System settings > Appointments > "Anyone can make an appointment with me" (off by default;
works with or without "Allow Dante to schedule appointments for me"). John, 2026-12-24: anyone may book by
text or call whatever their status or whether they're in the contacts, unless blocked; Drop is the block.
- Texts from unknown numbers, Pending and Reject contacts go to Dante (not held, no "restricted" reply) with
  `booking: {bookingOnly: true, note}` in the event. A new number still becomes Pending with an approval
  request, as before. Drop: texts only logged. OPT OUT: texts ignored (the carrier blocks texts to them), but
  they can book by phone.
- Calls: questions from any caller but Drop reach Dante (whatever "Whose questions go to Dante" says), marked
  the same way, and answers to unknown or low-trust callers aren't refused for trust. Private-detail and
  safety checks still apply.
- Dante's texts to someone who isn't an approved contact go out without approval only within "Booking replies
  allowed for" (Advanced, default 24 hours) after that person last texted or called; private details still
  hold, trust doesn't. Otherwise the usual approval.
- get_scheduling_rules and appointment_booked take contact_id, or phone (and name) for someone not in the
  contacts. Booking by phone creates a Pending contact with an approval request ("booked an appointment with
  Dante") without a separate approval text: the booking notice says "new contact" and links the contact page.
- Dante is told (tool results, the event field, the connector instructions) to help these people only with
  booking. The gateway can't check what his texts are about, so this relies on his instructions. Add the line
  "When a text or call says booking.bookingOnly, help that person only with booking an appointment" to his
  instructions in ChatGPT, and refresh the connector so he sees the new tool fields.
- Not copied to another gateway by the guided setup.
- v0.30.1 (Charles's test calls, 2026-12-24): the note carries `phone` (not in the contacts) or `contactId`
  and tells the assistant to book with it. With a stale tool list the assistant had decided it couldn't book
  someone without a contact ID: refresh the connector after an upgrade. Renaming the voice or assistant in
  Settings now republishes the call script to AgentLine with the new names (audit `call_script.names`); before,
  the voice kept the old names and was told to wait for an assistant its script didn't name, and it gave up
  on the caller within seconds. Late answers are kept as "[too late] ..." in call_questions.answer.
- v0.30.2 (Charles's booked test call, 2026-12-24): the voice said "let me check that" and then nothing for
  20-40 s (AgentLine's voice doesn't fill the wait itself, whatever the v0.29.1 note said). The worker now
  pushes a 'partial' "still checking" line every call_question_update_s seconds (12) while a question waits,
  not within 4 s of a hold or the standard reply; the deadline is unchanged. After booking, the voice said
  "that's booked" and then "I don't have confirmation that it's completed": earlier lines ("Don't say it's done
  until you're told it is" in the hold reply, and the assistant's own "do not confirm a booking until...")
  stayed with the voice. Those are gone or discouraged, and MID_CALL now says each push replaces earlier ones.
- v0.30.3 (2026-12-25): John's call.outgoing subscription expired at 10:32 (3-day lease from its last
  refresh on 12-22, not renewed); Dante re-subscribed at 15:14. Nothing warned about it: the subscription alert
  covered sms.received only. AlertChecker.subscription now also raises `no_outgoing_subscription` when
  call.outgoing has had no active subscription for alert_no_subscription_min, only if a call.outgoing
  subscription or an outgoing call has ever existed. Default lease (subscription_default_ttl_s, config and
  bridge.env.example) is now 30 days; both gateways' saved setting set to 2592000. If ChatGPT passes its own
  ttlMs, that still wins (up to subscription_max_ttl_s).
- v0.39.2 (2026-12-29): ChatGPT doesn't renew its subscriptions before refreshBefore, so a lease now starts again, for the length it
  was granted, on every request the assistant makes and every delivery it accepts (written at most once an hour). Only the newest
  subscription per event and filter: ChatGPT often subscribes again at a new address without ending the old one, which must still
  lapse or it is woken twice. An ended lease isn't revived; the no-subscription alerts still cover that.
- v0.39.3 (2026-12-30): after the owner was moved to AgenticFlowz, `deploy/moved.sh --to https://NEW-SITE` (the one-time link on standard
  input) puts BRIDGE_MOVED_TO and BRIDGE_MOVED_LINK in bridge.env, stops the worker and restarts the web service. The CRM then shows
  one page with one button; the link is only shown to somebody signed in here. Webhooks, /mcp and everything else answer 503, as if
  stopped. The database isn't touched. `--undo` takes both lines out and starts the worker again.

## Outgoing calls (v0.17.0+)

Dante asks the phone voice to call someone with `place_call`; the call happens on AgentLine and Dante is not on
the line. Off until switched on (Settings > Calls > Outgoing calls). Who is called without asking you: Active
contacts with "May call" on, inside calling hours, under the daily limit and spending cap. Everything else is
held for you (text APPROVED/REJECT with the code, or Approvals). OPT OUT, Reject and Drop are never called.
`ALWAYS 1234` (or "Always allow and call" on the Approvals page, v0.31.0+) places the held call and also lets
Dante call and text that person without asking from then on: the contact becomes Active (a Pending person's held texts
go through, as when you approve them), "May call" and "May text" go on, and unknown or low trust becomes normal. Calling
hours, limits and the private-detail checks still apply. It works only for calls; a quick question to a number
that isn't a contact is just placed.
Dashboard: use against the limits; Calls page: every call, with Hang up / Cancel.

Go-live:
1. Settings > Calls > Outgoing calls: switch on. Check the names (General > Your assistant), the opening words,
   calling hours, tries, and where results go.
2. No connector refresh is needed: place_call and cancel_call are always listed, and refuse until this is on (v0.35.1).
3. Ask Dante to subscribe to `call.outgoing` (the dashboard warns while he isn't).
4. Add to Dante's instructions: "To have someone phoned, use place_call with a contact_id, a one-line purpose
   and a brief of what the phone voice may say. For a quick question to a business, use place_call with
   question instead (see Quick-question calls below). Follow results through
   call.outgoing; answer the phone voice's call.question at once, using outgoingCall for context. If a caller
   is returning one of your calls (recentOutgoingCalls), give that call's context so the voice carries on."
5. Optional: in the incoming Call script, tell the voice to ask for help when a caller says they're returning
   a call it has no note about.
6. Test: have Dante call you; hang up from the Calls page during the call to check AgentLine's hang-up.

## Quick-question calls (v0.27.0)

For questions to a business that don't need John's name: opening hours, a price, whether something is in
stock. Dante calls `place_call` with `question` (worded to follow "I was wondering", e.g. "what time you close
today") and `to` (or a `contact_id`); `brief` is optional details such as a model number.

- The voice gives no names at all: not John's, Dante's or its own. Opening words: Settings > Calls >
  Quick-question calls ("Hi there. I was wondering {question}?"). Instructions: Settings > Outgoing call script >
  Quick questions (versions and rollback, as for calls to people). Only `{question}`, `{brief}` and
  `{max_minutes}` can be used there.
- A number that isn't a contact is called at once (switch "Quick questions to new numbers wait for my approval"
  to hold them) and is never added to contacts. Opted-out, Rejected and Dropped contacts are still refused.
- Calling hours, the daily limit, the spending cap and the balance check still apply. The longest call is
  shorter (default 3 minutes).
- No answer (v0.27.2): busy, unanswered, or a recording picks up (the voice leaves no message). The voice
  tries again 15 minutes after the first try, 30 minutes after the second and 60 minutes after the third;
  after the fourth the call has failed. Settings > Calls > Quick-question calls: "No answer: second / third /
  fourth try after"; 0 stops the tries at that point. Dante gets a `call.outgoing` `retry_scheduled` event
  each time ("Try 2 of 4 is scheduled for ...") and the final result; John's result email comes once, at the
  end. While a retry waits, a second call to that number is refused (`already_requested`) and `cancel_call`
  (or check_call to see it) stops the remaining tries. This also applies to calls to people.
- Refused outright: John's full name in the question or brief (`names_not_allowed`), and any of his private
  details, card numbers or codes (`private_detail`). Nothing on these calls waits for approval for its content.
- The voice's mid-call questions reach Dante even though the business isn't a contact; the event's
  `outgoingCall.kind` is `question` with a note to answer without names.
- If the business calls back, Damon answers with the normal incoming greeting (John's name), which John
  accepted (2026-12-19). The Calls page and Approvals mark these calls "Quick question".
- Results (v0.27.1): `call.outgoing` events now reach Dante (before this fix they never did, for any outgoing
  call, because they lacked the agent ID the delivery filter matches on). Dante can also ask `check_call`
  (an `outgoingCallId`, or nothing for the last 5) and read an answered quick call with `get_call`, even
  though the business isn't a contact. A call with no answer has no transcript.

## Removing the AgentLine plugin from ChatGPT (v0.9.0+)

1. ChatGPT > Settings > Connectors: refresh "Dante Bridge" so Dante sees the new tools (send_sms,
   list_conversations, get_conversation, list_calls, get_call), then remove the AgentLine connector.
2. In Dante's instructions or memory, replace any mention of the AgentLine plugin: texts go through
   send_sms, history through the four history tools, contacts through the contact tools.
3. Test: ask Dante what a contact last texted, and to text you back.
If the gateway is down, Dante can't text at all; re-adding the AgentLine plugin is the temporary fallback.

## Approvals and contact status (v0.8.0+)

Opt-outs: AgentLine blocks every text to a number that texted STOP (until it texts START), so the person
gets no confirmation. With "Email me on Opt Out" on (the default, Settings > Texts > Approvals and opt-outs), John gets an email
each time someone opts out.

- **First, add yourself as a contact and make it the OWNER.** Until then your own texts to Dante are held
  as an unknown sender, and approval notices can only go by email.
- Panel > Approvals lists everyone waiting (new senders, JOIN requests, numbers Dante wants to text), with
  Approve / Reject / Drop. A contact page shows the same buttons and the held messages.
- By text (Settings > Texts > Approvals and opt-outs: text or both): the notice comes from Dante's number to the OWNER phone:
  reply `APPROVED 1234`, `REJECT 1234` or `DROP 1234` with the code in that notice. You get a confirmation.
- Panel > Texts lists every text the gateway sent or tried (Dante's and the system's), with AgentLine's result.
- Keywords are under Settings > Texts > Approvals and opt-outs > More options; every system text is under Settings > Texts > Automatic texts.

## Automatic contacts (v0.32.0+)

Settings > People and privacy > Contacts > "Contacts Dante adds are ready to use" (off by default). On: when you tell
Dante to add, call or text someone, they become an approved contact at once: Active, "May call" on, trust normal.
You get a notice by text and/or email (your approval setting).
- `NO 1234` (the notice's code, for 7 days) turns calls and texts to that person off and puts the status and trust
  back. It can't take back a call that has already gone out. Dante can't allow them again; you can, in the panel.
- `AUTO OFF` switches the setting off. Switch it back on in the panel.
- The usual approval still applies to people who contacted you first and are waiting, opted out, Reject or Drop
  (archived contacts count), low trust, calls you turned off yourself, more than the daily limit, or when no
  notice can be sent. "May share private details" is never turned on.

## Contacts (v0.7.0+)

- Panel > Contacts: search, New contact, open one to edit. Phones and emails one per line as
  `value | label`. Archive hides a contact from Dante (Show archived to restore).
- Open your own contact and choose **Make this the OWNER**: texts and calls from its numbers are marked
  as from you when they reach Dante. Only one contact can be the owner, and it can't be archived.
- Each contact page lists its history (who changed what, Dante or you, with before and after values).
- Settings > People and privacy > Contacts: Dante's access (read and write, read only, off), whether events name the sender,
  and (Advanced) whether Dante may change permissions, the default country code, the search result limit.
- Changing a setting never needs a connector refresh (v0.35.1): a tool that is switched off refuses and says why.
- After an upgrade that adds tools, ChatGPT may need the connector refreshed (Settings > Connectors >
  Dante Bridge > refresh) before Dante sees them.

## Connecting ChatGPT (OAuth, v0.6.0+)

1. In ChatGPT, add a connector with the URL `https://dante.jlssrv.com/mcp` and authentication **OAuth**
   (no client ID or secret needed: ChatGPT registers itself).
2. ChatGPT opens the gateway's sign-in: password, authenticator code, then **Allow**.
3. Ask Dante (in his dot) to subscribe to `sms.received` and `call.completed` through the new connector.
4. If an old connector exists: Subscriptions > **End** its subscriptions and remove it in ChatGPT.

Connected apps (panel) lists each app with a Disconnect button. Token lifetimes, the redirect allowlist and
registration on/off are under Settings > Connections > ChatGPT connection > More options.

## Admin users

```bash
deploy/admin.sh list
deploy/admin.sh create|set-password|reset-totp|disable|enable <username>
deploy/admin.sh rename <old-name> <new-name>   # also on the panel's Account page
deploy/admin.sh set-email <name> <address>     # account email, no confirmation link (the panel sends one)
```

Renaming signs that user out everywhere. Audit entries keep the name used at the time; the authenticator
app keeps working (its entry shows the old name until `reset-totp`).

Five failed logins from one IP in 15 minutes block that IP in the app; fail2ban (`dante-gateway-admin`)
bans it for an hour. Unban: `fail2ban-client set dante-gateway-admin unbanip <ip>`.

## Database

- MySQL `dante_gateway`, user `dante_gateway` (DSN in the env file). Created by the install from
  `/root/.my.cnf`.
- Schema: Alembic revisions in `agentline_bridge/migrations/versions/`; `gw init-db` applies them (also
  run before every web start). `gw db-sql` prints the full schema SQL for review.

## Health monitoring

- `GET https://dante.jlssrv.com/health`: the web process answers.
- `GET https://dante.jlssrv.com/ready`: database reachable and worker heartbeat under 60 s old; 503 otherwise.
- The admin dashboard shows the worker, subscriptions, deliveries, dead letters and call routing.
- `gw subs`, `gw deliveries [--dead]`, `gw receipts`: the same from the command line.
- Logs: `journalctl -u dante-gateway-web -u dante-gateway-worker`. They never contain secrets, tokens,
  request paths, message bodies or full phone numbers.

## Backup and restore

```bash
# Backup
mysqldump --single-transaction --no-tablespaces dante_gateway > /root/dante-gateway-$(date +%F).sql
cp -p /etc/dante-gateway/bridge.env /root/dante-gateway-$(date +%F).env   # contains secrets
chmod 600 /root/dante-gateway-*

# Restore
systemctl stop dante-gateway-worker dante-gateway-web
mysql dante_gateway < /root/dante-gateway-DATE.sql
systemctl start dante-gateway-web dante-gateway-worker
```

Keep the env file with the dump: without its `BRIDGE_DATA_KEY` the encrypted values in the dump can't be read.

## Upgrade and rollback

Releases are tagged (`v0.5.0`, ...). Before an upgrade, take a backup (above).

```bash
sudo -u www-data git pull && deploy/install.sh --apache --no-smtp   # re-run: updates venv, migrates, restarts
curl -fsS http://127.0.0.1:8791/ready
```

Rollback: check out the previous tag, restore the pre-upgrade dump if a migration ran, re-run the install.

## Troubleshooting

| Symptom | Check |
|---|---|
| ChatGPT cannot connect | `curl https://dante.jlssrv.com/health`; `systemctl status dante-gateway-web`; the token in the URL matches the env file (a wrong token returns 404 and logs `bad path token`). |
| Events not delivered | Dashboard / `gw subs` (active? expired?), Deliveries page (status, last error, Retry). |
| Call emails not arriving | Email page (status and last error), Settings > Connections > Email (SMTP), "Send a test email". |
| `/ready` returns 503 | `systemctl status dante-gateway-worker`; journal. |
| Locked out of the panel | `deploy/admin.sh set-password` or `reset-totp`; `fail2ban-client set dante-gateway-admin unbanip <ip>`. |

## AgentLine webhook

```bash
gw agentline-webhook show|test
gw agentline-webhook set --confirm      # replaces the agent's webhook (only with John's authorization)
gw agentline-webhook delete --confirm   # rollback
```

## Phone calls

- AgentLine's own voice answers calls and takes messages (greeting and instructions are AgentLine agent
  settings). Where the message goes is the panel setting **Calls > Where incoming calls go**: Dante,
  email, or both.
- The hang-up policy exists but is off: AgentLine's hang-up endpoint did not disconnect callers.

## Uninstall

`deploy/uninstall.sh` (final backup to /root first, asks before dropping data). See README.

## History

Until 2026-12-12 the bridge ran as v0.4.0, the `agentline-bridge` service on SQLite. Its data was imported
into MySQL at the cutover; see `docs/PLAN.md` for the earlier phases.

## Assistant's name (v0.12.3)

Settings > General > Your assistant > "Assistant's name" (default Dante). It is used on every panel page, in emails, text
notices, alerts, the authenticator-app label for new sign-ins, and in the tool descriptions and
instructions the assistant reads through the connector (ChatGPT shows the new name after a connector refresh; everything
works without one).
The "From name" for email defaults to "{assistant} Gateway", which follows the name. The site address,
server paths, service names and database names keep "dante" and are not affected.

## Where backups live (v0.12.4)

Daily backups are in `/var/www/dante.jlssrv.com/backups/dante-gateway` (folder 0700, files 0600, owned by
the service user). That is inside /var/www, so this server's nightly whole-server backup to S3 copies them
off the server, and outside the web root (`html/`), so they are never served. The folder is
`BRIDGE_BACKUP_DIR` in bridge.env (install.sh sets it and lets the sandboxed services write there;
`--backup-dir DIR` picks another). If the folder's owner is ever reset (for example a recursive chown of
the site folder), backups fail and the backup alert emails John; fix with
`chown -R dante-gateway:dante-gateway /var/www/dante.jlssrv.com/backups/dante-gateway`.

## Outgoing rules (v0.13.0)

Settings > Texts (Sending texts, Quiet hours, Loop protection, Links in texts). They apply to the assistant's texts (send_sms), not to the gateway's own notices.
- **Daily limit per person** (default 20 in 24 hours, 0 = none): beyond it send_sms returns `daily_limit`.
- **Quiet hours** (default on, 21:00 to 08:00 in the gateway's time zone): texts are scheduled for the end of
  quiet hours (send_sms returns `scheduled` with `sendAt`) unless the person texted within the last 60
  minutes. Texts John approves go out at once; texts to John aren't delayed (Advanced). Scheduled texts are
  on Texts > scheduled, with Cancel. A scheduled text is dropped if the contact is no longer Active or
  allowed by the time it's due.
- **Loop protection:** if the assistant and one number each send 5 texts within 10 minutes (Advanced), the
  number is paused for 60 minutes both ways (`loop_paused`; incoming texts logged, not delivered), and John
  gets one email. Lift it on the contact page.
- **Links:** shorteners are refused (`link_shortener`). Suspicious links (raw IP, `xn--` names, a user name
  before the host) are held for approval; with "Hold every link not on my list", so is any site not on
  John's list (subdomains included).
- The OWNER contact is exempt from all but the shortener rule.

## Photos and files (v0.39.0)

In `<backup folder>/files` (normally `/var/www/<site>/backups/<instance>/files`), under random names, readable only by the service
user. The table `crm_files` says what each one is. The gateway's daily backup has that table but **not the files**: the
server's nightly backup of `/var/www` has them. To move or restore a gateway, copy the `files` folder too, owned by the service
user. The uninstaller puts them in its final backup and asks before deleting them.

One file can be 25 MB, a person can have 1,000, and uploads stop when less than 2 GB of disk is free. The phone makes photos
smaller (2400 pixels, about 1 MB) and leaves out the place they were taken. A removed file can be brought back for 30 days, then the
worker deletes it.

## Retention

Two times since v0.36.0:
- **Conversations** (texts in and out, call transcripts, the assistant's outgoing calls and their notes): CRM > More >
  Settings, "Keep the words of texts and calls for" (`conversation_keep_days`, 3 years). Expect about 5 KB per text or
  call in the database. Making it shorter deletes the older ones for good at the next clean-up (every 10 minutes).
- **Technical records** (deliveries to the assistant, emails, system texts, held messages, call questions, webhook records):
  Settings > Data and security > Data, "Keep technical records for" (`event_retention_days`, 30 days).

Contacts, notes, money, the activity list and the audit log are kept; backups keep copies for `backup_keep_days`; AgentLine
keeps its own history.

## Call script (G6, v0.14.0)

Panel > Call script: the phone voice's greeting, instructions and voicemail message. The first visit saves
AgentLine's current script as version 1. "Publish to AgentLine" sends only the changed fields
(`PATCH /v1/agents/{id}`) and records a new version; nothing is recorded if AgentLine refuses. Each version
page shows the changes from the one before and can restore it (published as a new version). If the script
was changed in AgentLine's own dashboard, the page says so and offers to save it as a version. Publishes
and imports are in the audit log.

Contact page > "Notes for the phone voice" (up to 400 characters, John only): pushed to AgentLine as the
contact fact `notes` on each of the contact's numbers (`PUT /v1/agents/{id}/contact-facts`), seen by the
voice only on calls with those numbers. Removed when the contact isn't Active, is archived, or loses the
number. Caller ID can be faked: write only what anyone calling from that number may hear. A failed update is
shown on the contact page; saving again retries.

## Questions from the phone voice (v0.15.0)

When a caller asks something the call script doesn't cover ("is John free next week?"), AgentLine's phone voice
sends a `call.utterance` event and keeps the caller waiting ("still looking...") until facts come back. Before
v0.15.0 nothing answered, so after 45 seconds AgentLine gave up (`call.runtime_failed`, `no_response`).

Settings > Calls > Questions during calls:
- **When the phone voice needs an answer during a call**: the standard reply at once (default), or ask the
  assistant first.
- **Standard reply**: an instruction for the voice (it rephrases it), up to 1000 characters.
- **Whose questions go to the assistant**: Active contacts (default) or every caller.
- **Wait for the assistant's answer for**: default 30 seconds, then the standard reply.
- Advanced: private details on calls (off), most questions per call (5).

How it works: the gateway stores the question before acknowledging the webhook, then answers with AgentLine's
documented `POST /v1/calls/{call_id}/context` using the API key (the event's one-time push token is removed
before the webhook record is stored and is never used). In assistant mode it sends the MCP event
`call.question` and pushes a "progress" note (not spoken); the assistant answers with the `answer_call_question`
tool. The worker's own thread falls back to the standard reply at the deadline, retries failed pushes, and
stops once the call ends. The standard reply is used instead of asking the assistant when the caller isn't
allowed, the question is flagged high risk, the per-call limit is reached, or ChatGPT isn't subscribed to
`call.question`. The assistant's answer is checked like a text, but nothing can wait for approval on a live
call: "never send" details, card numbers, codes and passwords, private details (unless allowed on calls for that
contact) and answers to unknown or low-trust callers are refused and the caller gets the standard reply.

Every question, what the voice was given and how long it took are on the Calls page. Question and answer text
follow the retention setting.

To use assistant mode, ChatGPT must subscribe to `call.question` (refresh the connector, then add the trigger
for phone questions as for texts).

v0.15.1: when the caller keeps talking, AgentLine withdraws the open question and asks a new one (new turn_id,
not the documented higher revision). An answer to the withdrawn question (HTTP 409) now goes to the newest open
question on the same call, checked again; never to another call. The Calls page shows the first as "superseded".

## Settings page layout (v0.15.2)

Settings are grouped (General, Texts, Calls, People and privacy, Connections, Data and security) with a
navigation bar that stays on screen. Each section keeps its less-used settings under "More options". The order
is defined once in settings.LAYOUT; a setting missing from it stops the gateway from starting (and fails the
tests), so a new setting can't silently disappear from the page.

## Settings removed in v0.15.3

John, 2026-12-12: remove settings that no longer apply.
- "Allow the old secret-URL connection": ChatGPT uses OAuth; the `/mcp/<token>` address and
  `BRIDGE_MCP_PATH_TOKEN` are gone (the install removes the old line from the env file).
- "Write message text to the system log": nothing read it.
- "Hang up incoming calls", "Hang-up attempts", "Hang-up request timeout": AgentLine's hang-up endpoint did
  not disconnect callers (tested 2026-12-12) and the phone voice now answers every call. Calls from Drop
  contacts are still sent one hang-up request (3 attempts, 5 s timeout), listed on the Calls page.
Saved values of these settings are deleted by migration 0013.

## Introductions (v0.16.0)

John, 2026-12-13: Dante should know whether to introduce himself fully ("Hi, this is Dante, an AI assistant
for John St. Pierre..."), briefly ("Hey Ann, Dante here") or not at all. Dante words it himself; the gateway
only gives him the level, as `introduction_needed` in `get_contact`, and `introductionNeeded` in
`search_contacts` entries and in `senderContact` on incoming events.
- Levels: Full, Short, None, and Never (John only: no introduction, never recalculated; the owner contact was
  set to Never by migration 0014).
- Any conversation sets the level to None and restarts the count: a text from the person (recorded before the
  event reaches Dante, so a reply never needs an introduction), a call from them, or one of Dante's own texts
  once it is actually sent. The gateway's own texts (approval notices, opt-out confirmations, restricted
  replies) don't count. The time is kept on the contact (`last_conversation_at`), so it survives the
  retention clean-up.
- The worker recalculates every minute: no conversation for "Days between full introductions" (default 30)
  means Full; for "Days between short introductions" (default 7) means Short; otherwise None. Settings >
  People and privacy > Introductions. Short must be fewer days than full.
- New contacts start at "Introduction for new contacts" (default Full) and keep it until their first
  conversation. That includes a contact the gateway creates for an unknown number that texts or calls in
  (v0.16.1, John: unknown people get the default); only contacts that existed before the message are reset. A level John sets on a contact holds until the next conversation; then the calculation takes
  over again.
- Migration 0014 filled in `last_conversation_at` from the history still kept (30 days).
- Dante can read the level but not change it. ChatGPT needs a connector refresh to see the new field
  descriptions.

## The CRM (v0.33.0+)

The people app for the owner's phone, at `https://<site>/crm`. It shows the gateway's own contacts, so anything changed
there applies to calls and texts at once.

- **Set up a phone:** dashboard > Account > "Phones that open the CRM" > "Add a phone (QR code)", then scan it with the
  phone's camera; or "Text the link to my phone" (goes to the OWNER contact's first number). The link works once, for
  1 hour. On the phone, open it in Chrome, tap the button and use the fingerprint, then "Add to home screen".
- **Phone lost or replaced:** dashboard > Account > Remove. It is locked out at once.
- **Every phone out:** change the dashboard password. Each phone then asks for the fingerprint again; remove the
  phones that shouldn't have it.
- **"Set it up" on the sign-in page** uses the dashboard password and code instead of a link.
- **Fingerprint asked too often or not often enough:** CRM > More > Settings (12 hours unused).
  It is always asked for again after 90 days.
- **"Pick from my phone" is missing:** only Chrome on Android offers it. Samsung's browser doesn't.
- **The site address changed:** fingerprints belong to the address they were set up on. Add the phones again.
- Wrong sign-ins count toward the same limits and fail2ban jail as the dashboard's.
- After upgrading, refresh the connector in ChatGPT so the assistant sees `add_contacts` and the new name fields.
- **Activity (v0.34.0+):** the worker copies one line per call, text and appointment into `crm_activity` every 15 seconds
  and keeps it. The words go after the time set in the CRM ("Keep the words of texts and calls for",
  3 years); the list then shows only that it happened. Notes and follow-ups are kept until the owner deletes them.
- **No reminder arrived:** it goes out once a day from the hour set in the CRM under More > Settings (8 AM), only when something is due, by the way
  set for approvals. A follow-up added for today after that hour isn't texted; it is on the Today screen.
- **Merged the wrong two people:** the second one is archived, not deleted. Take its numbers off the first person in the
  CRM, then restore it from the dashboard's archived contacts. Notes and activity stay with the first.
- **Google Voice buttons:** set in the CRM under More > Settings, not on the dashboard. Call opens the Google Voice app on
  Android; Text only copies the number ("Phone number copied"), because the app refuses text links
  and the website's shows an empty page on a phone (tried 2026-12-28). On a computer Call opens voice.google.com. Google doesn't document the links, so they may stop working one
  day. Set it back to "No" for the phone's own apps.
- After upgrading to v0.34.0, refresh the connector in ChatGPT again: there are five new tools.
- **Money (v0.35.0+):** kept in `crm_money`, every change in `crm_money_changes`; both are in the daily backup and are never
  cleaned up. A wrong entry is voided in the CRM and can be counted again from the "voided" list on that person's Money page.
- **The assistant can't see money:** CRM > More > Settings, "May ... see clients' money?". It works at once. If the assistant
  doesn't know the money tools at all, refresh the connector in ChatGPT once (needed after upgrading to v0.35.1).
- **The assistant's texts suddenly wait for approval ("mentions money"):** that comes with letting it see money. It looks for
  words such as owe, balance, overdue, invoice and payment, and for dollar amounts that match something recorded. Other
  prices go through.
