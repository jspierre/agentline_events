"""Configuration loaded from an env file and/or the process environment.

Secrets never live in the repository. The installed service reads
/etc/dante-gateway/bridge.env (mode 0640, root:dante-gateway).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


def _parse_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            values[key.strip()] = val
    return values


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


_NAME_RE = re.compile(r"\{\{(\w+)\}\}|\{(assistant|voice|owner_full|owner)\}")

@dataclass
class Config:
    db_path: str
    backup_dir: str = ""                       # bootstrap (the service sandbox must allow it); "" = beside the DB
    # SQLAlchemy URL; MySQL in production (mysql+pymysql://user:pw@localhost/db?charset=utf8mb4).
    # Empty = SQLite file at db_path.
    database_url: str = ""
    moved_to: str = ""                         # the owner moved to this site (moved.py); set by deploy/moved.sh
    moved_link: str = ""                       # the one-time link that sets up their phone there: a secret
    # Flask session signing key and the key that encrypts TOTP secrets (Fernet, urlsafe base64).
    secret_key: str = ""
    data_key: str = ""
    admin_session_idle_s: int = 30 * 60
    admin_session_max_s: int = 12 * 3600
    crm_enabled: bool = True                   # the phone-first app at /crm (crm.py)
    follow_up_reminders: bool = True           # one notice in the morning with what is due (clients.py)
    follow_up_reminder_hour: int = 8
    crm_google_voice: str = "off"              # Call and Text buttons open Google Voice: off | business | everyone
    conversation_keep_days: int = 1095         # words of texts and calls, for the CRM; technical records: event_retention_days
    assistant_money: str = "off"               # may the assistant see clients' money: off | read | write (money.py)
    crm_idle_h: int = 12                       # hours unused before it asks for the fingerprint again
    login_max_failures: int = 5
    login_window_s: int = 15 * 60
    # Set false only for local plain-HTTP development of the admin panel.
    cookie_secure: bool = True
    # Outgoing email (call notifications), through an SMTP relay
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: str = "starttls"  # starttls | ssl | none
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_from_name: str = "{assistant} Gateway"  # {assistant} becomes the assistant's name
    call_email_to: str = ""                    # blank: the account email (v0.25.0)
    # The owner's account email, read from admin_users by settings.refresh (not a setting itself).
    account_email: str = ""
    timezone: str = "America/Chicago"
    # Where incoming calls go: dante | email | both (admin panel setting)
    call_routing: str = "dante"
    # Questions the phone voice asks mid-call (call_questions.py; John, 2026-12-12)
    call_question_mode: str = "reply"          # reply | assistant
    call_question_reply: str = (
        "Nothing can be looked up during this call, and {owner}'s schedule and personal details aren't available. "
        "Don't say you're checking. Tell the caller {owner} isn't available right now and offer to take a "
        "message so {owner} can call back.")
    # When the assistant is asked but too slow (John, 2026-12-15: a booking took 41 s and missed the wait)
    call_question_slow_reply: str = (
        "It's still being worked on and will take one more moment. Ask them to hold on briefly.")
    # Spoken while the caller waits, every call_question_update_s seconds (Charles, 2026-12-24: 20-40 s of dead
    # silence after "let me check that"). 0: off.
    call_question_update_s: int = 12
    call_question_update_reply: str = (
        "Tell the caller in a few words that you're still checking and thank them for holding. Nothing else.")
    call_question_who: str = "active"          # active | everyone
    call_question_wait_s: int = 30
    # Holds per question while the assistant is still working, each one more wait (John, 2026-12-22: ChatGPT
    # took 104 s; "we can't depend on ChatGPT to always be snappy"). 0: no hold, the standard reply at once.
    call_question_holds: int = 2
    call_question_private: bool = False
    call_question_max_per_call: int = 5
    # Outgoing calls (John, 2026-12-15; docs/FUTURE-GATEWAY-PLAN.md "Outgoing calls design")
    outgoing_calls_enabled: bool = False       # master switch; nothing is dialled while off
    call_out_routing: str = "same"             # same | dante | email | both (results of outgoing calls)
    call_out_per_day: int = 10
    call_out_daily_cap: float = 5.0            # USD; over it, John is asked to add funds and approve
    call_out_rate: float = 0.12                # USD a minute, AgentLine's price (cap estimates)
    call_out_max_minutes: int = 10
    call_out_hold_expiry_h: int = 4            # held calls John hasn't answered expire
    call_out_follow_quiet_hours: bool = True   # calling hours = outside the texting quiet hours
    call_out_start: str = "09:00"              # own calling hours (when not following texting hours)
    call_out_end: str = "20:00"
    call_out_tries: int = 3                    # in all, when nobody answers (John: 3 tries, 30 minutes apart)
    call_out_retry_gap_min: int = 30
    call_out_retry_after_voicemail: bool = False   # John: stop once a voicemail has been left
    call_out_return_days: int = 7              # return calls: the voice knows why we called for this long
    # The phone voice has its own name (John, 2026-12-15): Damon talks on the phone, Dante is who he asks.
    voice_name: str = "Damon"
    call_intro_full: str = "Hi {first_name}, this is {voice}, {owner_full}'s AI assistant. I'm calling for {owner}, and this call is transcribed."
    call_intro_short: str = "Hi {first_name}, it's {voice}, {owner_full}'s AI assistant."
    call_intro_none: str = "Hey {first_name}, it's {voice}."
    call_intro_never: str = "Hey {first_name}, it's {voice}."
    # Quick-question calls (v0.27.0): no names at all; the voice just asks.
    call_intro_question: str = "Hi there. I was wondering {question}?"
    quick_call_max_minutes: int = 3
    # Quick questions, no answer: try again this many minutes after try 1, 2, 3; 0 stops there (John, 2026-12-18).
    quick_call_retry_1_min: int = 15
    quick_call_retry_2_min: int = 30
    quick_call_retry_3_min: int = 60
    quick_call_needs_approval: bool = False
    call_out_question_reply: str = (
        "Nothing can be looked up during this call. Don't say you're checking. Say you'll pass the question "
        "on so it can be answered later, then carry on with the reason for the call. You placed this call: "
        "never offer to take a message.")
    new_contact_may_call: bool = False         # John, 2026-12-15: new contacts start with "may call" off
    # OAuth 2.1 for the MCP endpoint (G2)
    oauth_access_ttl_s: int = 3600
    oauth_refresh_ttl_s: int = 30 * 86400
    oauth_code_ttl_s: int = 300
    oauth_redirect_prefixes: list[str] = field(default_factory=lambda: [
        "https://chatgpt.com/connector_platform_oauth_redirect", "https://chatgpt.com/connector/oauth/"])
    oauth_registration_enabled: bool = True
    oauth_max_clients: int = 25
    # Contacts (G3)
    dante_contacts_access: str = "read_write"   # off | read | read_write
    dante_may_edit_permissions: bool = False
    auto_contacts: bool = False                 # people the assistant adds are allowed at once (auto_contacts.py)
    auto_contacts_per_day: int = 20
    auto_contacts_batch_per_day: int = 200      # people added several at once (add_contacts)
    annotate_sender_contact: bool = True
    default_country_code: str = "1"
    contacts_search_limit: int = 20
    # How Dante introduces himself (v0.16.0): level for new contacts, and days without any conversation
    # before a short, then a full, introduction is needed again.
    introduction_default: str = "full"         # full | short | none
    introduction_full_days: int = 30
    introduction_short_days: int = 7
    # G4: contact status, keywords, approvals, texts
    approval_notify: str = "both"              # text | email | both
    flag_high_action: str = "forward_email"    # forward | forward_email | hold (G5)
    flag_extra_words: list[str] = field(default_factory=list)
    inbound_per_sender_per_hour: int = 20
    # Outgoing rules (John, 2026-12-12; see send_rules.py)
    per_contact_per_day: int = 20
    loop_texts: int = 5
    loop_window_min: int = 10
    loop_pause_min: int = 60
    quiet_hours_enabled: bool = True
    quiet_start: str = "21:00"
    quiet_end: str = "08:00"
    quiet_reply_window_min: int = 60
    quiet_owner_exempt: bool = True
    link_policy: str = "suspicious"
    link_allowlist: list[str] = field(default_factory=list)
    assistant_name: str = "Dante"              # shown everywhere instead of a fixed name
    owner_name: str = "John"                   # the person the assistants work for: {owner} (John, 2026-12-15)
    owner_full_name: str = ""                  # {owner_full}; blank: the same as owner_name (John, 2026-12-15)
    # Appointments (John, 2026-12-15): the assistant books in the owner's calendar with its own connector,
    # for contacts allowed private details; it offers times, never the rules; the owner is told of each.
    scheduling_enabled: bool = False
    scheduling_rules: str = ""
    # Open booking (John, 2026-12-24): anyone may book by text or call, whatever their status or whether they
    # are in the contacts; only Drop (blocked) contacts can't. Replies to them only within the window below.
    scheduling_open: bool = False
    scheduling_open_reply_h: int = 24
    optout_notify_email: bool = True
    balance_warn_below: float = 5.0            # dashboard warning (John, 2026-12-12)
    balance_cache_s: int = 300
    alerts_enabled: bool = True                # G8
    alert_email_to: str = ""                   # blank: the account email
    alert_repeat_h: int = 24
    alert_no_subscription_min: int = 30
    alert_delivery_stuck_min: int = 15
    alert_bad_signatures_per_hour: int = 5
    backup_enabled: bool = True
    backup_hour: int = 3                       # local time
    backup_keep_days: int = 14
    agentline_dashboard_url: str = "https://agentline.cloud/dashboard"   # dashboard "Top up" link
    private_hold: list[str] = field(default_factory=list)    # "value | label" lines (John, 2026-12-12)
    private_block: list[str] = field(default_factory=list)
    dante_private_details: bool = True         # labels + lookup for allowed contacts (John, 2026-12-12)
    trust_hold_outgoing: bool = True           # texts to unknown/low trust contacts need John's approval
    trust_hold_flagged: bool = True            # flagged texts from unknown/low trust contacts are always held
    trust_raise_on_approve: bool = True        # approving a contact raises trust unknown -> normal           # John, 2026-12-12
    approval_email_to: str = ""                # blank: the account email
    optout_keywords: list[str] = field(default_factory=lambda: [
        "STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "OPTOUT", "OPT OUT", "REVOKE"])
    optin_keywords: list[str] = field(default_factory=lambda: [
        "START", "JOIN", "UNSTOP", "SUBSCRIBE", "OPTIN", "OPT IN"])
    msg_optout_confirm: str = "You have been unsubscribed and will no longer receive messages from us."
    msg_restricted: str = ("This number is restricted from this service. If you believe this is in error, "
                           "contact the service owner.")
    msg_approved: str = "You have been approved and can now receive messages from us. Reply STOP to unsubscribe."
    msg_rejected: str = "Your request was not approved."
    msg_dropped: str = "Your request was not approved. This is the only notice you will receive."
    restricted_reply_cooldown_h: int = 24
    admin_notice_texts_per_hour: int = 10
    sms_sends_per_hour: int = 60
    sms_max_attempts: int = 5
    sms_plain_punctuation: bool = True
    sms_split_long: bool = True
    sms_number_parts: bool = False  # John, 2026-12-12: parts go out in order; no (1/2) labels
    sms_part_gap_s: int = 3
    history_visible: str = "active"            # active | everyone
    # The pre-OAuth capability URL /mcp/<token>; switch off once ChatGPT is reconnected with OAuth.
    bind_host: str = "127.0.0.1"
    bind_port: int = 8791
    public_base_url: str = "https://dante.jlssrv.com"
    # Capability token in the MCP URL path: /mcp/<token>. ChatGPT custom MCP
    # servers support OAuth or no-auth only; see docs/PLAN.md section 4.
    # Single principal this bridge serves (one owner, one dot).
    principal: str = "owner"
    agentline_agent_id: str = ""
    agentline_number: str = ""
    # Phase 2: AgentLine webhook HMAC secret (not used in Phase 1).
    agentline_webhook_secret: str = ""
    agentline_signature_header: str = "X-Webhook-Signature"
    # Keep raw AgentLine webhook bodies (contain message text) for format checks; pruned with retention.
    store_raw_webhooks: bool = True
    # Phase 2 is off until John authorizes connecting the AgentLine webhook.
    agentline_webhook_enabled: bool = False
    # Inbound call policy: "off" or "all" (hang up every incoming call). Needs the API key.
    agentline_api_key: str = ""
    subscription_default_ttl_s: int = 30 * 24 * 3600
    subscription_max_ttl_s: int = 30 * 24 * 3600
    max_subscriptions: int = 20
    verification_cache_s: int = 7 * 24 * 3600
    secret_rotation_overlap_s: int = 24 * 3600
    callback_timeout_s: float = 10.0
    # Comma-separated host suffixes callbacks must match; empty = any public host.
    callback_host_allowlist: list[str] = field(default_factory=list)
    max_attempts: int = 12
    backoff_base_s: float = 5.0
    backoff_max_s: float = 3600.0
    event_retention_days: int = 30
    max_request_bytes: int = 256 * 1024
    rate_limit_per_minute: int = 120
    # DEVELOPMENT ONLY: allow http:// and loopback callbacks for local tests.
    dev_allow_local_callbacks: bool = False

    @classmethod
    def load(cls, env_file: str | None = None) -> "Config":
        values: dict[str, str] = {}
        path = env_file or os.environ.get("BRIDGE_ENV_FILE")
        if path and os.path.exists(path):
            values.update(_parse_env_file(path))
        # Process environment overrides the file.
        for k, v in os.environ.items():
            if k.startswith("BRIDGE_"):
                values[k] = v

        def g(key: str, default: str = "") -> str:
            return values.get("BRIDGE_" + key, default)

        db_path = g("DB_PATH", "/var/lib/dante-gateway/bridge.db")
        allow = [h.strip().lower().lstrip(".") for h in g("CALLBACK_HOST_ALLOWLIST").split(",") if h.strip()]
        cfg = cls(
            db_path=db_path,
            backup_dir=g("BACKUP_DIR"),
            database_url=g("DATABASE_URL"),
            moved_to=g("MOVED_TO").rstrip("/"),
            moved_link=g("MOVED_LINK"),
            secret_key=g("SECRET_KEY"),
            data_key=g("DATA_KEY"),
            admin_session_idle_s=int(g("ADMIN_SESSION_IDLE_S", str(30 * 60))),
            admin_session_max_s=int(g("ADMIN_SESSION_MAX_S", str(12 * 3600))),
            login_max_failures=int(g("LOGIN_MAX_FAILURES", "5")),
            login_window_s=int(g("LOGIN_WINDOW_S", str(15 * 60))),
            cookie_secure=_bool(g("COOKIE_SECURE"), True),
            smtp_host=g("SMTP_HOST"),
            smtp_port=int(g("SMTP_PORT", "587") or 587),
            smtp_security=g("SMTP_SECURITY", "starttls").lower(),
            smtp_user=g("SMTP_USER"),
            smtp_password=g("SMTP_PASSWORD"),
            smtp_from=g("SMTP_FROM"),
            smtp_from_name=g("SMTP_FROM_NAME", "{assistant} Gateway"),
            call_email_to=g("CALL_EMAIL_TO"),
            timezone=g("TIMEZONE", "America/Chicago"),
            call_routing=g("CALL_ROUTING", "dante"),
            bind_host=g("BIND_HOST", "127.0.0.1"),
            bind_port=int(g("BIND_PORT", "8791")),
            public_base_url=g("PUBLIC_BASE_URL", "https://dante.jlssrv.com").rstrip("/"),
            principal=g("PRINCIPAL", "owner"),
            agentline_agent_id=g("AGENTLINE_AGENT_ID"),
            agentline_number=g("AGENTLINE_NUMBER"),
            agentline_webhook_secret=g("AGENTLINE_WEBHOOK_SECRET"),
            agentline_signature_header=g("AGENTLINE_SIGNATURE_HEADER", "X-Webhook-Signature"),
            store_raw_webhooks=_bool(g("STORE_RAW_WEBHOOKS"), True),
            agentline_webhook_enabled=_bool(g("AGENTLINE_WEBHOOK_ENABLED"), False),
            agentline_api_key=g("AGENTLINE_API_KEY"),
            subscription_default_ttl_s=int(g("SUB_DEFAULT_TTL_S", str(30 * 24 * 3600))),
            subscription_max_ttl_s=int(g("SUB_MAX_TTL_S", str(30 * 24 * 3600))),
            max_subscriptions=int(g("MAX_SUBSCRIPTIONS", "20")),
            callback_timeout_s=float(g("CALLBACK_TIMEOUT_S", "10")),
            callback_host_allowlist=allow,
            max_attempts=int(g("MAX_ATTEMPTS", "12")),
            backoff_base_s=float(g("BACKOFF_BASE_S", "5")),
            backoff_max_s=float(g("BACKOFF_MAX_S", "3600")),
            event_retention_days=int(g("EVENT_RETENTION_DAYS", "30")),
            max_request_bytes=int(g("MAX_REQUEST_BYTES", str(256 * 1024))),
            rate_limit_per_minute=int(g("RATE_LIMIT_PER_MINUTE", "120")),
            dev_allow_local_callbacks=_bool(g("DEV_ALLOW_LOCAL_CALLBACKS"), False),
        )
        return cfg

    @property
    def db_url(self) -> str:
        from .db import sqlite_url
        return self.database_url or sqlite_url(self.db_path)

    @property
    def app_name(self) -> str:
        return f"{self.assistant_name} Gateway"

    @property
    def owner_full(self) -> str:
        return self.owner_full_name or self.owner_name

    def name(self, text: str) -> str:
        """Fill the three names, all settings: {assistant} (the chat assistant), {voice} (the phone voice) and
        {owner} (the person they work for). John, 2026-12-12 and 2026-12-15: no name is fixed in the code."""
        names = {"assistant": self.assistant_name, "voice": self.voice_name, "owner": self.owner_name,
                 "owner_full": self.owner_full}
        # {{owner}} shows a placeholder itself, e.g. in help that lists the placeholders
        return _NAME_RE.sub(lambda m: "{%s}" % m.group(1) if m.group(1) else names[m.group(2)], text)

    # Where each kind of email goes (v0.25.0): the address set in System settings, else the account
    # email. The older fallbacks after that only matter on an install with no account email yet.
    @property
    def call_to(self) -> str:
        return self.call_email_to or self.account_email

    @property
    def approval_to(self) -> str:
        return self.approval_email_to or self.account_email or self.call_email_to

    @property
    def alert_to(self) -> str:
        return self.alert_email_to or self.account_email or self.approval_email_to or self.call_email_to

    @property
    def smtp_ready(self) -> bool:
        """Mail can be sent (to any address)."""
        # A username without a readable password would only fail to log in, and repeated failures get this
        # server banned by the mail server's fail2ban (happened 2026-12-12 with a restored copy).
        return bool(self.smtp_host and self.smtp_from and not (self.smtp_user and not self.smtp_password))

    @property
    def smtp_configured(self) -> bool:
        """Mail can be sent and there is somewhere to send call messages."""
        return self.smtp_ready and bool(self.call_to)

    def validate_for_serving(self) -> list[str]:
        problems = []
        if self.smtp_security not in ("starttls", "ssl", "none"):
            problems.append("BRIDGE_SMTP_SECURITY must be starttls, ssl or none")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(self.timezone)
        except Exception:
            problems.append(f"BRIDGE_TIMEZONE {self.timezone!r} is not a known time zone")
        if len(self.secret_key) < 32:
            problems.append("BRIDGE_SECRET_KEY must be set (at least 32 random characters)")
        if not self.data_key:
            problems.append("BRIDGE_DATA_KEY must be set (python3 -m agentline_bridge gen-data-key)")
        if self.dev_allow_local_callbacks and self.bind_host not in ("127.0.0.1", "::1", "localhost"):
            problems.append("BRIDGE_DEV_ALLOW_LOCAL_CALLBACKS may only be used with a loopback bind address")
        return problems
