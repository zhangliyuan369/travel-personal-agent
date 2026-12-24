import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from travel.durable_store import DurableStore
from travel.execution import Checkpoint, DurableRun, LeaseExpired

DSN = os.getenv("TRAVEL_TEST_POSTGRES_DSN")


@pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
def test_worker_takeover_fences_late_commit_and_preserves_events():
    store = DurableStore(DSN)
    store.initialize()
    run = DurableRun(owner="durable-test")
    store.create(run)
    claimed = store.claim("worker-a", lease_seconds=30)
    assert claimed is not None
    _, first = claimed

    with store._connect() as db:
        db.execute(
            "UPDATE travel_execution_runs SET lease_until=now()-interval '1 second' WHERE run_id=%s",
            (run.run_id,),
        )
        db.commit()

    assert store.expire_leases() == 1
    with pytest.raises(LeaseExpired):
        store.finish(run.run_id, "worker-a", first, "DONE")

    _, second = store.claim("worker-b", lease_seconds=30)
    assert second > first
    checkpoint = Checkpoint.from_reference(
        "weather",
        1,
        "normalized-input",
        "blob://durable-test/1",
        "controlled-result",
        "travel@candidate",
        datetime.now(UTC) + timedelta(minutes=5),
    )
    store.checkpoint(run.run_id, "worker-b", second, checkpoint)
    store.finish(run.run_id, "worker-b", second, "DONE")

    result = store.get(run.run_id)
    assert result.status == "DONE"
    events = store.events(run.run_id)
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert [event.status for event in events] == [
        "READY",
        "RUNNING",
        "RETRY",
        "RUNNING",
        "DONE",
    ]


@pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
def test_cancel_invalidates_worker_lease():
    store = DurableStore(DSN)
    store.initialize()
    run = DurableRun(owner="durable-cancel", run_id=uuid4())
    store.create(run)
    _, token = store.claim("worker-c", lease_seconds=30)
    store.cancel(run.run_id)

    with pytest.raises(LeaseExpired):
        store.renew(run.run_id, "worker-c", token)
    assert store.get(run.run_id).status == "CANCELLED"
