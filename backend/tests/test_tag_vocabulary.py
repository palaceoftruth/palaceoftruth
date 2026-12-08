"""Constrained tagging: the vocabulary hint, the mapping, and the shadow record.

These tests are hermetic. They exercise the real constrain path and the real
prompt builder with a stubbed model call, so a failure here is a defect in the
code under test, not in a provider.
"""

from __future__ import annotations

import pytest

from app.services.llm import LLMService, TagExtraction
from app.services.tag_vocabulary import (
    MAX_HINT_CHARS,
    MAX_HINT_TERMS,
    Vocabulary,
    constrain,
    render_hint,
    shadow_diff,
    shadow_report,
    taxonomy_record,
)

TERMS = (
    "pricing",
    "10-delta put",
    "0dte spx",
    "risk management",
    "options",
    "iron condor",
    "palace",
    "retrieval",
    "taxonomy",
    "embeddings",
)


def _vocab(*, shadow: bool = False, aliases: dict[str, str] | None = None) -> Vocabulary:
    return Vocabulary(
        enabled=True,
        shadow=shadow,
        terms=TERMS,
        labels={term: term for term in TERMS},
        aliases=aliases or {},
    )


# --- The mapping ------------------------------------------------------------


def test_disabled_vocabulary_passes_free_tags_through() -> None:
    result = constrain(["Pricing", "pricing", "made-up"], Vocabulary(), limit=10)
    assert result.tags == ["pricing", "made-up"]
    assert result.unmapped == []


def test_on_list_terms_are_kept_and_deduplicated() -> None:
    result = constrain(["pricing", "Pricing", "options"], _vocab(), limit=10)
    assert result.tags == ["pricing", "options"]
    assert result.unmapped == []


def test_alias_maps_onto_its_term_and_is_reported() -> None:
    result = constrain(["cost"], _vocab(aliases={"cost": "pricing"}), limit=10)
    assert result.tags == ["pricing"]
    assert result.mapped == ["cost -> pricing"]


def test_off_list_output_is_returned_not_dropped() -> None:
    result = constrain(["pricing", "quantum basket weaving"], _vocab(), limit=10)
    assert result.tags == ["pricing"]
    assert result.unmapped == ["quantum basket weaving"]


def test_limit_is_applied_after_mapping() -> None:
    result = constrain(list(TERMS), _vocab(), limit=3)
    assert result.tags == list(TERMS[:3])


# --- The hint ---------------------------------------------------------------


def test_hint_is_empty_when_the_vocabulary_is_off() -> None:
    assert render_hint(Vocabulary()) == ""


def test_hint_lists_the_terms() -> None:
    hint = render_hint(_vocab())
    assert "pricing" in hint and "iron condor" in hint


def test_hint_is_bounded_by_terms_and_characters() -> None:
    many = Vocabulary(
        enabled=True,
        terms=tuple(f"term-{index:04d}" for index in range(MAX_HINT_TERMS + 500)),
    )
    hint = render_hint(many)
    assert len(hint) <= MAX_HINT_CHARS
    assert hint.count(",") + 1 <= MAX_HINT_TERMS


# --- The shadow record ------------------------------------------------------


def test_shadow_diff_states_both_directions() -> None:
    diff = shadow_diff(["pricing", "free only"], ["pricing", "canonical only"])
    assert diff["overlap"] == ["pricing"]
    assert diff["free_only"] == ["free only"]
    assert diff["canonical_only"] == ["canonical only"]


def test_shadow_report_groups_by_source_type() -> None:
    report = shadow_report(
        [
            {"source_type": "note", "free": ["pricing", "free only"], "canonical": ["pricing"]},
            {"source_type": "note", "free": ["options"], "canonical": ["options"]},
            {"source_type": "webpage", "free": ["retrieval"], "canonical": ["retrieval"]},
        ]
    )
    assert report["note"]["items"] == 2
    assert report["note"]["match_rate"] == 0.667
    assert report["webpage"]["match_rate"] == 1.0


def test_taxonomy_record_is_shadow_aware() -> None:
    generation = constrain(["pricing", "free only"], _vocab(shadow=True), limit=10)
    record = taxonomy_record(
        _vocab(shadow=True),
        _StubGeneration(generation.tags, generation.unmapped),
        free_tags=["pricing", "free only"],
    )
    assert record is not None
    assert record["mode"] == "shadow"
    assert record["shadow"]["free_only"] == ["free only"]
    assert record["unmapped"] == ["free only"]

    canonical = taxonomy_record(
        _vocab(),
        _StubGeneration(["pricing"], []),
        free_tags=["pricing", "free only"],
    )
    assert canonical is not None
    assert canonical["mode"] == "canonical"
    assert "shadow" not in canonical


def test_taxonomy_record_is_none_when_nothing_was_constrained() -> None:
    record = taxonomy_record(
        Vocabulary(), _StubGeneration(["x"], [], constrained=False), free_tags=["x"]
    )
    assert record is None


class _StubGeneration:
    def __init__(
        self, tags: list[str], unmapped: list[str], *, constrained: bool = True
    ) -> None:
        self.tags = tags
        self.unmapped = unmapped
        self.mapped: list[str] = []
        self.confidence = 0.8
        self.abstained = False
        self.constrained = constrained


# --- The prompt -------------------------------------------------------------


def _service(returned: TagExtraction, captured: dict) -> LLMService:
    service = LLMService.__new__(LLMService)

    async def fake_complete_structured(messages, schema, schema_name=None, model=None):
        captured["messages"] = messages
        captured["schema"] = schema
        return returned

    service.complete_structured = fake_complete_structured  # type: ignore[method-assign]
    return service


@pytest.mark.asyncio
async def test_generate_tags_enumerates_the_vocabulary_and_abstain_option() -> None:
    captured: dict = {}
    service = _service(
        TagExtraction(tags=["pricing"], categories=["markets"], confidence=0.9),
        captured,
    )
    await service.generate_tags("A note about pricing.", vocabulary=_vocab())
    system = captured["messages"][0]["content"]
    assert "pricing" in system
    assert "abstain" in system.lower()
    assert "ONLY" in system


@pytest.mark.asyncio
async def test_generate_tags_records_off_list_output() -> None:
    captured: dict = {}
    service = _service(
        TagExtraction(
            tags=["pricing", "quantum basket weaving"],
            categories=["markets"],
            confidence=0.7,
        ),
        captured,
    )
    result = await service.generate_tags("A note.", vocabulary=_vocab())
    assert result.tags == ["pricing"]
    assert result.unmapped == ["quantum basket weaving"]
    assert result.constrained is True


@pytest.mark.asyncio
async def test_generate_tags_honours_abstain() -> None:
    captured: dict = {}
    service = _service(
        TagExtraction(tags=["pricing"], categories=[], confidence=0.1, abstain=True),
        captured,
    )
    result = await service.generate_tags("Unrelated text.", vocabulary=_vocab())
    assert result.tags == []
    assert result.abstained is True


@pytest.mark.asyncio
async def test_generate_tags_still_unpacks_as_a_pair() -> None:
    captured: dict = {}
    service = _service(TagExtraction(tags=["free tag"], categories=["misc"]), captured)
    tags, categories = await service.generate_tags("A note.")
    assert tags == ["free tag"]
    assert categories == ["misc"]


# --- The 50-item acceptance fixture -----------------------------------------


def test_fifty_item_fixture_reaches_ninety_percent_on_list() -> None:
    """The card's acceptance: 50 items, at least 90 percent on-list tags.

    The fixture models a good but imperfect tagger: most answers are canonical,
    some use an alias, and every fifth item carries one invented term. The rate
    is measured over what the model produced, so dropping the invented terms
    would not flatter the result.
    """
    vocabulary = _vocab(aliases={"cost": "pricing", "iron-condor": "iron condor"})
    produced = 0
    on_list = 0
    unmapped_seen: list[str] = []

    for index in range(50):
        item_terms: list[str] = list(TERMS[index % 5 : index % 5 + 9])
        if index % 5 == 0:
            item_terms.append("cost")
        if index % 5 == 1:
            item_terms.append("iron-condor")
        if index % 5 == 4:
            item_terms.append(f"invented term {index}")
        result = constrain(item_terms, vocabulary, limit=10)
        produced += len(item_terms)
        on_list += len(result.tags)
        unmapped_seen.extend(result.unmapped)

    rate = on_list / produced
    assert rate >= 0.90, f"on-list rate {rate:.3f} is below the 0.90 acceptance bar"
    assert unmapped_seen, "the fixture must include off-list output so the record is exercised"
