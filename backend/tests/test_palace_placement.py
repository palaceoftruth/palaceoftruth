"""Placement decisions: the score, the Inbox landing, and room reuse.

The old router took the first three title words as a room name, so every note
title became a room. These tests pin the replacement: a title never decides a
room, and a decision below the threshold lands in Inbox instead of inventing one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import palace as palace_service
from app.services.palace import (
    INBOX_ROOM_NAME,
    INBOX_WING_NAME,
    PlacementDecision,
    _decide_placement,
    _infer_room_name,
    _infer_room_stable_key,
    _infer_wing_name,
    _reuse_similar_room,
)


def _item(
    *,
    path: str = "",
    title: str = "",
    tags: list[str] | None = None,
    categories: list[str] | None = None,
    metadata: dict | None = None,
):
    metadata_ = dict(metadata or {})
    metadata_.setdefault("sync_relative_path", path)
    return SimpleNamespace(
        metadata_=metadata_,
        title=title,
        tags=tags or [],
        categories=categories or [],
    )


# --- The Inbox landing ------------------------------------------------------


def test_plain_note_lands_in_inbox_not_a_new_room() -> None:
    decision = _decide_placement(_item(title="Random thought about the garden"))
    assert decision.wing == INBOX_WING_NAME
    assert decision.room == INBOX_ROOM_NAME
    assert decision.confidence == 0.0
    assert decision.is_inbox is True


def test_title_words_no_longer_decide_a_room() -> None:
    decision = _decide_placement(
        _item(title="Quarterly Pricing Strategy Notes For The Launch")
    )
    assert decision.room == INBOX_ROOM_NAME
    assert _infer_room_name(_item(title="Quarterly Pricing Strategy Notes")) == INBOX_ROOM_NAME


def test_thousand_titles_create_zero_rooms_per_title() -> None:
    """The acceptance dry run: a thousand distinct titles, one Inbox room."""
    keys = set()
    for index in range(1000):
        decision = _decide_placement(_item(title=f"Note number {index} about item {index}"))
        keys.add(_infer_room_stable_key(_item(), decision.wing, decision.room))
        assert decision.room == INBOX_ROOM_NAME, decision
    assert keys == {"general:inbox"}


# --- Precedence -------------------------------------------------------------


def test_explicit_placement_wins_over_every_derived_signal() -> None:
    item = _item(
        path="product/pricing/launch.md",
        title="Launch",
        tags=["pricing"],
        metadata={"palace": {"wing": "Founder Notes", "room": "Q1 Planning"}},
    )
    decision = _decide_placement(item)
    assert (decision.wing, decision.room) == ("Founder Notes", "Q1 Planning")
    assert decision.confidence == 1.0
    assert decision.reason == "explicit"


def test_explicit_room_only_fills_the_wing_with_general() -> None:
    decision = _decide_placement(_item(metadata={"palace": {"room": "Backlog"}}))
    assert (decision.wing, decision.room) == (INBOX_WING_NAME, "Backlog")
    assert decision.reason == "explicit"


def test_sync_path_still_wins_over_tags() -> None:
    item = _item(path="product/pricing/launch-note.md", title="x", tags=["security"])
    decision = _decide_placement(item)
    assert (decision.wing, decision.room) == ("Product / Growth", "Pricing")
    assert decision.reason == "sync-path"


def test_canonical_tag_decides_when_there_is_no_path() -> None:
    decision = _decide_placement(_item(title="x", tags=["pricing", "launch"]))
    assert (decision.wing, decision.room) == ("Product / Growth", "Pricing")
    assert decision.reason == "canonical-tag"
    assert decision.confidence == 0.75


def test_a_tag_with_no_wing_match_keeps_the_tag_as_the_room() -> None:
    decision = _decide_placement(_item(title="x", tags=["iron condor"]))
    assert (decision.wing, decision.room) == ("General", "Iron Condor")
    assert decision.reason == "canonical-tag"


def test_scope_is_the_last_derived_signal() -> None:
    item = _item(
        tags=["scope-agent", "agent-orchestrator"],
        metadata={"memory_entry": {"scope": {"type": "agent", "key": "orchestrator"}}},
    )
    decision = _decide_placement(item)
    assert (decision.wing, decision.room) == ("Infra / Code / Agents", "Orchestrator")
    assert decision.reason == "scope"


# --- The threshold ----------------------------------------------------------


def test_a_decision_below_the_threshold_lands_in_inbox() -> None:
    item = _item(
        tags=["scope-agent", "agent-orchestrator"],
        metadata={"memory_entry": {"scope": {"type": "agent", "key": "orchestrator"}}},
    )
    decision = _decide_placement(item, threshold=0.7)
    assert (decision.wing, decision.room) == (INBOX_WING_NAME, INBOX_ROOM_NAME)
    assert decision.reason == "below-threshold:scope"
    assert decision.confidence == 0.65


def test_a_high_confidence_decision_survives_a_high_threshold() -> None:
    item = _item(path="product/pricing/launch-note.md", title="x")
    decision = _decide_placement(item, threshold=0.85)
    assert (decision.wing, decision.room) == ("Product / Growth", "Pricing")


def test_explicit_placement_survives_any_threshold() -> None:
    item = _item(metadata={"palace": {"wing": "Founder Notes", "room": "Journal"}})
    assert _decide_placement(item, threshold=1.0).reason == "explicit"


# --- Room reuse -------------------------------------------------------------


class _SiblingResult:
    def __init__(self, rows) -> None:
        self._rows = rows

    def scalars(self):
        return self._rows


class _ReuseDb:
    def __init__(self, rows) -> None:
        self.rows = rows
        self.added: list = []

    async def execute(self, _statement):
        return _SiblingResult(self.rows)

    def add(self, row) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_near_duplicate_room_is_reused_and_logged() -> None:
    existing = SimpleNamespace(slug="pricing-narrative", id="room-1")
    db = _ReuseDb([existing])
    wing = SimpleNamespace(id="wing-1")
    room = await _reuse_similar_room(
        db, tenant_id="tenant-a", wing=wing, room_name="Pricing Narratives", threshold=0.82
    )
    assert room is existing
    assert len(db.added) == 1
    event = db.added[0]
    assert event.event_type == "room-reuse"
    assert event.payload["matched_slug"] == "pricing-narrative"
    assert event.payload["candidate_slug"] == "pricing-narratives"


@pytest.mark.asyncio
async def test_dissimilar_room_is_not_reused() -> None:
    db = _ReuseDb([SimpleNamespace(slug="pricing-narrative", id="room-1")])
    room = await _reuse_similar_room(
        db, tenant_id="tenant-a", wing=SimpleNamespace(id="w"), room_name="Orchestrator", threshold=0.82
    )
    assert room is None
    assert db.added == []


@pytest.mark.asyncio
async def test_inbox_is_never_a_reuse_target() -> None:
    db = _ReuseDb([SimpleNamespace(slug="inbox", id="room-1")])
    room = await _reuse_similar_room(
        db, tenant_id="tenant-a", wing=SimpleNamespace(id="w"), room_name="Inbox", threshold=0.5
    )
    assert room is None


def test_decision_exposes_the_reason_for_storage() -> None:
    decision = PlacementDecision("General", "Inbox", 0.0, "inbox")
    assert decision.is_inbox is True
    assert palace_service.is_canon_item(SimpleNamespace(source_type="canon", metadata_={})) is True
