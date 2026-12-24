import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from travel.planning import Planner, PlanTurn


class FakeDurableStore:
    def __init__(self):
        self.calls = []

    def create(self, run):
        self.calls.append(("create", run.run_id))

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


def planner_with_fake(store, outcome):
    planner = object.__new__(Planner)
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

    async def run(*_args):
        return result

    planner = planner_with_fake(store, run)
    turn = PlanTurn(session_id="s", message="查天气")
    assert asyncio.run(planner.run("alice", "key", turn, frozenset(), Root())) is result
    assert [call[0] for call in store.calls] == ["create", "claim", "checkpoint", "finish"]
    assert store.calls[-1][-1] == "DONE"


def test_planner_marks_retry_when_execution_raises():
    store = FakeDurableStore()

    async def run(*_args):
        raise TimeoutError("upstream")

    planner = planner_with_fake(store, run)
    turn = PlanTurn(session_id="s", message="查天气")
    with pytest.raises(TimeoutError, match="upstream"):
        asyncio.run(planner.run("alice", "key", turn, frozenset(), Root()))
    assert store.calls[-1][-1] == "RETRY"
