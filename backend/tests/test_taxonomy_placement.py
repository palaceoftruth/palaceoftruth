"""Placement must resolve a term through the catalog, not copy the tag.

The regression these tests pin: ``_tag_room_name`` returned the first semantic
tag title-cased, so ``ibm`` became the room ``Ibm`` and 409 tagged items would
have created 200 new rooms against a catalog of 94.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.palace import _catalog_room_for, _decide_placement
from app.services.taxonomy import INBOX_ROOM_NAME, INBOX_WING_NAME


def _item(*, tags: list[str], categories: list[str] | None = None, path: str = ""):
    metadata_ = {"sync_relative_path": path}
    return SimpleNamespace(
        metadata_=metadata_,
        title="An item",
        tags=tags,
        categories=categories or [],
    )


CATALOG = {
    "spx-0dte": ("Trading & Markets", "SPX 0DTE"),
    "iron-condor": ("Trading & Markets", "Iron Condor"),
}


def test_catalog_term_places_item_in_its_room() -> None:
    decision = _decide_placement(_item(tags=["spx-0dte"]), catalog=CATALOG)
    assert decision.wing == "Trading & Markets"
    assert decision.room == "SPX 0DTE"
    assert decision.reason == "catalog"
    assert decision.confidence == 0.85


def test_unknown_tag_with_catalog_goes_to_inbox() -> None:
    decision = _decide_placement(_item(tags=["ibm"]), catalog=CATALOG)
    assert decision.wing == INBOX_WING_NAME
    assert decision.room == INBOX_ROOM_NAME
    assert "no-catalog-match" in decision.reason


def test_first_matching_tag_decides_the_room() -> None:
    decision = _decide_placement(_item(tags=["ibm", "iron-condor"]), catalog=CATALOG)
    assert decision.room == "Iron Condor"


def test_categories_are_consulted_after_tags() -> None:
    decision = _decide_placement(_item(tags=["ibm"], categories=["spx-0dte"]), catalog=CATALOG)
    assert decision.room == "SPX 0DTE"


def test_alias_key_places_like_its_term() -> None:
    catalog = {**CATALOG, "0dte": ("Trading & Markets", "SPX 0DTE")}
    decision = _decide_placement(_item(tags=["0dte"]), catalog=catalog)
    assert decision.room == "SPX 0DTE"


def test_no_catalog_keeps_the_legacy_tag_rule() -> None:
    """Callers without a session still get the old behaviour, unchanged."""
    decision = _decide_placement(_item(tags=["ibm"]))
    assert decision.room == "Ibm"
    assert decision.reason == "canonical-tag"


def test_threshold_above_catalog_confidence_sends_item_to_inbox() -> None:
    """The threshold is meaningful now: it can reject a catalog placement."""
    decision = _decide_placement(_item(tags=["spx-0dte"]), threshold=0.9, catalog=CATALOG)
    assert decision.wing == INBOX_WING_NAME
    assert decision.reason.startswith("below-threshold")


def test_catalog_room_for_returns_none_when_nothing_matches() -> None:
    assert _catalog_room_for(["ibm"], [], CATALOG) is None
    assert _catalog_room_for([], [], CATALOG) is None


def test_catalog_placement_is_stable_across_repeat_calls() -> None:
    item = _item(tags=["spx-0dte"])
    first = _decide_placement(item, catalog=CATALOG)
    second = _decide_placement(item, catalog=CATALOG)
    assert (first.wing, first.room) == (second.wing, second.room)