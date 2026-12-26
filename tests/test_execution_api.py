from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from travel.execution import DurableRun, ExecutionEvent
from travel.execution_api import execution_router


def test_durable_control_plane_is_disabled_by_default(tmp_path):
    from travel.main import create_app

    run_id = uuid4()
    with TestClient(create_app(tmp_path / "db", {"token": "alice"})) as client:
        response = client.get(
            f"/api/v1/executions/{run_id}", headers={"Authorization": "Bearer token"}
        )
    assert response.status_code == 503


def test_control_plane_scopes_status_events_and_cancel_to_owner():
    run = DurableRun(owner="alice")
    event = ExecutionEvent(
        run_id=run.run_id,
        seq=1,
        status="READY",
        actor="api",
        fencing_token=0,
        at=datetime.now(UTC),
        detail="created",
    )

    class FakeStore:
        def get(self, run_id):
            if run_id != run.run_id:
                raise KeyError
            return run

        def events(self, run_id, after=0):
            return [event] if after < 1 else []

        def checkpoints(self, run_id):
            return {}

        def cancel(self, run_id, actor, owner):
            assert (run_id, actor, owner) == (run.run_id, "alice", "alice")

    app = FastAPI()
    app.include_router(execution_router(FakeStore(), lambda: "alice"))
    with TestClient(app) as client:
        status = client.get(f"/api/v1/executions/{run.run_id}")
        events = client.get(f"/api/v1/executions/{run.run_id}/events?after=0")
        cancelled = client.post(f"/api/v1/executions/{run.run_id}/cancel")
    assert status.status_code == 200 and status.json()["owner"] == "alice"
    assert events.status_code == 200 and len(events.json()["events"]) == 1
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"
