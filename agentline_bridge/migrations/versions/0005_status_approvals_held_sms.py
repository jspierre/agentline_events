"""status approvals held sms

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12 11:41:57.483531
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():

    op.create_table('approval_requests',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('code', sa.String(length=8), nullable=False),
    sa.Column('reason', sa.String(length=16), nullable=False),
    sa.Column('messaged_in', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('notified_text_at', sa.BigInteger(), nullable=True),
    sa.Column('notified_email_at', sa.BigInteger(), nullable=True),
    sa.Column('resolved_at', sa.BigInteger(), nullable=True),
    sa.Column('resolution', sa.String(length=16), nullable=True),
    sa.Column('resolved_by', sa.String(length=80), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('approval_requests', schema=None) as batch_op:
        batch_op.create_index('approval_requests_code', ['code', 'resolved_at'], unique=False)
        batch_op.create_index('approval_requests_open', ['contact_id', 'resolved_at'], unique=False)

    op.create_table('held_messages',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('direction', sa.String(length=4), nullable=False),
    sa.Column('provider_event_id', sa.String(length=191), nullable=True),
    sa.Column('payload_json', sa.Text().with_variant(mysql.MEDIUMTEXT(), 'mysql'), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('released_at', sa.BigInteger(), nullable=True),
    sa.Column('discarded_at', sa.BigInteger(), nullable=True),
    sa.Column('outcome', sa.String(length=32), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.create_index('held_messages_contact', ['contact_id', 'released_at', 'discarded_at'], unique=False)

    op.create_table('sms_outbox',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('dedup_key', sa.String(length=191), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=True),
    sa.Column('to_number', sa.String(length=20), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('next_attempt_at', sa.BigInteger(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('sent_at', sa.BigInteger(), nullable=True),
    sa.Column('provider_message_id', sa.String(length=64), nullable=True),
    sa.Column('http_status', sa.Integer(), nullable=True),
    sa.Column('last_error', sa.String(length=255), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('dedup_key', name='sms_outbox_dedup')
    )
    with op.batch_alter_table('sms_outbox', schema=None) as batch_op:
        batch_op.create_index('sms_outbox_due', ['status', 'next_attempt_at'], unique=False)
        batch_op.create_index('sms_outbox_to', ['to_number', 'kind', 'created_at'], unique=False)

    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('status', sa.String(length=8), server_default='active', nullable=False))




def downgrade():

    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.drop_column('status')

    with op.batch_alter_table('sms_outbox', schema=None) as batch_op:
        batch_op.drop_index('sms_outbox_to')
        batch_op.drop_index('sms_outbox_due')

    op.drop_table('sms_outbox')
    with op.batch_alter_table('held_messages', schema=None) as batch_op:
        batch_op.drop_index('held_messages_contact')

    op.drop_table('held_messages')
    with op.batch_alter_table('approval_requests', schema=None) as batch_op:
        batch_op.drop_index('approval_requests_open')
        batch_op.drop_index('approval_requests_code')

    op.drop_table('approval_requests')

