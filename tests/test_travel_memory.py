from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from travel.main import create_app
from travel.runs import Conflict
from travel.travel_memory import MemoryCreate, MemoryRevoke, TravelMemoryStore


def test_memory_requires_consent_and_supports_snapshot_and_revoke(tmp_path):
    with pytest.raises(ValidationError):
        MemoryCreate(kind="hotel", key="preferred", value="全季")

    store = TravelMemoryStore(tmp_path / "db")
    store.initialize()
    first = store.create(
        "alice",
        MemoryCreate(kind="hotel", key="preferred", value="全季", consent=True),
    )
    newer = store.create(
        "alice",
        MemoryCreate(kind="hotel", key="preferred", value="亚朵", consent=True),
    )
    assert store.snapshot("alice")["hotel.preferred"] == "亚朵"
    with pytest.raises(Conflict):
        store.revoke("alice", newer.memory_id, MemoryRevoke(expected_version=9))
    revoked = store.revoke(
        "alice", newer.memory_id, MemoryRevoke(expected_version=newer.version)
    )
    assert revoked.status == "REVOKED"
    assert store.snapshot("alice")["hotel.preferred"] == "全季"
    assert store.list("alice", include_inactive=True)[0].memory_id == newer.memory_id
    assert first.memory_id != newer.memory_id


def test_expired_memory_is_omitted_from_snapshot(tmp_path):
    store = TravelMemoryStore(tmp_path / "db")
    store.initialize()
    memory = store.create(
        "alice",
        MemoryCreate(
            kind="budget",
            key="daily_cap",
            value="1000",
            consent=True,
            expires_at=datetime.now(UTC) + timedelta(seconds=1),
        ),
    )
    assert store.snapshot("alice")["budget.daily_cap"] == "1000"
    with store._transaction(write=True) as execute:
        execute(
            "UPDATE travel_memories SET expires_at=? WHERE memory_id=?",
            (datetime.now(UTC).isoformat(), str(memory.memory_id)),
        )
    assert store.snapshot("alice") == {}


def test_memory_api_is_owner_scoped_and_revocable(tmp_path):
    with TestClient(create_app(tmp_path / "db", {"one": "alice", "two": "bob"})) as client:
        headers = {"Authorization": "Bearer one"}
        created = client.post(
            "/api/v1/memories",
            headers=headers,
            json={
                "kind": "transport",
                "key": "preferred",
                "value": "高铁二等座",
                "consent": True,
            },
        )
        assert created.status_code == 201
        memory_id = created.json()["memory_id"]
        assert client.get(
            "/api/v1/memories", headers={"Authorization": "Bearer two"}
        ).json() == []
        revoked = client.post(
            f"/api/v1/memories/{memory_id}/revoke",
            headers=headers,
            json={"expected_version": 1, "reason": "不再使用"},
        )
        assert revoked.status_code == 200 and revoked.json()["status"] == "REVOKED"
        assert client.get("/api/v1/memories", headers=headers).json() == []
        assert (
            client.get(
                "/api/v1/memories?include_inactive=true", headers=headers
            ).json()[0]["status"]
            == "REVOKED"
        )
