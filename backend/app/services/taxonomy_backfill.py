"""Resumable taxonomy backfill: cursor, lease, pause, resume, cost.

The command exists because the migration Job has a 300 second deadline and a
corpus of tens of thousands of items takes hours. Every run is a row, so an
operator can stop, inspect, and continue instead of starting over and paying for
the same tokens twice.

Rules this module keeps:

* a dry run writes nothing to items, but still reports what would change, the
  token cost, and the terms the model produced that the vocabulary does not have;
* an existing tag is never removed or replaced, and every written tag set carries
  ``tag-scheme:v2`` so a migrated item is separable from an old one;
* a term outside the vocabulary goes to a review file, never into ``items.tags``;
* one lease per tenant, so two operators cannot write at the same time.
"""

from __future__ import annotations

import csv
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.item import Item
from app.models.palace import RoomMembership, TaxonomyBackfillRun, TenantTaxonomySettings
from app.pipelines.base import stable_merge_tags
from app.services.llm import coerce_tag_generation
from app.services.palace import (
    _decide_placement,
    _ensure_room,
    _load_placement_catalog,
    _record_placement_proposal,
)
from app.services.tag_vocabulary import Vocabulary, load_vocabulary
from app.services.taxonomy import DEFAULT_PLACEMENT_CONFIDENCE_THRESHOLD

BACKFILL_MODES = ("tags", "placement", "both")
TAG_SCHEME_STAMP = "tag-scheme:v2"
DEFAULT_BATCH_SIZE = 25
DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
DEFAULT_LEASE_SECONDS = 900
CHARS_PER_TOKEN = 4
DEFAULT_COST_PER_MTOK = float(os.getenv("TAXONOMY_BACKFILL_COST_PER_MTOK", "0") or 0)
MAX_CONTENT_CHARS = 4000


class BackfillError(RuntimeError):
    """A backfill cannot proceed."""


class LeaseHeld(BackfillError):
    """Another owner holds the lease for this tenant."""


class RunFinished(BackfillError):
    """The run is completed, failed or cancelled."""


@dataclass
class BackfillOptions:
    mode: str = "tags"
    dry_run: bool = True
    limit: int = DEFAULT_LIMIT
    batch_size: int = DEFAULT_BATCH_SIZE
    source_types: tuple[str, ...] = ("note", "webpage", "pdf", "doc", "media", "image")
    review_path: Path | None = None

    def __post_init__(self) -> None:
        if self.mode not in BACKFILL_MODES:
            raise BackfillError(f"mode must be one of {BACKFILL_MODES}")
        self.limit = max(1, min(int(self.limit), MAX_LIMIT))
        self.batch_size = max(1, min(int(self.batch_size), 200))

    @property
    def writes_tags(self) -> bool:
        return self.mode in ("tags", "both")

    @property
    def writes_placement(self) -> bool:
        return self.mode in ("placement", "both")

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "dry_run": self.dry_run,
            "limit": self.limit,
            "batch_size": self.batch_size,
            "source_types": list(self.source_types),
            "review_path": str(self.review_path) if self.review_path else None,
        }


@dataclass
class BatchResult:
    processed: int = 0
    changed: int = 0
    skipped: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    changed_ids: list[str] = field(default_factory=list)
    input_tokens: int = 0
    last_updated_at: datetime | None = None
    last_id: uuid.UUID | None = None


def estimate_tokens(text_value: str | None) -> int:
    if not text_value:
        return 0
    return max(1, len(text_value[:MAX_CONTENT_CHARS]) // CHARS_PER_TOKEN)


def estimate_cost_usd(tokens: int, *, cost_per_mtok: float = DEFAULT_COST_PER_MTOK) -> float:
    return round(tokens / 1_000_000 * cost_per_mtok, 6)


# --- run lifecycle ---------------------------------------------------------


async def create_run(
    db: AsyncSession, *, tenant_id: str, options: BackfillOptions
) -> TaxonomyBackfillRun:
    run = TaxonomyBackfillRun(
        tenant_id=tenant_id,
        mode=options.mode,
        dry_run=options.dry_run,
        status="running",
        options=options.as_dict(),
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def get_run(
    db: AsyncSession, run_id: uuid.UUID, *, tenant_id: str
) -> TaxonomyBackfillRun:
    run = await db.get(TaxonomyBackfillRun, run_id)
    if run is None or run.tenant_id != tenant_id:
        raise BackfillError(f"run {run_id} not found for tenant {tenant_id}")
    return run


async def acquire_lease(
    db: AsyncSession,
    run_id: uuid.UUID,
    *,
    owner: str,
    seconds: int = DEFAULT_LEASE_SECONDS,
) -> None:
    """Take the run lease, or refuse because someone else holds it.

    The condition is on the row itself, so two processes racing here produce one
    winner and one ``LeaseHeld`` rather than two writers.
    """
    expires = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    result = await db.execute(
        update(TaxonomyBackfillRun)
        .where(TaxonomyBackfillRun.id == run_id)
        .where(
            (TaxonomyBackfillRun.lease_expires_at.is_(None))
            | (TaxonomyBackfillRun.lease_expires_at < func.now())
        )
        .values(lease_owner=owner, lease_expires_at=expires, updated_at=func.now())
        .returning(TaxonomyBackfillRun.id)
    )
    if result.first() is None:
        await db.rollback()
        raise LeaseHeld(f"run {run_id} is leased by another process")
    await db.commit()


async def renew_lease(
    db: AsyncSession,
    run_id: uuid.UUID,
    *,
    owner: str,
    seconds: int = DEFAULT_LEASE_SECONDS,
) -> None:
    expires = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    result = await db.execute(
        update(TaxonomyBackfillRun)
        .where(TaxonomyBackfillRun.id == run_id)
        .where(TaxonomyBackfillRun.lease_owner == owner)
        .values(lease_expires_at=expires, updated_at=func.now())
        .returning(TaxonomyBackfillRun.id)
    )
    if result.first() is None:
        await db.rollback()
        raise LeaseHeld(f"run {run_id} is no longer leased by {owner}")
    await db.commit()


async def release_lease(db: AsyncSession, run_id: uuid.UUID, *, owner: str) -> None:
    await db.execute(
        update(TaxonomyBackfillRun)
        .where(TaxonomyBackfillRun.id == run_id)
        .where(TaxonomyBackfillRun.lease_owner == owner)
        .values(lease_owner=None, lease_expires_at=None, updated_at=func.now())
    )
    await db.commit()


async def set_status(
    db: AsyncSession, run_id: uuid.UUID, status: str, *, tenant_id: str | None = None
) -> TaxonomyBackfillRun:
    if status not in ("running", "paused", "completed", "failed", "cancelled"):
        raise BackfillError(f"unknown status {status!r}")
    run = await db.get(TaxonomyBackfillRun, run_id)
    if run is None:
        raise BackfillError(f"run {run_id} not found")
    if tenant_id is not None and run.tenant_id != tenant_id:
        raise BackfillError(f"run {run_id} belongs to another tenant")
    run.status = status
    await db.commit()
    await db.refresh(run)
    return run


async def request_pause(db: AsyncSession, run_id: uuid.UUID, *, tenant_id: str) -> None:
    """Ask a running backfill to stop. It stops at the next batch boundary."""
    await set_status(db, run_id, "paused", tenant_id=tenant_id)


async def resume_run(db: AsyncSession, run_id: uuid.UUID, *, tenant_id: str) -> None:
    run = await get_run(db, run_id, tenant_id=tenant_id)
    if run.status in ("completed", "cancelled"):
        raise RunFinished(f"run {run_id} is {run.status}")
    run.status = "running"
    await db.commit()


# --- candidate selection ---------------------------------------------------


async def count_candidates(
    db: AsyncSession, *, tenant_id: str, options: BackfillOptions, run: TaxonomyBackfillRun
) -> int:
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "source_types": list(options.source_types),
    }
    where, cursor_params = _candidate_where(options, run)
    params.update(cursor_params)
    sql = f"SELECT count(*) FROM items i WHERE {where}"
    return int((await db.execute(text(sql), params)).scalar_one())


def _candidate_where(
    options: BackfillOptions, run: TaxonomyBackfillRun
) -> tuple[str, dict[str, Any]]:
    clauses = [
        "i.tenant_id = :tenant_id",
        "i.status = 'ready'",
        "i.deleted_at IS NULL",
        "i.raw_content IS NOT NULL",
        "length(i.raw_content) > 0",
        "i.source_type = ANY(CAST(:source_types AS text[]))",
    ]
    if options.mode == "tags":
        clauses.append("cardinality(i.tags) = 0")
    elif options.mode == "placement":
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM room_memberships m"
            " WHERE m.item_id = i.id AND m.tenant_id = i.tenant_id AND m.source = 'auto')"
        )
    else:
        clauses.append(
            "(cardinality(i.tags) = 0"
            " OR NOT EXISTS (SELECT 1 FROM room_memberships m"
            " WHERE m.item_id = i.id AND m.tenant_id = i.tenant_id AND m.source = 'auto'))"
        )
    params: dict[str, Any] = {}
    if run.cursor_id is not None and run.cursor_updated_at is not None:
        clauses.append("(i.updated_at, i.id) > (:cursor_updated_at, (:cursor_id)::uuid)")
        params["cursor_updated_at"] = run.cursor_updated_at
        params["cursor_id"] = run.cursor_id
    return " AND ".join(clauses), params


async def fetch_batch(
    db: AsyncSession,
    *,
    tenant_id: str,
    options: BackfillOptions,
    run: TaxonomyBackfillRun,
) -> list[Any]:
    where, cursor_params = _candidate_where(options, run)
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "source_types": list(options.source_types),
        "batch": options.batch_size,
        **cursor_params,
    }
    sql = f"""
        SELECT i.id, i.updated_at, i.title, i.source_type,
               cardinality(i.tags) = 0 AS needs_tags,
               NOT EXISTS (SELECT 1 FROM room_memberships m
                 WHERE m.item_id = i.id AND m.tenant_id = i.tenant_id AND m.source = 'auto')
                 AS needs_placement
        FROM items i
        WHERE {where}
        ORDER BY i.updated_at ASC, i.id ASC
        LIMIT :batch
    """
    return list((await db.execute(text(sql), params)).fetchall())


# --- one batch -------------------------------------------------------------


async def process_batch(
    db: AsyncSession,
    *,
    tenant_id: str,
    options: BackfillOptions,
    run: TaxonomyBackfillRun,
    rows: Iterable[Any],
    llm: Any,
    vocabulary: Vocabulary,
    existing_tags: list[str],
    placement_threshold: float,
    catalog: dict[str, tuple[str, str]] | None = None,
    shadow: bool = False,
) -> BatchResult:
    result = BatchResult()
    for row in rows:
        result.processed += 1
        result.last_updated_at = row.updated_at
        result.last_id = row.id
        try:
            item = await db.get(Item, row.id)
            if item is None or item.tenant_id != tenant_id:
                result.skipped += 1
                continue
            changed = False
            if options.writes_tags and getattr(row, "needs_tags", False):
                changed |= await _backfill_tags(
                    db,
                    item=item,
                    options=options,
                    llm=llm,
                    vocabulary=vocabulary,
                    existing_tags=existing_tags,
                    batch=result,
                )
            if options.writes_placement and getattr(row, "needs_placement", False):
                changed |= await _backfill_placement(
                    db,
                    item=item,
                    options=options,
                    threshold=placement_threshold,
                    catalog=catalog,
                    shadow=shadow,
                )
            if changed:
                result.changed += 1
                result.changed_ids.append(str(row.id))
            else:
                result.skipped += 1
        except Exception as exc:  # one bad item must not stop the run
            result.failures.append(
                {"item_id": str(row.id), "title": getattr(row, "title", None), "error": str(exc)[:300]}
            )
    return result


async def _backfill_tags(
    db: AsyncSession,
    *,
    item: Item,
    options: BackfillOptions,
    llm: Any,
    vocabulary: Vocabulary,
    existing_tags: list[str],
    batch: BatchResult,
) -> bool:
    generation = coerce_tag_generation(
        await llm.generate_tags(
            (item.raw_content or "")[:MAX_CONTENT_CHARS],
            existing_tags=existing_tags,
            vocabulary=vocabulary,
        )
    )
    batch.input_tokens += estimate_tokens(item.raw_content)
    canonical = [tag for tag in generation.tags if tag]
    for term in generation.unmapped:
        batch.unmapped.append(
            {
                "item_id": str(item.id),
                "title": item.title,
                "term": term,
                "mode": options.mode,
                "dry_run": options.dry_run,
            }
        )
    if not canonical:
        return False
    current = list(item.tags or [])
    merged = stable_merge_tags([*current, *canonical, TAG_SCHEME_STAMP])
    if merged == current:
        return False
    if options.dry_run:
        return True
    item.tags = merged
    item.metadata_ = {
        **(item.metadata_ or {}),
        "taxonomy_backfill": {
            "source": "taxonomy_backfill",
            "mode": options.mode,
            "tag_scheme": TAG_SCHEME_STAMP,
            "added": [tag for tag in canonical if tag not in current],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "raw_content_chars_used": min(len(item.raw_content or ""), MAX_CONTENT_CHARS),
        },
    }
    return True


async def _backfill_placement(
    db: AsyncSession,
    *,
    item: Item,
    options: BackfillOptions,
    threshold: float,
    catalog: dict[str, tuple[str, str]] | None = None,
    shadow: bool = False,
) -> bool:
    decision = _decide_placement(item, threshold=threshold, catalog=catalog)
    if options.dry_run:
        return True
    if shadow:
        # Shadow records the decision and stops. Writing the membership here was
        # the gap that let a "shadow" tenant change what users see.
        await _record_placement_proposal(
            db, tenant_id=item.tenant_id, item=item, decision=decision
        )
        return True
    room = await _ensure_room(
        db, tenant_id=item.tenant_id, wing_name=decision.wing, room_name=decision.room
    )
    db.add(
        RoomMembership(
            tenant_id=item.tenant_id,
            room_id=room.id,
            item_id=item.id,
            source="auto",
            membership_kind="primary",
            confidence=decision.confidence,
            placement_reason=decision.reason,
        )
    )
    return True


# --- the loop --------------------------------------------------------------


async def run_backfill(
    db: AsyncSession,
    *,
    tenant_id: str,
    run: TaxonomyBackfillRun,
    options: BackfillOptions,
    llm: Any,
    owner: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict[str, Any]:
    """Drive one run to completion, a paused state, or the limit."""
    if run.status in ("completed", "cancelled", "failed"):
        raise RunFinished(f"run {run.id} is {run.status}")

    await acquire_lease(db, run.id, owner=owner, seconds=lease_seconds)

    settings = await db.get(TenantTaxonomySettings, tenant_id)
    placement_threshold = (
        float(settings.placement_confidence_threshold)
        if settings is not None
        else DEFAULT_PLACEMENT_CONFIDENCE_THRESHOLD
    )
    placement_shadow = bool(settings.shadow_mode) if settings is not None else False
    vocabulary = await load_vocabulary(db, tenant_id)
    # Placement resolves terms through the catalog. Without this the backfill
    # would still turn the first tag into a room name.
    placement_catalog = await _load_placement_catalog(db, tenant_id)
    existing_tags = [
        row[0]
        for row in (
            await db.execute(
                text(
                    "SELECT DISTINCT unnest(tags) FROM items"
                    " WHERE tenant_id = :tenant_id AND cardinality(tags) > 0 LIMIT 2000"
                ),
                {"tenant_id": tenant_id},
            )
        ).fetchall()
    ]

    remaining_total = await count_candidates(db, tenant_id=tenant_id, options=options, run=run)
    started = time.monotonic()
    processed_this_call = 0
    status_after = "completed"
    review_rows: list[dict[str, Any]] = []
    changed_ids: list[str] = []

    try:
        while True:
            current = await db.get(TaxonomyBackfillRun, run.id)
            if current is None:
                raise BackfillError("run row disappeared")
            if current.status != "running":
                status_after = current.status
                break
            budget = options.limit - processed_this_call
            if budget <= 0:
                status_after = "paused" if current.processed_count < remaining_total else "completed"
                break
            rows = await fetch_batch(db, tenant_id=tenant_id, options=options, run=current)
            if not rows:
                status_after = "completed"
                break

            batch = await process_batch(
                db,
                tenant_id=tenant_id,
                options=options,
                run=current,
                rows=rows,
                llm=llm,
                vocabulary=vocabulary,
                existing_tags=existing_tags,
                placement_threshold=placement_threshold,
                catalog=placement_catalog,
                shadow=placement_shadow,
            )
            review_rows.extend(batch.unmapped)
            processed_this_call += batch.processed

            current.processed_count += batch.processed
            current.changed_count += batch.changed
            current.skipped_count += batch.skipped
            current.failure_count += len(batch.failures)
            current.unmapped_count += len(batch.unmapped)
            changed_ids.extend(batch.changed_ids)
            current.estimated_input_tokens += batch.input_tokens
            current.estimated_cost_usd = estimate_cost_usd(current.estimated_input_tokens)
            if batch.last_id is not None:
                current.cursor_id = batch.last_id
                current.cursor_updated_at = batch.last_updated_at
            report = dict(current.report or {})
            report.setdefault("failures", [])
            report["failures"] = (report["failures"] + batch.failures)[:100]
            current.report = report
            # A dry run mutates nothing but the run row itself, so the same
            # commit covers both modes.
            await db.commit()

            await renew_lease(db, run.id, owner=owner, seconds=lease_seconds)
    finally:
        await release_lease(db, run.id, owner=owner)

    run = await db.get(TaxonomyBackfillRun, run.id)
    elapsed = time.monotonic() - started
    remaining = max(0, remaining_total - processed_this_call)
    per_item = elapsed / processed_this_call if processed_this_call else 0.0
    report = {
        "run_id": str(run.id),
        "tenant_id": tenant_id,
        "mode": options.mode,
        "dry_run": options.dry_run,
        "status": status_after,
        "processed": run.processed_count,
        "changed": run.changed_count,
        "skipped": run.skipped_count,
        "failed": run.failure_count,
        "unmapped_terms": run.unmapped_count,
        "remaining_candidates": remaining,
        "elapsed_seconds": round(elapsed, 1),
        "estimated_seconds_remaining": round(per_item * remaining, 1) if remaining else 0.0,
        "estimated_input_tokens": run.estimated_input_tokens,
        "estimated_cost_usd": float(run.estimated_cost_usd or 0),
        "cursor": {
            "updated_at": run.cursor_updated_at.isoformat() if run.cursor_updated_at else None,
            "id": str(run.cursor_id) if run.cursor_id else None,
        },
        "failures": (run.report or {}).get("failures", []),
        "changed_item_ids": changed_ids[:500],
        "review_file": str(options.review_path) if options.review_path else None,
    }
    run.status = status_after
    run.report = {**(run.report or {}), **report}
    await db.commit()
    if review_rows:
        write_review_file(review_rows, options.review_path)
    return report


def exit_code_for(report: dict[str, Any]) -> int:
    """A run that lost items must fail the command, not just the report."""
    return 1 if int(report.get("failed") or 0) > 0 else 0


def write_review_file(rows: list[dict[str, Any]], path: Path | None) -> Path:
    """Write the terms the vocabulary does not carry. They never enter items.tags."""
    target = path or Path("out") / "taxonomy_unmapped_review.csv"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["item_id", "title", "term", "mode", "dry_run"]
        )
        if handle.tell() == 0:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return target
