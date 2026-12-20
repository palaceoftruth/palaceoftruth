"""Room merge: move memberships, keep a redirect, refuse the unsafe pairs, unmerge.

A merge must never lose an item or leave a membership pointing at the source
room. These tests pin the plan, the commit, the idempotent repeat, the refusals
(cross-wing, self, published charter, non-active), and the unmerge window.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.models.canon import CanonPage
from app.models.palace import PalaceRoomEvent, PalaceRoomMerge, Room, RoomMembership
from app.schemas.palace import (
    PalaceRoomMergeRequest,
    PalaceRoomMergeResponse,
    PalaceRoomUnmergeResponse,
    PalaceRoomUpdate,
)
from app.services.palace import (
    _plan_room_merge,
    _room_status,
    merge_rooms,
    unmerge_rooms,
    update_room,
)

TENANT = "tenant-a"


class _Rows:
    def __init__(self, rows) -> None:
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class FakeSession:
    def __init__(self, objects=None, *, scalar_results=None, execute_results=None) -> None:
        self.objects = objects or {}
        self.added = []
        self.deleted = []
        self.scalar_results = list(scalar_results or [])
        self.execute_results = list(execute_results or [])

    async def get(self, model, key):
        return self.objects.get((model, key))

    async def scalar(self, _statement):
        if self.scalar_results:
            return self.scalar_results.pop(0)
        return None

    async def execute(self, _statement, _params=None):
        return _Rows(self.execute_results.pop(0) if self.execute_results else [])

    async def delete(self, obj) -> None:
        self.deleted.append(obj)
        key = (type(obj), getattr(obj, "id", None))
        self.objects.pop(key, None)

    def add(self, obj) -> None:
        self.added.append(obj)
        obj_id = getattr(obj, "id", None)
        if obj_id is not None:
            self.objects[(type(obj), obj_id)] = obj

    async def commit(self) -> None:
        return None


def _room(
    *,
    wing_id: uuid.UUID,
    name: str = "Pricing",
    state: str = "active",
    redirect_room_id: uuid.UUID | None = None,
    generation: int = 4,
    stable_key: str | None = None,
) -> Room:
    return Room(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        wing_id=wing_id,
        slug="pricing",
        stable_key=stable_key or "sales:pricing-notes",
        name=name,
        state=state,
        redirect_room_id=redirect_room_id,
        membership_generation=generation,
        closet_generation=generation,
        snapshot_generation=generation,
        tunnel_generation=generation,
    )


def _membership(
    *,
    room_id: uuid.UUID,
    item_id: uuid.UUID | None = None,
    source: str = "auto",
    membership_kind: str = "primary",
    confidence: float = 0.9,
) -> RoomMembership:
    return RoomMembership(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        room_id=room_id,
        item_id=item_id or uuid.uuid4(),
        membership_kind=membership_kind,
        source=source,
        confidence=confidence,
        placement_reason="catalog",
        note=None,
    )


def _merge_session(
    source: Room,
    target: Room,
    *,
    source_memberships: list[RoomMembership],
    target_memberships: list[RoomMembership],
    charter=None,
    active_merge=None,
):
    session = FakeSession({(Room, source.id): source, (Room, target.id): target})
    session.scalar_results = [active_merge, charter]
    session.execute_results = [source_memberships, target_memberships]
    return session


# --- the plan ---------------------------------------------------------------


def test_plan_splits_moved_rows_from_rows_the_target_already_holds() -> None:
    shared_item = uuid.uuid4()
    source_only = uuid.uuid4()
    moved = _membership(room_id=uuid.uuid4(), item_id=shared_item, source="auto")
    target_row = _membership(room_id=uuid.uuid4(), item_id=shared_item, source="auto")
    pinned_ok = _membership(room_id=uuid.uuid4(), item_id=shared_item, source="pinned")

    plan = _plan_room_merge(
        [moved, pinned_ok, _membership(room_id=uuid.uuid4(), item_id=source_only)],
        {(target_row.item_id, target_row.source)},
    )

    assert [m.item_id for m in plan.to_dedupe] == [shared_item]
    assert set(m.item_id for m in plan.to_move) == {shared_item, source_only}
    assert len(plan.to_move) == 2
    assert plan.items_affected == 2


# --- preview ---------------------------------------------------------------


def test_merge_preview_reports_counts_and_changes_nothing() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing, name="Pricing")
    target = _room(wing_id=wing, name="Pricing Notes")
    shared = uuid.uuid4()
    source_memberships = [
        _membership(room_id=source.id, item_id=shared, source="auto", confidence=0.95),
        _membership(room_id=source.id, item_id=uuid.uuid4(), source="auto"),
    ]
    target_memberships = [
        _membership(room_id=target.id, item_id=shared, source="auto", confidence=0.5),
    ]
    session = _merge_session(
        source,
        target,
        source_memberships=source_memberships,
        target_memberships=target_memberships,
    )

    response = asyncio.run(
        merge_rooms(
            session,
            tenant_id=TENANT,
            room_id=source.id,
            body=PalaceRoomMergeRequest(target_room_id=target.id, preview=True),
        )
    )

    assert response.preview is True
    assert response.merge_id is None
    assert response.memberships_to_move == 1
    assert response.memberships_to_dedupe == 1
    assert response.items_affected == 2
    assert response.target_membership_generation == 5
    assert source.state == "active"
    assert source.redirect_room_id is None
    assert target.membership_generation == 4
    assert session.added == []
    assert session.deleted == []
    assert all(m.room_id == source.id for m in source_memberships)


# --- commit ----------------------------------------------------------------


def test_merge_moves_memberships_sets_redirect_and_bumps_target_generation() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing, name="Pricing")
    target = _room(wing_id=wing, name="Pricing Notes")
    stable_key = source.stable_key
    shared = uuid.uuid4()
    moved_row = _membership(room_id=source.id, item_id=uuid.uuid4(), source="auto")
    duplicate = _membership(room_id=source.id, item_id=shared, source="auto", confidence=0.98, membership_kind="primary")
    duplicate.placement_reason = "high-confidence catalog match"
    duplicate.note = "from the merge"
    target_row = _membership(room_id=target.id, item_id=shared, source="auto", confidence=0.4, membership_kind="supporting")
    session = _merge_session(
        source,
        target,
        source_memberships=[moved_row, duplicate],
        target_memberships=[target_row],
    )

    response = asyncio.run(
        merge_rooms(
            session,
            tenant_id=TENANT,
            room_id=source.id,
            body=PalaceRoomMergeRequest(target_room_id=target.id),
        )
    )

    assert response.preview is False
    assert response.idempotent is False
    assert response.merge_id is not None
    assert response.memberships_to_move == 1
    assert response.memberships_to_dedupe == 1
    assert moved_row.room_id == target.id
    assert duplicate in session.deleted
    assert target_row.confidence == 0.98
    assert target_row.placement_reason == "high-confidence catalog match"
    assert target_row.note == "from the merge"
    assert target_row.membership_kind == "primary"
    assert source.state == "merged"
    assert source.redirect_room_id == target.id
    assert source.stable_key == stable_key
    assert target.membership_generation == 5
    merges = [obj for obj in session.added if isinstance(obj, PalaceRoomMerge)]
    assert len(merges) == 1
    merge = merges[0]
    assert merge.state == "active"
    assert merge.source_room_id == source.id
    assert merge.target_room_id == target.id
    assert merge.memberships_moved == 1
    assert merge.memberships_deduped == 1
    assert merge.items_affected == 2
    assert len(merge.membership_snapshot) == 2
    outcomes = sorted(entry["outcome"] for entry in merge.membership_snapshot)
    assert outcomes == ["deduped", "moved"]
    assert merge.expires_at > datetime.now(timezone.utc) + timedelta(days=6)
    events = [obj for obj in session.added if isinstance(obj, PalaceRoomEvent)]
    assert [event.event_type for event in events] == ["merge"]
    assert events[0].room_id == source.id
    assert events[0].payload["target_room_id"] == str(target.id)
    assert events[0].payload["stable_key"] == stable_key


def test_merge_repeat_with_the_same_pair_is_a_noop() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing, state="merged")
    target = _room(wing_id=wing)
    source.redirect_room_id = target.id
    merge = PalaceRoomMerge(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        source_room_id=source.id,
        target_room_id=target.id,
        state="active",
        memberships_moved=2,
        memberships_deduped=1,
        items_affected=3,
        membership_snapshot=[],
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    session = FakeSession({(Room, source.id): source, (Room, target.id): target}, scalar_results=[merge])

    response = asyncio.run(
        merge_rooms(
            session,
            tenant_id=TENANT,
            room_id=source.id,
            body=PalaceRoomMergeRequest(target_room_id=target.id),
        )
    )

    assert response.idempotent is True
    assert response.merge_id == merge.id
    assert response.memberships_to_move == 2
    assert response.memberships_to_dedupe == 1
    assert session.added == []
    assert session.deleted == []
    assert target.membership_generation == 4


# --- refusals ---------------------------------------------------------------


def test_merge_refuses_a_cross_wing_pair_with_422() -> None:
    source = _room(wing_id=uuid.uuid4())
    target = _room(wing_id=uuid.uuid4())
    session = _merge_session(source, target, source_memberships=[], target_memberships=[])

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=target.id),
            )
        )
    assert error.value.status_code == 422
    assert source.state == "active"


def test_merge_refuses_a_room_merged_into_another_target() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing, state="merged")
    target = _room(wing_id=wing)
    other = _room(wing_id=wing)
    source.redirect_room_id = other.id
    merge = PalaceRoomMerge(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        source_room_id=source.id,
        target_room_id=other.id,
        state="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    session = FakeSession(
        {(Room, source.id): source, (Room, target.id): target}, scalar_results=[merge]
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=target.id),
            )
        )
    assert error.value.status_code == 409


def test_merge_refuses_a_source_with_a_published_canon_charter() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing)
    target = _room(wing_id=wing)
    session = FakeSession(
        {(Room, source.id): source, (Room, target.id): target},
        scalar_results=[None, uuid.uuid4()],
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=target.id),
            )
        )
    assert error.value.status_code == 409
    assert "canon charter" in error.value.detail
    assert source.state == "active"


@pytest.mark.parametrize(
    ("source_state", "target_state"),
    [("archived", "active"), ("active", "merged"), ("active", "redirected")],
)
def test_merge_refuses_non_active_rooms_with_422(source_state: str, target_state: str) -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing, state=source_state)
    target = _room(wing_id=wing, state=target_state)
    session = _merge_session(source, target, source_memberships=[], target_memberships=[])

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=target.id),
            )
        )
    assert error.value.status_code == 422


def test_merge_refuses_a_redirected_source_without_an_active_merge() -> None:
    wing = uuid.uuid4()
    other = _room(wing_id=wing)
    source = _room(wing_id=wing, state="merged")
    source.redirect_room_id = other.id
    target = _room(wing_id=wing)
    session = _merge_session(source, target, source_memberships=[], target_memberships=[])

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=target.id),
            )
        )
    assert error.value.status_code == 409


def test_merge_refuses_a_self_merge_with_422() -> None:
    wing = uuid.uuid4()
    room = _room(wing_id=wing)
    session = FakeSession({(Room, room.id): room})
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=room.id,
                body=PalaceRoomMergeRequest(target_room_id=room.id),
            )
        )
    assert error.value.status_code == 422


def test_merge_hides_another_tenant_room_as_404() -> None:
    source = _room(wing_id=uuid.uuid4())
    foreign = _room(wing_id=uuid.uuid4())
    foreign.tenant_id = "tenant-b"
    session = FakeSession({(Room, source.id): source, (Room, foreign.id): foreign})
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            merge_rooms(
                session,
                tenant_id=TENANT,
                room_id=source.id,
                body=PalaceRoomMergeRequest(target_room_id=foreign.id),
            )
        )
    assert error.value.status_code == 404


# --- unmerge ----------------------------------------------------------------


def _merged_pair():
    wing = uuid.uuid4()
    source = _room(wing_id=wing, state="merged", generation=7)
    target = _room(wing_id=wing, name="Pricing Notes", generation=5)
    source.redirect_room_id = target.id
    moved = _membership(room_id=target.id, item_id=uuid.uuid4(), source="auto", confidence=0.75)
    moved.membership_kind = "supporting"
    moved.placement_reason = "merge"
    moved.note = "kept"
    deduped_item = uuid.uuid4()
    duplicate = _membership(room_id=source.id, item_id=deduped_item, source="auto", confidence=0.8)
    snapshot = [
        {
            "membership_id": str(moved.id),
            "item_id": str(moved.item_id),
            "membership_kind": "supporting",
            "source": "auto",
            "confidence": 0.75,
            "placement_reason": "merge",
            "note": "kept",
            "outcome": "moved",
        },
        {
            "membership_id": str(duplicate.id),
            "item_id": str(deduped_item),
            "membership_kind": "primary",
            "source": "auto",
            "confidence": 0.8,
            "placement_reason": "catalog",
            "note": None,
            "outcome": "deduped",
        },
    ]
    merge = PalaceRoomMerge(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        source_room_id=source.id,
        target_room_id=target.id,
        state="active",
        memberships_moved=1,
        memberships_deduped=1,
        items_affected=2,
        membership_snapshot=snapshot,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    session = FakeSession(
        {(Room, source.id): source, (Room, target.id): target, (RoomMembership, moved.id): moved},
        scalar_results=[merge, None],
    )
    return session, source, target, merge, moved, deduped_item


def test_unmerge_restores_moved_and_deduplicated_memberships() -> None:
    session, source, target, merge, moved, deduped_item = _merged_pair()

    response = asyncio.run(unmerge_rooms(session, tenant_id=TENANT, room_id=source.id))

    assert isinstance(response, PalaceRoomUnmergeResponse)
    assert response.memberships_restored == 2
    assert response.memberships_skipped == 0
    assert moved.room_id == source.id
    assert source.state == "active"
    assert source.redirect_room_id is None
    assert source.membership_generation == 8
    assert target.membership_generation == 6
    assert merge.state == "unmerged"
    assert merge.unmerged_at is not None
    recreated = [
        obj for obj in session.added if isinstance(obj, RoomMembership)
    ]
    assert len(recreated) == 1
    assert recreated[0].room_id == source.id
    assert recreated[0].item_id == deduped_item
    assert recreated[0].source == "auto"
    assert recreated[0].confidence == 0.8
    events = [obj for obj in session.added if isinstance(obj, PalaceRoomEvent)]
    assert [event.event_type for event in events] == ["unmerge"]


def test_unmerge_skips_a_moved_membership_removed_since_the_merge() -> None:
    session, source, target, merge, moved, _deduped_item = _merged_pair()
    session.objects.pop((RoomMembership, moved.id))
    session.scalar_results = [merge, None]

    response = asyncio.run(unmerge_rooms(session, tenant_id=TENANT, room_id=source.id))

    assert response.memberships_restored == 1
    assert response.memberships_skipped == 1
    assert source.state == "active"


def test_unmerge_refuses_after_the_retention_window() -> None:
    session, source, target, merge, moved, _deduped_item = _merged_pair()
    merge.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)

    with pytest.raises(HTTPException) as error:
        asyncio.run(unmerge_rooms(session, tenant_id=TENANT, room_id=source.id))
    assert error.value.status_code == 409
    assert "retention window" in error.value.detail
    assert source.state == "merged"
    assert moved.room_id == target.id


def test_unmerge_without_an_active_merge_is_409() -> None:
    wing = uuid.uuid4()
    room = _room(wing_id=wing)
    session = FakeSession({(Room, room.id): room}, scalar_results=[None])
    with pytest.raises(HTTPException) as error:
        asyncio.run(unmerge_rooms(session, tenant_id=TENANT, room_id=room.id))
    assert error.value.status_code == 409


# --- surfaces that must agree ------------------------------------------------


def test_merged_room_status_reads_as_redirected() -> None:
    status = _room_status(3, 3, 3, room_state="merged")
    assert status.status == "redirected"


def test_update_room_refuses_a_merged_room() -> None:
    wing = uuid.uuid4()
    room = _room(wing_id=wing, state="merged")
    session = FakeSession({(Room, room.id): room})
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            update_room(
                session, tenant_id=TENANT, room_id=room.id, body=PalaceRoomUpdate(name="New")
            )
        )
    assert error.value.status_code == 409
    assert "Merged" in error.value.detail
    assert room.name == "Pricing"


def test_merge_response_schema_accepts_a_preview_payload() -> None:
    payload = PalaceRoomMergeResponse(
        preview=True,
        merge_id=None,
        idempotent=False,
        source_room_id=uuid.uuid4(),
        target_room_id=uuid.uuid4(),
        source_room_name="Pricing",
        target_room_name="Pricing Notes",
        memberships_to_move=2,
        memberships_to_dedupe=0,
        items_affected=2,
        target_membership_generation=5,
    )
    assert payload.model_dump()["preview"] is True


# --- HTTP surface ------------------------------------------------------------


def _client(session):
    from app.api.palace import router
    from app.auth import AuthContext, verify_memory_auth
    from app.database import get_db
    from app.mcp_scopes import LEGACY_API_KEY_SCOPES

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    async def override_get_db():
        yield session

    async def override_verify(request: Request):
        request.state.auth_context = AuthContext(
            tenant_id=TENANT,
            auth_mode="api_key",
            subject_id="key-hash",
            token_hash_reference="key-hash",
            scopes=LEGACY_API_KEY_SCOPES,
            capabilities=frozenset(LEGACY_API_KEY_SCOPES),
        )
        request.state.tenant_id = TENANT
        request.state.key_hash = "key-hash"
        request.state.auth_mode = "api_key"
        return "raw-key"

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[verify_memory_auth] = override_verify
    return TestClient(app)


def test_merge_endpoint_returns_the_preview_payload() -> None:
    wing = uuid.uuid4()
    source = _room(wing_id=wing)
    target = _room(wing_id=wing, name="Pricing Notes")
    source_memberships = [_membership(room_id=source.id), _membership(room_id=source.id)]
    session = _merge_session(
        source, target, source_memberships=source_memberships, target_memberships=[]
    )
    client = _client(session)

    response = client.post(
        f"/api/v1/palace/rooms/{source.id}/merge",
        json={"target_room_id": str(target.id), "preview": True},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["preview"] is True
    assert body["source_room_id"] == str(source.id)
    assert body["target_room_id"] == str(target.id)
    assert body["memberships_to_move"] == 2
    assert body["target_membership_generation"] == 5


def test_merge_endpoint_propagates_a_cross_wing_422() -> None:
    source = _room(wing_id=uuid.uuid4())
    target = _room(wing_id=uuid.uuid4(), name="Pricing Notes")
    session = _merge_session(source, target, source_memberships=[], target_memberships=[])
    client = _client(session)

    response = client.post(
        f"/api/v1/palace/rooms/{source.id}/merge",
        json={"target_room_id": str(target.id)},
    )

    assert response.status_code == 422
    assert "wing" in response.json()["detail"]


def test_unmerge_endpoint_reverts_the_active_merge() -> None:
    session, source, target, merge, moved, _deduped_item = _merged_pair()
    client = _client(session)

    response = client.post(f"/api/v1/palace/rooms/{source.id}/unmerge")

    assert response.status_code == 200
    body = response.json()
    assert body["merge_id"] == str(merge.id)
    assert body["memberships_restored"] == 2
    assert source.state == "active"
