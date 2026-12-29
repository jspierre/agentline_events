"""Settings managed in the admin panel (/admin/settings).

Design rule (John, 2026-12-12): everything that can be an option is an option in
the admin panel. Only bootstrap values stay in the env file: the database DSN,
the session and data keys, the bind address, the MCP path token, the AgentLine
webhook signing secret (set together with AgentLine by the CLI) and the
development-only switches.

Each setting maps to a Config attribute. The env file supplies the default;
a value saved in the panel overrides it (stored in the `settings` table, secrets
encrypted with BRIDGE_DATA_KEY). Both processes pick up changes within a few
seconds (refresh()).
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

from .config import Config
from .db import Database

REFRESH_EVERY_S = 3.0
_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
# Placeholders a spoken call introduction may use (outgoing calls, John 2026-12-15).
GREETING_FIELDS = ("first_name", "name", "voice", "assistant", "owner", "owner_full")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True)
class Setting:
    name: str                # Config attribute and database key
    kind: str                # str | int | float | bool | choice | secret | email | recipient | hosts | timezone | url | urls | words | sms | voice | greeting | notes
    label: str
    help: str = ""
    section: str = ""       # set from LAYOUT below
    advanced: bool = False
    choices: dict = field(default_factory=dict)
    min: float | None = None
    max: float | None = None
    warn: str = ""           # shown next to the field (consequences of changing it)
    unit: str = ""
    optional: bool = False   # words/lines: may be empty
    private: bool = False    # value kept out of the audit log


CONTACTS_ACCESS_CHOICES = {
    "read_write": "Search, read, add and edit (agent notes too)",
    "read": "Search and read only",
    "off": "No access (contact tools refuse)",
}

CALL_ROUTING_CHOICES = {
    "dante": "Send to {assistant} (ChatGPT)",
    "email": "Email to me only ({assistant} isn't told about calls)",
    "both": "Both: email me and send to {assistant}",
}

SETTINGS: list[Setting] = [
    Setting("per_contact_per_day", "int", "Most texts to one person per day", min=0, max=500, help="{assistant}'s texts to one person in any 24 hours; beyond this they're refused. "
                                 "0 = no limit. Doesn't apply to you (OWNER)."),
    Setting("quiet_hours_enabled", "bool", "Quiet hours", help="During quiet hours {assistant}'s texts are scheduled for the morning instead of sent, unless the "
                 "person texted recently. Texts you approve go out at once. Times use the gateway's time zone."),
    Setting("quiet_start", "time", "Quiet hours start", help="24-hour time, e.g. 21:00"),
    Setting("quiet_end", "time", "Quiet hours end", help="24-hour time, e.g. 08:00"),
    Setting("quiet_reply_window_min", "int", "Allow replies during quiet hours if they texted within",
            advanced=True, min=0, max=1440, unit="minutes",
            help="0 = schedule even replies."),
    Setting("quiet_owner_exempt", "bool", "Quiet hours don't apply to texts to you", advanced=True),
    Setting("loop_pause_min", "int", "Pause a possible loop for", min=1, max=1440,
            unit="minutes",
            help="If {assistant} and one number keep texting each other fast (two automated systems answering "
                 "each other), texts both ways are paused this long and you're emailed. Lift it on the contact page."),
    Setting("loop_texts", "int", "Loop: texts each way", advanced=True, min=0, max=100,
            help="A loop is this many texts from {assistant} and this many from them within the window. 0 = off."),
    Setting("loop_window_min", "int", "Loop: within", advanced=True, min=1, max=240,
            unit="minutes"),
    Setting("link_policy", "choice", "Links in {assistant}'s texts", choices={"suspicious": "Hold suspicious links for my approval",
                     "unlisted": "Hold every link not on my list of sites",
                     "off": "Don't check links"},
            help="Suspicious: raw IP addresses, look-alike (xn--) names, a user name before the site. Link "
                 "shorteners (bit.ly etc.) are always refused; AgentLine refuses them too. Doesn't apply to you."),
    Setting("link_allowlist", "hosts", "My list of sites", optional=True,
            help="Sites {assistant} may link to without approval when the setting above is \"every link not on my "
                 "list\". A site includes its subdomains (example.com covers www.example.com)."),
    Setting("owner_name", "name", "Your name", help="The person {assistant} and the phone voice work for. Used in "
                 "{assistant}'s tool descriptions and instructions, the messages {assistant} gets back, the opening "
                 "words and instructions on calls {assistant} places ({{owner}}), and the standard replies. The "
                 "Call script for incoming calls has its own wording: change the name there too."),
    Setting("owner_full_name", "name", "Your full name", optional=True,
            help="For {{owner_full}}, where you want the phone voice or {assistant} to use your full name; "
                 "{{owner}} stays the short name above. Spell it the way it should be said (e.g. \"Saint\" "
                 "for \"St.\"). Blank: the same as your name. Works everywhere {{owner}} does, including the "
                 "Call script and the instructions for {assistant}'s calls."),
    Setting("assistant_name", "name", "Chat assistant's name (ChatGPT)", help="The assistant in ChatGPT that texts, reads "
                 "events and answers the phone voice's questions. Used everywhere the gateway names the assistant: these pages, emails, text notices, alerts and "
                 "the descriptions of its tools. The gateway is called \"<name> Gateway\"."),
    # --- Basic ----------------------------------------------------------
    Setting("call_routing", "choice", "Where incoming calls go", choices=CALL_ROUTING_CHOICES,
            help="After AgentLine's voice takes a message, send the transcript to {assistant}, email it to you, or both. "
                 "Missed calls follow the same choice. If email is chosen but not set up, calls go to {assistant} so "
                 "nothing is lost."),
    Setting("call_email_to", "recipient", "Email calls to", help="Call messages and missed calls."),
    Setting("call_question_mode", "choice", "When the phone voice needs an answer during a call", choices={"reply": "Give it my standard reply (below) at once",
                     "assistant": "Ask {assistant}, then use my standard reply if there's no answer in time"},
            help="AgentLine's phone voice asks for help when a caller wants something its script doesn't cover "
                 "(\"does {owner} have time next week?\"). The caller hears \"still looking...\" until an answer "
                 "comes back. Asking {assistant} needs ChatGPT subscribed to phone questions (call.question); "
                 "without it, the standard reply is used at once. Every question is listed on the Calls page."),
    Setting("call_question_reply", "voice", "Standard reply for the phone voice", help="An instruction for the voice, not words it reads out: it says it in its own words. Used for "
                 "every question when the setting above is the standard reply, and when {assistant} isn't asked, "
                 "declines, or gives an answer that can't be said on a call."),
    Setting("call_question_slow_reply", "voice", "Reply when {assistant} is still working",
            help="An instruction for the voice, not words it reads out. When {assistant} was asked but hasn't "
                 "answered in time (on any call), the voice says this and keeps waiting the same time again; an "
                 "answer in that time is said at once. This repeats up to the number of holds set below, then "
                 "the standard reply. An answer that comes even later is still given to the voice for the rest "
                 "of the call."),
    Setting("call_question_update_s", "int", "While the caller waits, say something every", min=0, max=40,
            unit="seconds",
            help="So the caller doesn't sit in silence while {assistant} works: the voice says the next setting "
                 "(e.g. \"Still checking, thanks for holding\") this often until the answer comes. 0: off (silence "
                 "until the answer or a hold). AgentLine's voice doesn't fill the wait by itself."),
    Setting("call_question_update_reply", "voice", "What the voice says while the caller waits",
            help="An instruction for the voice, not words it reads out. Keep it short: it's said every few "
                 "seconds while {assistant} works."),
    Setting("call_question_who", "choice", "Whose questions go to {assistant}", choices={"active": "Only callers whose number belongs to an Active contact (and you)",
                     "everyone": "Every caller"},
            help="Others get the standard reply. Caller ID can be faked, so {assistant}'s answers are checked "
                 "either way: answers to unknown and low-trust callers follow the same rule as texts."),
    Setting("call_question_wait_s", "int", "Wait for {assistant}'s answer for", min=5, max=170,
            unit="seconds",
            help="Then the caller gets the standard reply. The caller hears \"still looking...\" meanwhile. "
                 "AgentLine itself stops waiting after about 45 seconds, so keep this below that (40 works)."),
    Setting("call_question_holds", "int", "Times the caller is asked to hold while {assistant} works", min=0, max=5,
            help="Each hold waits the time above again. 2 holds with a 40-second wait give {assistant} about two "
                 "minutes in all. AgentLine stops listening about 3 minutes after a question, so holds past that "
                 "are skipped. 0: no hold; the caller gets the standard reply after the first wait."),
    Setting("call_question_private", "bool", "...and may say them on phone calls",
            help="Off: an answer from {assistant} containing one of your 'Hold for my approval' details is never "
                 "said on a call, even to an allowed contact, because caller ID is easy to fake; the caller gets "
                 "the standard reply. On: allowed on calls with contacts marked \"may share private details\" "
                 "(and you). 'Never send' details, card numbers, codes and passwords are never said."),
    Setting("call_question_max_per_call", "int", "Most questions sent to {assistant} per call", advanced=True, min=1, max=50, help="Further questions on that call get the standard reply."),
    Setting("smtp_host", "str", "SMTP server", help="Outgoing mail server, e.g. smtp.example.com. Leave empty to turn email off."),
    Setting("smtp_port", "int", "SMTP port", min=1, max=65535,
            help="Usually 587 (STARTTLS) or 465 (SSL)."),
    Setting("smtp_security", "choice", "Connection security", choices={"starttls": "STARTTLS (port 587)", "ssl": "SSL/TLS (port 465)",
                     "none": "None (only for a relay on this server)"}),
    Setting("smtp_user", "str", "SMTP username", help="Leave empty if the server needs no login."),
    Setting("smtp_password", "secret", "SMTP password", help="Stored encrypted. Leave blank to keep the current password."),
    Setting("smtp_from_name", "str", "From name", help="The sender name shown in your inbox. The placeholder in the default (assistant in curly "
                 "braces) becomes the assistant's name. Leave empty to show only the address."),
    Setting("smtp_from", "email", "From address", help="Must be an address the SMTP server is allowed to send as."),
    Setting("approval_notify", "choice", "How to tell you a contact is waiting for approval", choices={"both": "Text and email", "text": "Text to the OWNER contact's phone",
                     "email": "Email only (with a link to the contact)"},
            help="With text on, reply APPROVED 1234, REJECT 1234 or DROP 1234 (the code is in the notice) from "
                 "the OWNER number. For a call, ALWAYS 1234 approves it and lets {assistant} call and text that person "
                 "without asking from now on. If a text can't be sent (no OWNER contact, or it fails), you get the email."),
    Setting("approval_email_to", "recipient", "Email approvals to", help="Contacts waiting for approval, held texts and calls, bookings and opt-outs."),
    Setting("optout_notify_email", "bool", "Email me on Opt Out", help="When someone texts STOP (or another opt-out word), or AgentLine reports they did. They get no "
                 "confirmation text: AgentLine blocks all texts to them after STOP."),
    Setting("msg_optout_confirm", "sms", "Reply to an opt-out keyword", advanced=True),
    Setting("msg_restricted", "sms", "Reply to a Reject contact who texts or calls", advanced=True),
    Setting("msg_approved", "sms", "Text when you approve someone who messaged in", advanced=True),
    Setting("msg_rejected", "sms", "Text when you reject someone who messaged in", advanced=True),
    Setting("msg_dropped", "sms", "One-time text when you drop someone who messaged in", advanced=True),
    Setting("private_hold", "lines", "Hold for my approval", optional=True, private=True,
            help="One per line: the detail, then optionally | and a label, e.g. \"123 Main St | home address\" or "
                 "\"4417 1234 5678 9113 | Visa card\". A text from {assistant} that contains one waits for your approval "
                 "(by text code or on the Approvals page). Case, spacing and punctuation don't matter; numbers "
                 "match with any separators. Not checked for contacts marked \"{assistant} may share your private "
                 "details with them\", or for your OWNER contact. {assistant} can see the labels, and can ask for a "
                 "labeled entry's value for one of those allowed contacts; each request is in the audit log "
                 "and on the contact's page. Entries without a label can't be asked for."),
    Setting("private_block", "lines", "Never send", optional=True, private=True,
            help="Same format. A text containing one of these is refused outright, to anyone but you (allowed "
                 "contacts included), and {assistant} is told which label matched so it can be left out. {assistant} can "
                 "never ask for these. Card numbers, Social Security numbers, verification codes and "
                 "passwords are always held for approval, whatever is listed here."),
    Setting("dante_private_details", "bool", "{assistant} may look up your private details",
            help="For contacts marked \"may share private details\" (and you): gives {assistant} the list of "
                 "labels and lets {assistant} ask for a value. Every request is logged. Texts follow your rules "
                 "above; whether they may be said on phone calls is the next setting."),
    Setting("scheduling_enabled", "bool", "Allow {assistant} to schedule appointments for me",
            help="{assistant} books appointments in your calendar (with the calendar connector in ChatGPT) for "
                 "contacts you marked \"may share private details\", and for you. {assistant} offers specific open "
                 "times and never tells anyone the instructions below. You get a text or email for each booking "
                 "(by \"How to tell you about approvals\"), and it's in the audit log."),
    Setting("scheduling_open", "bool", "Anyone can make an appointment with me",
            help="For a business: {assistant} may book an appointment for anyone who texts or calls, whatever their "
                 "contact status (Pending, Reject, OPT OUT by phone only) and whether or not they're in your "
                 "contacts. Only contacts set to Drop (blocked) can't. Their texts reach {assistant} marked "
                 "\"booking only\" instead of waiting for your approval (you're still asked to approve new people "
                 "as usual), {assistant}'s replies to them go out without approval, and their questions on calls "
                 "reach {assistant}. {assistant} is told to help them only with booking. Private-detail checks "
                 "still apply. Works with or without the setting above."),
    Setting("scheduling_open_reply_h", "int", "Booking replies allowed for", min=1, max=168, unit="hours",
            advanced=True,
            help="With \"Anyone can make an appointment with me\": {assistant} may text someone who isn't an "
                 "approved contact only this long after they last texted or called. After that, texts to them wait "
                 "for your approval as usual."),
    Setting("scheduling_rules", "notes", "Instructions for scheduling", optional=True, private=True,
            help="When and how {assistant} may book you, e.g. \"Any weekday after 5pm; weekends in any open "
                 "timeslot. 30 minutes unless they ask for longer. Never before 9am.\" Up to 1000 characters."),
    Setting("trust_hold_outgoing", "bool", "Hold {assistant}'s texts to unknown and low trust contacts",
            help="Each text waits for your approval. Contacts {assistant} creates start at unknown trust."),
    Setting("trust_hold_flagged", "bool", "Always hold flagged texts from unknown and low trust contacts",
            help="Whatever 'When a text or call looks like manipulation' says. High trust "
                                     "contacts are also exempt from the per-sender text limit."),
    Setting("trust_raise_on_approve", "bool", "Approving a contact raises unknown trust to normal",
            advanced=True),
    Setting("flag_high_action", "choice", "When a text or call looks like manipulation", choices={"forward_email": "Pass it to {assistant} with a warning, and email me",
                     "forward": "Pass it to {assistant} with a warning",
                     "hold": "Hold it for my review, and email me ({assistant} isn't woken)"},
            help="The checks always run: attempts to change {assistant}'s instructions, requests for passwords, codes "
                 "or account details, requests for money, gift cards or crypto, and someone claiming to be you "
                 "from another number. {assistant} always sees the warning. Held messages can be released or "
                 "discarded on the contact page. Unknown senders are held for approval anyway."),
    Setting("flag_extra_words", "words", "Watch words", optional=True,
            help="Extra words or phrases that flag a text as high risk, e.g. your bank's name. Comma-separated."),
    Setting("inbound_per_sender_per_hour", "int", "Texts per sender per hour passed to {assistant}",
            advanced=True, min=0, max=1000,
            help="Beyond this, texts from that sender are logged but not passed to {assistant} until the hour is up, "
                 "and you get one email. Your OWNER number is never limited. 0 turns the limit off."),
    Setting("optout_keywords", "words", "Opt-out keywords", advanced=True,
            help="A text that is exactly one of these (any case) opts the sender out. Comma-separated.",
            warn="Common words like END or CANCEL opt out an Active contact who sends just that word; this is "
                 "the carrier standard."),
    Setting("optin_keywords", "words", "Opt-in (re-subscribe) keywords", advanced=True,
            help="From someone not Active, puts them in Pending and asks you. From an Active contact it is an "
                 "ordinary message for {assistant}."),
    Setting("restricted_reply_cooldown_h", "int", "Restricted reply at most once per number every",
            advanced=True, min=1, max=720, unit="hours",
            help="Limits the cost of a Reject number texting or calling repeatedly."),
    Setting("admin_notice_texts_per_hour", "int", "Most approval texts to you per hour", advanced=True, min=1, max=100, help="Beyond this, approval notices go by email only."),
    Setting("sms_sends_per_hour", "int", "Most texts {assistant} may send per hour", advanced=True, min=1, max=1000),
    Setting("sms_plain_punctuation", "bool", "Use plain punctuation in texts", advanced=True,
            help="Replaces dashes, curly quotes and \"...\" with plain ones. One such character makes a text "
                 "split into parts after 70 characters instead of 160, and some phones show the parts as "
                 "separate texts."),
    Setting("sms_split_long", "bool", "Split long texts into separate texts, in order", advanced=True, help="AgentLine's own split arrives as separate texts in random order on some phones. "
                                "With this on, the gateway splits at sentence or word breaks and sends each part "
                                "after the one before. Each part is billed as a text."),
    Setting("sms_number_parts", "bool", "Number the parts, e.g. (1/2)", advanced=True,
            help="Off by default: parts are sent in order with a pause. Turn on only if parts arrive out of "
                 "order on someone's phone."),
    Setting("sms_part_gap_s", "int", "Pause between parts", advanced=True, min=0, max=30,
            unit="seconds"),
    Setting("sms_max_attempts", "int", "Attempts for a system text before giving up", advanced=True, min=1, max=20),
    Setting("dante_contacts_access", "choice", "{assistant}'s access to contacts", choices=CONTACTS_ACCESS_CHOICES,
            help="{assistant} never writes your User notes or Instructions, and never changes the owner contact except "
                 "{assistant}'s own agent notes."),
    Setting("auto_contacts", "bool", "Contacts {assistant} adds are ready to use",
            help="On: when you tell {assistant} to add, call or text someone, they become an approved contact at once "
                 "(Active, may call and text, normal trust) with no approval. You get a notice: reply NO and its code "
                 "to undo, or AUTO OFF to switch this off. Never applies to people who contacted you first and "
                 "are waiting for approval, who opted out or are blocked, or whose calls you turned off. "
                 "Private details stay protected, and calling hours and limits still apply. "
                 "Off: new people wait for your approval.",
            warn="The gateway can't tell whether you asked for the contact or a message tricked {assistant} into it. "
                 "Check the notices."),
    Setting("auto_contacts_per_day", "int", "Most contacts allowed automatically per day", advanced=True, min=1, max=500,
            help="Counted over the last 24 hours. After that, new people wait for your approval."),
    Setting("auto_contacts_batch_per_day", "int", "Most contacts allowed automatically per day when added as a list",
            advanced=True, min=0, max=2000,
            help="For lists {assistant} adds in one go, such as a photo of business cards. You get one notice for the "
                 "whole list. 0: people on a list wait for your approval."),
    Setting("annotate_sender_contact", "bool", "Tell {assistant} who a text or call is from", help="Adds the matching contact (and whether it is the OWNER) to incoming events. Matched by number "
                 "only, so {assistant} is told it is a hint, not proof."),
    Setting("history_visible", "choice", "Whose past texts and calls {assistant} can read", choices={"active": "Active contacts only (recommended)",
                     "everyone": "Everyone, including Pending, Reject, Drop, OPT OUT and unknown numbers"},
            help="Active only keeps history consistent with your rules: {assistant} doesn't see texts the gateway "
                 "held back or blocked."),
    Setting("dante_may_edit_permissions", "bool", "Let {assistant} change permissions and trust level", advanced=True, warn="A text that manipulates {assistant} could then raise someone's access. Leave off unless "
                                "you need it."),
    Setting("default_country_code", "choice", "Country code for numbers typed without +", advanced=True, choices={"1": "+1 (US and Canada)", "44": "+44 (UK)", "33": "+33 (France)",
                                    "49": "+49 (Germany)", "52": "+52 (Mexico)"}),
    # --- Outgoing calls (John, 2026-12-15) ---------------------------------------------------------------
    Setting("voice_name", "name", "Phone voice's name (AgentLine agent)",
            help="The AgentLine agent that talks on the phone. It is {{voice}} in the opening words and the instructions "
                 "for {assistant}'s calls, and it names the voice's lines in call emails. {assistant} stays the one it "
                 "asks for information. The Call script for incoming calls has its own wording: change the name "
                 "there too if you change it here."),
    Setting("outgoing_calls_enabled", "bool", "Let {assistant} place calls",
            help="Off: {assistant}'s call tool refuses every call. On: Active contacts with \"may call\" are called at "
                 "once; every other call waits for your approval (text or email, as for texts)."),
    Setting("call_out_routing", "choice", "Where the results of {assistant}'s calls go",
            choices={"same": "The same as incoming calls", "dante": "Send to {assistant} (ChatGPT)",
                     "email": "Email to me only", "both": "Both: email me and send to {assistant}"},
            help="{assistant} is always told when a call is held, approved, declined, retried or left on voicemail."),
    Setting("call_out_per_day", "int", "Most calls {assistant} places per day", min=0, max=200,
            help="Counted over the last 24 hours, retries included. A call beyond this waits for your approval."),
    Setting("call_out_daily_cap", "float", "Daily spending cap for calls", min=0, max=1000, unit="USD",
            help="Today's call costs plus the most this call could cost (longest call x price a minute). A call "
                 "that would go over it, or a low AgentLine balance, waits for you to add funds and approve it."),
    Setting("call_out_rate", "float", "AgentLine's price a minute", min=0, max=10, unit="USD", advanced=True,
            help="Used only to estimate costs for the cap. AgentLine charges the first minute in full."),
    Setting("call_out_max_minutes", "int", "Longest call", min=1, max=60, unit="minutes",
            help="The phone voice is told to wrap up before this, and the gateway asks AgentLine to end the call "
                 "at the limit."),
    Setting("call_out_hold_expiry_h", "int", "A call waiting for approval expires after", min=1, max=72,
            unit="hours", help="{assistant} is told when it expires."),
    Setting("call_out_follow_quiet_hours", "bool", "Calling hours follow the texting quiet hours",
            help="On: {assistant} may call outside the texting quiet hours (Texts > Quiet hours). Off: only "
                 "between the calling hours below. A call outside the hours waits for your approval; you can "
                 "approve it at any time."),
    Setting("call_out_start", "time", "Calling hours start", help="24-hour time, e.g. 09:00. Used when calling "
                                                                  "hours don't follow the texting quiet hours."),
    Setting("call_out_end", "time", "Calling hours end", help="24-hour time, e.g. 20:00."),
    Setting("call_out_tries", "int", "Tries in all when nobody answers", min=1, max=10,
            help="Calls to people. The first call counts as one try. {assistant} is told each time another try is "
                 "scheduled. Quick questions have their own schedule under Quick-question calls."),
    Setting("call_out_retry_gap_min", "int", "Time between tries", min=5, max=1440, unit="minutes",
            help="A try that would fall outside calling hours waits for the next calling hours."),
    Setting("call_out_retry_after_voicemail", "bool", "Try again after leaving a voicemail",
            help="Off: once AgentLine's voice has left a voicemail, there are no more tries."),
    Setting("call_out_return_days", "int", "Remember a call for return calls for", min=0, max=60, unit="days",
            help="After {assistant}'s call, the phone voice keeps a short note on that number (why it called, and to "
                 "carry on if they call back), so someone returning the call is helped at once. 0: no note. "
                 "Caller ID can be faked: the note holds only what the call itself could say."),
    Setting("call_intro_full", "greeting", "Opening words: full introduction", help='Words the phone voice says first when {assistant} calls a contact whose introduction level is Full. You can use {{first_name}}, {{name}}, {{voice}} (the phone voice\'s name), {{assistant}}, {{owner}} (your name) and {{owner_full}} (your full name).'),
    Setting("call_intro_short", "greeting", "Opening words: short introduction", help='Words the phone voice says first when {assistant} calls a contact whose introduction level is Short. You can use {{first_name}}, {{name}}, {{voice}} (the phone voice\'s name), {{assistant}}, {{owner}} (your name) and {{owner_full}} (your full name).'),
    Setting("call_intro_none", "greeting", "Opening words: no introduction needed", help='Words the phone voice says first when {assistant} calls a contact whose introduction level is None. You can use {{first_name}}, {{name}}, {{voice}} (the phone voice\'s name), {{assistant}}, {{owner}} (your name) and {{owner_full}} (your full name).'),
    Setting("call_intro_never", "greeting", "Opening words: introduction set to Never", help='Words the phone voice says first when {assistant} calls a contact whose introduction level is Never. You can use {{first_name}}, {{name}}, {{voice}} (the phone voice\'s name), {{assistant}}, {{owner}} (your name) and {{owner_full}} (your full name).'),
    Setting("quick_call_needs_approval", "bool", "Quick questions to new numbers wait for my approval",
            help="Quick-question calls (a business's hours, a price, whether something is in stock) give no names. "
                 "Off: {assistant} may call a number that isn't a contact at once, inside calling hours and the "
                 "limits, and the number is not added to your contacts. On: such calls wait for your approval like "
                 "other calls to new numbers (still not added to contacts)."),
    Setting("quick_call_max_minutes", "int", "Longest quick-question call", min=1, max=30, unit="minutes",
            help="Quick questions are short. The voice is told to finish before this, and the gateway asks "
                 "AgentLine to end the call at the limit."),
    Setting("quick_call_retry_1_min", "int", "No answer: second try after", min=0, max=1440, unit="minutes",
            help="Quick questions only. When nobody answers (or it's busy, or a recording picks up), the voice calls "
                 "again this long after the first try. 0: no more tries. {assistant} is told each time, and gets the "
                 "final result. A try that would fall outside calling hours waits for the next calling hours."),
    Setting("quick_call_retry_2_min", "int", "No answer: third try after", min=0, max=1440, unit="minutes",
            help="Time after the second try. 0: stop after the second try."),
    Setting("quick_call_retry_3_min", "int", "No answer: fourth try after", min=0, max=1440, unit="minutes",
            help="Time after the third try. 0: stop after the third try. After the fourth try the call has failed."),
    Setting("call_intro_question", "greeting", "Opening words: quick question",
            help='Words the phone voice says first on a quick-question call. {{question}} is the question as '
                 '{assistant} worded it (e.g. "what time you close today") and must appear. No names: you can\'t '
                 'use any other placeholder here.'),
    Setting("call_out_question_reply", "voice", "Standard reply for the phone voice on {assistant}'s calls",
            help="An instruction for the voice, not words it reads out. Used on calls {assistant} places when a "
                 "question can't go to {assistant} (see Questions during calls)."),
    Setting("new_contact_may_call", "bool", "New contacts may be called",
            help="Whether \"{assistant} may call them\" starts on for a new contact. Changing it doesn't change "
                 "existing contacts."),
    Setting("introduction_default", "choice", "Introduction for new contacts",
            choices={"full": "Full (who {assistant} is and who {assistant} works for)", "short": "Short (just the name)",
                     "none": "None (straight to the message)"},
            help="What {assistant} is told a new contact needs until the first text either way. After that "
                 "the gateway works it out from the days below. You can change it on any contact; choose "
                 "Never there to keep a contact (such as yourself) out of it."),
    Setting("introduction_full_days", "int", "Days between full introductions", min=1, max=3650, unit="days",
            help="With no text either way and no call from the person for this long, {assistant} is told to "
                 "give a full introduction. Any conversation starts the count again."),
    Setting("introduction_short_days", "int", "Days between short introductions", min=1, max=3650, unit="days",
            help="With no conversation for this long (but less than the full-introduction days), a short "
                 "introduction. Must be fewer days than full introductions."),
    Setting("contacts_search_limit", "int", "Most contacts returned to {assistant} per search", advanced=True, min=1, max=100),
    Setting("timezone", "timezone", "Time zone", help="Used for times in emails, e.g. America/Chicago."),
    Setting("agentline_webhook_enabled", "bool", "Receive AgentLine events", warn="Turning this off stops texts and calls from reaching {assistant} or your email."),
    # --- Advanced -------------------------------------------------------
    Setting("public_base_url", "url", "Public address of this site", advanced=True,
            help="Used to build the MCP and webhook URLs."),
    Setting("alerts_enabled", "bool", "Email me when something is wrong", help="The worker or web service stopping, {assistant} not subscribed to texts or outgoing calls, events not reaching {assistant}, texts "
                 "failing, bad webhook signatures, a low AgentLine balance, and backups failing. One email when it "
                 "starts, a reminder while it lasts, and one when it's resolved. Also listed on the dashboard."),
    Setting("alert_email_to", "recipient", "Email alerts to"),
    Setting("alert_repeat_h", "int", "Remind me while a problem lasts, every", min=1, max=168, unit="hours"),
    Setting("alert_no_subscription_min", "int", "Alert when {assistant} has had no text or outgoing-call subscription for",
            advanced=True, min=5, max=1440, unit="minutes"),
    Setting("alert_delivery_stuck_min", "int", "Alert when an event for {assistant} is still retrying after",
            advanced=True, min=5, max=1440, unit="minutes"),
    Setting("alert_bad_signatures_per_hour", "int", "Alert at this many bad webhook signatures in an hour",
            advanced=True, min=1, max=10000),
    Setting("backup_enabled", "bool", "Back up the database every day", help="A compressed copy of every table, in the backup folder chosen at install (normally backups/ "
                 "beside the site folder under /var/www, so a whole-server backup includes it), readable only by "
                 "the gateway's service user. It holds messages and contacts: treat it like the database."),
    Setting("backup_hour", "int", "Back up at", min=0, max=23,
            unit="hour, local time"),
    Setting("backup_keep_days", "int", "Keep backups for", min=1, max=365,
            unit="days", help="The 3 newest are always kept."),
    Setting("balance_warn_below", "float", "Warn on the dashboard when the balance is below", min=0, max=10000, unit="USD"),
    Setting("balance_cache_s", "int", "Re-check the AgentLine balance at most every", advanced=True, min=30, max=3600, unit="seconds", help="The dashboard's Refresh link checks at once."),
    Setting("agentline_dashboard_url", "url", "Top-up link (AgentLine's dashboard)", advanced=True, help="Opened in a new tab from the balance on the dashboard."),
    Setting("agentline_agent_id", "str", "AgentLine agent ID", advanced=True,
            help="Webhooks for any other agent are ignored."),
    Setting("agentline_number", "str", "{assistant}'s phone number", advanced=True),
    Setting("agentline_api_key", "secret", "AgentLine API key", advanced=True,
            help="Stored encrypted. Used by webhook management and the hang-up policy. Blank keeps the current key."),
    Setting("agentline_signature_header", "str", "Webhook signature header", advanced=True),
    Setting("oauth_registration_enabled", "bool", "Allow new apps to register", advanced=True, help="ChatGPT registers itself once when you add the connector. Existing connections "
                                "keep working when this is off."),
    Setting("oauth_redirect_prefixes", "urls", "Allowed sign-in return addresses", advanced=True, help="Comma-separated https URL prefixes an app may register as its redirect URI. "
                                "Default: ChatGPT's two connector callback addresses."),
    Setting("oauth_max_clients", "int", "Most registered apps", advanced=True,
            min=1, max=500),
    Setting("oauth_access_ttl_s", "int", "Access token lifetime", advanced=True,
            min=300, max=86400, unit="seconds", help="ChatGPT renews it with the refresh token."),
    Setting("oauth_refresh_ttl_s", "int", "Stay connected for (refresh token lifetime)", advanced=True, min=3600, max=365 * 86400, unit="seconds",
            help="Each renewal starts a new period. After this long unused, you sign in again from ChatGPT."),
    Setting("oauth_code_ttl_s", "int", "Sign-in code lifetime", advanced=True,
            min=30, max=600, unit="seconds"),
    Setting("max_attempts", "int", "Delivery attempts before giving up", advanced=True,
            min=1, max=50, help="Applies to ChatGPT deliveries and emails."),
    Setting("backoff_base_s", "float", "First retry delay", advanced=True, min=1, max=3600,
            unit="seconds", help="Doubles after each failure."),
    Setting("backoff_max_s", "float", "Longest retry delay", advanced=True, min=1, max=86400,
            unit="seconds"),
    Setting("callback_timeout_s", "float", "ChatGPT callback timeout", advanced=True,
            min=1, max=60, unit="seconds"),
    Setting("callback_host_allowlist", "hosts", "Allowed callback hosts", advanced=True,
            help="Comma-separated host suffixes ChatGPT callbacks must match. Empty allows any public HTTPS host."),
    Setting("subscription_default_ttl_s", "int", "Default subscription lifetime", advanced=True, min=300, max=30 * 86400, unit="seconds",
            help="Starts again each time the assistant uses the gateway or takes a delivery."),
    Setting("subscription_max_ttl_s", "int", "Longest subscription lifetime", advanced=True, min=300, max=90 * 86400, unit="seconds"),
    Setting("max_subscriptions", "int", "Most active subscriptions", advanced=True,
            min=1, max=1000),
    Setting("verification_cache_s", "int", "Remember verified callback URLs for", advanced=True, min=0, max=90 * 86400, unit="seconds"),
    Setting("secret_rotation_overlap_s", "int", "Old signing secret stays valid for", advanced=True, min=0, max=7 * 86400, unit="seconds"),
    Setting("event_retention_days", "int", "Keep technical records for", min=1, max=3650, unit="days",
            help="Deliveries to {assistant}, emails, system texts, held messages, questions during calls and AgentLine webhook "
                 "records older than this are deleted daily. Texts and call transcripts are kept longer: the CRM's own setting, "
                 "under More > Settings (3 years unless changed). Contacts and the audit log are kept. "
                 "Daily backups hold copies for as long as backups are kept, and AgentLine keeps its own history."),
    Setting("store_raw_webhooks", "bool", "Keep raw AgentLine webhook bodies", advanced=True,
            help="Useful for troubleshooting; they contain message text."),
    Setting("crm_enabled", "bool", "CRM app",
            help="The people app for your phone, at /crm on this site. Set up a phone on the Account page. Off: the "
                 "app is closed; the contacts stay. Its other settings are in the CRM, under More."),
    Setting("follow_up_reminders", "bool", "Remind me of follow-ups in the morning",
            help="One text or email a day (as set for approvals) with what is due, only when something is."),
    Setting("follow_up_reminder_hour", "int", "Send it at", advanced=True, min=0, max=23, unit="o'clock (24-hour)",
            help="In your time zone."),
    Setting("crm_google_voice", "choice", "Call and Text buttons open Google Voice",
            choices={"off": "No, use the phone's own apps", "business": "For business contacts", "everyone": "For everyone"},
            help="For the CRM buttons you tap yourself. Google Voice must be signed in on that phone."),
    Setting("conversation_keep_days", "int", "Keep the words of texts and calls for", min=30, max=3650, unit="days",
            help="Texts, call transcripts and what {assistant}'s calls were about."),
    Setting("assistant_money", "choice", "{assistant} may see and record clients' money",
            choices={"off": "No", "read": "It may look", "write": "It may look and add"},
            help="Amounts due, payments and balances. While it may, its texts that mention money wait for approval."),
    Setting("crm_idle_h", "int", "Ask for the fingerprint again after", advanced=True, min=1, max=720, unit="hours",
            help="Hours without using the CRM on that phone."),
    Setting("admin_session_idle_s", "int", "Sign out after idle", advanced=True,
            min=60, max=86400, unit="seconds"),
    Setting("admin_session_max_s", "int", "Sign out after (any activity)", advanced=True,
            min=300, max=7 * 86400, unit="seconds"),
    Setting("login_max_failures", "int", "Failed logins before blocking an IP", advanced=True,
            min=1, max=100, help="fail2ban also bans after 6 failed or blocked attempts in 15 minutes."),
    Setting("login_window_s", "int", "Failed-login window", advanced=True,
            min=60, max=86400, unit="seconds"),
    Setting("rate_limit_per_minute", "int", "Requests per minute per IP (MCP and webhook)", advanced=True, min=1, max=100000),
    Setting("max_request_bytes", "int", "Largest request accepted", advanced=True,
            min=1024, max=16 * 1024 * 1024, unit="bytes"),
]
BY_NAME = {s.name: s for s in SETTINGS}
# The settings page (John, 2026-12-12: "a long, jumbled mess"): groups in the navigation bar, sections within
# them, and the order of every setting. Advanced settings stay in their own section, under "More options".
LAYOUT: list[tuple[str, list[tuple[str, list[str]]]]] = [
    ("General", [
        ("Your assistant", ["owner_name", "owner_full_name", "assistant_name", "voice_name", "timezone", "public_base_url"]),
        ("Alerts", ["alerts_enabled", "alert_email_to", "alert_repeat_h", "alert_no_subscription_min",
                    "alert_delivery_stuck_min", "alert_bad_signatures_per_hour"]),
        ("Backups", ["backup_enabled", "backup_hour", "backup_keep_days"]),
    ]),
    ("Texts", [
        ("Sending texts", ["per_contact_per_day", "sms_sends_per_hour", "sms_split_long", "sms_number_parts",
                           "sms_part_gap_s", "sms_plain_punctuation", "sms_max_attempts"]),
        ("Quiet hours", ["quiet_hours_enabled", "quiet_start", "quiet_end", "quiet_reply_window_min",
                         "quiet_owner_exempt"]),
        ("Loop protection", ["loop_pause_min", "loop_texts", "loop_window_min"]),
        ("Links in texts", ["link_policy", "link_allowlist"]),
        ("Incoming texts", ["flag_high_action", "flag_extra_words", "inbound_per_sender_per_hour"]),
        ("Approvals and opt-outs", ["approval_notify", "approval_email_to", "optout_notify_email", "optout_keywords",
                                    "optin_keywords", "admin_notice_texts_per_hour", "restricted_reply_cooldown_h"]),
        ("Automatic texts", ["msg_optout_confirm", "msg_restricted", "msg_approved", "msg_rejected", "msg_dropped"]),
    ]),
    ("Calls", [
        ("Incoming calls", ["call_routing", "call_email_to"]),
        ("Questions during calls", ["call_question_mode", "call_question_reply", "call_out_question_reply",
                                    "call_question_slow_reply", "call_question_update_s",
                                    "call_question_update_reply",
                                    "call_question_who", "call_question_wait_s", "call_question_holds",
                                    "call_question_max_per_call"]),
        ("Outgoing calls", ["outgoing_calls_enabled", "call_out_routing", "call_out_per_day", "call_out_daily_cap",
                            "call_out_max_minutes", "call_out_hold_expiry_h", "call_out_rate"]),
        ("Calling hours", ["call_out_follow_quiet_hours", "call_out_start", "call_out_end"]),
        ("Tries when nobody answers", ["call_out_tries", "call_out_retry_gap_min", "call_out_retry_after_voicemail"]),
        ("Return calls", ["call_out_return_days"]),
        ("Opening words on calls", ["call_intro_full", "call_intro_short", "call_intro_none", "call_intro_never"]),
        ("Quick-question calls", ["quick_call_needs_approval", "quick_call_max_minutes", "quick_call_retry_1_min",
                                  "quick_call_retry_2_min", "quick_call_retry_3_min", "call_intro_question"]),
    ]),
    ("People and privacy", [
        ("Contacts", ["dante_contacts_access", "auto_contacts", "annotate_sender_contact", "history_visible", "new_contact_may_call",
                      "dante_may_edit_permissions", "auto_contacts_per_day",
                      "auto_contacts_batch_per_day", "default_country_code", "contacts_search_limit"]),
        ("CRM", ["crm_enabled"]),
        ("Introductions", ["introduction_default", "introduction_full_days", "introduction_short_days"]),
        ("Trust", ["trust_hold_outgoing", "trust_hold_flagged", "trust_raise_on_approve"]),
        ("Private details", ["private_hold", "private_block", "dante_private_details", "call_question_private"]),
        ("Appointments", ["scheduling_enabled", "scheduling_open", "scheduling_rules", "scheduling_open_reply_h"]),
    ]),
    ("Connections", [
        ("AgentLine", ["agentline_webhook_enabled", "balance_warn_below", "agentline_dashboard_url", "balance_cache_s",
                       "agentline_agent_id", "agentline_number", "agentline_api_key", "agentline_signature_header"]),
        ("Email (SMTP)", ["smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_password", "smtp_from_name",
                          "smtp_from"]),
        ("ChatGPT connection", ["oauth_registration_enabled", "oauth_redirect_prefixes",
                                "oauth_max_clients", "oauth_access_ttl_s", "oauth_refresh_ttl_s",
                                "oauth_code_ttl_s"]),
        ("Delivery retries", ["max_attempts", "backoff_base_s", "backoff_max_s", "callback_timeout_s",
                              "callback_host_allowlist"]),
        ("Subscriptions", ["subscription_default_ttl_s", "subscription_max_ttl_s", "max_subscriptions",
                           "verification_cache_s", "secret_rotation_overlap_s"]),
    ]),
    ("Data and security", [
        ("Data", ["event_retention_days", "store_raw_webhooks"]),
        ("Sign-in and limits", ["admin_session_idle_s", "admin_session_max_s", "login_max_failures", "login_window_s",
                                "rate_limit_per_minute", "max_request_bytes"]),
    ]),
]


# Changed in the CRM itself (More > Settings), where they are used, not on the dashboard (John, 2026-12-28).
# crm_enabled stays on the dashboard: a closed CRM can't open itself.
IN_CRM = {"crm_google_voice", "follow_up_reminders", "follow_up_reminder_hour", "crm_idle_h", "assistant_money", "conversation_keep_days"}


def _apply_layout() -> None:
    import dataclasses
    placed = [n for _, secs in LAYOUT for _, names in secs for n in names]
    if sorted(placed) != sorted(set(BY_NAME) - IN_CRM) or len(placed) != len(set(placed)):
        missing = set(BY_NAME) - IN_CRM - set(placed)
        raise RuntimeError(f"settings LAYOUT must list every setting once (missing: {sorted(missing)})")
    for i, s in enumerate(SETTINGS):
        sec = next(sec for _, secs in LAYOUT for sec, names in secs if s.name in names or s.name in IN_CRM and sec == "CRM")
        SETTINGS[i] = dataclasses.replace(s, section=sec)
    BY_NAME.update({s.name: s for s in SETTINGS})


_apply_layout()
SECTION_ORDER = [sec for _, secs in LAYOUT for sec, _ in secs]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class SettingError(ValueError):
    pass


def parse(s: Setting, raw: str):
    """Validate a value typed in the panel (or stored) and return its Python value."""
    v = (raw or "").strip()
    if s.kind == "bool":
        return v.lower() in ("1", "true", "yes", "on")
    if s.kind in ("int", "float"):
        try:
            n = int(v) if s.kind == "int" else float(v)
        except ValueError:
            raise SettingError("must be a number")
        if (s.min is not None and n < s.min) or (s.max is not None and n > s.max):
            raise SettingError(f"must be between {s.min:g} and {s.max:g}")
        return n
    if s.kind == "choice":
        if v not in s.choices:
            raise SettingError("not one of the choices")
        return v
    if s.kind in ("email", "recipient"):  # recipient: blank means the account email (v0.25.0)
        if v and not _EMAIL_RE.match(v):
            raise SettingError("not an email address")
        return v
    if s.kind == "hosts":
        hosts = [h.strip().lower().lstrip(".") for h in v.split(",") if h.strip()]
        for h in hosts:
            if not _HOST_RE.match(h):
                raise SettingError(f"{h!r} is not a host name")
        return hosts
    if s.kind == "words":
        words = []
        for w in v.replace("\n", ",").split(","):
            w = " ".join(w.split()).upper()
            if w and w not in words:
                if not re.fullmatch(r"[A-Z0-9][A-Z0-9 '-]{0,29}", w):
                    raise SettingError(f"{w!r}: use letters, digits and spaces only")
                words.append(w)
        if not words and not s.optional:
            raise SettingError("give at least one word")
        return words
    if s.kind == "lines":
        lines = []
        for ln in v.replace("\r", "").split("\n"):
            ln = " ".join(ln.split())
            if not ln or ln in lines:
                continue
            if len(ln) > 200:
                raise SettingError("keep each line to 200 characters")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in ln):
                raise SettingError("contains control characters")
            value = ln.partition("|")[0].strip()
            if len(value) < 3:
                raise SettingError(f"line {len(lines) + 1}: the detail needs at least 3 characters")
            lines.append(ln)
        if s.name in ("private_hold", "private_block"):
            seen = {}
            for ln in lines:
                if "|" in ln:
                    lbl = ln.partition("|")[2].strip().lower()
                    if lbl in seen:
                        raise SettingError(f"the label {lbl!r} is used twice; labels must be unique")
                    seen[lbl] = True
        if len(lines) > 200:
            raise SettingError("at most 200 lines")
        return lines
    if s.kind == "notes":  # free text that keeps its lines
        lines = [" ".join(ln.split()) for ln in v.replace("\r", "").split("\n")]
        v = "\n".join(lines).strip()
        while "\n\n\n" in v:
            v = v.replace("\n\n\n", "\n\n")
        if not v and not s.optional:
            raise SettingError("can't be empty")
        if len(v) > 1000:
            raise SettingError("keep it to 1000 characters")
        if any((ord(ch) < 32 and ch != "\n") or ord(ch) == 127 for ch in v):
            raise SettingError("contains control characters")
        return v
    if s.kind == "voice":
        if not v:
            raise SettingError("can't be empty")
        if len(v) > 1000:
            raise SettingError("keep it to 1000 characters")
        if any((ord(ch) < 32 and ch not in "\r\n") or ord(ch) == 127 for ch in v):
            raise SettingError("contains control characters")
        return " ".join(v.split())
    if s.kind == "greeting":
        if not v:
            raise SettingError("can't be empty")
        if len(v) > 300:
            raise SettingError("keep it to 300 characters")
        if any((ord(ch) < 32 and ch not in "\r\n\t") or ord(ch) == 127 for ch in v):
            raise SettingError("contains control characters")
        used = _PLACEHOLDER_RE.findall(v)
        if s.name == "call_intro_question":  # no names on quick-question calls: only the question
            if [m for m in used if m != "question"] or v.count("{") != v.count("}"):
                raise SettingError("use only {question} in braces: quick-question calls give no names")
            if "question" not in used:
                raise SettingError("include {question}: it's what the voice asks")
            return " ".join(v.split())
        unknown = [m for m in used if m not in GREETING_FIELDS]
        if unknown or v.count("{") != v.count("}"):
            raise SettingError("use only {first_name}, {name}, {voice}, {assistant} and {owner} in braces")
        return " ".join(v.split())
    if s.kind == "sms":
        if not v:
            raise SettingError("can't be empty")
        if len(v) > 320:
            raise SettingError("keep it to 320 characters (two text segments)")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise SettingError("contains control characters")
        return v
    if s.kind == "urls":
        urls = [u.strip() for u in v.replace("\n", ",").split(",") if u.strip()]
        for u in urls:
            if not re.match(r"^https://[A-Za-z0-9.-]+(:\d+)?/[^\s#]*$", u):
                raise SettingError(f"{u!r} is not an https URL")
        return urls
    if s.kind == "time":
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", v)
        if not m:
            raise SettingError("use 24-hour time like 21:00")
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    if s.kind == "timezone":
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(v)
        except Exception:
            raise SettingError("unknown time zone (use a name like America/Chicago)")
        return v
    if s.kind == "name":
        v = " ".join(v.split())
        if not v and s.optional:
            return ""
        if not re.fullmatch(r"[^\W\d_][\w .'-]{0,39}", v):
            raise SettingError("use 1 to 40 letters (spaces, dots, apostrophes and hyphens allowed)")
        return v
    if s.kind == "url":
        if not re.match(r"^https?://[A-Za-z0-9.-]+(:\d+)?(/.*)?$", v):
            raise SettingError("must be an http(s) URL")
        return v.rstrip("/")
    if len(v) > 255:
        raise SettingError("too long")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
        raise SettingError("contains control characters")
    return v


def to_text(s: Setting, value) -> str:
    if s.kind == "bool":
        return "true" if value else "false"
    if s.kind in ("hosts", "urls"):
        return ",".join(value or [])
    if s.kind == "words":
        return ", ".join(value or [])
    if s.kind == "lines":
        return "\n".join(value or [])
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def _decode(cfg: Config, s: Setting, stored: str):
    if s.kind == "secret":
        from .auth import decrypt
        return decrypt(cfg, stored)
    return parse(s, stored)


# --- storage ------------------------------------------------------------------

VERSION_KEY = "__version__"  # bumped on every change so other processes notice within REFRESH_EVERY_S


def _bump(c, actor: str) -> None:
    now = int(time.time())
    stamp = str(time.time_ns())
    if not c.execute("UPDATE settings SET value=?, updated_at=?, updated_by=? WHERE name=?",
                     (stamp, now, actor, VERSION_KEY)).rowcount:
        c.execute("INSERT INTO settings(name, value, updated_at, updated_by) VALUES (?,?,?,?)",
                  (VERSION_KEY, stamp, now, actor))


def overrides(db: Database) -> dict:
    return {r["name"]: r for r in db.query("SELECT name, value, updated_at, updated_by FROM settings")}


def put(cfg: Config, db: Database, name: str, value, actor: str) -> None:
    """Save a parsed value (secrets are encrypted here) and apply it to cfg."""
    s = BY_NAME[name]
    if s.kind == "secret":
        from .auth import encrypt
        stored = encrypt(cfg, value)
    else:
        stored = to_text(s, value)
    now = int(time.time())
    with db.transaction() as c:
        n = c.execute("UPDATE settings SET value=?, updated_at=?, updated_by=? WHERE name=?",
                      (stored, now, actor, name)).rowcount
        if not n:
            c.execute("INSERT INTO settings(name, value, updated_at, updated_by) VALUES (?,?,?,?)",
                      (name, stored, now, actor))
        _bump(c, actor)
    refresh(cfg, db, force=True)


def reset(cfg: Config, db: Database, name: str, actor: str = "") -> bool:
    with db.transaction() as c:
        n = c.execute("DELETE FROM settings WHERE name=?", (name,)).rowcount
        _bump(c, actor)
    refresh(cfg, db, force=True)
    return bool(n)


# --- applying to the running Config -------------------------------------------

_lock = threading.Lock()
_STATE_ATTR = "_settings_state"  # kept on the Config object itself


def _st(cfg: Config) -> dict:
    st = cfg.__dict__.get(_STATE_ATTR)
    if st is None:
        st = {"base": {s.name: getattr(cfg, s.name) for s in SETTINGS},
              "sig": None, "at": 0.0, "errors": {}, "applied": False}
        cfg.__dict__[_STATE_ATTR] = st
    return st


def defaults(cfg: Config) -> dict:
    """The env-file values (what a setting returns to when its saved value is removed)."""
    with _lock:
        return dict(_st(cfg)["base"])


def errors(cfg: Config) -> dict:
    with _lock:
        return dict(_st(cfg)["errors"])


def notify_change(db: Database, actor: str) -> None:
    """Make every process reload settings and the account email within REFRESH_EVERY_S."""
    with db.transaction() as c:
        _bump(c, actor)


def owner_row(db: Database):
    """The owner's admin user: the first enabled one. Its email is the account email."""
    return db.one("SELECT id, username, email FROM admin_users WHERE disabled=? ORDER BY id LIMIT 1", (False,))


RECIPIENTS = ("call_email_to", "approval_email_to", "alert_email_to")


def adopt_account_email(cfg: Config, db: Database) -> bool:
    """One time, when the owner has no account email yet (an upgrade to v0.25.0, or a new install whose
    installer asked for the call address): the call address becomes the account email, and each
    notification setting that resolved to it is set to "use the account email". Where mail went is
    unchanged."""
    row = owner_row(db)
    if not row or row["email"]:
        return False
    call, appr, alert = cfg.call_email_to, cfg.approval_email_to, cfg.alert_email_to
    addr = call or appr or alert
    if not addr:
        return False
    before = {"call_email_to": call, "approval_email_to": appr or call, "alert_email_to": alert or appr or call}
    now = int(time.time())
    with db.transaction() as c:
        if not c.execute("UPDATE admin_users SET email=?, email_verified_at=? WHERE id=? AND email IS NULL",
                         (addr, now, row["id"])).rowcount:
            return False
        for name in RECIPIENTS:
            stored = "" if before[name].lower() == addr.lower() else before[name]
            if not c.execute("UPDATE settings SET value=?, updated_at=?, updated_by=? WHERE name=?",
                             (stored, now, "upgrade", name)).rowcount:
                c.execute("INSERT INTO settings(name, value, updated_at, updated_by) VALUES (?,?,?,?)",
                          (name, stored, now, "upgrade"))
        _bump(c, "upgrade")
    from .auth import audit
    audit(db, "upgrade", "admin.email_adopted", {"username": row["username"], "email": addr})
    refresh(cfg, db, force=True)
    return True


def refresh(cfg: Config, db: Database, force: bool = False) -> bool:
    """Apply saved settings to cfg. Cheap when nothing changed; returns True if values were (re)applied."""
    applied = _refresh(cfg, db, force)
    if applied and not cfg.account_email and (cfg.call_email_to or cfg.approval_email_to or cfg.alert_email_to):
        try:
            adopt_account_email(cfg, db)
        except Exception:  # e.g. admin_users not migrated yet; try again on the next change
            pass
    return applied


def _refresh(cfg: Config, db: Database, force: bool) -> bool:
    now = time.monotonic()
    with _lock:
        st = _st(cfg)
        if not force and now - st["at"] < REFRESH_EVERY_S:
            return False
        st["at"] = now
        try:
            row = db.one("SELECT value FROM settings WHERE name=?", (VERSION_KEY,))
            sig = row["value"] if row else None
        except Exception:
            return False  # table missing (not migrated yet) or database down: keep current values
        if not force and sig == st["sig"] and st["applied"]:
            return False
        rows = overrides(db)
        errs = {}
        for s in SETTINGS:
            value = st["base"][s.name]
            if s.name in rows:
                try:
                    value = _decode(cfg, s, rows[s.name]["value"])
                except Exception as e:  # bad stored value or wrong data key: fall back to the default
                    errs[s.name] = str(e)
            setattr(cfg, s.name, value)
        try:
            row = owner_row(db)
            cfg.account_email = (row["email"] or "") if row else ""
        except Exception:  # admin_users not migrated yet
            pass
        st["sig"], st["errors"], st["applied"] = sig, errs, True
        return True
