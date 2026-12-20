"""Optional integration tests. Use isolated test services only."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from travel.main import create_app
from travel.preferences import Preferences

DSN = os.getenv("TRAVEL_TEST_POSTGRES_DSN")
URL = os.getenv("TRAVEL_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not (DSN and URL), reason="requires test PostgreSQL and Redis")


def test_postgres_redis_roundtrip_and_stale_refill(tmp_path):
    import psycopg

    owner = uuid4().hex
    path = tmp_path / "journal"
    auth = {"Authorization": "Bearer me"}
    endpoint = "/api/v1/preferences"
    store = Preferences(path, DSN, URL)
    with TestClient(create_app(path, {"me": owner}, preferences=store)) as client:

        def save(i, name):
            return client.put(
                endpoint,
                headers={**auth, "Idempotency-Key": str(i)},
                json={"hotel": name, "expected_version": i},
            )

        assert save(0, "亚朵").json() == {"hotel": "亚朵", "version": 1}
        assert client.get(endpoint, headers=auth).json()["hotel"] == "亚朵"
        with psycopg.connect(DSN) as db:
            generation, hotel = db.execute(
                "SELECT generation, hotel FROM travel_preferences WHERE owner=%s", (owner,)
            ).fetchone()
        assert hotel == "亚朵"
        cache = store.cache
        key = cache.key(generation)
        assert 0 < cache.client.ttl(key) <= 300
        old = cache.get(generation)
        assert old.hotel == "亚朵"
        cache.client.set(key, b"bad JSON", ex=30)
        assert store.read(owner) == old and cache.get(generation) == old
        assert save(1, "全季").json() == {"hotel": "全季", "version": 2}
        assert cache.get(generation) is None
        cache.put(generation, old)  # A slow reader finishes after invalidation.
        plan = client.post(
            "/api/v1/plans",
            headers={**auth, "Idempotency-Key": "p1"},
            json={"session_id": "travel", "message": "酒店按之前的偏好"},
        ).json()
        assert plan["hotel_choice"]["preferred"] == "全季"
        assert plan["hotel_choice"]["profile_version"] == 2
        assert save(2, None).json() == {"hotel": None, "version": 3}
        assert store.read(owner).hotel is None
        cache.discard(generation)
    with TestClient(
        create_app(path, {"me": owner}, preferences=Preferences(path, DSN, URL))
    ) as c:
        assert c.get(endpoint, headers=auth).json() == {"version": 3, "hotel": None}


def test_postgres_concurrent_initial_write_with_redis_offline(tmp_path):
    owner = uuid4().hex
    path = tmp_path / "journal"
    store = Preferences(path, DSN, f"unix://{tmp_path}/absent.sock")
    with TestClient(create_app(path, {"me": owner}, preferences=store)) as client:

        def save(i):
            return client.put(
                "/api/v1/preferences",
                headers={"Authorization": "Bearer me", "Idempotency-Key": str(i)},
                json={"hotel": f"酒店{i}", "expected_version": 0},
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(save, range(4)))
        assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
        assert store.read(owner).model_dump() == next(
            r.json() for r in responses if r.status_code == 200
        )
