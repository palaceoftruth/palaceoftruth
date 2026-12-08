"""Add the tenant shadow-mode switch for constrained tagging.

Revision ID: 077_taxonomy_shadow_mode
Revises: 076_taxonomy_catalog
Create Date: 2026-12-08

Shadow mode stages the rollout: the model's free tags stay on the item, and the
constrained set is recorded beside them in ``items.metadata.taxonomy`` so the
match rate can be read before ranking changes. Default true, because a tenant
that switches the catalog on should see the comparison before it changes search.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "077_taxonomy_shadow_mode"
down_revision = "076_taxonomy_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_taxonomy_settings",
        sa.Column(
            "shadow_mode",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_taxonomy_settings", "shadow_mode")
