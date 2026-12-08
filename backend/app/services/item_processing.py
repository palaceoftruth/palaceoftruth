from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.embedding_profile import is_default_embedding_profile, resolve_embedding_profile
from app.models.embedding import Embedding, EmbeddingProfileVector
from app.models.item import Item
from app.models.job import Job
from app.services.chunker import chunk_text
from app.services.embedder import EmbeddingRequestError, EmbeddingService
from app.services.embedding_storage import embedding_record_for_profile
from app.services.item_dates import apply_effective_date
from app.services.job_progress import job_event_status_for_job_status, record_job_progress_event
from app.services.llm import LLMService, coerce_tag_generation
from app.services.tag_vocabulary import (
    VOCABULARY_SQL_LIMIT,
    load_vocabulary,
    taxonomy_record,
)
from app.pipelines.base import stable_merge_tags
from app.utils.hash import compute_content_hash

logger = logging.getLogger(__name__)


@dataclass
class PrebuiltItemProcessResult:
    status: str
    item_id: uuid.UUID
    duplicate_of: uuid.UUID | None = None


async def _set_job_progress(
    db: AsyncSession,
    job: Job | None,
    *,
    phase: str,
    status: str | None = None,
    progress: int | None = None,
    message: str | None = None,
) -> None:
    if job is None:
        return
    if status is not None:
        job.status = status
    if progress is not None:
        job.progress = progress
    await record_job_progress_event(
        db,
        job=job,
        phase=phase,
        status=job_event_status_for_job_status(status),
        progress=job.progress if progress is None else progress,
        message=message,
    )


def canon_content_hash(item_id, body: str) -> str:
    """The dedup key for a canon page body.

    Canon pages are distinct documents even when their text is identical: two
    rooms may legitimately carry the same boilerplate charter, and a placeholder
    page may repeat across sections. ``idx_items_content_hash_tenant_unique`` is
    a real unique index, so a content-only key would reject the second page
    outright. The key is namespaced by the page's own item id, exactly as an
    authorized memory promotion namespaces its copy. Retries of one page keep
    the same key, so re-publishing unchanged text still makes zero embedding
    calls.
    """
    return compute_content_hash(f"palace:canon:{item_id}:{compute_content_hash(body)}")


def _is_shared_memory_promotion(job: Job | None) -> bool:
    """Only the server-owned admission record authorizes an intentional copy."""
    if job is None or job.job_type != "memory_artifact":
        return False
    payload = job.payload if isinstance(job.payload, dict) else {}
    admission = payload.get("admission")
    promotion = admission.get("promotion") if isinstance(admission, dict) else None
    return (
        payload.get("scope_type") == "tenant_shared"
        and isinstance(promotion, dict)
        and promotion.get("kind") == "agent_memory_to_tenant_shared"
    )


async def process_prebuilt_item(
    db: AsyncSession,
    *,
    item: Item,
    embedder: EmbeddingService,
    llm: LLMService,
    tenant_id: str,
    job: Job | None = None,
    enable_ai_enrichment: bool = False,
) -> PrebuiltItemProcessResult:
    """Chunk, embed, and optionally enrich a pre-created item.

    Used by the generic POST /items background embed flow and the memory facade's
    tracked memory-artifact worker. Caller-owned fields win: AI enrichment only
    fills summary/tags/categories when they are missing.
    """
    item_id = item.id
    job_id = job.id if job is not None else None
    if not item.raw_content:
        raise ValueError(f"Item {item_id} has no raw_content")

    try:
        await _set_job_progress(db, job, phase="started", status="processing", progress=15)
        await db.commit()

        raw_content = item.raw_content
        content_hash = compute_content_hash(raw_content)
        # A server-authorized promotion is a separate scoped copy of identical
        # content. Namespace its dedup key by the stable target item ID so the
        # tenant-wide unique content index does not collapse it into its private
        # source. Retries of this item keep the same key; ordinary writes and
        # caller-supplied promotion metadata retain content-only deduplication.
        if _is_shared_memory_promotion(job):
            content_hash = compute_content_hash(f"palace:memory-promotion:{item.id}:{content_hash}")
        elif getattr(item, "source_type", None) == "canon":
            # Canon pages namespace their own key: identical boilerplate in two
            # rooms is legal, and the tenant-wide unique index would reject it.
            content_hash = canon_content_hash(item.id, raw_content)
        existing_id = await db.scalar(
            select(Item.id)
            .where(Item.content_hash == content_hash)
            .where(Item.id != item.id)
            .where(Item.tenant_id == tenant_id)
            .where(Item.status != "failed")
            .where(Item.status != "deleted")
            .where(Item.deleted_at.is_(None))
            .limit(1)
        )
        if existing_id:
            item.status = "failed"
            if job is not None:
                job.status = "duplicate"
                job.progress = 100
                job.duplicate_of = existing_id
                job.completed_at = datetime.now(timezone.utc)
                await record_job_progress_event(
                    db,
                    job=job,
                    phase="dedupe",
                    status="completed",
                    progress=100,
                    message="Duplicate content detected",
                    metadata={"duplicate_of": str(existing_id)},
                )
            await db.commit()
            logger.info(
                "prebuilt item %s is duplicate of item %s",
                item.id,
                existing_id,
            )
            return PrebuiltItemProcessResult(
                status="duplicate",
                item_id=item.id,
                duplicate_of=existing_id,
            )

        item.content_hash = content_hash
        chunks = chunk_text(raw_content)
        embeddings_data = await embedder.embed_texts([chunk["text"] for chunk in chunks])

        await _set_job_progress(db, job, phase="embedded", progress=70)
        await db.commit()

        if enable_ai_enrichment:
            text_preview = item.raw_content[:4000]
            vocabulary = await load_vocabulary(db, tenant_id)
            vocab_result = await db.execute(
                sa_text(
                    "SELECT DISTINCT unnest(tags) AS tag FROM items"
                    " WHERE status='ready' AND tenant_id=:tid AND cardinality(tags) > 0"
                    " LIMIT :tag_limit"
                ).bindparams(tid=tenant_id, tag_limit=VOCABULARY_SQL_LIMIT)
            )
            existing_tags = [row.tag for row in vocab_result]
            summary, tag_result = await asyncio.gather(
                llm.summarize(text_preview),
                llm.generate_tags(
                    text_preview,
                    existing_tags=existing_tags,
                    vocabulary=vocabulary,
                ),
            )
            tag_result = coerce_tag_generation(tag_result)
            if not item.summary:
                item.summary = summary
            # Shadow mode keeps the free tags on the item so ranking does not move
            # until a human reads the comparison. Canonical mode writes the terms.
            written_tags = tag_result.raw_tags if vocabulary.shadow else tag_result.tags
            if not item.tags:
                item.tags = stable_merge_tags(written_tags)
            if not item.categories:
                item.categories = stable_merge_tags(tag_result.categories)
            taxonomy_entry = taxonomy_record(
                vocabulary, tag_result, free_tags=tag_result.raw_tags
            )
            if taxonomy_entry is not None:
                item.metadata_ = {**(item.metadata_ or {}), "taxonomy": taxonomy_entry}

        item.content_chunks = chunks
        apply_effective_date(item)
        item.status = "ready"

        # Retries and stale-job recovery can legitimately replay the same worker path.
        # Clear only the active profile so side-by-side comparison vectors survive.
        embedding_profile = getattr(embedder, "profile", resolve_embedding_profile())
        if is_default_embedding_profile(embedding_profile):
            await db.execute(
                delete(Embedding).where(
                    Embedding.item_id == item.id,
                    Embedding.tenant_id == tenant_id,
                )
            )
        else:
            await db.execute(
                delete(EmbeddingProfileVector)
                .where(
                    EmbeddingProfileVector.item_id == item.id,
                    EmbeddingProfileVector.tenant_id == tenant_id,
                )
                .where(EmbeddingProfileVector.profile_name == embedding_profile.profile_name)
            )

        for chunk, vector in zip(chunks, embeddings_data):
            db.add(
                embedding_record_for_profile(
                    tenant_id=item.tenant_id,
                    item_id=item.id,
                    chunk_index=chunk["index"],
                    chunk_text=chunk["text"],
                    vector=vector,
                    profile=embedding_profile,
                )
            )

        if job is not None:
            job.status = "completed"
            job.progress = 100
            job.error_message = None
            job.completed_at = datetime.now(timezone.utc)
            await record_job_progress_event(
                db,
                job=job,
                phase="completed",
                status="completed",
                progress=100,
                message="Item processing completed",
            )

        await db.commit()
        return PrebuiltItemProcessResult(status="completed", item_id=item.id)

    except Exception as exc:
        await db.rollback()
        logger.exception("prebuilt item processing failed for item %s: %s", item_id, exc)
        try:
            # Rollback expires ORM state in async sessions. Reload by scalar IDs so
            # failure persistence cannot mask the provider error with MissingGreenlet.
            failed_item = await db.get(Item, item_id)
            failed_job = await db.get(Job, job_id) if job_id is not None else None
            if failed_item is not None:
                failed_item.status = "failed"
            if failed_job is not None:
                failed_job.status = "failed"
                failed_job.error_message = str(exc)[:500]
                failed_job.completed_at = datetime.now(timezone.utc)
                metadata: dict[str, object] = {"error_class": exc.__class__.__name__}
                if isinstance(exc, EmbeddingRequestError):
                    metadata.update(
                        {
                            "failure_kind": exc.failure_kind,
                            "retryable": exc.retryable,
                            "provider_status_code": exc.provider_status_code,
                        }
                    )
                await record_job_progress_event(
                    db,
                    job=failed_job,
                    phase="failed",
                    status="failed",
                    progress=failed_job.progress,
                    message=str(exc),
                    metadata=metadata,
                )
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("failed to persist processing error for item %s job %s", item_id, job_id)
        raise
