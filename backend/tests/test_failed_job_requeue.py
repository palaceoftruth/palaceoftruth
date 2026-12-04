"""Contract tests for the failed-job requeue and its checkpointed backfill."""

import json
import uuid
from types import SimpleNamespace

import pytest

from app.workers import feed_tasks
from app.workers.feed_tasks import _is_permanent_failure
from scripts import backfill_failed_jobs
from scripts.backfill_failed_jobs import _load_checkpoint, _save_checkpoint


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [youtube] abc: Video unavailable",
        "Private video. Sign in if you've been granted access",
        "This video has been removed by the uploader",
        "The account associated with this video has been terminated",
        "Stale job with no source URL — cannot requeue",
        "Stale image job — source file no longer on disk, please re-upload",
        "Unsupported vision image media type",
    ],
)
def test_permanent_failures_are_not_requeued(message: str) -> None:
    assert _is_permanent_failure(message) is True


@pytest.mark.parametrize(
    "message",
    [
        None,
        "",
        "Vision analysis failed transiently",
        "ERROR: [youtube] abc: Requested format is not available",
        "Vision provider unavailable after bounded retries",
        "connect timeout",
    ],
)
def test_transient_failures_are_requeued(message) -> None:
    assert _is_permanent_failure(message) is False


def test_checkpoint_starts_empty(tmp_path) -> None:
    data = _load_checkpoint(tmp_path / "missing.json")
    assert data["completed"] == []
    assert data["failed"] == {}
    assert data["pending"] == []
    assert data["batches"] == []


def test_checkpoint_round_trips_and_leaves_no_temp_file(tmp_path) -> None:
    path = tmp_path / "backfill.json"
    data = _load_checkpoint(path)
    data["completed"].append("11111111-1111-1111-1111-111111111111")
    data["failed"]["22222222-2222-2222-2222-222222222222"] = "boom"
    _save_checkpoint(path, data)

    reloaded = _load_checkpoint(path)
    assert reloaded["completed"] == ["11111111-1111-1111-1111-111111111111"]
    assert reloaded["failed"] == {"22222222-2222-2222-2222-222222222222": "boom"}
    assert "updated_at" in reloaded
    # The atomic replace must not leave a partial file behind.
    assert not path.with_suffix(".json.tmp").exists()
    json.loads(path.read_text())


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class _FakeSession:
    """Records what the requeue asks of a session without touching a database."""

    def __init__(self, rows):
        self.rows = rows
        self.get_calls = 0
        self.commits = 0

    async def execute(self, *_args, **_kwargs):
        return _FakeResult(self.rows)

    async def get(self, *_args, **_kwargs):
        self.get_calls += 1
        return None

    async def commit(self):
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def _failed_image_row():
    return SimpleNamespace(
        id=uuid.uuid4(),
        job_type="image",
        tenant_id="11111111-1111-1111-1111-111111111111",
        payload={"retry_task": {"task_name": "process_image", "task_kwargs": {}}},
        error_message="Vision analysis failed transiently",
        source_url=None,
        raw_content=None,
        attempt_count=1,
    )


class _FakePool:
    """Stands in for ArqRedis: only the calls the requeue makes."""

    def __init__(self):
        self.deleted = []

    async def delete(self, *keys):
        self.deleted.extend(keys)
        return len(keys)


@pytest.mark.asyncio
async def test_rejected_enqueue_leaves_the_job_failed(monkeypatch) -> None:
    """A rejected enqueue must not move the job to 'queued'.

    Committing 'queued' before the enqueue is what produced the orphans: the row
    became invisible to the selector that only looks for 'failed', while its open
    attempt made every later run abort on "already has an active attempt".
    """
    session = _FakeSession([_failed_image_row()])

    monkeypatch.setattr(feed_tasks, "system_async_session", lambda: session)
    monkeypatch.setattr(
        feed_tasks, "load_retry_task_from_payload", lambda **_kwargs: ("process_image", {})
    )
    monkeypatch.setattr(feed_tasks, "queue_kwargs_for_task", lambda _name: {})

    async def _requeueable(*_args, **_kwargs):
        return True

    monkeypatch.setattr(feed_tasks, "_stale_job_is_requeueable", _requeueable)

    async def _reject(*_args, **_kwargs):
        raise RuntimeError("pool closed")

    monkeypatch.setattr(feed_tasks, "enqueue_worker_job", _reject)

    summary = await feed_tasks.requeue_failed_jobs(_FakePool(), batch_size=1, job_types=["image"])

    assert summary["queued"] == 0
    assert summary["queued_ids"] == []
    assert summary["enqueue_failed"] == 1
    # The row was never loaded or committed, so it stays 'failed' and retryable.
    assert session.get_calls == 0
    assert session.commits == 0


@pytest.mark.asyncio
async def test_silent_no_op_enqueue_leaves_the_job_failed(monkeypatch) -> None:
    """ARQ returns None for a duplicate id instead of raising.

    Counting that as success is how a job ends up 'queued' with no work behind
    it, so a None from a non-media task must be treated as a failure.
    """
    session = _FakeSession([_failed_image_row()])

    monkeypatch.setattr(feed_tasks, "system_async_session", lambda: session)
    monkeypatch.setattr(
        feed_tasks, "load_retry_task_from_payload", lambda **_kwargs: ("process_image", {})
    )
    monkeypatch.setattr(feed_tasks, "queue_kwargs_for_task", lambda _name: {})

    async def _requeueable(*_args, **_kwargs):
        return True

    async def _swallow(*_args, **_kwargs):
        return None

    monkeypatch.setattr(feed_tasks, "_stale_job_is_requeueable", _requeueable)
    monkeypatch.setattr(feed_tasks, "enqueue_worker_job", _swallow)

    summary = await feed_tasks.requeue_failed_jobs(_FakePool(), batch_size=1, job_types=["image"])

    assert summary["queued"] == 0
    assert summary["enqueue_failed"] == 1
    assert session.get_calls == 0
    assert session.commits == 0


@pytest.mark.asyncio
async def test_active_arq_job_is_skipped_without_touching_the_row(monkeypatch) -> None:
    """A job ARQ still owns must not be enqueued twice."""
    session = _FakeSession([_failed_image_row()])

    monkeypatch.setattr(feed_tasks, "system_async_session", lambda: session)
    monkeypatch.setattr(
        feed_tasks, "load_retry_task_from_payload", lambda **_kwargs: ("process_image", {})
    )
    monkeypatch.setattr(feed_tasks, "queue_kwargs_for_task", lambda _name: {})

    async def _not_requeueable(*_args, **_kwargs):
        return False

    async def _should_not_run(*_args, **_kwargs):
        raise AssertionError("enqueue must not be attempted for an active job")

    monkeypatch.setattr(feed_tasks, "_stale_job_is_requeueable", _not_requeueable)
    monkeypatch.setattr(feed_tasks, "enqueue_worker_job", _should_not_run)

    summary = await feed_tasks.requeue_failed_jobs(_FakePool(), batch_size=1, job_types=["image"])

    assert summary["queued"] == 0
    assert summary["skipped_active"] == 1
    assert session.commits == 0


@pytest.mark.asyncio
async def test_accepted_enqueue_marks_the_job_queued(monkeypatch) -> None:
    """The happy path still records the attempt and commits the row."""
    row = _failed_image_row()
    session = _FakeSession([row])
    attempts = []

    class _Job:
        id = row.id
        tenant_id = row.tenant_id
        item_id = None
        status = "failed"
        progress = 100
        error_message = "boom"
        completed_at = "set"

    async def _get(_model, _job_id, **_kwargs):
        session.get_calls += 1
        return _Job()

    session.get = _get  # type: ignore[assignment]

    async def _attempt(_db, *, job_id, tenant_id, trigger, **_kwargs):
        attempts.append((job_id, tenant_id, trigger))

    async def _close(_db, *, job_id, **_kwargs):
        return 0

    async def _requeueable(*_args, **_kwargs):
        return True

    async def _accept(*_args, **_kwargs):
        return object()

    monkeypatch.setattr(feed_tasks, "system_async_session", lambda: session)
    monkeypatch.setattr(
        feed_tasks, "load_retry_task_from_payload", lambda **_kwargs: ("process_image", {})
    )
    monkeypatch.setattr(feed_tasks, "queue_kwargs_for_task", lambda _name: {})
    monkeypatch.setattr(feed_tasks, "_stale_job_is_requeueable", _requeueable)
    monkeypatch.setattr(feed_tasks, "enqueue_worker_job", _accept)
    monkeypatch.setattr(feed_tasks, "create_job_attempt", _attempt)
    monkeypatch.setattr(feed_tasks, "close_stale_active_attempts", _close)

    pool = _FakePool()
    summary = await feed_tasks.requeue_failed_jobs(pool, batch_size=1, job_types=["image"])

    assert summary["queued"] == 1
    assert summary["queued_ids"] == [str(row.id)]
    assert attempts and attempts[0][2] == "nightly_requeue"
    assert session.commits == 1
    # Stale keys are cleared before the enqueue so it cannot be a silent no-op.
    assert f"arq:job:{row.id}" in pool.deleted


@pytest.mark.asyncio
async def test_batch_states_reads_through_the_system_session(monkeypatch) -> None:
    """The drain must not use a tenant-scoped session.

    Under tenant row-level security an unscoped session sees zero rows, so every
    job id in the batch read as missing and each batch burned its full
    --drain-timeout while the work actually completed.
    """
    job_id = str(uuid.uuid4())
    row = SimpleNamespace(id=job_id, status="completed", error_message=None)
    session = _FakeSession([row])
    calls = {"n": 0}

    def _factory():
        calls["n"] += 1
        return session

    monkeypatch.setattr(backfill_failed_jobs, "system_async_session", _factory)

    states = await backfill_failed_jobs._batch_states([job_id])

    assert calls["n"] == 1
    assert states[job_id] == ("completed", None)
