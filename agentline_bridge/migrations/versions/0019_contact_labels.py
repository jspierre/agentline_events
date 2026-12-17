"""contacts: map stored labels onto the fixed lists (v0.26.0, John 2026-12-17)

Phones: mobile, home, work, fax, other. Emails: home, work, secondary, other. Addresses: home, work,
deliveries, other. Dates: birthday, anniversary, spouse birthday, other. Data only; no schema change.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-17
"""
import json

from alembic import op
import sqlalchemy as sa

from agentline_bridge.contacts import normalize_label


revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    for pid, kind, label in conn.execute(sa.text("SELECT id, kind, label FROM contact_points")).fetchall():
        new = normalize_label(kind, label)
        if new != label:
            conn.execute(sa.text("UPDATE contact_points SET label=:l WHERE id=:i"), {"l": new, "i": pid})
    for cid, addrs, dates in conn.execute(sa.text("SELECT id, addresses_json, dates_json FROM contacts")).fetchall():
        a, d = json.loads(addrs or "[]"), json.loads(dates or "[]")
        a2 = [{**x, "label": normalize_label("address", x.get("label"))} for x in a]
        d2 = [{**x, "label": normalize_label("date", x.get("label")) or "other"} for x in d]
        if a2 != a or d2 != d:
            conn.execute(sa.text("UPDATE contacts SET addresses_json=:a, dates_json=:d WHERE id=:i"),
                         {"a": json.dumps(a2), "d": json.dumps(d2), "i": cid})


def downgrade():
    pass  # the old labels were free text; the mapped ones are still valid labels
