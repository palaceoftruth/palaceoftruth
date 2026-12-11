"""Record what placement would do while shadow mode is on.

Revision ID: 080_placement_proposals
Revises: 079_tag_term_placement
Create Date: 2026-12-11

``shadow_mode`` covered tagging only. Placement wrote a real ``RoomMembership``
whether the tenant was in shadow or not, so a "shadow" run still changed what
users saw. This table is where a shadowed placement decision lands instead: one
row per item, replaced on the next decision, holding the wing, room, confidence
and reason the rule produced.

One row per item, not one per run. A proposal is a statement about where the
item should be now, so a newer decision supersedes the older one. That keeps the
table the size of the corpus rather than the size of the run history.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "080_placement_proposals"
down_revision = "079_tag_term_placement"
branch_labels = None
depends_on = None

TABLE = "placement_proposals"


def _enable_rls(table: str) -> None:
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.execute(sa.text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"'))
    op.execute(
        sa.text(
            f"""
        CREATE POLICY tenant_isolation ON "{table}"
        USING (
            current_setting('app.system_access', true) = 'true'
            OR tenant_id = current_setting('app.tenant_id', true)
        )
        WITH CHECK (
            current_setting('app.system_access', true) = 'true'
            OR tenant_id = current_setting('app.tenant_id', true)
        )
        """
        )
    )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column(
            "item_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("wing_name", sa.Text(), nullable=False),
        sa.Column("room_name", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("placement_reason", sa.Text(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("tenant_id", "item_id", name="uq_placement_proposals_item"),
    )
    op.create_index(
        "ix_placement_proposals_tenant_pair",
        TABLE,
        ["tenant_id", "wing_name", "room_name"],
    )
    _enable_rls(TABLE)


def downgrade() -> None:
    op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{TABLE}"'))
    op.drop_index("ix_placement_proposals_tenant_pair", table_name=TABLE)
    op.drop_table(TABLE)