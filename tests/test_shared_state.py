"""Private pilot accounts and cross-process journal semantics."""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from travel.accounts import Directory
from travel.main import create_app, from_env
from travel.migrate import migrate, verify_source

DSN = os.getenv("TRAVEL_TEST_POSTGRES_DSN")
postgres = pytest.mark.skipif(not DSN, reason="needs disposable PostgreSQL")
CHAT = "/api/v1/chat"
PLANS = "/api/v1/plans"
PROFILE = "/api/v1/preferences"
DIRECT = "/api/v1/skills/policy_query"
QUESTION = {"city": "杭州", "as_of": "2026-12-21", "question": "住宿上限是多少"}
BUDGET = {"session_id": "same", "budget": {"limit": 3000}}
HOTEL = {"session_id": "same", "message": "这次住全季"}
RECALL = {"session_id": "same", "message": "还是住刚才那家"}
SAVE = {"expected_version": 0, "hotel": "亚朵"}


def auth(token="a", key="same"):
    return {"Authorization": "Bearer " + token, "Idempotency-Key": key}


def account(token, tenant="demo", user="alice", **changes):
    return {
        "tenant": tenant,
        "user": user,
        "token_sha256": sha256(token.encode()).hexdigest(),
        "skills": ["budget_estimate", "trip_compare", "policy_query"],
        "documents": ["travel"],
        **changes,
    }


def configure(monkeypatch, path, records):
    for name in (
        "TRAVEL_MODEL",
        "TRAVEL_TRACING",
        "TRAVEL_BGE_DIR",
        "TRAVEL_POSTGRES_DSN",
        "TRAVEL_REDIS_URL",
        "TRAVEL_JOURNAL_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRAVEL_DB", str(path))
    monkeypatch.setenv("TRAVEL_TOKEN", "old")
    monkeypatch.setenv("TRAVEL_AUTH_MODE", "accounts")
    monkeypatch.setenv("TRAVEL_ACCOUNTS", json.dumps(records))


@pytest.mark.parametrize(
    "records",
    [
        [],
        [account("a"), account("b")],
        [account("a"), account("a", user="other")],
        [account("a", tenant="bad:tenant")],
        [account("a", skills=["unknown"])],
        [account("a", documents=[])],
        [account("a", token_sha256="plaintext")],
    ],
)
def test_reject_ambiguous_accounts(records):
    with pytest.raises(ValueError):
        Directory.load(json.dumps(records))


def test_missing_or_mixed_settings_fail_closed(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path / "db", [account("old")])
    with pytest.raises(ValueError, match="legacy"):
        from_env()
    monkeypatch.setenv("TRAVEL_ACCOUNTS", "")
    with pytest.raises(ValueError, match="TRAVEL_ACCOUNTS"):
        from_env()
    monkeypatch.setenv("TRAVEL_AUTH_MODE", "legacy")
    monkeypatch.setenv("TRAVEL_ACCOUNTS", json.dumps([account("a")]))
    with pytest.raises(ValueError, match="TRAVEL_AUTH_MODE"):
        from_env()
    monkeypatch.delenv("TRAVEL_ACCOUNTS")
    monkeypatch.setenv("TRAVEL_JOURNAL_BACKEND", "postgres")
    with pytest.raises(ValueError, match="TRAVEL_POSTGRES_DSN"):
        from_env()


@pytest.mark.parametrize("shared", [False, pytest.param(True, marks=postgres)])
def test_isolated_accounts(tmp_path, monkeypatch, shared):
    user = uuid4().hex
    path = tmp_path / "db"
    configure(
        monkeypatch,
        path,
        [
            account("a", user=user),
            account("b", "other", user),
            account("c", user=user + "2", skills=["weather_query"]),
            account("d", user=user + "3"),
        ],
    )
    if shared:
        monkeypatch.setenv("TRAVEL_JOURNAL_BACKEND", "postgres")
        monkeypatch.setenv("TRAVEL_POSTGRES_DSN", DSN)
        if cache := os.getenv("TRAVEL_TEST_REDIS_URL"):
            monkeypatch.setenv("TRAVEL_REDIS_URL", cache)
    with TestClient(from_env()) as c:
        assert c.get(PROFILE, headers=auth("old")).status_code == 401
        assert c.get(PROFILE, headers=auth("c")).status_code == 403
        assert c.post(CHAT, headers=auth("c"), json=BUDGET).status_code == 403
        assert (
            c.post(CHAT, headers=auth(), json={**BUDGET, "owner": "other"}).status_code == 422
        )
        assert c.put(PROFILE, headers=auth(), json=SAVE).json()["hotel"] == "亚朵"
        assert (
            c.post(DIRECT, headers=auth(), json=QUESTION).json()["result"]["nightly_cap"]
            == "400"
        )
        other = c.post(DIRECT, headers=auth("b"), json=QUESTION).json()["result"]
        assert not other["citations"] and other["nightly_cap"] is None
        plan = c.post(PLANS, headers=auth(), json=HOTEL).json()
        run = c.post(CHAT, headers=auth(), json=BUDGET).json()
        for token in ("b", "d"):
            assert c.get(PROFILE, headers=auth(token)).json()["hotel"] is None
            assert c.get(PLANS + "/" + plan["run_id"], headers=auth(token)).status_code == 404
            assert (
                c.get("/api/v1/runs/" + run["run_id"], headers=auth(token)).status_code == 404
            )
            edit = {**HOTEL, "run_id": plan["run_id"], "expected_version": 1}
            assert c.post(PLANS, headers=auth(token), json=edit).status_code == 404
            assert (
                c.post(PLANS, headers=auth(token), json=RECALL).json()["hotel_choice"][
                    "preferred"
                ]
                is None
            )
            assert (
                c.post(CHAT, headers=auth(token), json=BUDGET).json()["run_id"] != run["run_id"]
            )
    assert path.exists() != shared


@postgres
def test_import_replay_recall_and_source_guard(tmp_path):
    owner = uuid4().hex
    users = {"a": owner}
    path = tmp_path / "db"
    with TestClient(create_app(path, users)) as c:
        run = c.post(CHAT, headers=auth(), json=BUDGET).json()
        plan = c.post(PLANS, headers=auth(), json=HOTEL).json()
        edit = {
            **HOTEL,
            "message": "这次住如家",
            "run_id": plan["run_id"],
            "expected_version": 1,
        }
        latest = c.post(PLANS, headers=auth(key="edit"), json=edit).json()
        assert latest["version"] == 2
        assert c.put(PROFILE, headers=auth(), json=SAVE).status_code == 200
    before = path.read_bytes()
    counts = {"turns": 1, "plan_turns": 2, "travel_preferences": 1}
    assert migrate(path, DSN) == {"mode": "check", "verified": counts}
    with (
        pytest.raises(RuntimeError, match="Unmigrated"),
        TestClient(create_app(path, users, journal_dsn=DSN)),
    ):
        pytest.fail("legacy state ignored")
    for _ in range(2):
        assert migrate(path, DSN, apply=True)["verified"] == counts
    assert path.read_bytes() == before
    with TestClient(create_app(path, users, journal_dsn=DSN)) as c:
        assert c.post(CHAT, headers=auth(), json=BUDGET).json() == run
        assert c.post(PLANS, headers=auth(), json=HOTEL).json() == plan
        assert c.get(PLANS + "/" + plan["run_id"], headers=auth()).json() == latest
        assert c.get(PROFILE, headers=auth()).json() == {"hotel": "亚朵", "version": 1}
        recall = c.post(PLANS, headers=auth(key="again"), json=RECALL)
        assert recall.json()["hotel_choice"]["preferred"] == "如家"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE turns SET fingerprint='changed'")
    with pytest.raises(RuntimeError, match="Unmigrated"):
        verify_source(path, DSN)
    with pytest.raises(ValueError, match="Conflicting target"):
        migrate(path, DSN, apply=True)


@postgres
def test_rollback_if_preference_conflicts(tmp_path):
    users = {"a": uuid4().hex}
    path = tmp_path / "db"
    with TestClient(create_app(path, users)) as c:
        run = c.post(CHAT, headers=auth(), json=BUDGET).json()
        assert c.put(PROFILE, headers=auth(), json=SAVE).status_code == 200
    with TestClient(create_app(tmp_path / "new", users, journal_dsn=DSN)) as c:
        assert c.put(PROFILE, headers=auth(), json={**SAVE, "hotel": "全季"}).status_code == 200
        for apply in (False, True):
            with pytest.raises(ValueError, match="Conflicting preference"):
                migrate(path, DSN, apply=apply)
        assert c.get("/api/v1/runs/" + run["run_id"], headers=auth()).status_code == 404
        assert c.get(PROFILE, headers=auth()).json()["hotel"] == "全季"


@postgres
@pytest.mark.parametrize("endpoint,body", [(CHAT, BUDGET), (PLANS, HOTEL)])
def test_two_instances_compete_for_key_and_version(tmp_path, endpoint, body):
    users = {"a": uuid4().hex}

    def client(name):
        return TestClient(create_app(tmp_path / name, users, journal_dsn=DSN))

    with client("one") as one, client("two") as two, ThreadPoolExecutor(2) as pool:

        def race(payload, keys):
            futures = [
                pool.submit(c.post, endpoint, headers=auth(key=k), json=payload)
                for c, k in zip((one, two), keys, strict=True)
            ]
            return [f.result() for f in futures]

        a, b = race(body, ["same", "same"])
        assert a.status_code == b.status_code == 200 and a.json() == b.json()
        edit = {**body, "run_id": a.json()["run_id"], "expected_version": 1}
        assert two.post(endpoint, headers=auth(), json=edit).status_code == 409
        results = race(edit, ["left", "right"])
        assert sorted(r.status_code for r in results) == [200, 409]
        assert next(r.json() for r in results if r.status_code == 200)["version"] == 2


@postgres
def test_bad_source_and_unavailable_database(tmp_path, monkeypatch):
    import psycopg

    path = tmp_path / "db"
    path.touch()
    with pytest.raises(ValueError, match="No travel tables"):
        migrate(path, DSN)
    with TestClient(create_app(tmp_path / "service", {"a": uuid4().hex}, journal_dsn=DSN)) as c:

        def offline(*args, **kwargs):
            raise psycopg.OperationalError("private connection details")

        monkeypatch.setattr(psycopg, "connect", offline)
        for url, body in [(PLANS, HOTEL), (CHAT, BUDGET)]:
            result = c.post(url, headers=auth(), json=body)
            assert result.status_code == 503 and "private" not in result.text
