"""Database schema (SQLAlchemy Core). Alembic migrations are generated from this.

Works on MySQL 8 (production) and SQLite (development and tests). Backups and restores cover exactly the tables named
here, so a table that only a migration knows is not backed up (tests/test_schema.py checks that none is).
"""

from __future__ import annotations

from sqlalchemy import (BigInteger, Boolean, Column, Index, Integer, LargeBinary, MetaData, String, Table, Text,
                        UniqueConstraint)
from sqlalchemy.dialects import mysql

metadata = MetaData()

# MySQL TEXT/BLOB stop at 64 KiB; event bodies may reach 256 KiB.
BigText = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")
BigBlob = LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql")
Ts = BigInteger  # unix seconds

subscriptions = Table(
    "subscriptions", metadata,
    Column("id", String(64), primary_key=True),
    Column("principal", String(128), nullable=False),
    Column("name", String(64), nullable=False),
    Column("arguments_json", Text, nullable=False),
    Column("url", String(2048), nullable=False),
    Column("secret", String(255), nullable=False),
    Column("prev_secret", String(255)),
    Column("prev_secret_until", Ts),
    Column("created_at", Ts, nullable=False),
    Column("refreshed_at", Ts, nullable=False),
    Column("expires_at", Ts),
    Column("status", String(16), nullable=False, server_default="active"),
    Column("last_delivery_at", Ts),
    Column("last_error", String(255)),
    Column("failed_since", Ts),
    Index("subscriptions_name", "name", "status"),
)

verifications = Table(
    "verifications", metadata,
    Column("principal", String(128), primary_key=True),
    Column("url_hash", String(64), primary_key=True),   # sha256 of url (URLs exceed index limits)
    Column("url", String(2048), nullable=False),
    Column("verified_at", Ts, nullable=False),
)

events = Table(
    "events", metadata,
    Column("event_id", String(64), primary_key=True),
    Column("source", String(32), nullable=False),
    Column("provider_event_id", String(191)),
    Column("name", String(64), nullable=False),
    Column("occurred_at", String(40), nullable=False),
    Column("data_json", BigText, nullable=False),
    Column("received_at", Ts, nullable=False),
    UniqueConstraint("source", "provider_event_id", name="events_provider"),
    Index("events_name_received", "name", "received_at"),
)

deliveries = Table(
    "deliveries", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String(64), nullable=False),
    Column("subscription_id", String(64), nullable=False),
    Column("body", BigBlob, nullable=False),
    Column("status", String(16), nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("next_attempt_at", Ts, nullable=False),
    Column("last_status", Integer),
    Column("last_error", String(255)),
    Column("created_at", Ts, nullable=False),
    Column("delivered_at", Ts),
    UniqueConstraint("event_id", "subscription_id", name="deliveries_event_sub"),
    Index("deliveries_due", "status", "next_attempt_at"),
)

webhook_receipts = Table(
    "webhook_receipts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("received_at", Ts, nullable=False),
    Column("event_type", String(64)),
    Column("provider_event_id", String(191)),
    Column("signature_ok", Boolean, nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("remote", String(64)),
    Column("raw_body", BigText),
    Column("sender", String(20)),                           # sms sender, for the per-sender rate limit (G5)
    Index("webhook_receipts_time", "received_at"),
    Index("webhook_receipts_sender", "sender", "received_at"),
    Index("webhook_receipts_provider", "provider_event_id"),
)

call_hangups = Table(
    "call_hangups", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("call_id", String(64), nullable=False),
    Column("caller", String(32)),
    Column("received_at", Ts, nullable=False),
    Column("finished_at", Ts, nullable=False),
    Column("outcome", String(16), nullable=False),
    Column("http_status", Integer),
    Column("error", String(64)),
    Column("attempts", Integer, nullable=False),
    Index("call_hangups_time", "received_at"),
)

# --- Gateway (G1) ---------------------------------------------------------

admin_users = Table(
    "admin_users", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", String(255), nullable=False),
    Column("totp_secret_enc", Text),            # Fernet-encrypted with BRIDGE_DATA_KEY
    Column("totp_confirmed", Boolean, nullable=False, server_default="0"),
    Column("totp_last_step", BigInteger),        # replay protection for TOTP codes
    Column("session_version", Integer, nullable=False, server_default="1"),
    Column("created_at", Ts, nullable=False),
    Column("last_login_at", Ts),
    Column("disabled", Boolean, nullable=False, server_default="0"),
    # Account email (v0.25.0). The owner's (first enabled admin's) is the default for every
    # notification address in System settings. A change is confirmed by a link sent to the new address.
    Column("email", String(254)),
    Column("email_verified_at", Ts),
    Column("email_pending", String(254)),
    Column("email_token_hash", String(64)),     # sha256 of the link token; the token itself isn't stored
    Column("email_token_expires", Ts),
    Column("email_token_sent_at", Ts),
)

login_attempts = Table(
    "login_attempts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", Ts, nullable=False),
    Column("ip", String(64), nullable=False),
    Column("username", String(64)),
    Column("stage", String(16), nullable=False),   # password | totp
    Column("success", Boolean, nullable=False),
    Index("login_attempts_ip", "ip", "at"),
)

audit_log = Table(
    "audit_log", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", Ts, nullable=False),
    Column("actor", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("detail", Text),
    Column("ip", String(64)),
    Index("audit_log_time", "at"),
)

worker_heartbeat = Table(
    "worker_heartbeat", metadata,
    Column("name", String(32), primary_key=True),
    Column("beat_at", Ts, nullable=False),
    Column("pid", Integer),
)

# --- Call routing to email (migration 0002) -------------------------------
settings = Table(
    "settings", metadata,
    Column("name", String(64), primary_key=True),
    Column("value", Text, nullable=False),
    Column("updated_at", Ts, nullable=False),
    Column("updated_by", String(64)),
)

email_outbox = Table(
    "email_outbox", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("dedup_key", String(191), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("to_addr", String(255), nullable=False),
    Column("subject", String(255), nullable=False),
    Column("body", BigText, nullable=False),
    Column("status", String(16), nullable=False),  # pending | sent | dead
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("next_attempt_at", Ts, nullable=False),
    Column("last_error", String(255)),
    Column("created_at", Ts, nullable=False),
    Column("sent_at", Ts),
    UniqueConstraint("dedup_key", name="email_outbox_dedup"),
    Index("email_outbox_due", "status", "next_attempt_at"),
)

# --- OAuth 2.1 (G2, migration 0003) ----------------------------------------
oauth_clients = Table(
    "oauth_clients", metadata,
    Column("client_id", String(64), primary_key=True),
    Column("client_secret_hash", String(64)),          # sha256 hex; NULL for public clients
    Column("client_name", String(128), nullable=False),
    Column("redirect_uris", Text, nullable=False),     # JSON list
    Column("token_auth_method", String(32), nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("created_ip", String(64)),
    Column("last_used_at", Ts),
    Column("revoked_at", Ts),
)

oauth_codes = Table(
    "oauth_codes", metadata,
    Column("code_hash", String(64), primary_key=True),
    Column("client_id", String(64), nullable=False),
    Column("user_id", Integer, nullable=False),
    Column("redirect_uri", Text, nullable=False),
    Column("code_challenge", String(128), nullable=False),
    Column("resource", String(255), nullable=False),
    Column("scope", String(255), nullable=False),
    Column("expires_at", Ts, nullable=False),
    Column("used_at", Ts),
)

oauth_tokens = Table(
    "oauth_tokens", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("token_hash", String(64), nullable=False),
    Column("kind", String(8), nullable=False),         # access | refresh
    Column("family_id", String(64), nullable=False),   # one per authorization; rotation stays in the family
    Column("client_id", String(64), nullable=False),
    Column("user_id", Integer, nullable=False),
    Column("scope", String(255), nullable=False),
    Column("resource", String(255), nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("expires_at", Ts, nullable=False),
    Column("used_at", Ts),                             # refresh tokens: when rotated
    Column("revoked_at", Ts),
    Column("last_used_at", Ts),
    UniqueConstraint("token_hash", name="oauth_tokens_hash"),
    Index("oauth_tokens_family", "family_id"),
    Index("oauth_tokens_client", "client_id"),
)

# --- Contacts (G3, migration 0004) -------------------------------------------
# Kept only on this server (John, 2026-12-12): never synced to AgentLine.
contacts = Table(
    "contacts", metadata,
    Column("id", String(32), primary_key=True),          # ct_...
    Column("name", String(120), nullable=False),
    # The parts of a person's name (v0.33.0). `name` stays the full name, put together from them.
    Column("title", String(20)),                         # Mr., Ms., Dr.
    Column("first_name", String(60)),
    Column("last_name", String(80)),
    Column("suffix", String(20)),
    Column("is_company", Boolean, nullable=False, server_default="0"),   # a business with no person
    Column("kind", String(8)),                           # business | personal | both
    Column("call_style", String(8)),                     # first | title | custom (nickname); NULL: nickname or first
    Column("say_as", String(80)),                        # how the phone voice says that name
    Column("keep_typed", Boolean, nullable=False, server_default="0"),   # no automatic capitals (tidy.py)
    Column("name_checked", Boolean, nullable=False, server_default="0"),
    Column("nickname", String(80)),
    Column("organisation", String(120)),
    Column("relationship", String(80)),
    Column("preferred_channel", String(8), nullable=False, server_default="any"),
    Column("tags_json", Text, nullable=False),             # JSON list of strings
    Column("addresses_json", Text, nullable=False),        # JSON list of {label, street, city, region, postal_code, country}
    Column("dates_json", Text, nullable=False),            # JSON list of {label, date: YYYY-MM-DD or --MM-DD, note}
    Column("user_notes", Text),                            # John's; Dante reads, never writes
    Column("agent_notes", Text),                           # Dante's; John may edit
    Column("instructions", Text),                          # John's instructions to Dante about this person
    Column("voice_notes", Text),                           # G6: John's; the phone voice sees them (contact facts)
    Column("voice_notes_error", String(255)),
    Column("may_text", Boolean, nullable=False, server_default="1"),
    Column("may_call", Boolean, nullable=False, server_default="0"),   # new contacts: off (John, 2026-12-15)
    Column("may_share_private", Boolean, nullable=False, server_default="0"),
    Column("trust_level", String(8), nullable=False, server_default="normal"),
    Column("is_owner", Boolean, nullable=False, server_default="0"),  # at most one; set by John only
    Column("status", String(8), nullable=False, server_default="active"),  # active|pending|reject|drop|opt_out
    # How Dante should introduce himself (v0.16.0): full|short|none|never. The gateway recalculates it from
    # last_conversation_at unless it's "never" or John set it by hand since the last conversation.
    Column("introduction_needed", String(8), nullable=False, server_default="full"),
    Column("introduction_manual", Boolean, nullable=False, server_default="0"),
    Column("last_conversation_at", Ts),                    # last text either way or incoming call
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("updated_at", Ts, nullable=False),
    Column("updated_by", String(80), nullable=False),
    Column("archived_at", Ts),
    # Clients (v0.34.0)
    Column("stage", String(10)),                           # lead | quoted | active | past | supplier | other
    Column("source", String(10)),                          # how they found the owner: referral | website | repeat | other
    Column("source_note", String(120)),                    # who referred them
    Column("website", String(200)),
    Column("merged_into", String(32)),                     # archived because it was the same person as this one
    Column("own_json", Text),                              # {"1": "..."}: the owner's own fields, by slot (crm_fields)
    Index("contacts_name", "name"),
)

contact_points = Table(
    "contact_points", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("kind", String(8), nullable=False),            # phone | email
    Column("value", String(254), nullable=False),         # E.164 phone or lower-case email
    Column("label", String(40)),
    Column("position", Integer, nullable=False, server_default="0"),
    Index("contact_points_value", "kind", "value"),
    Index("contact_points_contact", "contact_id"),
)

crm_notes = Table(                                           # dated notes about a person (clients.py)
    "crm_notes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("body", Text, nullable=False),
    Column("pinned", Boolean, nullable=False, server_default="0"),
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("updated_at", Ts, nullable=False),
    Column("deleted_at", Ts),
    Index("crm_notes_contact", "contact_id", "created_at"),
)

crm_followups = Table(
    "crm_followups", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("what", String(200), nullable=False),
    Column("due", String(10), nullable=False),             # YYYY-MM-DD, in the owner's time zone
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("reminded_at", Ts),
    Column("done_at", Ts),
    Column("done_by", String(80)),
    Column("removed_at", Ts),
    Index("crm_followups_contact", "contact_id"),
    Index("crm_followups_due", "done_at", "due"),
)

crm_activity = Table(                                        # one line per call, text and appointment, without the words
    "crm_activity", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("akey", String(191), nullable=False),           # where it came from: ev:, call:, oc:, sms:, appt:
    Column("contact_id", String(32)),
    Column("number", String(20)),
    Column("kind", String(12), nullable=False),            # call_in | call_out | text_in | text_out | booking
    Column("at", Ts, nullable=False),
    Column("outcome", String(16)),
    Column("seconds", Ts),                                 # length of a call; for a booking, when it starts
    Column("ref", String(64)),                             # the event with the words, while it lasts
    Column("title", String(120)),                          # bookings only
    UniqueConstraint("akey", name="crm_activity_key"),
    Index("crm_activity_contact", "contact_id", "at"),
    Index("crm_activity_number", "number", "at"),
    Index("crm_activity_at", "at"),
)

crm_calls = Table(                                           # each finished call whole, for the owner (clients.keep_call)
    "crm_calls", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("call_id", String(80), nullable=False),
    Column("direction", String(10), nullable=False),       # inbound | outbound
    Column("number", String(40)),
    Column("at", Ts, nullable=False),
    Column("seconds", Ts),
    Column("summary", Text),
    Column("transcript_json", BigText, nullable=False),
    UniqueConstraint("call_id", name="crm_calls_call"),
    Index("crm_calls_at", "at"),
)

crm_money = Table(                                           # amounts due and payments (money.py)
    "crm_money", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("kind", String(4), nullable=False),             # due | paid
    Column("cents", Ts, nullable=False),
    Column("what", String(200)),
    Column("day", String(10), nullable=False),
    Column("due", String(10)),
    Column("invoice", String(40)),
    Column("method", String(10)),
    Column("once", String(32)),                            # stops the same form being saved twice
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("voided_at", Ts),
    UniqueConstraint("once", name="crm_money_once"),
    Index("crm_money_contact", "contact_id", "day"),
    Index("crm_money_day", "kind", "day"),
)

crm_jobs = Table(                                            # several projects for one client (jobs.py)
    "crm_jobs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("name", String(120), nullable=False),
    Column("cents", Ts),                                   # what it is worth, if known
    Column("status", String(16), nullable=False),          # quoted | agreed | in_progress | done | not_going_ahead
    Column("due", String(10)),
    Column("note", Text),
    Column("once", String(32)),
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("updated_at", Ts, nullable=False),
    Column("removed_at", Ts),
    UniqueConstraint("once", name="crm_jobs_once"),
    Column("money_id", Integer),                           # the amount due made from it; it counts while that isn't voided
    Index("crm_jobs_contact", "contact_id", "status"),
    Index("crm_jobs_status", "status", "due"),
)

crm_job_changes = Table(                                     # each status a job had, for the activity list
    "crm_job_changes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", Integer, nullable=False),
    Column("at", Ts, nullable=False),
    Column("by_whom", String(80), nullable=False),
    Column("status", String(16), nullable=False),
    Index("crm_job_changes_job", "job_id", "at"),
)

crm_files = Table(                                           # photos and files; the contents are on disk (files.py)
    "crm_files", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("job_id", Integer),
    Column("disk_name", String(48), nullable=False),          # its random name on disk
    Column("name", String(200), nullable=False),           # what it was called on the phone
    Column("mime", String(40)),                            # image/...: a photo that can be shown; empty: download only
    Column("size", Ts, nullable=False),
    Column("thumb", Boolean, nullable=False),
    Column("caption", String(200)),
    Column("once", String(32)),
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(80), nullable=False),
    Column("removed_at", Ts),
    UniqueConstraint("disk_name", name="crm_files_disk_name"),
    UniqueConstraint("once", name="crm_files_once"),
    Index("crm_files_contact", "contact_id", "created_at"),
    Index("crm_files_job", "job_id"),
    Index("crm_files_removed", "removed_at"),
)

crm_fields = Table(                                          # names of the owner's own fields, slots 1 to 5
    "crm_fields", metadata,
    Column("slot", Integer, primary_key=True, autoincrement=False),
    Column("name", String(40), nullable=False),
)

crm_money_changes = Table(                                   # what an entry said before each change
    "crm_money_changes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("money_id", Integer, nullable=False),
    Column("at", Ts, nullable=False),
    Column("by_whom", String(80), nullable=False),
    Column("action", String(8), nullable=False),
    Column("was_json", Text, nullable=False),
    Index("crm_money_changes_entry", "money_id", "id"),
)

crm_not_same = Table(                                        # pairs the owner said are different people
    "crm_not_same", metadata,
    Column("a", String(32), primary_key=True),
    Column("b", String(32), primary_key=True),
)

contact_changes = Table(
    "contact_changes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("at", Ts, nullable=False),
    Column("actor", String(80), nullable=False),          # "dante" or "admin:<username>"
    Column("action", String(16), nullable=False),         # create | update | note | merge | archive | restore
    Column("changes_json", BigText, nullable=False),      # {field: [before, after]}
    Index("contact_changes_contact", "contact_id", "at"),
)


# --- G4: approvals, held messages, SMS outbox (migration 0005) --------------------
approval_requests = Table(
    "approval_requests", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("code", String(8), nullable=False),
    Column("reason", String(16), nullable=False),          # join | inbound | outbound
    Column("messaged_in", Boolean, nullable=False),        # the person texted us (gets the result notice)
    Column("created_at", Ts, nullable=False),
    Column("notified_text_at", Ts),
    Column("notified_email_at", Ts),
    Column("resolved_at", Ts),
    Column("resolution", String(16)),                       # approved | reject | drop | opt_out | superseded
    Column("resolved_by", String(80)),
    Index("approval_requests_open", "contact_id", "resolved_at"),
    Index("approval_requests_code", "code", "resolved_at"),
)

held_messages = Table(
    "held_messages", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("direction", String(4), nullable=False),        # in | out
    Column("provider_event_id", String(191)),               # inbound: AgentLine event id
    Column("payload_json", BigText, nullable=False),       # inbound: {name, data, occurred}; outbound: {to, body}
    Column("created_at", Ts, nullable=False),
    Column("released_at", Ts),
    Column("discarded_at", Ts),
    Column("outcome", String(32)),
    Column("reason", String(16)),                           # NULL: contact approval (G4) | flagged (G5) | outgoing
    Column("code", String(8)),                              # outgoing: John's approval code for this one text
    Column("why", String(255)),                             # outgoing: why it was held (labels only, no values)
    Index("held_messages_contact", "contact_id", "released_at", "discarded_at"),
)

sms_outbox = Table(
    "sms_outbox", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("dedup_key", String(191), nullable=False),
    Column("kind", String(24), nullable=False),            # dante | optout_confirm | restricted | approved | rejected | dropped | admin_notice | admin_reply
    Column("contact_id", String(32)),
    Column("to_number", String(20), nullable=False),
    Column("body", Text, nullable=False),
    Column("status", String(12), nullable=False),          # pending | sent | failed | dead
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("next_attempt_at", Ts, nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("sent_at", Ts),
    Column("provider_message_id", String(64)),
    Column("http_status", Integer),
    Column("last_error", String(255)),
    # A long text the gateway split itself (v0.8.2): parts go out in order, each after the one before is sent.
    Column("group_key", String(191)),
    Column("part", Integer),
    Column("parts", Integer),
    Column("segments", Integer),                           # as AgentLine reports it
    Column("cost", String(12)),                            # USD, as AgentLine reports it
    UniqueConstraint("dedup_key", name="sms_outbox_dedup"),
    Index("sms_outbox_due", "status", "next_attempt_at"),
    Index("sms_outbox_to", "to_number", "kind", "created_at"),
    Index("sms_outbox_group", "group_key", "part"),
    Index("sms_outbox_sent", "kind", "sent_at"),
)


call_scripts = Table(                                        # G6: versions of the phone voice's script
    "call_scripts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("version", Integer, nullable=False, unique=True),
    Column("initial_greeting", Text),
    Column("system_prompt", Text),
    Column("voicemail_message", Text),
    Column("note", String(255)),
    Column("source", String(16), nullable=False),          # imported | panel | rollback
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(64), nullable=False),
)

send_pauses = Table(                                         # loop protection (send_rules.py)
    "send_pauses", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("number", String(20), nullable=False),
    Column("contact_id", String(32)),
    Column("reason", String(32), nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("until_at", Ts, nullable=False),
    Column("lifted_at", Ts),
    Column("lifted_by", String(64)),
    Index("send_pauses_number", "number", "until_at"),
)

contact_grants = Table(                                      # automatic contacts (auto_contacts.py)
    "contact_grants", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32), nullable=False),
    Column("code", String(8), nullable=False),             # the owner replies NO <code> to undo
    Column("added", Boolean, nullable=False, server_default="0"),
    Column("batch", Boolean, nullable=False, server_default="0"),   # added with others: one code for all
    Column("before_json", Text, nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("undone_at", Ts),
    Column("undone_by", String(64)),
    Index("contact_grants_code", "code", "created_at"),
    Index("contact_grants_created", "created_at"),
)

crm_passkeys = Table(                                        # phones that open the CRM by fingerprint (passkeys.py)
    "crm_passkeys", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, nullable=False),
    Column("credential_hash", String(64), nullable=False),
    Column("credential_id", Text, nullable=False),         # base64url
    Column("public_key", Text, nullable=False),            # base64url
    Column("sign_count", BigInteger, nullable=False),
    Column("name", String(80), nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("last_used_at", Ts),
    UniqueConstraint("credential_hash", name="crm_passkeys_cred"),
)

crm_links = Table(                                           # one-time links that add a phone
    "crm_links", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, nullable=False),
    Column("token_hash", String(64), nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("expires_at", Ts, nullable=False),
    Column("used_at", Ts),
    UniqueConstraint("token_hash", name="crm_links_token"),
)

alerts = Table(
    "alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("akey", String(64), nullable=False),            # see alerts.TITLES
    Column("title", String(255), nullable=False),
    Column("detail", Text),
    Column("first_seen", Ts, nullable=False),
    Column("last_sent", Ts),
    Column("resolved_at", Ts),
    Index("alerts_open", "akey", "resolved_at"),
)

call_questions = Table(                                      # questions the phone voice asks mid-call (call_questions.py)
    "call_questions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("call_id", String(80), nullable=False),
    Column("turn_id", String(80), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("created_at", Ts, nullable=False),
    Column("deadline_at", Ts, nullable=False),             # fall back to the fixed reply from here
    Column("expires_at", Ts, nullable=False),              # AgentLine stops listening
    Column("from_number", String(20)),
    Column("contact_id", String(32)),
    Column("mode", String(12), nullable=False),            # reply | assistant
    Column("route_reason", String(24), nullable=False),    # assistant | reply | not_allowed | flagged | ...
    Column("risk", String(8)),
    Column("status", String(12), nullable=False),          # waiting | ready | pushing | done | failed
    Column("outcome", String(16)),                         # reply | answer | declined | refused | timeout | ...
    Column("ask", Text),
    Column("reply_text", Text),                            # what the voice is given
    Column("answer", Text),                                # the assistant's answer as given
    Column("event_id", String(64)),
    Column("claimed_at", Ts),
    Column("answered_at", Ts),
    Column("settled_at", Ts),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("http_status", Integer),
    Column("holds", Integer, nullable=False, server_default="0"),   # "still working" holds said so far
    UniqueConstraint("call_id", "turn_id", name="call_questions_turn"),
    Index("call_questions_due", "status", "deadline_at"),
    Index("call_questions_created", "created_at"),
)

live_calls = Table(                                          # caller of a call in progress (call.utterance has no number)
    "live_calls", metadata,
    Column("call_id", String(80), primary_key=True),
    Column("from_number", String(20), nullable=False),
    Column("started_at", Ts, nullable=False),
)

# --- Outgoing calls (John, 2026-12-15; outgoing_calls.py) ------------------------------------------------

outgoing_call_scripts = Table(                               # versions of the instructions for calls Dante places
    "outgoing_call_scripts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("version", Integer, nullable=False, unique=True),
    Column("system_prompt", Text, nullable=False),
    Column("note", String(255)),
    Column("source", String(16), nullable=False),          # default | panel | rollback
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(64), nullable=False),
)

question_call_scripts = Table(                               # versions of the instructions for quick-question calls
    "question_call_scripts", metadata,                       # (v0.27.0: no names, the voice just asks the question)
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("version", Integer, nullable=False, unique=True),
    Column("system_prompt", Text, nullable=False),
    Column("note", String(255)),
    Column("source", String(16), nullable=False),          # default | panel | rollback
    Column("created_at", Ts, nullable=False),
    Column("created_by", String(64), nullable=False),
)

outgoing_calls = Table(                                      # one call Dante asked for, with all its tries
    "outgoing_calls", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", String(32)),                       # NULL until a bare number is approved (always, quick questions)
    Column("to_number", String(20), nullable=False),
    Column("kind", String(16), nullable=False, server_default="person"),  # person | question (v0.27.0)
    Column("contact_name", String(120)),                    # a bare number: the name Dante gave, for the new contact
    Column("purpose", String(255), nullable=False),
    Column("brief", Text),
    Column("language", String(16)),
    # held | approved | dialling | in_call | retry_wait | done | declined | expired | refused | canceled | failed
    Column("status", String(16), nullable=False),
    Column("result", String(16)),                           # answered | voicemail | no_answer | busy | failed
    Column("hold_reasons", String(255)),                    # comma-separated: approval_needed, unknown_number, ...
    Column("code", String(8)),                              # John's approval code for this call
    Column("decided_at", Ts),
    Column("decided_by", String(80)),
    Column("tries", Integer, nullable=False, server_default="0"),
    Column("next_try_at", Ts),
    Column("expires_at", Ts),                               # held: when the request lapses
    Column("script_version", Integer),
    Column("cost_cents", Integer, nullable=False, server_default="0"),
    Column("result_detail", String(255)),                   # AgentLine's reason (e.g. "reached voicemail")
    Column("fact_until", Ts),                               # return-call note on the number at AgentLine until
    Column("created_at", Ts, nullable=False),
    Column("updated_at", Ts, nullable=False),
    Index("outgoing_calls_due", "status", "next_try_at"),
    Index("outgoing_calls_fact", "fact_until"),
    Index("outgoing_calls_contact", "contact_id", "created_at"),
    Index("outgoing_calls_created", "created_at"),
)

outgoing_call_tries = Table(                                 # each dial of an outgoing call
    "outgoing_call_tries", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("outgoing_call_id", Integer, nullable=False),
    Column("try_no", Integer, nullable=False),
    Column("call_id", String(80)),                          # AgentLine's call id
    Column("started_at", Ts, nullable=False),
    Column("ended_at", Ts),
    Column("status", String(16), nullable=False),           # dialling | in_progress | answered | voicemail | no_answer | busy | failed
    Column("duration_s", Integer),
    Column("cost_cents", Integer),
    Column("http_status", Integer),
    Column("error", String(255)),
    Index("outgoing_call_tries_call", "outgoing_call_id", "try_no"),
    Index("outgoing_call_tries_call_id", "call_id"),
)
