#!/usr/bin/env python3
"""Run the Palace retrieval benchmark against the production search path.

Seeds the labelled fixture into an isolated tenant of a disposable PostgreSQL
database (pgvector required, schema at head), then calls
``SearchService.vector_search`` for every query and reports recall@k, MRR,
precision@k and the forbidden-hit rate, per category and overall.

    RETRIEVAL_BENCHMARK_DATABASE_URL=postgresql+asyncpg://... \
      uv run --frozen --python 3.12 python scripts/retrieval_benchmark.py

Exit codes: 0 = at or above baseline, 1 = regression below baseline or failing
fixture, 2 = usage or environment error.

The embedder is a deterministic hashed bag-of-words encoder so the run needs
no network and no API key. It measures the retrieval pipeline (SQL candidate
generation, scope and currentness filters, weighted scoring, reranking
settings), not the semantic quality of the production embedding model. A
change to the embedding model is out of scope for this number.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

for _name, _value in (
    ("DATABASE_URL", "postgresql+asyncpg://benchmark:benchmark@localhost/benchmark"),
    ("REDIS_URL", "redis://localhost:6379/0"),
    ("OPENAI_API_KEY", "benchmark-placeholder"),
    ("OPENROUTER_API_KEY", "benchmark-placeholder"),
    ("API_KEY", "benchmark-placeholder"),
    ("LLM_API_KEY", "benchmark-placeholder"),
    ("LLM_BASE_URL", "https://llm.invalid/v1"),
    ("PALACEOFTRUTH_ADMIN_SECRET", "benchmark-placeholder"),
):
    os.environ.setdefault(_name, _value)

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from app.embedding_profile import EMBEDDING_DIMENSIONS, resolve_embedding_profile  # noqa: E402
from app.evals.retrieval_benchmark import (  # noqa: E402
    BenchmarkQuery,
    aggregate,
    compare_to_baseline,
    render_report,
    score_outcome,
)
from app.services.search import SearchService  # noqa: E402

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "a an the and or of to in on for with by is are was were be been being it its this that these those "
    "at as from into about over under again more most very can will just do does did so if then than there".split()
)


def _tokens(value: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(value.lower()) if t not in _STOPWORDS and len(t) > 1]


class DeterministicEmbedder:
    """Hashed bag-of-words vectors, L2 normalised, deterministic per token."""

    def __init__(self, dimensions: int = EMBEDDING_DIMENSIONS) -> None:
        self.dimensions = dimensions
        self.profile = resolve_embedding_profile()

    def embed(self, value: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for token in _tokens(value):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "little") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign
        norm = sum(v * v for v in vector) ** 0.5
        if norm:
            vector = [v / norm for v in vector]
        return vector

    async def embed_single(self, value: str) -> list[float]:
        return self.embed(value)


def _vec_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vector) + "]"


def _uuid_for(namespace: uuid.UUID, value: str) -> uuid.UUID:
    return uuid.uuid5(namespace, value)


async def _seed(session: AsyncSession, tenant_id: str, items: list[dict[str, Any]], embedder: DeterministicEmbedder) -> dict[str, uuid.UUID]:
    namespace = uuid.UUID("6f0b5b0a-3b8f-4f3e-9f2e-8d6c1b0a2f11")
    item_uuids: dict[str, uuid.UUID] = {}
    entry_ids: dict[str, uuid.UUID] = {}

    for raw in items:
        item_uuid = _uuid_for(namespace, raw["id"])
        item_uuids[raw["id"]] = item_uuid
        entry_ids[raw["id"]] = uuid.uuid4()

    for raw in items:
        item_uuid = item_uuids[raw["id"]]
        body = raw["body"]
        chunk_text = "\n".join(part for part in (raw.get("title"), raw.get("summary"), body) if part)
        vector = embedder.embed(chunk_text)
        literal = _vec_literal(vector)
        metadata = {"memory_entry": {"scope": {"type": "tenant_shared"}}}
        await session.execute(
            text(
                """
                INSERT INTO items (id, tenant_id, source_type, title, summary, raw_content, tags, metadata,
                                   status, created_at, updated_at, effective_date)
                VALUES (:id, :tenant_id, 'note', :title, :summary, :raw_content, CAST(:tags AS text[]),
                        CAST(:metadata AS jsonb), 'ready', now(), now(), :effective_date)
                """
            ),
            {
                "id": item_uuid,
                "tenant_id": tenant_id,
                "title": raw["title"],
                "summary": raw.get("summary"),
                "raw_content": body,
                "tags": raw.get("tags") or [],
                "metadata": json.dumps(metadata),
                "effective_date": datetime.fromisoformat(raw["effective_date"].replace("Z", "+00:00")) if raw.get("effective_date") else None,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO embeddings (item_id, tenant_id, chunk_index, chunk_text, embedding, embedding_half)
                VALUES (:item_id, :tenant_id, 0, :chunk_text,
                        CAST(:vec AS vector(1536)), CAST(:vec AS halfvec(1536)))
                """
            ),
            {"item_id": item_uuid, "tenant_id": tenant_id, "chunk_text": chunk_text, "vec": literal},
        )
        await session.execute(
            text(
                """
                INSERT INTO memory_entries (id, tenant_id, item_id, scope_type, scope_key, metadata)
                VALUES (:id, :tenant_id, :item_id, 'tenant_shared', NULL, '{}'::jsonb)
                """
            ),
            {"id": entry_ids[raw["id"]], "tenant_id": tenant_id, "item_id": item_uuid},
        )

    for raw in items:
        superseded_by = raw.get("superseded_by")
        if not superseded_by:
            continue
        target = entry_ids.get(superseded_by)
        if target is None:
            raise SystemExit(f"fixture error: {raw['id']} superseded_by unknown item {superseded_by}")
        await session.execute(
            text(
                "UPDATE memory_entries SET superseded_by_entry_id = :target WHERE tenant_id = :tenant_id AND item_id = :item_id"
            ),
            {"target": target, "tenant_id": tenant_id, "item_id": item_uuids[raw["id"]]},
        )
    return item_uuids


async def _cleanup(session: AsyncSession, tenant_id: str) -> None:
    await session.execute(text("DELETE FROM items WHERE tenant_id = :tenant_id"), {"tenant_id": tenant_id})
    await session.execute(text("DELETE FROM memory_entries WHERE tenant_id = :tenant_id"), {"tenant_id": tenant_id})


async def run(args: argparse.Namespace) -> int:
    fixture = json.loads(Path(args.fixture).read_text())
    queries = [BenchmarkQuery.from_dict(raw) for raw in fixture["queries"]]
    items = fixture["items"]

    database_url = args.database_url or os.environ.get("RETRIEVAL_BENCHMARK_DATABASE_URL")
    if not database_url:
        print("RETRIEVAL_BENCHMARK_DATABASE_URL or --database-url is required", file=sys.stderr)
        return 2
    async_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    engine = create_async_engine(async_url)
    tenant_id = f"retrieval-benchmark-{uuid.uuid4().hex[:12]}"
    embedder = DeterministicEmbedder()
    outcomes = []

    try:
        async with AsyncSession(engine) as session:
            async with session.begin():
                await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
                await session.execute(text("SELECT set_config('app.system_access', 'true', true)"))
                item_uuids = await _seed(session, tenant_id, items, embedder)

        async with AsyncSession(engine) as session:
            async with session.begin():
                await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
                await session.execute(text("SELECT set_config('app.system_access', 'true', true)"))
                for query in queries:
                    service = SearchService(session, embedder, tenant_id)  # type: ignore[arg-type]
                    results = await service.vector_search(query=query.query, limit=query.k)
                    returned = [str(r.item_id) for r in results]
                    # Map fixture ids back from the deterministic uuids.
                    reverse = {str(u): name for name, u in item_uuids.items()}
                    returned_names = [reverse.get(rid, rid) for rid in returned]
                    outcomes.append(
                        score_outcome(
                            query_id=query.id,
                            category=query.category,
                            k=query.k,
                            returned_item_ids=returned_names,
                            expected_item_ids=query.expected_item_ids,
                            forbidden_item_ids=query.forbidden_item_ids,
                        )
                    )
    finally:
        try:
            async with AsyncSession(engine) as session:
                async with session.begin():
                    await session.execute(text("SELECT set_config('app.system_access', 'true', true)"))
                    await _cleanup(session, tenant_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must not hide the report
            print(f"cleanup warning: {exc}", file=sys.stderr)
        await engine.dispose()

    report = aggregate(outcomes)
    print(render_report(report, outcomes))

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(
                {"overall": {k: v for k, v in report.items() if k != "categories"}, "categories": report["categories"],
                 "queries": [o.as_dict() for o in outcomes]},
                indent=2,
            )
        )

    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text())
        regressions = compare_to_baseline(report, baseline)
        if regressions:
            print("\nREGRESSIONS below baseline:")
            for line in regressions:
                print(" -", line)
            return 1
        print("\nNo metric below the committed baseline.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", default=str(BACKEND_ROOT / "tests" / "fixtures" / "retrieval_benchmark_fixture.json"))
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
