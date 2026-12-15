"""outgoing calls: script versions, calls, tries; new contacts start with may_call off

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-15

Existing contacts keep their may_call value (John, 2026-12-15: they were set on purpose). The column's
default for new rows becomes off. The first script version is written by the gateway on first use.
"""
from alembic import op
import sqlalchemy as sa


revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('outgoing_call_scripts',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('system_prompt', sa.Text(), nullable=False),
    sa.Column('note', sa.String(length=255), nullable=True),
    sa.Column('source', sa.String(length=16), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=64), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('version')
    )
    op.create_table('outgoing_calls',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=True),
    sa.Column('to_number', sa.String(length=20), nullable=False),
    sa.Column('purpose', sa.String(length=255), nullable=False),
    sa.Column('brief', sa.Text(), nullable=True),
    sa.Column('language', sa.String(length=16), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('result', sa.String(length=16), nullable=True),
    sa.Column('hold_reasons', sa.String(length=255), nullable=True),
    sa.Column('code', sa.String(length=8), nullable=True),
    sa.Column('decided_at', sa.BigInteger(), nullable=True),
    sa.Column('decided_by', sa.String(length=80), nullable=True),
    sa.Column('tries', sa.Integer(), server_default='0', nullable=False),
    sa.Column('next_try_at', sa.BigInteger(), nullable=True),
    sa.Column('expires_at', sa.BigInteger(), nullable=True),
    sa.Column('script_version', sa.Integer(), nullable=True),
    sa.Column('cost_cents', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('updated_at', sa.BigInteger(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.create_index('outgoing_calls_contact', ['contact_id', 'created_at'], unique=False)
        batch_op.create_index('outgoing_calls_created', ['created_at'], unique=False)
        batch_op.create_index('outgoing_calls_due', ['status', 'next_try_at'], unique=False)
    op.create_table('outgoing_call_tries',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('outgoing_call_id', sa.Integer(), nullable=False),
    sa.Column('try_no', sa.Integer(), nullable=False),
    sa.Column('call_id', sa.String(length=80), nullable=True),
    sa.Column('started_at', sa.BigInteger(), nullable=False),
    sa.Column('ended_at', sa.BigInteger(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('duration_s', sa.Integer(), nullable=True),
    sa.Column('cost_cents', sa.Integer(), nullable=True),
    sa.Column('http_status', sa.Integer(), nullable=True),
    sa.Column('error', sa.String(length=255), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('outgoing_call_tries', schema=None) as batch_op:
        batch_op.create_index('outgoing_call_tries_call', ['outgoing_call_id', 'try_no'], unique=False)
        batch_op.create_index('outgoing_call_tries_call_id', ['call_id'], unique=False)
    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.alter_column('may_call', existing_type=sa.Boolean(), existing_nullable=False,
                              server_default='0')


def downgrade():
    with op.batch_alter_table('contacts', schema=None) as batch_op:
        batch_op.alter_column('may_call', existing_type=sa.Boolean(), existing_nullable=False,
                              server_default='1')
    with op.batch_alter_table('outgoing_call_tries', schema=None) as batch_op:
        batch_op.drop_index('outgoing_call_tries_call_id')
        batch_op.drop_index('outgoing_call_tries_call')
    op.drop_table('outgoing_call_tries')
    with op.batch_alter_table('outgoing_calls', schema=None) as batch_op:
        batch_op.drop_index('outgoing_calls_due')
        batch_op.drop_index('outgoing_calls_created')
        batch_op.drop_index('outgoing_calls_contact')
    op.drop_table('outgoing_calls')
    op.drop_table('outgoing_call_scripts')
