from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

import app.models  # noqa: F401
from app.database import Base
from app.models.palace import RoomMembership, TagAlias, TagTerm, TenantTaxonomySettings
from app.pipelines.base import stable_merge_tags
from app.services import taxonomy

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "alembic" / "versions" / "076_taxonomy_catalog.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("taxonomy_catalog_migration", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "value",
    ["pricing", "10-delta put", "0dte spx", "  Doc-Site  ", "site:simon_willison"],
)
def test_term_key_matches_item_tag_normalization(value: str) -> None:
    """The key must equal what stable_merge_tags already writes to items.tags."""
    expected = stable_merge_tags([value])[0]
    assert taxonomy.normalize_term_key(value) == expected


def test_term_key_preserves_internal_spaces() -> None:
    """Slugifying would break the join with existing multi-word tags."""
    assert taxonomy.normalize_term_key("10-delta put") == "10-delta put"


def test_term_key_is_bounded() -> None:
    long_value = "a" * 400
    assert len(taxonomy.normalize_term_key(long_value)) == taxonomy.MAX_TERM_KEY_LENGTH


@pytest.mark.parametrize("value", ["", "   ", "\n\t"])
def test_term_key_rejects_blank_input(value: str) -> None:
    with pytest.raises(ValueError):
        taxonomy.normalize_term_key_or_raise(value)


def test_inbox_stable_key_is_reserved_general_inbox() -> None:
    assert taxonomy.INBOX_STABLE_KEY == "general:inbox"
    assert taxonomy.inbox_stable_key() == "general:inbox"
    assert taxonomy.inbox_stable_key(wing_name="General", room_slug="inbox") == "general:inbox"


@pytest.mark.parametrize(
    ("wing", "room"),
    [
        ("General", "Inbox"),
        ("AI & Agents", "Coding Agents"),
        ("S&P 500", "Volatility"),
        ("Infrastructure & Ops", "Kubernetes"),
        ("Research & Reference", "Papers"),
    ],
)
def test_inbox_stable_key_matches_room_inference(wing: str, room: str) -> None:
    """A named key must equal the key the room inference would actually create.

    Punctuation is dropped and tokens are capped, so a plain space-to-hyphen
    replacement produces keys that match no room.
    """
    from typing import cast

    from app.models.item import Item
    from app.services.palace import _infer_room_stable_key

    # The inference ignores its first argument; only the two names matter.
    assert taxonomy.inbox_stable_key(wing_name=wing, room_slug=room) == _infer_room_stable_key(
        cast(Item, None), wing, room
    )


def test_merged_into_fk_restricts_delete() -> None:
    """Deleting a merge target must be refused by the FK, not by the check constraint.

    ``ck_tag_terms_merge_shape`` requires ``merged_into_id`` to be non-null while
    ``status = 'merged'``, so ``ON DELETE SET NULL`` would turn a delete into a
    check violation. The FK must refuse the delete instead.
    """
    fk = next(iter(TagTerm.__table__.c["merged_into_id"].foreign_keys))
    assert fk.ondelete == "RESTRICT"


def test_tag_term_declares_merge_shape_constraints() -> None:
    table = TagTerm.__table__
    names = {constraint.name for constraint in table.constraints}
    assert "uq_tag_terms_tenant_kind_key" in names
    assert "ck_tag_terms_kind" in names
    assert "ck_tag_terms_status" in names
    assert "ck_tag_terms_merge_shape" in names
    assert "ck_tag_terms_merge_not_self" in names
    assert "merged_into_id" in table.c


def test_tag_alias_unique_per_tenant() -> None:
    table = TagAlias.__table__
    names = {constraint.name for constraint in table.constraints}
    assert "uq_tag_aliases_tenant_alias" in names
    assert "term_id" in table.c


def test_taxonomy_settings_defaults_are_dark_and_bounded() -> None:
    table = TenantTaxonomySettings.__table__
    assert table.c["enabled"].server_default.arg == "false"
    assert table.c["inbox_room_stable_key"].server_default.arg == "general:inbox"
    assert table.primary_key.columns.keys() == ["tenant_id"]
    names = {constraint.name for constraint in table.constraints}
    assert "ck_tenant_taxonomy_settings_confidence" in names
    assert "ck_tenant_taxonomy_settings_reuse" in names


def test_room_membership_keeps_placement_reason() -> None:
    assert "placement_reason" in RoomMembership.__table__.c
    assert RoomMembership.__table__.c["placement_reason"].nullable is True


def test_migration_is_the_single_head_and_covers_every_new_tenant_table() -> None:
    migration = _load_migration()
    tenant_models = {
        table.name for table in Base.metadata.tables.values() if "tenant_id" in table.c
    }
    assert migration.revision == "076_taxonomy_catalog"
    assert migration.down_revision == "075_canon_push_webhooks"
    assert set(migration.TENANT_TABLES) <= tenant_models
    assert set(migration.TENANT_TABLES) == {"tag_terms", "tag_aliases", "tenant_taxonomy_settings"}


def test_migration_enables_forced_rls_and_has_a_real_downgrade() -> None:
    source = MIGRATION.read_text()
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "current_setting('app.tenant_id', true)" in source
    assert "tenant_erasure_states" in source
    assert 'ondelete="RESTRICT"' in source
    assert "def downgrade" in source
    downgrade = source.split("def downgrade", 1)[1]
    assert "drop_column(\"room_memberships\"" in downgrade
    assert "drop_table(\"tag_aliases\")" in downgrade
    assert "drop_table(\"tag_terms\")" in downgrade
    assert "drop_table(\"tenant_taxonomy_settings\")" in downgrade
