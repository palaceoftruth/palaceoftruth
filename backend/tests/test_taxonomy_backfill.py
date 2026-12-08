"""Backfill mechanics that do not need a database.

The loop itself is proved against PostgreSQL in the integration check; these pin
the rules that decide what a run reports and what it refuses to write.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.llm import TagGeneration
from app.services.taxonomy_backfill import (
    BackfillError,
    BackfillOptions,
    TAG_SCHEME_STAMP,
    _backfill_tags,
    estimate_cost_usd,
    estimate_tokens,
    exit_code_for,
    write_review_file,
)


def test_token_estimate_is_bounded_by_the_content_window() -> None:
    assert estimate_tokens(None) == 0
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd" * 10) == 10
    assert estimate_tokens("x" * 100_000) == 1000


def test_cost_estimate_follows_the_configured_price() -> None:
    assert estimate_cost_usd(1_000_000, cost_per_mtok=0.5) == 0.5
    assert estimate_cost_usd(0) == 0.0
    assert estimate_cost_usd(2000, cost_per_mtok=1.0) == 0.002


def test_mode_controls_which_writes_happen() -> None:
    assert BackfillOptions(mode="tags").writes_tags is True
    assert BackfillOptions(mode="tags").writes_placement is False
    assert BackfillOptions(mode="placement").writes_tags is False
    assert BackfillOptions(mode="both").writes_placement is True
    with pytest.raises(BackfillError):
        BackfillOptions(mode="everything")


def test_limit_is_clamped_so_one_typo_cannot_start_a_full_corpus_run() -> None:
    assert BackfillOptions(limit=0).limit == 1
    assert BackfillOptions(limit=10_000_000).limit == 5000
    assert BackfillOptions(batch_size=10_000).batch_size == 200


def test_review_file_writes_one_header_across_calls(tmp_path: Path) -> None:
    target = tmp_path / "review.csv"
    write_review_file([{"item_id": "a", "title": "t", "term": "x", "mode": "tags", "dry_run": True}], target)
    write_review_file([{"item_id": "b", "title": "t", "term": "y", "mode": "tags", "dry_run": True}], target)
    lines = target.read_text().strip().splitlines()
    assert lines[0].startswith("item_id,title,term")
    assert len(lines) == 3


class _FakeLLM:
    def __init__(self, tags, unmapped=()) -> None:
        self.tags = list(tags)
        self.unmapped = list(unmapped)
        self.calls = 0

    async def generate_tags(self, content, *, existing_tags=None, vocabulary=None):
        self.calls += 1
        return TagGeneration(tags=self.tags, categories=[], unmapped=self.unmapped)


class _NoDb:
    def add(self, _row) -> None:  # pragma: no cover - must not be called
        raise AssertionError("dry run must not write")


def _item(tags=None, content="Body text about pricing."):
    return SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        tenant_id="tenant-a",
        title="A note",
        raw_content=content,
        tags=list(tags or []),
        metadata_={},
        categories=[],
    )


@pytest.mark.asyncio
async def test_dry_run_reports_change_but_writes_nothing() -> None:
    item = _item()
    batch = SimpleNamespace(input_tokens=0, unmapped=[])
    changed = await _backfill_tags(
        _NoDb(),
        item=item,
        options=BackfillOptions(dry_run=True),
        llm=_FakeLLM(["pricing"]),
        vocabulary=None,
        existing_tags=[],
        batch=batch,
    )
    assert changed is True
    assert item.tags == []
    assert item.metadata_ == {}
    assert batch.input_tokens > 0


@pytest.mark.asyncio
async def test_write_adds_canonical_tags_and_the_scheme_stamp() -> None:
    item = _item(tags=[])
    batch = SimpleNamespace(input_tokens=0, unmapped=[])
    changed = await _backfill_tags(
        _NoDb(),
        item=item,
        options=BackfillOptions(dry_run=False),
        llm=_FakeLLM(["pricing", "launch"]),
        vocabulary=None,
        existing_tags=[],
        batch=batch,
    )
    assert changed is True
    assert "pricing" in item.tags and "launch" in item.tags
    assert TAG_SCHEME_STAMP in item.tags
    assert item.metadata_["taxonomy_backfill"]["tag_scheme"] == TAG_SCHEME_STAMP


@pytest.mark.asyncio
async def test_an_existing_tag_is_never_removed() -> None:
    item = _item(tags=["legacy-tag", "pricing"])
    batch = SimpleNamespace(input_tokens=0, unmapped=[])
    await _backfill_tags(
        _NoDb(),
        item=item,
        options=BackfillOptions(dry_run=False),
        llm=_FakeLLM(["launch"]),
        vocabulary=None,
        existing_tags=["legacy-tag", "pricing"],
        batch=batch,
    )
    assert "legacy-tag" in item.tags
    assert "pricing" in item.tags
    assert "launch" in item.tags


@pytest.mark.asyncio
async def test_off_list_terms_go_to_the_review_list_not_into_tags() -> None:
    item = _item()
    batch = SimpleNamespace(input_tokens=0, unmapped=[])
    await _backfill_tags(
        _NoDb(),
        item=item,
        options=BackfillOptions(dry_run=False),
        llm=_FakeLLM(["pricing"], unmapped=["invented term"]),
        vocabulary=None,
        existing_tags=[],
        batch=batch,
    )
    assert "invented term" not in item.tags
    assert [row["term"] for row in batch.unmapped] == ["invented term"]


def test_a_run_with_failures_exits_non_zero() -> None:
    assert exit_code_for({"failed": 0}) == 0
    assert exit_code_for({"failed": 3}) == 1
    assert exit_code_for({}) == 0
