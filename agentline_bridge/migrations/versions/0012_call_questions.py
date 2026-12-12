"""call questions

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-12 16:08:30.739892
"""
from alembic import op
import sqlalchemy as sa


revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('call_questions',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('call_id', sa.String(length=80), nullable=False),
    sa.Column('turn_id', sa.String(length=80), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('deadline_at', sa.BigInteger(), nullable=False),
    sa.Column('expires_at', sa.BigInteger(), nullable=False),
    sa.Column('from_number', sa.String(length=20), nullable=True),
    sa.Column('contact_id', sa.String(length=32), nullable=True),
    sa.Column('mode', sa.String(length=12), nullable=False),
    sa.Column('route_reason', sa.String(length=24), nullable=False),
    sa.Column('risk', sa.String(length=8), nullable=True),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('outcome', sa.String(length=16), nullable=True),
    sa.Column('ask', sa.Text(), nullable=True),
    sa.Column('reply_text', sa.Text(), nullable=True),
    sa.Column('answer', sa.Text(), nullable=True),
    sa.Column('event_id', sa.String(length=64), nullable=True),
    sa.Column('claimed_at', sa.BigInteger(), nullable=True),
    sa.Column('answered_at', sa.BigInteger(), nullable=True),
    sa.Column('settled_at', sa.BigInteger(), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('http_status', sa.Integer(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('call_id', 'turn_id', name='call_questions_turn')
    )
    with op.batch_alter_table('call_questions', schema=None) as batch_op:
        batch_op.create_index('call_questions_created', ['created_at'], unique=False)
        batch_op.create_index('call_questions_due', ['status', 'deadline_at'], unique=False)

    op.create_table('live_calls',
    sa.Column('call_id', sa.String(length=80), nullable=False),
    sa.Column('from_number', sa.String(length=20), nullable=False),
    sa.Column('started_at', sa.BigInteger(), nullable=False),
    sa.PrimaryKeyConstraint('call_id')
    )


def downgrade():
    op.drop_table('live_calls')
    with op.batch_alter_table('call_questions', schema=None) as batch_op:
        batch_op.drop_index('call_questions_due')
        batch_op.drop_index('call_questions_created')

    op.drop_table('call_questions')
