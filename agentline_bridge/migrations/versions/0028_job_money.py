"""CRM: a job knows the amount due that was made from it (v0.38.0)

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa


revision = '0028'
down_revision = '0027'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('crm_jobs', sa.Column('money_id', sa.Integer(), nullable=True))
    # Amounts already added with the job's button: same person, name and value, added after the job.
    con, used = op.get_bind(), set()
    for j in con.execute(sa.text("SELECT id, contact_id, name, cents, created_at FROM crm_jobs WHERE cents IS NOT NULL ORDER BY id")).fetchall():
        for m in con.execute(sa.text("SELECT id, what FROM crm_money WHERE contact_id=:c AND kind='due' AND cents=:n AND voided_at IS NULL "
                                     "AND created_at>=:t ORDER BY id"), {"c": j[1], "n": j[3], "t": j[4]}).fetchall():
            if m[0] not in used and (m[1] or "").lower() == j[2].lower():
                used.add(m[0])
                con.execute(sa.text("UPDATE crm_jobs SET money_id=:m WHERE id=:j"), {"m": m[0], "j": j[0]})
                break


def downgrade():
    op.drop_column('crm_jobs', 'money_id')
