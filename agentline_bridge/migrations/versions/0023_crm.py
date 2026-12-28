"""CRM step 1: name parts, business/personal, what to call people; phones that may open the CRM (v0.33.0)

Existing names are split into parts as a guess; name_checked stays off so the CRM asks the owner to look once.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None

NEW = (('title', 20), ('first_name', 60), ('last_name', 80), ('suffix', 20), ('kind', 8), ('call_style', 8), ('say_as', 80))
FLAGS = ('is_company', 'keep_typed', 'name_checked')


def upgrade():
    with op.batch_alter_table('contacts', schema=None) as b:
        for name, size in NEW:
            b.add_column(sa.Column(name, sa.String(length=size), nullable=True))
        for name in FLAGS:
            b.add_column(sa.Column(name, sa.Boolean(), nullable=False, server_default='0'))
    with op.batch_alter_table('contact_grants', schema=None) as b:
        b.add_column(sa.Column('batch', sa.Boolean(), nullable=False, server_default='0'))
    op.create_table('crm_passkeys',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('credential_hash', sa.String(length=64), nullable=False),
    sa.Column('credential_id', sa.Text(), nullable=False),
    sa.Column('public_key', sa.Text(), nullable=False),
    sa.Column('sign_count', sa.BigInteger(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('last_used_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('credential_hash', name='crm_passkeys_cred')
    )
    op.create_table('crm_links',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.BigInteger(), nullable=False),
    sa.Column('expires_at', sa.BigInteger(), nullable=False),
    sa.Column('used_at', sa.BigInteger(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_hash', name='crm_links_token')
    )
    from agentline_bridge import tidy
    db = op.get_bind()
    for cid, name in db.execute(sa.text("SELECT id, name FROM contacts")).fetchall():
        p = tidy.split(name)
        company = tidy.looks_like_company(name)
        if company:
            p = dict.fromkeys(p)
        db.execute(sa.text("UPDATE contacts SET title=:t, first_name=:f, last_name=:l, suffix=:s, is_company=:c "
                           "WHERE id=:id"),
                   {"t": p["title"], "f": (p["first_name"] or "")[:60] or None, "l": (p["last_name"] or "")[:80] or None,
                    "s": p["suffix"], "c": company, "id": cid})


def downgrade():
    op.drop_table('crm_links')
    op.drop_table('crm_passkeys')
    with op.batch_alter_table('contact_grants', schema=None) as b:
        b.drop_column('batch')
    with op.batch_alter_table('contacts', schema=None) as b:
        for name in FLAGS:
            b.drop_column(name)
        for name, _ in NEW:
            b.drop_column(name)
