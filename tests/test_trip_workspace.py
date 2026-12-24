from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from travel.budget import Budget
from travel.intents import Trip
from travel.main import create_app
from travel.runs import Conflict
from travel.trip_workspace import (
    TripWorkspaceCreate,
    TripWorkspacePatch,
    TripWorkspaceStore,
)


def test_workspace_lifecycle_is_versioned_and_auditable(tmp_path):
    store = TripWorkspaceStore(tmp_path / "db")
    store.initialize()
    created = store.create(
        "alice",
        TripWorkspaceCreate(
            title="上海客户拜访",
            session_id="session-1",
            trip=Trip(city="上海", days=2, budget=Budget(limit=3000)),
        ),
    )
    assert created.status == "PLANNING"
    assert store.list("bob") == []
    assert store.get("alice", created.trip_id).trip.city == "上海"

    confirmed = store.transition(
        "alice",
        created.trip_id,
        TripWorkspacePatch(expected_version=1, status="CONFIRMED"),
    )
    assert confirmed.version == 2 and confirmed.status == "CONFIRMED"
    with pytest.raises(Conflict):
        store.transition(
            "alice",
            created.trip_id,
            TripWorkspacePatch(expected_version=1, status="IN_PROGRESS"),
        )
    with pytest.raises(Conflict):
        store.transition(
            "alice",
            created.trip_id,
            TripWorkspacePatch(expected_version=2, status="COMPLETED"),
        )
    events = store.events("alice", created.trip_id)
    assert [event.event_type for event in events] == ["created", "status_changed"]


def test_workspace_api_is_owner_scoped(tmp_path):
    with TestClient(create_app(tmp_path / "db", {"one": "alice", "two": "bob"})) as client:
        headers = {"Authorization": "Bearer one"}
        created = client.post(
            "/api/v1/trips",
            headers=headers,
            json={"title": "杭州出差", "session_id": "s1"},
        )
        assert created.status_code == 201
        trip_id = created.json()["trip_id"]
        assert UUID(trip_id)
        assert client.get("/api/v1/trips", headers=headers).json()[0]["trip_id"] == trip_id
        assert (
            client.get(
                f"/api/v1/trips/{trip_id}",
                headers={"Authorization": "Bearer two"},
            ).status_code
            == 404
        )
        updated = client.patch(
            f"/api/v1/trips/{trip_id}",
            headers=headers,
            json={"expected_version": 1, "status": "CONFIRMED"},
        )
        assert updated.status_code == 200 and updated.json()["version"] == 2
        plan = client.post(
            "/api/v1/plans",
            headers={**headers, "Idempotency-Key": "trip-plan-1"},
            json={
                "session_id": "s1",
                "trip_id": trip_id,
                "updates": {
                    "city": "杭州",
                    "intents": ["budget_estimate"],
                    "budget": {
                        "limit": 2000,
                        "nights": 1,
                        "other_total": 100,
                        "hotels": [{"name": "全季", "nightly": 400}],
                    },
                },
            },
        )
        assert plan.status_code == 200 and plan.json()["trip_id"] == trip_id
        assert client.get(f"/api/v1/trips/{trip_id}", headers=headers).json()["trip"]["city"] == "杭州"
        assert len(client.get(f"/api/v1/trips/{trip_id}/events", headers=headers).json()) == 3
