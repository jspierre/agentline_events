"""delete saved values of settings removed in v0.15.3

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-12
"""
from alembic import op
import sqlalchemy as sa


revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None

RETIRED = ("legacy_token_url_enabled", "log_message_bodies", "hangup_inbound_calls", "hangup_attempts",
           "hangup_timeout_s")


def upgrade():
    settings = sa.table("settings", sa.column("name", sa.String))
    op.execute(settings.delete().where(settings.c.name.in_(RETIRED)))


def downgrade():
    pass  # the values only mattered to settings that no longer exist
