"""Contract tests for the failed-job requeue and its checkpointed backfill."""

import json

import pytest

from app.workers.feed_tasks import _is_permanent_failure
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
