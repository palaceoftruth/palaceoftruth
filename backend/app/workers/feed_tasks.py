"""ARQ task functions for RSS/Atom feed ingestion."""
import asyncio
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Collection, Sequence

from arq.jobs import Job as ArqJob, JobStatus
from sqlalchemy import bindparam, select, text

from app.config import settings
from app.database import async_session
from app.ingest_sanitize import sanitize_summary, sanitize_title
from app.models.feed import Feed
from app.models.item import Item
from app.models.job import Job
from app.pipelines.feed import FeedPipeline
from app.services.job_attempts import close_stale_active_attempts, create_job_attempt
from app.workers.queues import DEFAULT_WORKER_QUEUE, MEDIA_TASK_NAMES
from app.workers.queues import (
    enqueue_palace_job,
    enqueue_tenant_job,
    enqueue_worker_job,
    queue_kwargs_for_task,
)
from app.utils.job_payloads import load_retry_task_from_payload
from app.utils.webhook import maybe_dispatch_webhook

logger = logging.getLogger(__name__)


def tenant_async_session(tenant_id: str):
    try:
        return async_session(info={"tenant_id": tenant_id, "system_access": False})
    except TypeError:
        return async_session()


def system_async_session():
    try:
        return async_session(info={"tenant_id": "__unbound__", "system_access": True})
    except TypeError:
        return async_session()


async def _feed_tenant(feed_id: str, tenant_id: str | None) -> str:
    if tenant_id is not None:
        return str(tenant_id)
    parsed_feed_id = uuid.UUID(feed_id)
    async with system_async_session() as db:
        resolved = await db.scalar(select(Feed.tenant_id).where(Feed.id == parsed_feed_id))
    if resolved is None:
        raise ValueError(f"Legacy feed queue row {feed_id} was not found")
    return str(resolved)

_JOB_TYPE_TO_TASK = {
    "media": "process_media",
    "video": "process_media",
    "youtube": "process_media",
    "webpage": "process_webpage",
    "pdf": "process_pdf",
    "doc": "process_doc",
    "image": "process_image",
    "note": "process_note",
}

# Jobs stuck in these states longer than these thresholds are considered orphaned
_STALE_PROCESSING_MINUTES = max(35, settings.media_download_timeout_seconds // 60 + 5)
_STALE_QUEUED_MINUTES = 30       # ARQ dropped the queue on worker restart
_ACTIVE_ARQ_STATUSES = {JobStatus.queued, JobStatus.deferred, JobStatus.in_progress}

# Nightly failed-job requeue. Bounded on age, attempts and batch so a
# permanently broken source cannot loop forever.
_FAILED_REQUEUE_JOB_TYPES = ("media", "video", "youtube", "webpage", "pdf", "doc", "image", "note")
_FAILED_REQUEUE_WINDOW_DAYS = 7
_FAILED_REQUEUE_MAX_ATTEMPTS = 3
_FAILED_REQUEUE_BATCH = 25
# Errors no retry can fix. Matched case-insensitively against the stored
# message so a removed video is not re-downloaded every night.
_PERMANENT_FAILURE_MARKERS = (
    "video unavailable",
    "private video",
    "has been removed",
    "account associated with this video has been terminated",
    "not available in your country",
    "unsupported vision image media type",
    "no source url",
    "source file no longer on disk",
)


def _is_permanent_failure(error_message: str | None) -> bool:
    if not error_message:
        return False
    lowered = error_message.lower()
    return any(marker in lowered for marker in _PERMANENT_FAILURE_MARKERS)


async def _stale_job_is_requeueable(redis, job_id: str, *, queue_name: str = DEFAULT_WORKER_QUEUE) -> bool:
    """Return true only when Redis no longer has an active ARQ job for the DB row."""
    try:
        status = await ArqJob(job_id, redis=redis, _queue_name=queue_name).status()
    except Exception as exc:
        logger.warning(
            "requeue_stale_jobs: could not inspect ARQ status for job %s; leaving DB row unchanged: %s",
            job_id,
            exc,
        )
        return False
    if status in _ACTIVE_ARQ_STATUSES:
        logger.info("requeue_stale_jobs: job %s is still %s in ARQ; skipping", job_id, status.value)
        return False
    if status == JobStatus.complete:
        logger.warning("requeue_stale_jobs: job %s has a completed ARQ result but stale DB state; skipping duplicate enqueue", job_id)
        return False
    return True


def _extract_pdf_retry_payload(file_path: str) -> tuple[str, dict]:
    """Rebuild the PDF worker payload from the original temp file."""
    import fitz

    doc = fitz.open(file_path)
    try:
        metadata: dict[str, object] = {
            "page_count": len(doc),
            "file_size_bytes": os.path.getsize(file_path),
        }
        info = doc.metadata or {}
        if info.get("title"):
            metadata["doc_title"] = info["title"]
        if info.get("author"):
            metadata["doc_author"] = info["author"]
            metadata["author"] = info["author"]
        pages = [doc[index].get_text() for index in range(len(doc))]
    finally:
        doc.close()

    extracted_text = "\n\n".join(page for page in pages if page.strip())
    metadata["word_count"] = len(extracted_text.split())
    if not extracted_text.strip():
        raise ValueError("No text could be extracted from stale PDF job")
    return extracted_text, metadata


async def requeue_stale_jobs(ctx: dict) -> None:
    """Detect jobs orphaned by worker restarts and re-enqueue them.

    ARQ does not recover in-flight jobs after a worker crash — they remain
    stuck in 'processing' or 'queued' forever. This cron runs every 15 minutes
    and resets + re-enqueues any job that has been in those states too long.
    """
    async with system_async_session() as db:
        result = await db.execute(text(f"""
            SELECT j.id, j.job_type, j.status, j.item_id, j.tenant_id, j.payload,
                   i.source_url, i.title, i.raw_content
            FROM jobs j
            LEFT JOIN items i ON j.item_id = i.id
            WHERE (
                (j.status = 'processing' AND j.created_at < NOW() - INTERVAL '{_STALE_PROCESSING_MINUTES} minutes')
                OR
                (j.status = 'queued'     AND j.created_at < NOW() - INTERVAL '{_STALE_QUEUED_MINUTES} minutes')
            )
            AND j.job_type IN ('media', 'video', 'youtube', 'webpage', 'pdf', 'doc', 'image', 'note')
        """))
        stale = result.fetchall()

    if not stale:
        return

    logger.warning("requeue_stale_jobs: found %d stale job(s)", len(stale))

    for row in stale:
        job_id = str(row.id)
        task_name = _JOB_TYPE_TO_TASK.get(row.job_type)
        if not task_name:
            logger.warning("requeue_stale_jobs: unknown job_type %s for job %s", row.job_type, job_id)
            continue
        queue_kwargs = queue_kwargs_for_task(task_name)
        queue_names = [queue_kwargs.get("_queue_name", DEFAULT_WORKER_QUEUE)]
        if DEFAULT_WORKER_QUEUE not in queue_names:
            queue_names.append(DEFAULT_WORKER_QUEUE)
        if not all(
            [
                await _stale_job_is_requeueable(ctx["redis"], job_id, queue_name=queue_name)
                for queue_name in queue_names
            ]
        ):
            continue

        is_url_job = row.job_type in ("media", "video", "youtube", "webpage")
        if is_url_job and not row.source_url:
            logger.warning("requeue_stale_jobs: job %s has no source_url, marking failed", job_id)
            async with system_async_session() as db:
                job = await db.get(Job, row.id)
                if job:
                    job.status = "failed"
                    job.error_message = "Stale job with no source URL — cannot requeue"
                    job.completed_at = datetime.now(timezone.utc)
                    await db.commit()
            await maybe_dispatch_webhook(ctx["redis"], job_id)
            continue

        restored = load_retry_task_from_payload(
            job_type=row.job_type,
            job_id=row.id,
            tenant_id=row.tenant_id,
            payload=row.payload,
            expected_task_name=task_name,
        )
        if restored is not None:
            task_name, task_kwargs = restored
            if is_url_job:
                task_kwargs["url"] = row.source_url
        else:
            task_kwargs: dict = {"job_id": job_id, "tenant_id": row.tenant_id}

            if is_url_job:
                task_kwargs["url"] = row.source_url

            elif row.job_type == "pdf":
                file_path = f"/tmp/palaceoftruth/{job_id}.pdf"
                if row.raw_content:
                    task_kwargs["extracted_text"] = row.raw_content
                    task_kwargs["pdf_metadata"] = {}
                elif not os.path.exists(file_path):
                    logger.warning("requeue_stale_jobs: PDF file gone for job %s, marking failed", job_id)
                    async with system_async_session() as db:
                        job = await db.get(Job, row.id)
                        if job:
                            job.status = "failed"
                            job.error_message = "Stale PDF job — source file no longer on disk, please re-upload"
                            job.completed_at = datetime.now(timezone.utc)
                            await db.commit()
                    await maybe_dispatch_webhook(ctx["redis"], job_id)
                    continue
                else:
                    try:
                        extracted_text, pdf_metadata = _extract_pdf_retry_payload(file_path)
                    except Exception as exc:
                        logger.warning("requeue_stale_jobs: PDF retry extraction failed for job %s: %s", job_id, exc)
                        async with system_async_session() as db:
                            job = await db.get(Job, row.id)
                            if job:
                                job.status = "failed"
                                job.error_message = "Stale PDF job — could not rebuild retry payload from source file"
                                job.completed_at = datetime.now(timezone.utc)
                                await db.commit()
                        await maybe_dispatch_webhook(ctx["redis"], job_id)
                        continue
                    task_kwargs["extracted_text"] = extracted_text
                    task_kwargs["pdf_metadata"] = pdf_metadata

            elif row.job_type in ("doc", "image"):
                # doc/image: temp file is gone after background task; retry from raw_content if available
                if not row.raw_content:
                    logger.warning("requeue_stale_jobs: job %s (%s) has no raw_content, marking failed", job_id, row.job_type)
                    async with system_async_session() as db:
                        job = await db.get(Job, row.id)
                        if job:
                            job.status = "failed"
                            job.error_message = f"Stale {row.job_type} job — source file no longer on disk, please re-upload"
                            job.completed_at = datetime.now(timezone.utc)
                            await db.commit()
                    await maybe_dispatch_webhook(ctx["redis"], job_id)
                    continue
                if row.job_type == "doc":
                    task_kwargs["extracted_text"] = row.raw_content
                    task_kwargs["doc_metadata"] = {}
                else:
                    task_kwargs["description"] = row.raw_content
                    task_kwargs["image_metadata"] = {}

            elif row.job_type == "note":
                if not row.raw_content:
                    async with system_async_session() as db:
                        job = await db.get(Job, row.id)
                        if job:
                            job.status = "failed"
                            job.error_message = "Stale note job with no content — re-ingest required"
                            job.completed_at = datetime.now(timezone.utc)
                            await db.commit()
                    await maybe_dispatch_webhook(ctx["redis"], job_id)
                    continue
                task_kwargs["title"] = row.title or ""
                task_kwargs["content"] = row.raw_content

        # Reset job state and re-enqueue
        async with system_async_session() as db:
            job = await db.get(Job, row.id)
            if job:
                requeued_at = datetime.now(timezone.utc)
                job.status = "queued"
                job.progress = 0
                job.error_message = None
                job.completed_at = None
                job.duplicate_of = None
                job.created_at = requeued_at
                item_id = getattr(job, "item_id", None)
                if item_id:
                    item = await db.get(Item, item_id)
                    if item:
                        item.status = "processing"
                await db.commit()

        if task_name in ("process_media", "process_youtube"):
            await enqueue_worker_job(ctx["redis"], task_name, _job_id=job_id, **task_kwargs)
        else:
            await enqueue_worker_job(
                ctx["redis"], task_name, _job_id=job_id, **queue_kwargs, **task_kwargs
            )
        logger.info("requeue_stale_jobs: requeued job %s (%s) → %s", job_id, row.job_type, task_name)


async def requeue_failed_jobs(
    arq_pool,
    *,
    batch_size: int = _FAILED_REQUEUE_BATCH,
    job_types: Sequence[str] = _FAILED_REQUEUE_JOB_TYPES,
    max_attempts: int = _FAILED_REQUEUE_MAX_ATTEMPTS,
    window_days: int = _FAILED_REQUEUE_WINDOW_DAYS,
    exclude_job_ids: Collection[uuid.UUID] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Re-enqueue a bounded batch of failed jobs.

    Used nightly by the scheduler and by ``scripts/backfill_failed_jobs.py``
    for a controlled sweep. A job is skipped when its stored error is
    permanent, when it has already been attempted ``max_attempts`` times, or
    when it is older than ``window_days``. Those three bounds are what stop a
    permanently broken source from being retried every night forever.
    """
    excluded = {str(job_id) for job_id in (exclude_job_ids or ())}
    summary: dict[str, Any] = {
        "considered": 0,
        "queued": 0,
        "queued_ids": [],
        "skipped_permanent": 0,
        "skipped_attempts": 0,
        "skipped_excluded": 0,
        "skipped_unrebuildable": 0,
        "skipped_active": 0,
        "enqueue_failed": 0,
    }

    stmt = text(
        """
        SELECT j.id, j.job_type, j.tenant_id, j.payload, j.error_message,
               i.source_url, i.raw_content,
               (SELECT count(*) FROM job_attempts a WHERE a.job_id = j.id) AS attempt_count
        FROM jobs j
        LEFT JOIN items i ON i.id = j.item_id
        WHERE j.status = 'failed'
          AND j.job_type IN :job_types
          AND COALESCE(j.completed_at, j.created_at)
              > NOW() - make_interval(days => :window_days)
        ORDER BY COALESCE(j.completed_at, j.created_at) ASC
        LIMIT :limit
        """
    ).bindparams(bindparam("job_types", expanding=True))

    async with system_async_session() as db:
        result = await db.execute(
            stmt,
            {
                "job_types": list(job_types),
                "window_days": window_days,
                # Headroom: permanent failures and exhausted jobs are skipped
                # without counting against the batch.
                "limit": max(batch_size * 4, batch_size),
            },
        )
        rows = result.fetchall()

    for row in rows:
        if summary["queued"] >= batch_size:
            break
        summary["considered"] += 1

        if str(row.id) in excluded:
            summary["skipped_excluded"] += 1
            continue
        if _is_permanent_failure(row.error_message):
            summary["skipped_permanent"] += 1
            continue
        if int(row.attempt_count or 0) >= max_attempts:
            summary["skipped_attempts"] += 1
            continue

        task_name = _JOB_TYPE_TO_TASK.get(row.job_type)
        if not task_name:
            summary["skipped_unrebuildable"] += 1
            continue

        restored = load_retry_task_from_payload(
            job_type=row.job_type,
            job_id=row.id,
            tenant_id=row.tenant_id,
            payload=row.payload,
            expected_task_name=task_name,
        )
        if restored is None:
            # Without a stored payload the task cannot be rebuilt from the job
            # row alone. Leave it failed rather than enqueue a job that will
            # fail again for a different reason.
            summary["skipped_unrebuildable"] += 1
            continue

        task_name, task_kwargs = restored
        if row.job_type in ("media", "video", "youtube", "webpage"):
            task_kwargs["url"] = row.source_url

        if dry_run:
            summary["queued"] += 1
            summary["queued_ids"].append(str(row.id))
            continue

        # Enqueue first. The job row must stay 'failed' until ARQ has accepted
        # the work, otherwise a rejected enqueue leaves an orphan: status
        # 'queued' with an open attempt, invisible to this selector, and every
        # later run aborts on "already has an active attempt".
        try:
            queue_kwargs = queue_kwargs_for_task(task_name)
            queue_name = queue_kwargs.get("_queue_name", DEFAULT_WORKER_QUEUE)
            if not await _stale_job_is_requeueable(arq_pool, str(row.id), queue_name=queue_name):
                # ARQ still owns this id, or holds a completed result for it.
                # Enqueueing again would be a silent no-op.
                summary["skipped_active"] += 1
                continue
            # Nothing live owns the id, so any surviving arq: keys are
            # leftovers. They make enqueue_job return None without queueing,
            # which is how a job can be marked 'queued' and never run.
            await arq_pool.delete(f"arq:job:{row.id}", f"arq:result:{row.id}")
            enqueued = await enqueue_worker_job(
                arq_pool, task_name, _job_id=str(row.id), **queue_kwargs, **task_kwargs
            )
            if enqueued is None and task_name not in MEDIA_TASK_NAMES:
                raise RuntimeError(f"ARQ did not queue job {row.id}")
        except Exception as exc:  # noqa: BLE001 - one bad enqueue must not stop the batch
            logger.exception("requeue_failed_jobs: enqueue failed for job %s: %s", row.id, exc)
            summary["enqueue_failed"] += 1
            continue

        async with system_async_session() as db:
            job = await db.get(Job, row.id)
            if job is None or job.status != "failed":
                continue
            job.status = "queued"
            job.progress = 0
            job.error_message = None
            job.completed_at = None
            if job.item_id:
                item = await db.get(Item, job.item_id)
                if item:
                    item.status = "processing"
            # A stale attempt here is a leftover from an earlier rejected
            # enqueue; close it so create_job_attempt cannot abort the batch.
            await close_stale_active_attempts(db, job_id=job.id)
            await create_job_attempt(
                db,
                job_id=job.id,
                tenant_id=job.tenant_id,
                trigger="nightly_requeue",
            )
            await db.commit()

        summary["queued"] += 1
        summary["queued_ids"].append(str(row.id))

    return summary


async def requeue_failed_jobs_task(ctx: dict) -> None:
    """Nightly scheduler entry point."""
    summary = await requeue_failed_jobs(ctx["redis"])
    logger.info("requeue_failed_jobs: %s", summary)


async def poll_all_feeds(ctx: dict) -> None:
    """Cron dispatcher: query feeds due for polling and enqueue poll_feed for each."""
    async with system_async_session() as db:
        result = await db.execute(text("""
            SELECT id, tenant_id FROM feeds
            WHERE enabled = true
            AND deleted_at IS NULL
            AND (
                last_fetched_at IS NULL
                OR last_fetched_at < NOW() - (poll_interval || ' seconds')::interval
            )
        """))
        feeds_due = [(str(row.id), row.tenant_id) for row in result]

    for feed_id, tenant_id in feeds_due:
        await enqueue_tenant_job(
            ctx["redis"], "poll_feed", feed_id=feed_id, tenant_id=tenant_id
        )

    logger.info("poll_all_feeds: dispatched %d jobs", len(feeds_due))


async def poll_feed(ctx: dict, feed_id: str, tenant_id: str | None = None) -> None:
    """Fetch feed XML, parse entries, enqueue per-article jobs."""
    tenant_id = await _feed_tenant(feed_id, tenant_id)
    import feedparser
    from app.utils.outbound_http import fetch_public_http_bytes
    from app.utils.safe_xml import parse_safe_xml

    async with tenant_async_session(tenant_id) as db:
        feed = await db.get(Feed, uuid.UUID(feed_id))
        if not feed or not feed.enabled or feed.deleted_at is not None:
            logger.info("poll_feed: skipping feed %s (missing or disabled)", feed_id)
            return
        if tenant_id != feed.tenant_id:
            logger.warning(
                "poll_feed: rejected tenant mismatch for feed %s (job=%s, database=%s)",
                feed_id,
                tenant_id,
                feed.tenant_id,
            )
            return

        headers = {}
        if feed.etag:
            headers["If-None-Match"] = feed.etag
        if feed.last_modified:
            headers["If-Modified-Since"] = feed.last_modified

        try:
            feed_bytes, response = await asyncio.to_thread(
                fetch_public_http_bytes,
                feed.url,
                headers=headers,
                raise_for_status=False,
            )
            status = response.status_code
            if status == 304:
                # Not modified — update timestamp and return
                feed.last_fetched_at = datetime.now(timezone.utc)
                await db.commit()
                logger.info("poll_feed: feed %s not modified (304)", feed_id)
                return
            if status >= 400:
                raise ValueError(f"HTTP {status}")
            parse_safe_xml(feed_bytes)
            parsed = feedparser.parse(
                feed_bytes,
                response_headers=dict(response.headers),
            )
        except Exception as exc:
            feed.consecutive_failures += 1
            feed.last_error = str(exc)[:500]
            if feed.consecutive_failures >= settings.feed_max_failures:
                feed.enabled = False
                feed.paused_reason = "auto_disabled"
                logger.warning(
                    "poll_feed: feed %s auto-disabled after %d consecutive failures",
                    feed_id,
                    feed.consecutive_failures,
                )
            await db.commit()
            raise

        # Update conditional request headers for next poll
        if parsed.get("etag"):
            feed.etag = parsed.etag
        if parsed.get("modified"):
            feed.last_modified = parsed.modified

        # The feed document is publisher-controlled. Flatten the display strings
        # before they are persisted (L-15); the link is stored as-is because it
        # is only ever used as a URL, never as markup.
        feed.feed_metadata = {
            "feed_title": sanitize_title(parsed.feed.get("title")) or None,
            "site_url": parsed.feed.get("link"),
            "description": sanitize_summary(
                parsed.feed.get("description") or parsed.feed.get("subtitle")
            )
            or None,
        }
        feed.consecutive_failures = 0
        feed.last_error = None
        feed.last_fetched_at = datetime.now(timezone.utc)
        await db.commit()

        # Enqueue per-article jobs (cap at 50 for historical backfill)
        entries = parsed.entries[:50]
        enqueued = 0
        for entry in entries:
            entry_url = entry.get("link") or entry.get("id")
            if not entry_url:
                continue
            await enqueue_tenant_job(
                ctx["redis"],
                "process_feed_item",
                feed_id=feed_id,
                entry_url=entry_url,
                entry_title=entry.get("title", ""),
                entry_summary=entry.get("summary", ""),
                entry_author=entry.get("author"),
                entry_published=entry.get("published"),
                entry_guid=entry.get("id"),
                tenant_id=tenant_id,
            )
            enqueued += 1

        logger.info("poll_feed: feed %s — enqueued %d article jobs", feed_id, enqueued)


async def process_feed_item(
    ctx: dict,
    feed_id: str,
    entry_url: str,
    *,
    tenant_id: str | None = None,
    entry_title: str = "",
    entry_summary: str = "",
    entry_author: str | None = None,
    entry_published: str | None = None,
    entry_guid: str | None = None,
) -> None:
    """Run FeedPipeline for one article; enqueue relationship extraction on success."""
    tenant_id = await _feed_tenant(feed_id, tenant_id)
    async with tenant_async_session(tenant_id) as db:
        feed = await db.get(Feed, uuid.UUID(feed_id))
        if not feed:
            logger.warning("process_feed_item: feed %s not found", feed_id)
            return
        if tenant_id != feed.tenant_id:
            logger.warning(
                "process_feed_item: rejected tenant mismatch for feed %s (job=%s, database=%s)",
                feed_id,
                tenant_id,
                feed.tenant_id,
            )
            return

        pipeline = FeedPipeline(db, ctx["embedder"], ctx["llm"])
        item_id = await pipeline.process_entry(
            feed=feed,
            entry_url=entry_url,
            entry_title=entry_title,
            entry_summary=entry_summary,
            entry_author=entry_author,
            entry_published=entry_published,
            entry_guid=entry_guid,
            tenant_id=tenant_id,
        )

    if item_id:
        await enqueue_tenant_job(
            ctx["redis"],
            "extract_relationships",
            item_id=str(item_id),
            tenant_id=tenant_id,
        )
        await enqueue_palace_job(ctx["redis"], "mark_item_dirty_and_schedule", item_id=str(item_id), tenant_id=tenant_id, reason="ingest")
        logger.info("process_feed_item: item %s ready, relationships enqueued", item_id)
