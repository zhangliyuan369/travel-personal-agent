from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from travel.execution import Checkpoint, DurableRun, ExecutionConflict, LeaseExpired

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def checkpoint(node="weather", attempt=1):
    return Checkpoint.from_reference(
        node,
        attempt,
        "normalized-input",
        "blob://checkpoint/1",
        "controlled-result",
        "travel@candidate",
        NOW + timedelta(minutes=10),
    )


def test_fencing_rejects_late_worker_after_lease_expiry():
    run = DurableRun(owner="alice", run_id=uuid4())
    token = run.acquire("worker-a", lease_seconds=5, at=NOW)
    with pytest.raises(LeaseExpired):
        run.checkpoint("worker-a", token, checkpoint(), at=NOW + timedelta(seconds=6))
    assert run.status == "RUNNING"


def test_reacquisition_fences_old_worker_and_commits_once():
    run = DurableRun(owner="alice")
    first = run.acquire("worker-a", at=NOW)
    run.transition("worker-a", "RETRY", token=first, at=NOW + timedelta(seconds=1))
    second = run.acquire("worker-b", at=NOW + timedelta(seconds=2))
    assert second > first
    with pytest.raises(LeaseExpired):
        run.transition("worker-a", "DONE", token=first, at=NOW + timedelta(seconds=3))
    run.checkpoint("worker-b", second, checkpoint(), at=NOW + timedelta(seconds=3))
    run.transition("worker-b", "DONE", token=second, at=NOW + timedelta(seconds=4))
    assert run.status == "DONE"
    assert list(run.checkpoints) == ["weather"]
    assert [event.seq for event in run.events] == list(range(1, len(run.events) + 1))


def test_cancel_invalidates_current_lease():
    run = DurableRun(owner="alice")
    token = run.acquire("worker-a", at=NOW)
    run.cancel("api", at=NOW + timedelta(seconds=1))
    assert run.status == "CANCELLED" and run.fencing_token == token + 1
    with pytest.raises(LeaseExpired):
        run.renew("worker-a", token, at=NOW + timedelta(seconds=2))


def test_checkpoint_attempt_is_monotonic_and_transition_is_restricted():
    run = DurableRun(owner="alice")
    token = run.acquire("worker-a", at=NOW)
    run.checkpoint("worker-a", token, checkpoint(attempt=2), at=NOW)
    with pytest.raises(ExecutionConflict, match="stale"):
        run.checkpoint("worker-a", token, checkpoint(attempt=1), at=NOW)
    with pytest.raises(ExecutionConflict, match="invalid transition"):
        run.transition("worker-a", "READY", token=token, at=NOW)


def test_waiting_and_reconcile_have_explicit_human_resolution_paths():
    waiting = DurableRun(owner="alice")
    token = waiting.acquire("worker-a", at=NOW)
    waiting.transition("worker-a", "WAITING", token=token, at=NOW)
    waiting.transition("alice", "READY", at=NOW + timedelta(seconds=1))
    assert waiting.status == "READY"

    reconcile = DurableRun(owner="alice")
    token = reconcile.acquire("worker-a", at=NOW)
    reconcile.transition("worker-a", "RECONCILE", token=token, at=NOW)
    reconcile.transition("reviewer", "REVIEW", at=NOW + timedelta(seconds=1))
    assert reconcile.status == "REVIEW"
