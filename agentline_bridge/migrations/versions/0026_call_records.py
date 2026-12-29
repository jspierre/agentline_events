"""Complete call records for the CRM, and indexes for keeping conversations for years (v0.36.0)

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-28
"""
import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = '0026'
down_revision = '0025'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('crm_calls',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('call_id', sa.String(length=80), nullable=False),
    sa.Column('direction', sa.String(length=10), nullable=False),
    sa.Column('number', sa.String(length=40), nullable=True),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('seconds', sa.BigInteger(), nullable=True),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('transcript_json', sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('call_id', name='crm_calls_call')
    )
    op.create_index('crm_calls_at', 'crm_calls', ['at'])
    op.create_index('events_name_received', 'events', ['name', 'received_at'])
    op.create_index('sms_outbox_sent', 'sms_outbox', ['kind', 'sent_at'])
    # Calls that were only emailed to the owner: their words are still in the raw webhook records (kept 30 days).
    con = op.get_bind()
    seen = set()
    for r in con.execute(sa.text("SELECT received_at, raw_body FROM webhook_receipts WHERE event_type='call.completed' AND "
                                 "outcome IN ('emailed', 'routed_email') AND raw_body IS NOT NULL ORDER BY id")).fetchall():
        try:
            env = json.loads(r[1])
            p = {**env, **(env.get("payload") or {})}
            cid = str(p["call_id"])[:80]
            turns = [{"role": str(t.get("role") or "unknown")[:20], "text": str(t.get("text") or t.get("content") or "")}
                     for t in p.get("transcript") or [] if isinstance(t, dict)]
            secs = p.get("duration_seconds")
            row = {"c": cid, "n": str(p.get("from_number") or p.get("from") or "")[:40] or None, "a": r[0],
                   "s": int(secs) if isinstance(secs, (int, float)) else None,
                   "m": p["summary"] if isinstance(p.get("summary"), str) else None, "t": json.dumps(turns, ensure_ascii=False)}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if cid in seen or str(p.get("direction") or "inbound").lower() != "inbound":
            continue
        seen.add(cid)
        con.execute(sa.text("INSERT INTO crm_calls(call_id, direction, number, at, seconds, summary, transcript_json) VALUES "
                            "(:c, 'inbound', :n, :a, :s, :m, :t)"), row)


def downgrade():
    op.drop_index('sms_outbox_sent', table_name='sms_outbox')
    op.drop_index('events_name_received', table_name='events')
    op.drop_table('crm_calls')
