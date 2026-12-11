"""Shadow mode must stop placement from writing memberships.

The gap this pins: ``shadow_mode`` was read by tagging and by nothing else, so a
tenant marked as shadow received real ``RoomMembership`` writes from placement.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.models.palace import PlacementProposal, RoomMembership
from app.services import palace as palace_service
from app.services.taxonomy_backfill import BackfillOptions, _backfill_placement

TENANT = "tenant-a"
ROOM_ID = uuid.uuid4()
CATALOG = {"spx-0dte": ("Trading & Markets", "SPX 0DTE")}


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    """Enough of a session for the routing path, with writes recorded."""

    def __init__(self, *, shadow: bool):
        self.shadow = shadow
        self.added: list = []
        self.deleted: list = []

    async def execute(self, _stmt):
        return FakeResult([])

    async def scalar(self, _stmt):
        return None

    async def get(self, model, _pk):
        if model.__name__ == "TenantTaxonomySettings":
            return SimpleNamespace(
                placement_confidence_threshold=0.75,
                room_reuse_similarity_threshold=0.9,
                shadow_mode=self.shadow,
            )
        return None

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def flush(self):
        return None


def _item(*, tags=("spx-0dte",), status="ready", metadata=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        title="An item",
        source_type="note",
        status=status,
        tags=list(tags),
        categories=[],
        metadata_={"sync_relative_path": ""} if metadata is None else metadata,
    )


@pytest.mark.asyncio
async def test_shadow_records_proposal_and_writes_no_membership(monkeypatch):
    called = {"ensure_room": 0}

    async def _forbidden(*args, **kwargs):
        called["ensure_room"] += 1
        raise AssertionError("shadow must not ensure a room")

    monkeypatch.setattr(palace_service, "_ensure_room", _forbidden)

    db = FakeDB(shadow=True)
    affected = await palace_service._apply_room_routing(
        db, tenant_id=TENANT, item=_item(), generation=1, catalog=CATALOG
    )

    assert affected == set()
    assert called["ensure_room"] == 0
    assert not [o for o in db.added if isinstance(o, RoomMembership)]
    proposals = [o for o in db.added if isinstance(o, PlacementProposal)]
    assert len(proposals) == 1
    assert proposals[0].wing_name == "Trading & Markets"
    assert proposals[0].room_name == "SPX 0DTE"
    assert proposals[0].placement_reason == "catalog"


@pytest.mark.asyncio
async def test_shadow_off_writes_membership_and_no_proposal(monkeypatch):
    async def fake_ensure_room(db_arg, *, tenant_id, wing_name, room_name, reuse_threshold):
        return SimpleNamespace(id=ROOM_ID, membership_generation=0)

    monkeypatch.setattr(palace_service, "_ensure_room", fake_ensure_room)

    db = FakeDB(shadow=False)
    affected = await palace_service._apply_room_routing(
        db, tenant_id=TENANT, item=_item(), generation=1, catalog=CATALOG
    )

    assert ROOM_ID in affected
    memberships = [o for o in db.added if isinstance(o, RoomMembership)]
    assert len(memberships) == 1
    assert memberships[0].source == "auto"
    assert memberships[0].room_id == ROOM_ID
    assert not [o for o in db.added if isinstance(o, PlacementProposal)]


@pytest.mark.asyncio
async def test_shadow_keeps_existing_memberships(monkeypatch):
    """A shadowed pass must not delete what is already there."""
    existing = SimpleNamespace(room_id=uuid.uuid4(), source="auto")

    class DB(FakeDB):
        async def execute(self, _stmt):
            return FakeResult([existing])

    db = DB(shadow=True)
    await palace_service._apply_room_routing(
        db, tenant_id=TENANT, item=_item(), generation=1, catalog=CATALOG
    )

    assert db.deleted == []


@pytest.mark.asyncio
async def test_backfill_shadow_records_only():
    db = FakeDB(shadow=True)
    options = BackfillOptions(mode="placement", dry_run=False)

    changed = await _backfill_placement(
        db, item=_item(), options=options, threshold=0.75, catalog=CATALOG, shadow=True
    )

    assert changed is True
    assert not [o for o in db.added if isinstance(o, RoomMembership)]
    proposals = [o for o in db.added if isinstance(o, PlacementProposal)]
    assert len(proposals) == 1
    assert proposals[0].room_name == "SPX 0DTE"


@pytest.mark.asyncio
async def test_backfill_without_shadow_writes_membership(monkeypatch):
    async def fake_ensure_room(db_arg, *, tenant_id, wing_name, room_name):
        return SimpleNamespace(id=ROOM_ID)

    monkeypatch.setattr("app.services.taxonomy_backfill._ensure_room", fake_ensure_room)

    db = FakeDB(shadow=False)
    options = BackfillOptions(mode="placement", dry_run=False)
    await _backfill_placement(
        db, item=_item(), options=options, threshold=0.75, catalog=CATALOG, shadow=False
    )

    assert [o for o in db.added if isinstance(o, RoomMembership)]
    assert not [o for o in db.added if isinstance(o, PlacementProposal)]


@pytest.mark.asyncio
async def test_placement_settings_reports_shadow_flag():
    db = FakeDB(shadow=True)
    settings = await palace_service._placement_settings(db, TENANT)
    assert settings.shadow is True
    assert settings.confidence == 0.75
    assert settings.reuse == 0.9


@pytest.mark.asyncio
async def test_placement_settings_default_to_live_without_a_row():
    class NoRow(FakeDB):
        async def get(self, model, _pk):
            return None

    settings = await palace_service._placement_settings(NoRow(shadow=True), TENANT)
    assert settings.shadow is False
    assert settings.confidence == palace_service.DEFAULT_PLACEMENT_CONFIDENCE_THRESHOLD