"""introduction_needed on contacts

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-13

Adds the introduction level and the last-conversation time, fills the time in from the history still
kept (texts in, Dante's texts out, incoming calls), and sets the owner contact to "never". The worker
works out full/short/none from the times within a minute of starting.
"""
import json

from alembic import op
import sqlalchemy as sa


revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('introduction_needed', sa.String(length=8), server_default='full',
                                      nullable=False))
        batch_op.add_column(sa.Column('introduction_manual', sa.Boolean(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('last_conversation_at', sa.BigInteger(), nullable=True))
    conn = op.get_bind()
    by_phone = {}
    for r in conn.execute(sa.text("SELECT contact_id, value FROM contact_points WHERE kind='phone'")):
        by_phone.setdefault(r[1], []).append(r[0])
    last = {}

    def seen(contact_ids, at):
        for cid in contact_ids:
            if at and at > last.get(cid, 0):
                last[cid] = int(at)

    for name, data, at in conn.execute(sa.text(
            "SELECT name, data_json, received_at FROM events WHERE name IN ('sms.received', 'call.received')")):
        try:
            d = json.loads(data)
        except ValueError:
            continue
        if d.get("synthetic") or (name == "call.received" and d.get("direction") == "outbound"):
            continue
        seen(by_phone.get(d.get("from"), []), at)
    for sender, at in conn.execute(sa.text(
            "SELECT sender, received_at FROM webhook_receipts WHERE event_type='sms.received' AND sender IS NOT NULL")):
        seen(by_phone.get(sender, []), at)
    for cid, to, at in conn.execute(sa.text(
            "SELECT contact_id, to_number, sent_at FROM sms_outbox WHERE kind='dante' AND status='sent'")):
        seen([cid] if cid else by_phone.get(to, []), at)
    for cid, at in last.items():
        conn.execute(sa.text("UPDATE contacts SET last_conversation_at=:at WHERE id=:id"), {"at": at, "id": cid})
    conn.execute(sa.text("UPDATE contacts SET introduction_needed='never' WHERE is_owner=:t"), {"t": True})


def downgrade():
    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.drop_column('last_conversation_at')
        batch_op.drop_column('introduction_manual')
        batch_op.drop_column('introduction_needed')
