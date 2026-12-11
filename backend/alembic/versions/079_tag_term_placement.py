"""Store the catalog wing and room on each term.

Revision ID: 079_tag_term_placement
Revises: 078_taxonomy_backfill_runs
Create Date: 2026-12-10

The imported vocabulary already names a wing and a room for every term, but
``tag_terms`` had nowhere to keep them, so the import dropped the pair and
placement fell back to copying the first tag into a room name. That made rooms
called ``Ibm``, ``Tlt`` and ``Tsla``, and it added 200 rooms for 409 items
against a catalog of 94.

Two nullable columns fix the data loss without rewriting any existing row. A
term with no pair is still valid, it just cannot place an item on its own, and
placement sends such an item to the Inbox instead of inventing a room.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "079_tag_term_placement"
down_revision = "078_taxonomy_backfill_runs"
branch_labels = None
depends_on = None

TABLE = "tag_terms"


def upgrade() -> None:
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.add_column(TABLE, sa.Column("wing_name", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("room_name", sa.Text(), nullable=True))
    # Placement reads the whole map for a tenant once per index run, so the
    # lookup is by tenant and only over rows that can place something.
    op.create_index(
        "ix_tag_terms_tenant_placement",
        TABLE,
        ["tenant_id"],
        unique=False,
        postgresql_where=sa.text("wing_name IS NOT NULL AND room_name IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_tag_terms_tenant_placement", table_name=TABLE)
    op.drop_column(TABLE, "room_name")
    op.drop_column(TABLE, "wing_name")