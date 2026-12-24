"""Disposable PostgreSQL recovery drill for the durable execution protocol."""

import argparse
import json
import os
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import uuid4

from travel.durable_store import DurableStore
from travel.execution import Checkpoint, DurableRun, LeaseExpired


def drill(dsn: str) -> dict:
    started = perf_counter()
    owner = "recovery-eval-" + uuid4().hex
    store = DurableStore(dsn)
    store.initialize()
    run = DurableRun(owner=owner)
    store.create(run)
    first = store.claim("worker-a", lease_seconds=30, run_id=run.run_id)
    if first is None:
        raise RuntimeError("worker-a could not claim the run")
    _, first_token = first

    with store._connect() as db:
        db.execute(
            "UPDATE travel_execution_runs SET lease_until=now()-interval '1 second' WHERE run_id=%s",
            (run.run_id,),
        )
        db.commit()

    expired = store.expire_leases()
    stale_rejected = False
    try:
        store.finish(run.run_id, "worker-a", first_token, "DONE")
    except LeaseExpired:
        stale_rejected = True

    second = store.claim("worker-b", lease_seconds=30, run_id=run.run_id)
    if second is None:
        raise RuntimeError("worker-b could not take over the run")
    _, second_token = second
    store.checkpoint(
        run.run_id,
        "worker-b",
        second_token,
        Checkpoint.from_reference(
            "plan",
            1,
            "normalized-input",
            "receipt://recovery-eval/1",
            "controlled-result",
            "recovery-eval@1",
            datetime.now(UTC) + timedelta(minutes=5),
        ),
    )
    store.finish(run.run_id, "worker-b", second_token, "DONE")
    events = store.events(run.run_id)
    result = store.get(run.run_id)
    checks = {
        "lease_expired": expired == 1,
        "stale_worker_rejected": stale_rejected,
        "fencing_token_advanced": second_token > first_token,
        "checkpoint_persisted": len(store.events(run.run_id)) == 5,
        "terminal_done": result.status == "DONE",
        "monotonic_events": [event.seq for event in events] == list(range(1, 6)),
    }
    if not all(checks.values()):
        raise AssertionError(checks)
    return {
        "status": "passed",
        "checks": checks,
        "events": [event.status for event in events],
        "elapsed_ms": round((perf_counter() - started) * 1000, 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=os.getenv("TRAVEL_TEST_POSTGRES_DSN"))
    args = parser.parse_args()
    if not args.dsn:
        raise SystemExit("TRAVEL_TEST_POSTGRES_DSN or --dsn is required")
    print(json.dumps(drill(args.dsn), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
