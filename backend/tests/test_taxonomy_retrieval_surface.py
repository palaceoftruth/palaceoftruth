"""P6: tag filter resolution, room and wing filters, canonical-term scoring."""

from __future__ import annotations

import inspect

import pytest

from app.schemas.memory import AgentMemoryRetrieveRequest, MemoryRetrieveRequest
from app.schemas.palace import PalaceRetrieveRequest
from app.services import tag_vocabulary
from app.services.search import _source_aware_adjustments, _SearchCandidate
from app.services.tag_vocabulary import Vocabulary, resolve_tag_filters


def _vocab() -> Vocabulary:
    return Vocabulary(
        enabled=True,
        shadow=False,
        terms=("pricing", "iron condor", "official"),
        aliases={"pricing-narrative": "pricing", "options-trading": "iron condor"},
    )


@pytest.mark.asyncio
async def test_alias_filter_resolves_to_the_canonical_key():
    # A fake session: begin_nested returns an async context manager.
    class _FakeSession:
        def begin_nested(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    async def fake_load(db, tenant_id):
        return _vocab()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tag_vocabulary, "_load_vocabulary", fake_load)
    resolved = await resolve_tag_filters(_FakeSession(), "t1", ["pricing-narrative"])
    assert "pricing" in resolved
    assert "pricing-narrative" in resolved  # items not yet rewritten still match


@pytest.mark.asyncio
async def test_merged_term_filter_reaches_the_target_in_any_mode():
    class _FakeSession:
        def begin_nested(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    async def fake_load(db, tenant_id):
        return _vocab()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tag_vocabulary, "_load_vocabulary", fake_load)
    any_mode = await resolve_tag_filters(db := _FakeSession(), "t1", ["options-trading"], tags_mode="any")
    all_mode = await resolve_tag_filters(db, "t1", ["options-trading"], tags_mode="all")
    assert "iron condor" in any_mode
    assert all_mode == ["iron condor"]


@pytest.mark.asyncio
async def test_unknown_tag_stays_as_given_and_is_normalized():
    class _FakeSession:
        def begin_nested(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    async def fake_load(db, tenant_id):
        return _vocab()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tag_vocabulary, "_load_vocabulary", fake_load)
    resolved = await resolve_tag_filters(_FakeSession(), "t1", ["  Some Tag  "])
    assert resolved == ["some tag"]


@pytest.mark.asyncio
async def test_empty_filter_is_untouched(monkeypatch):
    assert await resolve_tag_filters(object(), "t1", None) is None
    assert await resolve_tag_filters(object(), "t1", []) == []


def _candidate(tags):
    from datetime import datetime, timezone

    return _SearchCandidate(
        item_id="i1",
        title="t",
        summary=None,
        source_type="note",
        source_url=None,
        tags=tags,
        created_at=datetime.now(timezone.utc),
        effective_date=None,
        effective_date_source=None,
        effective_date_quality=None,
        chunk_text="body",
        chunk_index=0,
        score=1.0,
        item_metadata={},
    )


def test_canonical_term_earns_a_bonus_only_when_its_class_is_authoritative():
    canonical = frozenset({"official", "pricing"})
    authority = _source_aware_adjustments(_candidate(["official"]), canonical_terms=canonical)
    assert "canonical_authority_term" in authority

    # A canonical topic term is a topic match and nothing more: no bonus.
    topic = _source_aware_adjustments(_candidate(["pricing"]), canonical_terms=canonical)
    assert "canonical_authority_term" not in topic

    # Without the catalog loaded the adjustment is absent, not zero.
    plain = _source_aware_adjustments(_candidate(["official"]))
    assert "canonical_authority_term" not in plain


def test_new_fields_are_optional_with_defaults():
    agent = AgentMemoryRetrieveRequest(query="q")
    assert agent.room is None and agent.wing is None
    assert MemoryRetrieveRequest(query="q").room_ids is None
    assert PalaceRetrieveRequest(query="q").room_filter_ids is None


def test_blank_room_or_wing_is_rejected():
    with pytest.raises(ValueError):
        AgentMemoryRetrieveRequest(query="q", room="   ")
    with pytest.raises(ValueError):
        AgentMemoryRetrieveRequest(query="q", wing="")


def test_mcp_tools_expose_the_new_optional_arguments():
    from app import mcp_server

    search_sig = inspect.signature(mcp_server.palace_search)
    assert "room" in search_sig.parameters and search_sig.parameters["room"].default is None
    assert "wing" in search_sig.parameters and search_sig.parameters["wing"].default is None
    remember_sig = inspect.signature(mcp_server.palace_remember)
    assert "placement" in remember_sig.parameters
    assert remember_sig.parameters["placement"].default is None
