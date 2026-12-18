"""Tests for the retrieval benchmark: pure metrics plus real-database gate.

The metrics tests run everywhere. The database tests need a disposable migrated
PostgreSQL database with pgvector (same service the query-plan gate uses) and
are skipped without RETRIEVAL_BENCHMARK_DATABASE_URL or PLAN_GATE_DATABASE_URL.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import types
from pathlib import Path

import pytest

from app.evals.retrieval_benchmark import (
    BenchmarkQuery,
    aggregate,
    compare_to_baseline,
    render_report,
    score_outcome,
    wilson_interval,
)

BACKEND = Path(__file__).resolve().parents[1]
FIXTURE = BACKEND / "tests" / "fixtures" / "retrieval_benchmark_fixture.json"
BASELINE = BACKEND / "tests" / "fixtures" / "retrieval_benchmark_baseline.json"
SCRIPT = BACKEND / "scripts" / "retrieval_benchmark.py"

DATABASE_URL = os.environ.get("RETRIEVAL_BENCHMARK_DATABASE_URL") or os.environ.get("PLAN_GATE_DATABASE_URL")


def test_score_outcome_recall_mrr_precision_and_forbidden() -> None:
    outcome = score_outcome(
        query_id="q1",
        category="paraphrase",
        k=3,
        returned_item_ids=["wrong-1", "expected-a", "forbidden-x"],
        expected_item_ids=["expected-a", "expected-b"],
        forbidden_item_ids=["forbidden-x"],
    )
    assert outcome.recall == pytest.approx(0.5)
    assert outcome.mrr == pytest.approx(0.5)
    assert outcome.precision == pytest.approx(1 / 3)
    assert outcome.forbidden_hits == 1
    assert outcome.rank_of_first_expected == 2


def test_score_outcome_counts_only_top_k() -> None:
    outcome = score_outcome(
        query_id="q2",
        category="exact_title",
        k=2,
        returned_item_ids=["wrong", "wrong-2", "expected-a"],
        expected_item_ids=["expected-a"],
    )
    assert outcome.recall == 0.0
    assert outcome.mrr == 0.0
    assert outcome.rank_of_first_expected is None


def test_aggregate_reports_categories_separately() -> None:
    outcomes = [
        score_outcome(query_id="a", category="exact_title", k=5, returned_item_ids=["x"], expected_item_ids=["x"]),
        score_outcome(query_id="b", category="paraphrase", k=5, returned_item_ids=["y"], expected_item_ids=["x"]),
    ]
    report = aggregate(outcomes)
    assert report["queries"] == 2
    assert report["categories"]["exact_title"]["mrr"] == 1.0
    assert report["categories"]["paraphrase"]["mrr"] == 0.0
    assert "mrr" in report
    assert render_report(report, outcomes).startswith("queries=2 ")


def test_compare_to_baseline_detects_regression() -> None:
    report = {"mrr": 0.4, "categories": {"paraphrase": {"mrr": 0.25}}}
    baseline = {"overall": {"mrr": 0.5}, "categories": {"paraphrase": {"mrr": 0.25}}}
    regressions = compare_to_baseline(report, baseline)
    assert any("mrr" in r for r in regressions)


def test_compare_to_baseline_ignores_missing_optional_metric() -> None:
    report = {"mrr": 0.5, "categories": {"paraphrase": {"mrr": 0.25}}}
    baseline = {"overall": {"mrr": 0.5, "new_metric": 0.9}, "categories": {"paraphrase": {"mrr": 0.25}}}
    assert compare_to_baseline(report, baseline) == []


def test_benchmark_query_rejects_expected_also_forbidden() -> None:
    with pytest.raises(ValueError):
        BenchmarkQuery.from_dict(
            {"id": "q", "query": "x", "expected_item_ids": ["a"], "forbidden_item_ids": ["a"]}
        )


def test_fixture_is_well_formed() -> None:
    payload = json.loads(FIXTURE.read_text())
    ids = {item["id"] for item in payload["items"]}
    assert len(ids) == len(payload["items"])
    assert len(payload["items"]) == 204
    assert len(payload["queries"]) == 64
    for raw in payload["queries"]:
        query = BenchmarkQuery.from_dict(raw)
        assert set(query.expected_item_ids) <= ids
        assert set(query.forbidden_item_ids) <= ids


def test_wilson_interval_stays_in_unit_bounds() -> None:
    low, high = wilson_interval(8, 10)
    assert 0.0 <= low < 0.8 < high <= 1.0


def _load_runner():
    spec = importlib.util.spec_from_file_location("retrieval_benchmark_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _args(baseline: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        fixture=str(FIXTURE),
        baseline=str(BASELINE) if baseline else None,
        database_url=DATABASE_URL,
        json_out=None,
    )


pytestmark_db = pytest.mark.skipif(
    not DATABASE_URL,
    reason="RETRIEVAL_BENCHMARK_DATABASE_URL or PLAN_GATE_DATABASE_URL is required for the database gate",
)


@pytestmark_db
def test_benchmark_gate_passes_on_the_committed_baseline() -> None:
    runner = _load_runner()
    exit_code = asyncio.run(runner.run(_args(baseline=True)))
    assert exit_code == 0


@pytestmark_db
def test_gate_fails_when_ranking_is_reversed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deliberate ranking regression must drop below the baseline and fail the gate."""
    runner = _load_runner()
    original = runner.SearchService.vector_search

    async def reversed_search(self, *args, **kwargs):
        results = await original(self, *args, **kwargs)
        return list(reversed(results))

    monkeypatch.setattr(runner.SearchService, "vector_search", reversed_search)
    exit_code = asyncio.run(runner.run(_args(baseline=True)))
    assert exit_code == 1
