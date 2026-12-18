"""Retrieval benchmark metrics for the production search path.

The placement harness in ``app.evals.palace`` scores token overlap only: it
never calls embeddings, SQL or the reranker, so it says nothing about what
``palace_search`` returns. This module holds the pure scoring for the benchmark
that drives ``SearchService.vector_search`` against a labelled fixture.

No database or network access lives here. The runner in
``scripts/retrieval_benchmark.py`` owns the seeding and the query loop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence


CATEGORIES = (
    "exact_title",
    "paraphrase",
    "temporal",
    "cross_writer",
    "stale_superseded",
)


@dataclass(frozen=True)
class BenchmarkQuery:
    id: str
    query: str
    expected_item_ids: tuple[str, ...]
    forbidden_item_ids: tuple[str, ...] = ()
    category: str = "paraphrase"
    k: int = 5

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BenchmarkQuery":
        category = str(raw.get("category") or "paraphrase")
        if category not in CATEGORIES:
            raise ValueError(f"unknown benchmark category: {category!r}")
        expected = tuple(str(v) for v in raw.get("expected_item_ids") or ())
        if not expected:
            raise ValueError(f"query {raw.get('id')!r} has no expected_item_ids")
        forbidden = tuple(str(v) for v in raw.get("forbidden_item_ids") or ())
        overlap = set(expected) & set(forbidden)
        if overlap:
            raise ValueError(
                f"query {raw.get('id')!r} lists the same item as expected and forbidden: "
                f"{sorted(overlap)}"
            )
        return cls(
            id=str(raw["id"]),
            query=str(raw["query"]),
            expected_item_ids=expected,
            forbidden_item_ids=forbidden,
            category=category,
            k=int(raw.get("k") or 5),
        )


@dataclass
class QueryOutcome:
    query_id: str
    category: str
    k: int
    returned_item_ids: list[str]
    expected_item_ids: list[str]
    forbidden_item_ids: list[str]
    recall: float = 0.0
    mrr: float = 0.0
    precision: float = 0.0
    forbidden_hits: int = 0
    rank_of_first_expected: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "category": self.category,
            "k": self.k,
            "recall": self.recall,
            "mrr": self.mrr,
            "precision": self.precision,
            "forbidden_hits": self.forbidden_hits,
            "rank_of_first_expected": self.rank_of_first_expected,
            "returned_item_ids": self.returned_item_ids,
            "expected_item_ids": self.expected_item_ids,
        }


def score_outcome(
    *,
    query_id: str,
    category: str,
    k: int,
    returned_item_ids: Sequence[str],
    expected_item_ids: Iterable[str],
    forbidden_item_ids: Iterable[str] = (),
) -> QueryOutcome:
    """Score one ranked result list at cutoff k.

    recall@k: fraction of expected ids present in the returned top k.
    precision@k: fraction of the returned top k that is expected.
    MRR: 1 / rank of the first expected id, 0 when none is returned.
    forbidden_hits: count of forbidden ids anywhere in the returned top k.
    """
    expected = list(dict.fromkeys(str(v) for v in expected_item_ids))
    forbidden = list(dict.fromkeys(str(v) for v in forbidden_item_ids))
    top = list(returned_item_ids[:k])
    top_set = set(top)
    expected_set = set(expected)
    forbidden_set = set(forbidden)

    hits = len(top_set & expected_set)
    recall = hits / len(expected_set) if expected_set else 0.0
    precision = (len(top_set & expected_set) / len(top)) if top else 0.0

    mrr = 0.0
    first_rank: int | None = None
    for index, item_id in enumerate(top, start=1):
        if item_id in expected_set:
            mrr = 1.0 / index
            first_rank = index
            break

    forbidden_hits = len(top_set & forbidden_set)

    return QueryOutcome(
        query_id=query_id,
        category=category,
        k=k,
        returned_item_ids=top,
        expected_item_ids=expected,
        forbidden_item_ids=forbidden,
        recall=recall,
        mrr=mrr,
        precision=precision,
        forbidden_hits=forbidden_hits,
        rank_of_first_expected=first_rank,
    )


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _round(value: float) -> float:
    return round(value, 4)


def aggregate(outcomes: Sequence[QueryOutcome]) -> dict[str, Any]:
    """Aggregate per-category and overall metrics. Never collapse categories."""
    by_category: dict[str, dict[str, Any]] = {}
    for outcome in outcomes:
        bucket = by_category.setdefault(
            outcome.category,
            {"queries": 0, "hits": 0, "recalls": [], "mrrs": [], "precisions": [], "forbidden": 0, "k": outcome.k},
        )
        bucket["queries"] += 1
        bucket["hits"] += 1 if outcome.recall > 0 else 0
        bucket["recalls"].append(outcome.recall)
        bucket["mrrs"].append(outcome.mrr)
        bucket["precisions"].append(outcome.precision)
        bucket["forbidden"] += 1 if outcome.forbidden_hits > 0 else 0

    categories: dict[str, dict[str, Any]] = {}
    for name in CATEGORIES:
        bucket = by_category.get(name)
        if not bucket:
            continue
        categories[name] = {
            "queries": bucket["queries"],
            "k": bucket["k"],
            "hit_rate": _round(bucket["hits"] / bucket["queries"]),
            "recall_at_k": _round(_mean(bucket["recalls"])),
            "mrr": _round(_mean(bucket["mrrs"])),
            "precision_at_k": _round(_mean(bucket["precisions"])),
            "forbidden_query_rate": _round(bucket["forbidden"] / bucket["queries"]),
        }

    returns = [o.recall for o in outcomes]
    mrrs = [o.mrr for o in outcomes]
    precisions = [o.precision for o in outcomes]
    return {
        "queries": len(outcomes),
        "recall_at_k": _round(_mean(returns)),
        "mrr": _round(_mean(mrrs)),
        "precision_at_k": _round(_mean(precisions)),
        "forbidden_query_rate": _round(
            sum(1 for o in outcomes if o.forbidden_hits > 0) / len(outcomes)
        )
        if outcomes
        else 0.0,
        "categories": categories,
    }


def _metric_value(metrics: dict[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    if value is None:
        return None
    return float(value)


def compare_to_baseline(report: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Return a list of regressions below the committed baseline.

    Baseline shape: ``{"overall": {"recall_at_k": 0.8, "mrr": 0.7, ...},
    "categories": {"exact_title": {"recall_at_k": 0.9}}}``. Any missing metric
    is skipped rather than treated as a regression, so adding a new metric to
    the report never fails an old baseline by itself.
    """
    regressions: list[str] = []

    def check(prefix: str, observed: dict[str, Any], target: dict[str, Any]) -> None:
        for key, raw_target in target.items():
            expected = float(raw_target)
            value = _metric_value(observed, key)
            if value is None:
                continue
            if value + 1e-9 < expected:
                regressions.append(
                    f"{prefix}{key}: {value:.4f} below baseline {expected:.4f}"
                )

    check("overall.", report, baseline.get("overall") or {})
    report_categories = report.get("categories") or {}
    for category, target in (baseline.get("categories") or {}).items():
        observed = report_categories.get(category)
        if not observed:
            regressions.append(f"category {category}: missing from report")
            continue
        check(f"{category}.", observed, target)
    return regressions


def render_report(report: dict[str, Any], outcomes: Sequence[QueryOutcome]) -> str:
    """Plain-text report: overall, per category, then one line per query."""
    lines: list[str] = []
    lines.append(
        f"queries={report['queries']} recall_at_k={report['recall_at_k']:.4f} "
        f"mrr={report['mrr']:.4f} precision_at_k={report['precision_at_k']:.4f} "
        f"forbidden_query_rate={report['forbidden_query_rate']:.4f}"
    )
    lines.append("")
    lines.append(f"{'category':<18}{'n':>4}{'hit':>8}{'recall':>9}{'mrr':>9}{'precision':>11}{'forbidden':>11}")
    for name, m in report["categories"].items():
        lines.append(
            f"{name:<18}{m['queries']:>4}"
            f"{m['hit_rate']:>8.3f}{m['recall_at_k']:>9.4f}{m['mrr']:>9.4f}"
            f"{m['precision_at_k']:>11.4f}{m['forbidden_query_rate']:>11.4f}"
        )
    lines.append("")
    for outcome in outcomes:
        status = "ok" if outcome.recall > 0 and outcome.forbidden_hits == 0 else "MISS"
        lines.append(
            f"{status:<4} {outcome.query_id:<34}{outcome.category:<18}"
            f"rank={outcome.rank_of_first_expected} recall={outcome.recall:.3f} "
            f"mrr={outcome.mrr:.3f} forbidden={outcome.forbidden_hits}"
        )
    return "\n".join(lines)


def wilson_interval(successes: int, trials: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a proportion. Used to state uncertainty on a small fixture."""
    if trials <= 0:
        return (0.0, 1.0)
    phat = successes / trials
    denom = 1 + z * z / trials
    centre = (phat + z * z / (2 * trials)) / denom
    margin = z * math.sqrt(phat * (1 - phat) / trials + z * z / (4 * trials * trials)) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))
