#!/usr/bin/env python3
"""Bounded, checkpointed backfill of failed Palace jobs.

One batch at a time: queue a batch, wait for every job in it to reach a
terminal state, record the outcome, then move on. The checkpoint is written
atomically after each batch, so an interrupted run resumes where it stopped
instead of re-queueing work that already succeeded.

Usage (inside the cluster, from the backend image):

    python -m scripts.backfill_failed_jobs \
        --job-type image --batch-size 25 \
        --checkpoint /tmp/palace-backfill-image.json

    python -m scripts.backfill_failed_jobs \
        --job-type media --batch-size 25 --window-days 120 \
        --checkpoint /tmp/palace-backfill-media.json

Add ``--dry-run`` first: it reports what would be queued and touches nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, text

from app.database import system_async_session
from app.workers.feed_tasks import requeue_failed_jobs

logger = logging.getLogger("backfill_failed_jobs")

_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"completed": [], "failed": {}, "pending": [], "batches": [], "started_at": _now()}
    with path.open() as handle:
        data = json.load(handle)
    data.setdefault("completed", [])
    data.setdefault("failed", {})
    data.setdefault("pending", [])
    data.setdefault("batches", [])
    data.setdefault("started_at", _now())
    return data


def _save_checkpoint(path: Path, data: dict[str, Any]) -> None:
    data["updated_at"] = _now()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


async def _batch_states(job_ids: list[str]) -> dict[str, tuple[str, str | None]]:
    if not job_ids:
        return {}
    stmt = text(
        "SELECT id, status, error_message FROM jobs WHERE id::text IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    # system_async_session, not async_session: the tenant-scoped session has no
    # tenant set here, so row-level security returns zero rows and every job id
    # in the batch reads as "missing". That made every batch burn its full
    # --drain-timeout and report completed=0 while the work actually ran.
    async with system_async_session() as db:
        rows = (await db.execute(stmt, {"ids": job_ids})).fetchall()
    return {str(row.id): (row.status, row.error_message) for row in rows}


async def _wait_for_batch(job_ids: list[str], *, timeout_seconds: int, poll_seconds: int) -> dict[str, tuple[str, str | None]]:
    """Poll until no job in the batch is still queued or processing."""
    deadline = asyncio.get_event_loop().time() + timeout_seconds
    while True:
        states = await _batch_states(job_ids)
        active = [
            job_id
            for job_id, (status, _error) in states.items()
            if status not in _TERMINAL_STATUSES
        ]
        missing = [job_id for job_id in job_ids if job_id not in states]
        if not active and not missing:
            return states
        if asyncio.get_event_loop().time() >= deadline:
            logger.warning(
                "batch drain timed out: %d still active, %d missing", len(active), len(missing)
            )
            return states
        await asyncio.sleep(poll_seconds)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--job-type",
        action="append",
        dest="job_types",
        help="Job type to backfill. Repeat for several. Default: image.",
    )
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--window-days", type=int, default=7, help="Only jobs failed within this many days.")
    parser.add_argument("--max-attempts", type=int, default=3, help="Skip jobs with this many attempts already.")
    parser.add_argument("--max-batches", type=int, default=0, help="0 means until nothing is left.")
    parser.add_argument("--drain-timeout", type=int, default=7200, help="Seconds to wait for one batch.")
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument("--pause-seconds", type=int, default=10, help="Pause between batches.")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


async def _main() -> int:
    args = _parse_args()
    job_types = tuple(args.job_types or ["image"])
    checkpoint = _load_checkpoint(args.checkpoint)

    known = set(checkpoint["completed"]) | set(checkpoint["failed"])
    logger.info(
        "start job_types=%s batch=%d window=%dd checkpoint=%s known=%d",
        ",".join(job_types),
        args.batch_size,
        args.window_days,
        args.checkpoint,
        len(known),
    )

    pool = None
    if not args.dry_run:
        from arq import create_pool

        from app.config import make_redis_settings
        from app.workers.serialization import job_deserializer, job_serializer

        pool = await create_pool(
            make_redis_settings(),
            job_serializer=job_serializer,
            job_deserializer=job_deserializer,
        )

    batches_run = 0
    try:
        while True:
            summary = await requeue_failed_jobs(
                pool,
                batch_size=args.batch_size,
                job_types=job_types,
                max_attempts=args.max_attempts,
                window_days=args.window_days,
                exclude_job_ids={job_id for job_id in known if job_id},
                dry_run=args.dry_run,
            )
            queued_ids = list(summary.get("queued_ids") or [])
            logger.info(
                "batch %d: queued=%d considered=%d skipped(permanent=%d attempts=%d unrebuildable=%d)",
                batches_run + 1,
                summary["queued"],
                summary["considered"],
                summary["skipped_permanent"],
                summary["skipped_attempts"],
                summary["skipped_unrebuildable"],
            )
            if not queued_ids:
                break

            batches_run += 1
            record: dict[str, Any] = {
                "batch": batches_run,
                "queued_at": _now(),
                "job_ids": queued_ids,
                "skipped": {
                    "permanent": summary["skipped_permanent"],
                    "attempts": summary["skipped_attempts"],
                    "unrebuildable": summary["skipped_unrebuildable"],
                },
            }

            if args.dry_run:
                record["dry_run"] = True
                checkpoint["batches"].append(record)
                _save_checkpoint(args.checkpoint, checkpoint)
                break

            states = await _wait_for_batch(
                queued_ids,
                timeout_seconds=args.drain_timeout,
                poll_seconds=args.poll_seconds,
            )
            completed = [job_id for job_id, (status, _e) in states.items() if status == "completed"]
            failed = {
                job_id: (error or "failed")
                for job_id, (status, error) in states.items()
                if status == "failed"
            }
            still_active = [
                job_id for job_id, (status, _e) in states.items() if status not in _TERMINAL_STATUSES
            ]

            checkpoint["completed"].extend(completed)
            checkpoint["failed"].update(failed)
            checkpoint["pending"] = still_active
            record.update(
                {"finished_at": _now(), "completed": len(completed), "failed": len(failed), "still_active": len(still_active)}
            )
            checkpoint["batches"].append(record)
            _save_checkpoint(args.checkpoint, checkpoint)

            logger.info(
                "batch %d done: completed=%d failed=%d still_active=%d total_completed=%d",
                batches_run,
                len(completed),
                len(failed),
                len(still_active),
                len(checkpoint["completed"]),
            )

            known = set(checkpoint["completed"]) | set(checkpoint["failed"])
            if args.max_batches and batches_run >= args.max_batches:
                logger.info("stopping: reached --max-batches %d", args.max_batches)
                break
            await asyncio.sleep(args.pause_seconds)
    finally:
        if pool is not None:
            await pool.close()

    print(
        json.dumps(
            {
                "batches": batches_run,
                "completed": len(checkpoint["completed"]),
                "failed": len(checkpoint["failed"]),
                "pending": len(checkpoint["pending"]),
                "checkpoint": str(args.checkpoint),
            }
        )
    )
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(_main()))
