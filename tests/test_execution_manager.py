import asyncio
from types import SimpleNamespace
from uuid import UUID

from travel.execution_manager import ExecutionManager
from travel.planning import PlanTurn
from travel.telemetry import Telemetry


class FakeStore:
    def __init__(self):
        self.calls = []

    def read(self, *_args):
        return None, None

    def find_request(self, *_args):
        return None

    def save_request(self, *_args):
        self.calls.append(("save_request",))

    def renew(self, *_args):
        self.calls.append(("renew",))

    def create(self, run):
        self.calls.append(("create", run.run_id))

    def claim(self, worker, lease_seconds, run_id):
        self.calls.append(("claim", worker, lease_seconds, run_id))
        return SimpleNamespace(run_id=run_id), 3

    def checkpoint(self, run_id, worker, token, value):
        self.calls.append(("checkpoint", run_id, worker, token, value.result_ref))

    def finish(self, run_id, worker, token, status):
        self.calls.append(("finish", run_id, worker, token, status))


def test_async_submission_runs_to_terminal_state():
    store = FakeStore()
    result = SimpleNamespace(
        status="SUCCEEDED",
        run_id=UUID("00000000-0000-0000-0000-000000000001"),
        version=1,
        model_dump_json=lambda: '{"status":"SUCCEEDED"}',
    )

    class Planner:
        worker_id = "worker-test"

        def __init__(self):
            self.store = store

        async def _run(self, *_args, **_kwargs):
            return result

    async def scenario():
        manager = ExecutionManager(Planner(), store, Telemetry())
        submitted = await manager.submit("alice", "key", PlanTurn(session_id="s", message="天气"), frozenset())
        assert submitted["status"] == "RUNNING"
        while manager.tasks:
            await asyncio.sleep(0)
        assert [call[0] for call in store.calls] == [
            "create",
            "save_request",
            "claim",
            "checkpoint",
            "finish",
        ]
        assert store.calls[-1][-1] == "DONE"
        await manager.shutdown()

    asyncio.run(scenario())
