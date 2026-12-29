"""CRM step 3: amounts due and payments, with the history of every change (v0.35.0)

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0025'
down_revision = '0024'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('crm_money',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('contact_id', sa.String(length=32), nullable=False),
    sa.Column('kind', sa.String(length=4), nullable=False),
    sa.Column('cents', sa.BigInteger(), nullable=False),
    sa.Column('what', sa.String(length=200), nullable=True),
    sa.Column('day', sa.String(length=10), nullable=False),
    sa.Column('due', sa.String(length=10), nullable=True),
    sa.Column('invoice', sa.String(length=40), nullable=True),
    sa.Column('method', sa.String(length=10), nullable=True),
    sa.Column('once', sa.String(length=32), nullable=True),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('created_by', sa.String(length=80), nullable=False),
    sa.Column('voided_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('once', name='crm_money_once')
    )
    op.create_index('crm_money_contact', 'crm_money', ['contact_id', 'day'])
    op.create_index('crm_money_day', 'crm_money', ['kind', 'day'])
    op.create_table('crm_money_changes',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('money_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.BigInteger(), nullable=False),
    sa.Column('by_whom', sa.String(length=80), nullable=False),
    sa.Column('action', sa.String(length=8), nullable=False),
    sa.Column('was_json', sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('crm_money_changes_entry', 'crm_money_changes', ['money_id', 'id'])


def downgrade():
    op.drop_table('crm_money_changes')
    op.drop_table('crm_money')
