import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from travel.durable_store import DurableStore
from travel.planning import Planner, PlanTurn


class FakeDurableStore:
    def __init__(self):
        self.calls = []

    def create(self, run):
        self.calls.append(("create", run.run_id))

    def save_request(self, *_args):
        self.calls.append(("save_request",))

    def renew(self, *_args):
        self.calls.append(("renew",))

    def claim(self, worker, lease_seconds, run_id):
        self.calls.append(("claim", worker, lease_seconds, run_id))
        return SimpleNamespace(run_id=run_id), 7

    def checkpoint(self, run_id, worker, token, value):
        self.calls.append(("checkpoint", run_id, worker, token, value.result_ref))

    def finish(self, run_id, worker, token, status):
        self.calls.append(("finish", run_id, worker, token, status))


class Root:
    def set_attribute(self, *_args):
        return None


DSN = os.getenv("TRAVEL_TEST_POSTGRES_DSN")


def planner_with_fake(store, outcome):
    planner = object.__new__(Planner)
    planner.store = SimpleNamespace(read=lambda *_args: (None, None))
    planner.durable_store = store
    planner.worker_id = "worker-test"
    planner._run = outcome
    return planner


def test_planner_records_checkpoint_and_done_for_successful_turn():
    store = FakeDurableStore()
    result = SimpleNamespace(
        status="SUCCEEDED",
        run_id=uuid4(),
        version=1,
        model_dump_json=lambda: '{"status":"SUCCEEDED"}',
    )

    async def run(*_args, **_kwargs):
        return result

    planner = planner_with_fake(store, run)
    turn = PlanTurn(session_id="s", message="查天气")
    assert asyncio.run(planner.run("alice", "key", turn, frozenset(), Root())) is result
    assert [call[0] for call in store.calls] == [
        "create",
        "save_request",
        "claim",
        "checkpoint",
        "finish",
    ]
    assert store.calls[-1][-1] == "DONE"


def test_planner_marks_retry_when_execution_raises():
    store = FakeDurableStore()

    async def run(*_args, **_kwargs):
        raise TimeoutError("upstream")

    planner = planner_with_fake(store, run)
    turn = PlanTurn(session_id="s", message="查天气")
    with pytest.raises(TimeoutError, match="upstream"):
        asyncio.run(planner.run("alice", "key", turn, frozenset(), Root()))
    assert store.calls[-1][-1] == "RETRY"


@pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
def test_planner_durable_lifecycle_with_postgres():
    owner = "durable-planner-" + uuid4().hex
    store = DurableStore(DSN, Fernet.generate_key().decode())
    store.initialize()
    result = SimpleNamespace(
        status="WAITING_INPUT",
        run_id=uuid4(),
        version=1,
        model_dump_json=lambda: '{"status":"WAITING_INPUT"}',
    )

    async def run(*_args, **_kwargs):
        return result

    planner = planner_with_fake(store, run)
    turn = PlanTurn(session_id="s", message="查天气")
    assert asyncio.run(planner.run(owner, "key", turn, frozenset(), Root())) is result
    with store._connect() as db:
        row = db.execute(
            "SELECT run_id,status FROM travel_execution_runs WHERE owner=%s ORDER BY created_at DESC LIMIT 1",
            (owner,),
        ).fetchone()
    assert row == (row[0], "WAITING")
    assert [event.status for event in store.events(row[0])] == [
        "READY",
        "RUNNING",
        "WAITING",
    ]
