"""Add the tenant tag catalog, aliases, taxonomy settings, and placement reason.

Revision ID: 076_taxonomy_catalog
Revises: 075_canon_push_webhooks
Create Date: 2026-12-05

A term row is the authority for a tag's display label, status and merge target.
``items.tags`` keeps storing the term key, so the GIN index and every retrieval
query stay unchanged.

The tenant switch follows the ``memory_scope_profiles`` precedent: one row per
tenant, read at request time, not a process environment variable. Both new
tables are tenant-owned, so ``app/enforce_tenant_rls.py`` must list them and
this revision must be named in ``REQUIRED_ALEMBIC_REVISION``.

The ``status`` and ``kind`` literals are repeated here rather than imported from
``app.models.palace`` on purpose: a migration must keep applying the values that
existed when it was written.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "076_taxonomy_catalog"
down_revision = "075_canon_push_webhooks"
branch_labels = None
depends_on = None


TENANT_TABLES = ("tag_terms", "tag_aliases", "tenant_taxonomy_settings")

TERM_KIND_SQL = "kind IN ('tag', 'category')"
TERM_STATUS_SQL = "status IN ('active', 'deprecated', 'merged')"


def _enable_rls(table: str) -> None:
    """Enable forced RLS with the same policy body as revision 067 and 072."""
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.execute(sa.text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"'))
    op.execute(sa.text(f'''
        CREATE POLICY tenant_isolation ON "{table}"
        USING (
            current_setting('app.system_access', true) = 'true'
            OR tenant_id = current_setting('app.tenant_id', true)
        )
        WITH CHECK (
            (
                current_setting('app.system_access', true) = 'true'
                OR tenant_id = current_setting('app.tenant_id', true)
            )
            AND NOT EXISTS (
                SELECT 1 FROM tenant_erasure_states AS erasure
                WHERE erasure.subject_tenant_id = tenant_id
            )
        )
    '''))


def _disable_rls(table: str) -> None:
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}"'))
    op.execute(sa.text(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY'))


def upgrade() -> None:
    op.create_table(
        "tag_terms",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="tag"),
        sa.Column("term_key", sa.String(160), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("merged_into_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
        # RESTRICT, not SET NULL: ck_tag_terms_merge_shape below requires
        # merged_into_id to be non-null whenever status is 'merged', so nulling
        # the child on delete would violate that check and fail the delete with a
        # confusing constraint error. A term that others merged into is retired
        # with status='deprecated', never deleted.
        sa.ForeignKeyConstraint(
            ["merged_into_id"],
            ["tag_terms.id"],
            name="fk_tag_terms_merged_into",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "kind",
            "term_key",
            name="uq_tag_terms_tenant_kind_key",
        ),
        sa.CheckConstraint(TERM_KIND_SQL, name="ck_tag_terms_kind"),
        sa.CheckConstraint(TERM_STATUS_SQL, name="ck_tag_terms_status"),
        sa.CheckConstraint(
            "(status = 'merged') = (merged_into_id IS NOT NULL)",
            name="ck_tag_terms_merge_shape",
        ),
        sa.CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id",
            name="ck_tag_terms_merge_not_self",
        ),
    )
    op.create_index("ix_tag_terms_tenant_status", "tag_terms", ["tenant_id", "status"])

    op.create_table(
        "tag_aliases",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("term_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alias_key", sa.String(160), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["term_id"],
            ["tag_terms.id"],
            name="fk_tag_aliases_term",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "alias_key",
            name="uq_tag_aliases_tenant_alias",
        ),
    )
    op.create_index("ix_tag_aliases_tenant_term", "tag_aliases", ["tenant_id", "term_id"])

    op.create_table(
        "tenant_taxonomy_settings",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "placement_confidence_threshold",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.6"),
        ),
        sa.Column(
            "room_reuse_similarity_threshold",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.82"),
        ),
        sa.Column(
            "inbox_room_stable_key",
            sa.Text(),
            nullable=False,
            server_default="general:inbox",
        ),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(
            "placement_confidence_threshold >= 0 AND placement_confidence_threshold <= 1",
            name="ck_tenant_taxonomy_settings_confidence",
        ),
        sa.CheckConstraint(
            "room_reuse_similarity_threshold >= 0 AND room_reuse_similarity_threshold <= 1",
            name="ck_tenant_taxonomy_settings_reuse",
        ),
    )

    for table in TENANT_TABLES:
        _enable_rls(table)

    op.add_column(
        "room_memberships",
        sa.Column("placement_reason", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("room_memberships", "placement_reason")

    for table in reversed(TENANT_TABLES):
        _disable_rls(table)

    op.drop_index("ix_tag_aliases_tenant_term", table_name="tag_aliases")
    op.drop_table("tag_aliases")
    op.drop_index("ix_tag_terms_tenant_status", table_name="tag_terms")
    op.drop_table("tag_terms")
    op.drop_table("tenant_taxonomy_settings")
