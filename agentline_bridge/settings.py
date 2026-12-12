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


@dataclass(frozen=True)
class Setting:
    name: str                # Config attribute and database key
    kind: str                # str | int | float | bool | choice | secret | email | hosts | timezone | url | urls | words | sms | voice
    label: str
    help: str = ""
    section: str = "General"
    advanced: bool = False
    choices: dict = field(default_factory=dict)
    min: float | None = None
    max: float | None = None
    warn: str = ""           # shown next to the field (consequences of changing it)
    unit: str = ""
    optional: bool = False   # words/lines: may be empty
    private: bool = False    # value kept out of the audit log


CONTACTS_ACCESS_CHOICES = {
    "read_write": "Search, read, add and edit (his own agent notes too)",
    "read": "Search and read only",
    "off": "No access (contact tools hidden)",
}

CALL_ROUTING_CHOICES = {
    "dante": "Send to {assistant} (ChatGPT)",
    "email": "Email to me only ({assistant} isn't told about calls)",
    "both": "Both: email me and send to {assistant}",
}

SETTINGS: list[Setting] = [
    Setting("per_contact_per_day", "int", "Most texts to one person per day", section="Outgoing rules",
            min=0, max=500, help="{assistant}'s texts to one person in any 24 hours; beyond this they're refused. "
                                 "0 = no limit. Doesn't apply to you (OWNER)."),
    Setting("quiet_hours_enabled", "bool", "Quiet hours", section="Outgoing rules",
            help="During quiet hours {assistant}'s texts are scheduled for the morning instead of sent, unless the "
                 "person texted recently. Texts you approve go out at once. Times use the gateway's time zone."),
    Setting("quiet_start", "time", "Quiet hours start", section="Outgoing rules", help="24-hour time, e.g. 21:00"),
    Setting("quiet_end", "time", "Quiet hours end", section="Outgoing rules", help="24-hour time, e.g. 08:00"),
    Setting("quiet_reply_window_min", "int", "Allow replies during quiet hours if they texted within",
            section="Outgoing rules", advanced=True, min=0, max=1440, unit="minutes",
            help="0 = schedule even replies."),
    Setting("quiet_owner_exempt", "bool", "Quiet hours don't apply to texts to you", section="Outgoing rules",
            advanced=True),
    Setting("loop_pause_min", "int", "Pause a possible loop for", section="Outgoing rules", min=1, max=1440,
            unit="minutes",
            help="If {assistant} and one number keep texting each other fast (two automated systems answering "
                 "each other), texts both ways are paused this long and you're emailed. Lift it on the contact page."),
    Setting("loop_texts", "int", "Loop: texts each way", section="Outgoing rules", advanced=True, min=0, max=100,
            help="A loop is this many texts from {assistant} and this many from them within the window. 0 = off."),
    Setting("loop_window_min", "int", "Loop: within", section="Outgoing rules", advanced=True, min=1, max=240,
            unit="minutes"),
    Setting("link_policy", "choice", "Links in {assistant}'s texts", section="Outgoing rules",
            choices={"suspicious": "Hold suspicious links for my approval",
                     "unlisted": "Hold every link not on my list of sites",
                     "off": "Don't check links"},
            help="Suspicious: raw IP addresses, look-alike (xn--) names, a user name before the site. Link "
                 "shorteners (bit.ly etc.) are always refused; AgentLine refuses them too. Doesn't apply to you."),
    Setting("link_allowlist", "hosts", "My list of sites", section="Outgoing rules", optional=True,
            help="Sites {assistant} may link to without approval when the setting above is \"every link not on my "
                 "list\". A site includes its subdomains (example.com covers www.example.com)."),
    Setting("assistant_name", "name", "Assistant's name", section="General",
            help="Used everywhere the gateway names your assistant: these pages, emails, text notices, alerts and "
                 "the descriptions the assistant's tools give it. The gateway is called \"<name> Gateway\"."),
    # --- Basic ----------------------------------------------------------
    Setting("call_routing", "choice", "Where incoming calls go", section="Calls", choices=CALL_ROUTING_CHOICES,
            help="After AgentLine's voice takes a message, send the transcript to {assistant}, email it to you, or both. "
                 "Missed calls follow the same choice. If email is chosen but not set up, calls go to {assistant} so "
                 "nothing is lost."),
    Setting("call_email_to", "email", "Email calls to", section="Calls",
            help="The address that receives call messages."),
    Setting("call_question_mode", "choice", "When the phone voice needs an answer during a call", section="Calls",
            choices={"reply": "Give it my standard reply (below) at once",
                     "assistant": "Ask {assistant}, then use my standard reply if there's no answer in time"},
            help="AgentLine's phone voice asks for help when a caller wants something its script doesn't cover "
                 "(\"does John have time next week?\"). The caller hears \"still looking...\" until an answer "
                 "comes back. Asking {assistant} needs ChatGPT subscribed to phone questions (call.question); "
                 "without it, the standard reply is used at once. Every question is listed on the Calls page."),
    Setting("call_question_reply", "voice", "Standard reply for the phone voice", section="Calls",
            help="An instruction for the voice, not words it reads out: it says it in its own words. Used for "
                 "every question when the setting above is the standard reply, and when {assistant} isn't asked, "
                 "declines, is too slow, or gives an answer that can't be said on a call."),
    Setting("call_question_who", "choice", "Whose questions go to {assistant}", section="Calls",
            choices={"active": "Only callers whose number belongs to an Active contact (and you)",
                     "everyone": "Every caller"},
            help="Others get the standard reply. Caller ID can be faked, so {assistant}'s answers are checked "
                 "either way: answers to unknown and low-trust callers follow the same rule as texts."),
    Setting("call_question_wait_s", "int", "Wait for {assistant}'s answer for", section="Calls", min=5, max=170,
            unit="seconds",
            help="Then the caller gets the standard reply. The caller hears \"still looking...\" meanwhile. "
                 "AgentLine gave up after 45 seconds in the first test, so keep it below that until tested."),
    Setting("call_question_private", "bool", "Let {assistant} give your private details on calls",
            section="Calls", advanced=True,
            help="Off: an answer containing one of your 'Hold for my approval' private details is never said on "
                 "a call (caller ID is easy to fake). On: allowed for contacts marked \"may share your private "
                 "details\". 'Never send' details, card numbers, codes and passwords are never said."),
    Setting("call_question_max_per_call", "int", "Most questions sent to {assistant} per call", section="Calls",
            advanced=True, min=1, max=50, help="Further questions on that call get the standard reply."),
    Setting("smtp_host", "str", "SMTP server", section="Email (SMTP)",
            help="Outgoing mail server, e.g. smtp.example.com. Leave empty to turn email off."),
    Setting("smtp_port", "int", "SMTP port", section="Email (SMTP)", min=1, max=65535,
            help="Usually 587 (STARTTLS) or 465 (SSL)."),
    Setting("smtp_security", "choice", "Connection security", section="Email (SMTP)",
            choices={"starttls": "STARTTLS (port 587)", "ssl": "SSL/TLS (port 465)",
                     "none": "None (only for a relay on this server)"}),
    Setting("smtp_user", "str", "SMTP username", section="Email (SMTP)",
            help="Leave empty if the server needs no login."),
    Setting("smtp_password", "secret", "SMTP password", section="Email (SMTP)",
            help="Stored encrypted. Leave blank to keep the current password."),
    Setting("smtp_from_name", "str", "From name", section="Email (SMTP)",
            help="The sender name shown in your inbox. The placeholder in the default (assistant in curly "
                 "braces) becomes the assistant's name. Leave empty to show only the address."),
    Setting("smtp_from", "email", "From address", section="Email (SMTP)",
            help="Must be an address the SMTP server is allowed to send as."),
    Setting("approval_notify", "choice", "How to tell you a contact is waiting for approval", section="Approvals",
            choices={"both": "Text and email", "text": "Text to the OWNER contact's phone",
                     "email": "Email only (with a link to the contact)"},
            help="With text on, reply APPROVED 1234, REJECT 1234 or DROP 1234 (the code is in the notice) from "
                 "the OWNER number. If a text can't be sent (no OWNER contact, or it fails), you get the email."),
    Setting("approval_email_to", "email", "Approval email to", section="Approvals",
            help="Blank: the call email address. Opt-out emails go here too."),
    Setting("optout_notify_email", "bool", "Email me on Opt Out", section="Approvals",
            help="When someone texts STOP (or another opt-out word), or AgentLine reports they did. They get no "
                 "confirmation text: AgentLine blocks all texts to them after STOP."),
    Setting("msg_optout_confirm", "sms", "Reply to an opt-out keyword", section="Approvals", advanced=True),
    Setting("msg_restricted", "sms", "Reply to a Reject contact who texts or calls", section="Approvals",
            advanced=True),
    Setting("msg_approved", "sms", "Text when you approve someone who messaged in", section="Approvals",
            advanced=True),
    Setting("msg_rejected", "sms", "Text when you reject someone who messaged in", section="Approvals",
            advanced=True),
    Setting("msg_dropped", "sms", "One-time text when you drop someone who messaged in", section="Approvals",
            advanced=True),
    Setting("private_hold", "lines", "Hold for my approval", section="Private details", optional=True, private=True,
            help="One per line: the detail, then optionally | and a label, e.g. \"123 Main St | home address\" or "
                 "\"4417 1234 5678 9113 | Visa card\". A text from {assistant} that contains one waits for your approval "
                 "(by text code or on the Approvals page). Case, spacing and punctuation don't matter; numbers "
                 "match with any separators. Not checked for contacts marked \"{assistant} may share your private "
                 "details with them\", or for your OWNER contact. {assistant} can see the labels, and can ask for a "
                 "labeled entry's value for one of those allowed contacts; each request is in the audit log "
                 "and on the contact's page. Entries without a label can't be asked for."),
    Setting("private_block", "lines", "Never send", section="Private details", optional=True, private=True,
            help="Same format. A text containing one of these is refused outright, to anyone but you (allowed "
                 "contacts included), and {assistant} is told which label matched so he can leave it out. {assistant} can "
                 "never ask for these. Card numbers, Social Security numbers, verification codes and "
                 "passwords are always held for approval, whatever is listed here."),
    Setting("dante_private_details", "bool", "{assistant} may look up private details for allowed contacts",
            section="Private details",
            help="Gives {assistant} the list of labels and lets him ask for a value when texting a contact you marked "
                 "\"may share private details\" (or you). Every request is logged."),
    Setting("trust_hold_outgoing", "bool", "Hold {assistant}'s texts to unknown and low trust contacts",
            section="Contacts",
            help="Each text waits for your approval. Contacts {assistant} creates start at unknown trust."),
    Setting("trust_hold_flagged", "bool", "Always hold flagged texts from unknown and low trust contacts",
            section="Contacts", help="Whatever 'When a text or call looks like manipulation' says. High trust "
                                     "contacts are also exempt from the per-sender text limit."),
    Setting("trust_raise_on_approve", "bool", "Approving a contact raises unknown trust to normal",
            section="Contacts", advanced=True),
    Setting("flag_high_action", "choice", "When a text or call looks like manipulation", section="Incoming rules",
            choices={"forward_email": "Pass it to {assistant} with a warning, and email me",
                     "forward": "Pass it to {assistant} with a warning",
                     "hold": "Hold it for my review, and email me ({assistant} isn't woken)"},
            help="The checks always run: attempts to change {assistant}'s instructions, requests for passwords, codes "
                 "or account details, requests for money, gift cards or crypto, and someone claiming to be you "
                 "from another number. {assistant} always sees the warning. Held messages can be released or "
                 "discarded on the contact page. Unknown senders are held for approval anyway."),
    Setting("flag_extra_words", "words", "Watch words", section="Incoming rules", optional=True,
            help="Extra words or phrases that flag a text as high risk, e.g. your bank's name. Comma-separated."),
    Setting("inbound_per_sender_per_hour", "int", "Texts per sender per hour passed to {assistant}",
            section="Incoming rules", advanced=True, min=0, max=1000,
            help="Beyond this, texts from that sender are logged but not passed to {assistant} until the hour is up, "
                 "and you get one email. Your OWNER number is never limited. 0 turns the limit off."),
    Setting("optout_keywords", "words", "Opt-out keywords", section="Approvals", advanced=True,
            help="A text that is exactly one of these (any case) opts the sender out. Comma-separated.",
            warn="Common words like END or CANCEL opt out an Active contact who sends just that word; this is "
                 "the carrier standard."),
    Setting("optin_keywords", "words", "Opt-in (re-subscribe) keywords", section="Approvals", advanced=True,
            help="From someone not Active, puts them in Pending and asks you. From an Active contact it is an "
                 "ordinary message for {assistant}."),
    Setting("restricted_reply_cooldown_h", "int", "Restricted reply at most once per number every",
            section="Approvals", advanced=True, min=1, max=720, unit="hours",
            help="Limits the cost of a Reject number texting or calling repeatedly."),
    Setting("admin_notice_texts_per_hour", "int", "Most approval texts to you per hour", section="Approvals",
            advanced=True, min=1, max=100, help="Beyond this, approval notices go by email only."),
    Setting("sms_sends_per_hour", "int", "Most texts {assistant} may send per hour", section="Approvals",
            advanced=True, min=1, max=1000),
    Setting("sms_plain_punctuation", "bool", "Use plain punctuation in texts", section="Approvals", advanced=True,
            help="Replaces dashes, curly quotes and \"...\" with plain ones. One such character makes a text "
                 "split into parts after 70 characters instead of 160, and some phones show the parts as "
                 "separate texts."),
    Setting("sms_split_long", "bool", "Split long texts into separate texts, in order", section="Approvals",
            advanced=True, help="AgentLine's own split arrives as separate texts in random order on some phones. "
                                "With this on, the gateway splits at sentence or word breaks and sends each part "
                                "after the one before. Each part is billed as a text."),
    Setting("sms_number_parts", "bool", "Number the parts, e.g. (1/2)", section="Approvals", advanced=True,
            help="Off by default: parts are sent in order with a pause. Turn on only if parts arrive out of "
                 "order on someone's phone."),
    Setting("sms_part_gap_s", "int", "Pause between parts", section="Approvals", advanced=True, min=0, max=30,
            unit="seconds"),
    Setting("sms_max_attempts", "int", "Attempts for a system text before giving up", section="Approvals",
            advanced=True, min=1, max=20),
    Setting("dante_contacts_access", "choice", "{assistant}'s access to contacts", section="Contacts",
            choices=CONTACTS_ACCESS_CHOICES,
            help="{assistant} never writes your User notes or Instructions, and never changes the owner contact except "
                 "his own agent notes."),
    Setting("annotate_sender_contact", "bool", "Tell {assistant} who a text or call is from", section="Contacts",
            help="Adds the matching contact (and whether it is the OWNER) to incoming events. Matched by number "
                 "only, so {assistant} is told it is a hint, not proof."),
    Setting("history_visible", "choice", "Whose past texts and calls {assistant} can read", section="Contacts",
            choices={"active": "Active contacts only (recommended)",
                     "everyone": "Everyone, including Pending, Reject, Drop, OPT OUT and unknown numbers"},
            help="Active only keeps history consistent with your rules: {assistant} doesn't see texts the gateway "
                 "held back or blocked."),
    Setting("dante_may_edit_permissions", "bool", "Let {assistant} change permissions and trust level", section="Contacts",
            advanced=True, warn="A text that manipulates {assistant} could then raise someone's access. Leave off unless "
                                "you need it."),
    Setting("default_country_code", "choice", "Country code for numbers typed without +", section="Contacts",
            advanced=True, choices={"1": "+1 (US and Canada)", "44": "+44 (UK)", "33": "+33 (France)",
                                    "49": "+49 (Germany)", "52": "+52 (Mexico)"}),
    Setting("contacts_search_limit", "int", "Most contacts returned to {assistant} per search", section="Contacts",
            advanced=True, min=1, max=100),
    Setting("legacy_token_url_enabled", "bool", "Allow the old secret-URL connection", section="ChatGPT connection",
            help="The pre-OAuth address /mcp/<token>. Turn this off once ChatGPT is connected with OAuth "
                 "(the Connected apps page shows when it is).",
            warn="While on, anyone with the old URL can use the MCP server without signing in."),
    Setting("timezone", "timezone", "Time zone", section="General",
            help="Used for times in emails, e.g. America/Chicago."),
    Setting("agentline_webhook_enabled", "bool", "Receive AgentLine events", section="General",
            warn="Turning this off stops texts and calls from reaching {assistant} or your email."),
    # --- Advanced -------------------------------------------------------
    Setting("public_base_url", "url", "Public address of this site", section="General", advanced=True,
            help="Used to build the MCP and webhook URLs."),
    Setting("alerts_enabled", "bool", "Email me when something is wrong", section="Alerts and backups",
            help="The worker or web service stopping, {assistant} not subscribed to texts, events not reaching him, texts "
                 "failing, bad webhook signatures, a low AgentLine balance, and backups failing. One email when it "
                 "starts, a reminder while it lasts, and one when it's resolved. Also listed on the dashboard."),
    Setting("alert_email_to", "email", "Alert email to", section="Alerts and backups",
            help="Blank: the approval email address, then the call email address."),
    Setting("alert_repeat_h", "int", "Remind me while a problem lasts, every", section="Alerts and backups",
            min=1, max=168, unit="hours"),
    Setting("alert_no_subscription_min", "int", "Alert when {assistant} has had no text subscription for",
            section="Alerts and backups", advanced=True, min=5, max=1440, unit="minutes"),
    Setting("alert_delivery_stuck_min", "int", "Alert when an event for {assistant} is still retrying after",
            section="Alerts and backups", advanced=True, min=5, max=1440, unit="minutes"),
    Setting("alert_bad_signatures_per_hour", "int", "Alert at this many bad webhook signatures in an hour",
            section="Alerts and backups", advanced=True, min=1, max=10000),
    Setting("backup_enabled", "bool", "Back up the database every day", section="Alerts and backups",
            help="A compressed copy of every table in the server's data folder (backups/), readable only by "
                 "the gateway's service user. It holds messages and contacts: treat it like the database."),
    Setting("backup_hour", "int", "Back up at", section="Alerts and backups", min=0, max=23,
            unit="hour, local time"),
    Setting("backup_keep_days", "int", "Keep backups for", section="Alerts and backups", min=1, max=365,
            unit="days", help="The 3 newest are always kept."),
    Setting("balance_warn_below", "float", "Warn on the dashboard when the balance is below", section="AgentLine",
            min=0, max=10000, unit="USD"),
    Setting("balance_cache_s", "int", "Re-check the AgentLine balance at most every", section="AgentLine",
            advanced=True, min=30, max=3600, unit="seconds", help="The dashboard's Refresh link checks at once."),
    Setting("agentline_dashboard_url", "url", "Top-up link (AgentLine's dashboard)", section="AgentLine",
            advanced=True, help="Opened in a new tab from the balance on the dashboard."),
    Setting("agentline_agent_id", "str", "AgentLine agent ID", section="AgentLine", advanced=True,
            help="Webhooks for any other agent are ignored."),
    Setting("agentline_number", "str", "{assistant}'s phone number", section="AgentLine", advanced=True),
    Setting("agentline_api_key", "secret", "AgentLine API key", section="AgentLine", advanced=True,
            help="Stored encrypted. Used by webhook management and the hang-up policy. Blank keeps the current key."),
    Setting("agentline_signature_header", "str", "Webhook signature header", section="AgentLine", advanced=True),
    Setting("hangup_inbound_calls", "choice", "Hang up incoming calls", section="AgentLine", advanced=True,
            choices={"off": "Off", "all": "Hang up every incoming call"},
            warn="Tested 2026-12-12: AgentLine's hang-up endpoint did not disconnect callers."),
    Setting("hangup_attempts", "int", "Hang-up attempts", section="AgentLine", advanced=True, min=1, max=10),
    Setting("hangup_timeout_s", "float", "Hang-up request timeout", section="AgentLine", advanced=True,
            min=1, max=60, unit="seconds"),
    Setting("oauth_registration_enabled", "bool", "Allow new apps to register", section="ChatGPT connection",
            advanced=True, help="ChatGPT registers itself once when you add the connector. Existing connections "
                                "keep working when this is off."),
    Setting("oauth_redirect_prefixes", "urls", "Allowed sign-in return addresses", section="ChatGPT connection",
            advanced=True, help="Comma-separated https URL prefixes an app may register as its redirect URI. "
                                "Default: ChatGPT's two connector callback addresses."),
    Setting("oauth_max_clients", "int", "Most registered apps", section="ChatGPT connection", advanced=True,
            min=1, max=500),
    Setting("oauth_access_ttl_s", "int", "Access token lifetime", section="ChatGPT connection", advanced=True,
            min=300, max=86400, unit="seconds", help="ChatGPT renews it with the refresh token."),
    Setting("oauth_refresh_ttl_s", "int", "Stay connected for (refresh token lifetime)", section="ChatGPT connection",
            advanced=True, min=3600, max=365 * 86400, unit="seconds",
            help="Each renewal starts a new period. After this long unused, you sign in again from ChatGPT."),
    Setting("oauth_code_ttl_s", "int", "Sign-in code lifetime", section="ChatGPT connection", advanced=True,
            min=30, max=600, unit="seconds"),
    Setting("max_attempts", "int", "Delivery attempts before giving up", section="Delivery", advanced=True,
            min=1, max=50, help="Applies to ChatGPT deliveries and emails."),
    Setting("backoff_base_s", "float", "First retry delay", section="Delivery", advanced=True, min=1, max=3600,
            unit="seconds", help="Doubles after each failure."),
    Setting("backoff_max_s", "float", "Longest retry delay", section="Delivery", advanced=True, min=1, max=86400,
            unit="seconds"),
    Setting("callback_timeout_s", "float", "ChatGPT callback timeout", section="Delivery", advanced=True,
            min=1, max=60, unit="seconds"),
    Setting("callback_host_allowlist", "hosts", "Allowed callback hosts", section="Delivery", advanced=True,
            help="Comma-separated host suffixes ChatGPT callbacks must match. Empty allows any public HTTPS host."),
    Setting("subscription_default_ttl_s", "int", "Default subscription lifetime", section="Subscriptions",
            advanced=True, min=300, max=30 * 86400, unit="seconds"),
    Setting("subscription_max_ttl_s", "int", "Longest subscription lifetime", section="Subscriptions",
            advanced=True, min=300, max=90 * 86400, unit="seconds"),
    Setting("max_subscriptions", "int", "Most active subscriptions", section="Subscriptions", advanced=True,
            min=1, max=1000),
    Setting("verification_cache_s", "int", "Remember verified callback URLs for", section="Subscriptions",
            advanced=True, min=0, max=90 * 86400, unit="seconds"),
    Setting("secret_rotation_overlap_s", "int", "Old signing secret stays valid for", section="Subscriptions",
            advanced=True, min=0, max=7 * 86400, unit="seconds"),
    Setting("event_retention_days", "int", "Keep message text and call transcripts for", section="Data",
            min=1, max=3650, unit="days",
            help="Events sent to {assistant} (texts and call transcripts), texts sent, emails, held messages and "
                 "AgentLine webhook records older than this are deleted daily. Contacts and the audit log are kept. "
                 "Daily backups hold copies for as long as backups are kept, and AgentLine keeps its own history."),
    Setting("store_raw_webhooks", "bool", "Keep raw AgentLine webhook bodies", section="Data", advanced=True,
            help="Useful for troubleshooting; they contain message text."),
    Setting("log_message_bodies", "bool", "Write message text to the system log", section="Data", advanced=True,
            warn="Leave off: message text would end up in the journal."),
    Setting("admin_session_idle_s", "int", "Sign out after idle", section="Security", advanced=True,
            min=60, max=86400, unit="seconds"),
    Setting("admin_session_max_s", "int", "Sign out after (any activity)", section="Security", advanced=True,
            min=300, max=7 * 86400, unit="seconds"),
    Setting("login_max_failures", "int", "Failed logins before blocking an IP", section="Security", advanced=True,
            min=1, max=100, help="fail2ban also bans after 6 failed or blocked attempts in 15 minutes."),
    Setting("login_window_s", "int", "Failed-login window", section="Security", advanced=True,
            min=60, max=86400, unit="seconds"),
    Setting("rate_limit_per_minute", "int", "Requests per minute per IP (MCP and webhook)", section="Security",
            advanced=True, min=1, max=100000),
    Setting("max_request_bytes", "int", "Largest request accepted", section="Security", advanced=True,
            min=1024, max=16 * 1024 * 1024, unit="bytes"),
]
BY_NAME = {s.name: s for s in SETTINGS}
SECTION_ORDER = ["Alerts and backups", "Calls", "Email (SMTP)", "Contacts", "Private details", "Outgoing rules",
                 "Approvals", "Incoming rules", "ChatGPT connection", "General", "AgentLine", "Delivery", "Subscriptions", "Data", "Security"]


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
    if s.kind == "email":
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
    if s.kind == "voice":
        if not v:
            raise SettingError("can't be empty")
        if len(v) > 1000:
            raise SettingError("keep it to 1000 characters")
        if any((ord(ch) < 32 and ch not in "\r\n") or ord(ch) == 127 for ch in v):
            raise SettingError("contains control characters")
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


def refresh(cfg: Config, db: Database, force: bool = False) -> bool:
    """Apply saved settings to cfg. Cheap when nothing changed; returns True if values were (re)applied."""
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
        st["sig"], st["errors"], st["applied"] = sig, errs, True
        return True
