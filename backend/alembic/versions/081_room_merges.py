"""Record room merges so a merge can be reverted inside its retention window.

Revision ID: 081_room_merges
Revises: 080_placement_proposals
Create Date: 2026-12-19

Rooms carried redirect and lineage columns but nothing wrote them, so two
duplicate rooms could never be folded together. A merge moves the source
room's memberships to the target, points the source at the target through
``redirect_room_id`` and sets the source state to ``merged``. This table keeps
the merge itself: the pair, the state, when the window closes, and a snapshot
of each source membership so an unmerge can put the rows back.

One active merge per source room is enforced by a partial unique index, so a
repeated call with the same pair is a no-op rather than a second move.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "081_room_merges"
down_revision = "080_placement_proposals"
branch_labels = None
depends_on = None

TABLE = "palace_room_merges"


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
            "source_room_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("rooms.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_room_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("rooms.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.String(length=20), nullable=False, server_default="active"),
        sa.Column("memberships_moved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("memberships_deduped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_affected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "membership_snapshot",
            sa.dialects.postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "merged_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("unmerged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('active', 'unmerged')", name="ck_palace_room_merges_state"),
    )
    op.create_index(
        "uq_palace_room_merges_active_source",
        TABLE,
        ["tenant_id", "source_room_id"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )
    op.create_index(
        "ix_palace_room_merges_tenant_target",
        TABLE,
        ["tenant_id", "target_room_id"],
    )
    _enable_rls(TABLE)


def downgrade() -> None:
    op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{TABLE}"'))
    op.drop_index("ix_palace_room_merges_tenant_target", table_name=TABLE)
    op.drop_index("uq_palace_room_merges_active_source", table_name=TABLE)
    op.drop_table(TABLE)
