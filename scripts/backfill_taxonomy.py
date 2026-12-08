#!/usr/bin/env python3
"""Resumable taxonomy backfill for one tenant.

Dry run first. It reports the candidate count, the token cost and the terms the
model produced that the vocabulary does not carry, and writes none of them into
items.tags.

    scripts/backfill_taxonomy.py run --tenant-id default --mode both --limit 500
    scripts/backfill_taxonomy.py run --tenant-id default --mode both --limit 500 --write
    scripts/backfill_taxonomy.py resume --tenant-id default --run-id <uuid> --write
    scripts/backfill_taxonomy.py pause  --tenant-id default --run-id <uuid>
    scripts/backfill_taxonomy.py status --tenant-id default --run-id <uuid>

Exit codes: 0 success, 1 the run finished with failures, 2 the run could not start.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("API_KEY", "taxonomy-backfill-unused")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://taxonomy-backfill:unused@localhost/palace")
os.environ.setdefault("OPENAI_API_KEY", "taxonomy-backfill-unused")
os.environ.setdefault("OPENROUTER_API_KEY", "taxonomy-backfill-unused")
os.environ.setdefault("LLM_API_KEY", "taxonomy-backfill-unused")

from app.database import async_session  # noqa: E402
from app.services.llm import LLMService  # noqa: E402
from app.services.taxonomy_backfill import (  # noqa: E402
    BackfillOptions,
    LeaseHeld,
    create_run,
    exit_code_for,
    get_run,
    request_pause,
    resume_run,
    run_backfill,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Resumable taxonomy backfill.")
    parser.add_argument("action", choices=["run", "resume", "pause", "status"])
    parser.add_argument("--tenant-id", default="default")
    parser.add_argument("--mode", choices=["tags", "placement", "both"], default="tags")
    parser.add_argument("--limit", type=int, default=500, help="Items this invocation may process.")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--run-id", default=None, help="Required for resume, pause and status.")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Persist changes. Omit for a dry run, which still reports cost and unmapped terms.",
    )
    parser.add_argument("--review-file", default=None, help="Where unmapped terms are written.")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON only.")
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    owner = f"cli:{os.getpid()}"

    async with async_session() as db:
        if args.action in ("pause", "status") or (args.action == "resume" and not args.run_id):
            if not args.run_id:
                print("--run-id is required for this action", file=sys.stderr)
                return 2
            run = await get_run(db, uuid.UUID(args.run_id), tenant_id=args.tenant_id)
            if args.action == "pause":
                await request_pause(db, run.id, tenant_id=args.tenant_id)
                run = await get_run(db, run.id, tenant_id=args.tenant_id)
            if args.action == "status":
                print(
                    json.dumps(
                        {
                            "run_id": str(run.id),
                            "status": run.status,
                            "mode": run.mode,
                            "dry_run": run.dry_run,
                            "processed": run.processed_count,
                            "changed": run.changed_count,
                            "failed": run.failure_count,
                            "cursor_id": str(run.cursor_id) if run.cursor_id else None,
                            "estimated_cost_usd": float(run.estimated_cost_usd or 0),
                        },
                        indent=2,
                    )
                )
                return 0
            if args.action == "pause":
                print(json.dumps({"run_id": str(run.id), "status": run.status}))
                return 0

        options = BackfillOptions(
            mode=args.mode,
            dry_run=not args.write,
            limit=args.limit,
            batch_size=args.batch_size,
            review_path=Path(args.review_file) if args.review_file else None,
        )

        if args.action == "resume":
            run = await get_run(db, uuid.UUID(args.run_id), tenant_id=args.tenant_id)
            await resume_run(db, run.id, tenant_id=args.tenant_id)
        else:
            run = await create_run(db, tenant_id=args.tenant_id, options=options)

        try:
            report = await run_backfill(
                db,
                tenant_id=args.tenant_id,
                run=run,
                options=options,
                llm=LLMService(),
                owner=owner,
            )
        except LeaseHeld as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"run {report['run_id']} {report['status']} | mode={report['mode']} "
            f"dry_run={report['dry_run']}"
        )
        print(
            f"  processed={report['processed']} changed={report['changed']} "
            f"skipped={report['skipped']} failed={report['failed']} "
            f"unmapped={report['unmapped_terms']}"
        )
        print(
            f"  cost=${report['estimated_cost_usd']:.4f} "
            f"tokens={report['estimated_input_tokens']} "
            f"remaining={report['remaining_candidates']} "
            f"eta={report['estimated_seconds_remaining']}s"
        )
        print(f"  cursor={report['cursor']}")
        if report.get("review_file"):
            print(f"  review={report['review_file']}")
        for failure in report.get("failures", [])[:5]:
            print(f"  FAILED {failure.get('item_id')}: {failure.get('error')}", file=sys.stderr)

    return exit_code_for(report)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
