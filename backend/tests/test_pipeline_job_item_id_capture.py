"""Guard: the pipeline must read ``job.item_id`` exactly once, up front.

Reading it after a commit or rollback touches an expired instance, which makes
SQLAlchemy attempt a lazy refresh outside the async greenlet. That raises
``MissingGreenlet`` instead of doing the IO, and it is how the media dedupe
path failed for every job whose content already existed.
"""

from __future__ import annotations

import pathlib

BASE = pathlib.Path(__file__).resolve().parents[1] / "app" / "pipelines" / "base.py"
LOAD = "job = await self.db.get(Job, job_id)"
CAPTURE = "job_item_id = job.item_id"


def _lines() -> list[str]:
    return BASE.read_text().splitlines()


def test_job_item_id_is_read_once() -> None:
    reads = [line.strip() for line in _lines() if "job.item_id" in line]
    assert len(reads) == 1, f"expected one job.item_id read, found {len(reads)}: {reads}"
    assert reads[0] == CAPTURE


def test_capture_happens_before_the_first_await() -> None:
    lines = _lines()
    load = next(i for i, line in enumerate(lines) if LOAD in line)
    capture = next(i for i, line in enumerate(lines) if CAPTURE in line)
    assert 0 < capture - load <= 8, (
        f"capture must follow the job load immediately; load={load + 1} capture={capture + 1}"
    )
