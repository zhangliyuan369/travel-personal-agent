from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from sqlite3 import connect

import pytest
from fastapi.testclient import TestClient
from travel.main import create_app, from_env

USERS = {"token-a": "tenant/one", "token-b": "tenant/two"}
QUOTE = "总预算3000元，住2晚，非住宿费用合计1500元，酒店亚朵每晚480元，酒店全季每晚380元，住宿标准每晚400元"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db", USERS)) as session:
        yield session


def headers(key="r1", user="a"):
    return {"Authorization": f"Bearer token-{user}", "Idempotency-Key": key}


def send(client, key="r1", user="a", **turn):
    return client.post(
        "/api/v1/chat", headers=headers(key, user), json={"session_id": "s", **turn}
    )


def follow(receipt):
    return {"run_id": receipt["run_id"], "expected_version": receipt["version"]}


def test_missing_then_compare_then_revise(client):
    first = send(client, budget={"limit": 3000}).json()
    assert first["status"] == "WAITING_INPUT"
    assert first["missing"] == ["nights", "other_total", "hotels"]
    assert first["options"] == []
    msg = QUOTE.split("，", 1)[1]
    second = send(client, "r2", message=msg, **follow(first)).json()
    assert second["run_id"] == first["run_id"] and second["version"] == 2
    assert second["status"] == "SUCCEEDED"
    assert second["options"] == [
        {
            "name": "亚朵",
            "lodging": "960",
            "total": "2460",
            "within_budget": True,
            "balance": "540",
            "lodging_excess": "160",
        },
        {
            "name": "全季",
            "lodging": "760",
            "total": "2260",
            "within_budget": True,
            "balance": "740",
            "lodging_excess": "0",
        },
    ]
    third = send(client, "r3", message="预算改成2200元", **follow(second)).json()
    assert all(not opt["within_budget"] for opt in third["options"])
    assert "至少需节省 60.00 元" in third["answer"]
    assert third["budget"]["hotels"] == second["budget"]["hotels"]
    assert send(client, "r2", message=msg, **follow(first)).json() == second
    assert client.get("/api/v1/runs/" + first["run_id"], headers=headers()).json() == third


def test_money_precision_and_unknown_cap(client):
    data = send(
        client,
        budget={
            "nights": 2,
            "other_total": "0.10",
            "limit": "0.30",
            "hotels": [{"name": "test", "nightly": "0.10"}],
        },
    ).json()
    option = data["options"][0]
    assert option["within_budget"] and Decimal(option["balance"]) == 0
    assert option["lodging_excess"] is None
    assert "无法判断" in data["answer"]
    clear = send(client, "r2", budget={"other_total": None}, **follow(data)).json()
    assert clear["missing"] == ["other_total"]
    zero = send(client, "r3", budget={"other_total": 0}, **follow(clear)).json()
    assert zero["options"][0]["balance"] == "0.10"


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"message": "  "},
        {"message": "预算3000元", "budget": {"limit": 3000}},
        {"message": "预算3000元，另帮我订票"},
        {"message": "住0晚"},
        {"message": "预算3000元，预算3100元"},
        {"budget": {}},
        {"budget": {"limit": -1}},
        {"budget": {"limit": "1.111"}},
        {"budget": {"limit": True}},
        {"budget": {"hotels": []}},
        {"budget": {"hotels": [{"name": "A", "nightly": 1}, {"name": "A", "nightly": 2}]}},
        {"budget": {"nights": True}},
        {"budget": {"nights": 1}, "expected_version": 1},
        {"message": "住2晚", "user_id": "forged"},
    ],
)
def test_no_receipt_for_invalid_input(client, invalid):
    assert send(client, **invalid).status_code == 422
    assert send(client, message="住2晚").status_code == 200


def test_session_and_owner_scope(client):
    assert send(client, user="unknown", message=QUOTE).status_code == 401
    a = send(client, message=QUOTE).json()
    b = send(client, user="b", message="住3晚").json()
    assert a["run_id"] != b["run_id"]
    assert (
        client.get("/api/v1/runs/" + a["run_id"], headers=headers(user="b")).status_code == 404
    )
    assert send(client, "r2", "b", message="住3晚", **follow(a)).status_code == 404
    assert send(client, "r2", session_id="x", message="住3晚", **follow(a)).status_code == 404
    assert send(client, message="预算2000元").status_code == 409


def test_racing_updates_and_retries(client, tmp_path):
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda i: send(client, message=QUOTE).json(), range(16)))
        assert all(r == receipts[0] for r in receipts)
        statuses = list(
            pool.map(
                lambda i: (
                    send(
                        client, f"edit{i}", budget={"limit": i}, **follow(receipts[0])
                    ).status_code
                ),
                range(8),
            )
        )
        assert sorted(statuses) == [200] + [409] * 7
    with connect(tmp_path / "db") as db:
        assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2


def test_persistent_replay_after_restart(tmp_path):
    path = tmp_path / "db"
    with TestClient(create_app(path, USERS)) as first:
        saved = send(first, message=QUOTE).json()
    with TestClient(create_app(path, USERS)) as after:
        assert send(after, message=QUOTE).json() == saved
        assert send(after, "r2", message="住3晚", **follow(saved)).json()["version"] == 2


def test_requires_token(monkeypatch):
    monkeypatch.delenv("TRAVEL_TOKEN", raising=False)
    with pytest.raises(ValueError, match="TRAVEL_TOKEN"):
        from_env()
