"""Check the result, execution path, and persisted state independently."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from travel.main import create_app
from travel.preferences import MemoryUnavailable, Preferences

PROFILE = "/api/v1/preferences"
PLANS = "/api/v1/plans"
AUTH = {"Authorization": "Bearer a"}
NAMES = {"a": "alice", "b": "bob"}
COSTS = "预算3000元，住2晚，非住宿费用合计1500元，比较亚朵和全季的住宿费用，亚朵每晚480元，全季每晚380元，住宿标准每晚500元"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db", NAMES)) as c:
        yield c


def put(c, key="save", version=0, hotel="亚朵", token="a"):
    return c.put(
        PROFILE,
        headers={"Authorization": "Bearer " + token, "Idempotency-Key": key},
        json={"hotel": hotel, "expected_version": version},
    )


def plan(c, key, text, old=None, session="S", token="a", **extra):
    body = {"message": text, "session_id": session, **extra}
    if old:
        body.update(run_id=old["run_id"], expected_version=old["version"])
    r = c.post(
        PLANS, headers={"Authorization": "Bearer " + token, "Idempotency-Key": key}, json=body
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_long_term_temporary_clear_and_replay(tmp_path):
    path = tmp_path / "db"
    with TestClient(create_app(path, NAMES)) as c:
        assert c.get(PROFILE, headers=AUTH).json() == {"hotel": None, "version": 0}
        result = c.put(
            PROFILE,
            headers={**AUTH, "Idempotency-Key": "first"},
            json={"expected_version": 0, "message": "请记住，我以后出差优先住亚朵。"},
        )
        assert result.json() == {"version": 1, "hotel": "亚朵"}
    with TestClient(create_app(path, NAMES)) as c:
        a = plan(c, "a", COSTS + "，酒店按之前的偏好")
        assert a["hotel_choice"]["recommended"] == "亚朵" and a["status"] == "SUCCEEDED"
        assert a["tasks"][0]["result"]["cheapest"] == ["全季"]
        b = plan(c, "b", "这次住全季", a)
        assert b["hotel_choice"]["source"] == "temporary"
        assert b["hotel_choice"]["recommended"] == "全季"
        assert b["tasks"][0]["reused"] and b["tasks"][0]["attempts"] == 0
        assert c.get(PROFILE, headers=AUTH).json() == result.json()
        d = plan(c, "d", "预算改成2200元", b)
        assert d["hotel_choice"]["preferred"] == "全季"
        assert d["hotel_choice"]["recommended"] is None
        assert "没有同时满足" in d["answer"]
        another = plan(c, "next", COSTS + "，酒店按之前偏好", session="S2")
        assert another["hotel_choice"]["recommended"] == "亚朵"
        assert put(c, "clear", 1, None).json() == {"version": 2, "hotel": None}
        assert plan(c, "a", COSTS + "，酒店按之前的偏好") == a
        e = plan(c, "reload", "预算改成2900元", another, session="S2")
        assert e["hotel_choice"]["profile_version"] == 2
        assert e["hotel_choice"]["preferred"] is None and "preferred_hotel" in e["missing"]
        assert e["status"] == "WAITING_INPUT"
        f = plan(c, "off", "这次不考虑酒店偏好", e, session="S2")
        assert f["status"] == "SUCCEEDED" and f["hotel_choice"] is None


def test_current_limit_beats_saved_preference_and_no_implicit_recall(client):
    put(client)
    assert plan(client, "plain", COSTS)["hotel_choice"] is None
    a = plan(client, "cap", COSTS.replace("每晚500元", "每晚400元") + "，酒店按之前的偏好")
    choice = a["hotel_choice"]
    assert choice["preferred"] == "亚朵" and choice["recommended"] == "全季"
    assert "超标 160.00" in a["answer"] and "超过住宿标准" in a["answer"]
    assert client.get(PROFILE, headers=AUTH).json() == {"hotel": "亚朵", "version": 1}
    b = plan(client, "nocap", COSTS.split("，住宿标准")[0], hotel_request={"mode": "saved"})
    assert b["hotel_choice"]["recommended"] is None and "暂不推荐" in b["answer"]
    c = plan(client, "noquote", "这次住如家", a)
    assert c["hotel_choice"]["preferred"] == "如家" and "未包含该酒店" in c["answer"]
    assert len(c["trip"]["budget"]["hotels"]) == 2


def test_short_memory_is_scoped_and_only_direct_selections_are_used(client):
    put(client)
    a = plan(client, "a", COSTS + "，酒店按之前的偏好")
    b = plan(client, "b", "还是住刚才那家")
    assert b["hotel_choice"]["preferred"] is None
    plan(client, "c", "这次住全季", a)
    assert (
        plan(client, "d", COSTS + "，还是住刚才那家")["hotel_choice"]["recommended"] == "全季"
    )
    assert (
        plan(client, "e", "还是住刚才那家", session="other")["hotel_choice"]["preferred"]
        is None
    )
    assert plan(client, "e", "还是住刚才那家", token="b")["hotel_choice"]["preferred"] is None
    assert plan(client, "f", "酒店按之前的偏好", token="b")["hotel_choice"]["preferred"] is None
    for i in range(9):
        plan(client, f"new-{i}", "预算3000元")
    assert plan(client, "g", "还是住刚才那家")["hotel_choice"]["preferred"] is None


def test_idempotent_version_and_racing_updates(client):
    a = put(client)
    assert a.json() == put(client).json() == {"version": 1, "hotel": "亚朵"}
    assert put(client, hotel="全季").status_code == 409
    assert put(client, "other", 0, "全季").status_code == 409
    with ThreadPoolExecutor(max_workers=5) as pool:
        replies = list(
            pool.map(lambda i: put(client, "k" + str(i), 1, "酒店" + str(i)), range(5))
        )
    assert sorted(r.status_code for r in replies) == [200] + [409] * 4
    assert client.get(PROFILE, headers=AUTH).json() == next(
        r.json() for r in replies if r.status_code == 200
    )
    assert put(client).status_code == 409
    assert put(client, hotel="如家", token="b").json() == {"version": 1, "hotel": "如家"}


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"user_id": "alice", "hotel": "甲"},
        {"message": "这次住全季"},
        {"message": "记住我以后优先住亚朵或者全季"},
        {"message": "不要记住我以后优先住亚朵"},
        {"message": "请记住，我以后出差优先住全季", "hotel": None},
        {"hotel": " "},
        {"hotel": "亚朵", "expected_version": True},
        {"message": None},
    ],
)
def test_invalid_save_never_changes_state(client, bad):
    result = client.put(
        PROFILE, headers={**AUTH, "Idempotency-Key": "bad"}, json={"expected_version": 0, **bad}
    )
    assert result.status_code == 422
    assert client.get(PROFILE, headers=AUTH).json()["version"] == 0


def test_no_model_writes_and_no_unauthorized_access(tmp_path):
    grants = {"alice": frozenset({"weather_query"}), "bob": frozenset({"budget_estimate"})}
    with TestClient(create_app(tmp_path / "db", NAMES, grants=grants)) as c:
        assert c.get(PROFILE).status_code == 401
        assert c.get(PROFILE, headers=AUTH).status_code == 403 and put(c).status_code == 403
        for message, token, code in [
            ("酒店按之前的偏好", "a", 403),
            ("请记住，我以后出差优先住亚朵", "b", 422),
            ("这次住亚朵，这次住全季", "b", 422),
        ]:
            r = c.post(
                PLANS,
                headers={"Authorization": "Bearer " + token, "Idempotency-Key": "key"},
                json={"message": message, "session_id": "same"},
            )
            assert r.status_code == code
        assert c.get(PROFILE, headers={"Authorization": "Bearer b"}).json()["version"] == 0


def test_storage_failure_keeps_financial_results_and_replay_is_stable(client, monkeypatch):
    def fail(*args):
        raise MemoryUnavailable("sensitive backend message")

    monkeypatch.setattr(Preferences, "read", fail)
    assert client.get(PROFILE, headers=AUTH).status_code == 503
    a = plan(client, "p", COSTS + "，酒店按之前的偏好")
    assert a["status"] == "PARTIAL" and a["hotel_choice"]["unavailable"]
    assert a["tasks"][0]["result"]["price_spread"] == "200"
    assert "sensitive" not in str(a)
    b = plan(client, "override", "这次住全季", a)
    assert b["status"] == "SUCCEEDED" and b["hotel_choice"]["recommended"] == "全季"
    assert plan(client, "p", COSTS + "，酒店按之前的偏好") == a


@pytest.mark.parametrize(
    "request_text", ["酒店按之前偏好，这次住全季", "这次住全季，酒店按之前的偏好"]
)
def test_direct_override_wins_in_either_order(client, monkeypatch, request_text):
    put(client)
    monkeypatch.setattr(Preferences, "read", lambda *_: pytest.fail("should not read profile"))
    a = plan(client, "direct", request_text + "，" + COSTS)
    assert a["hotel_choice"]["source"] == "temporary"
    assert a["hotel_choice"]["recommended"] == "全季"


def test_reloaded_profile_does_not_require_recalculation(client):
    put(client)
    a = plan(client, "first", COSTS + "，酒店按之前偏好，看看预算够不够")
    assert put(client, "next", 1, "全季").status_code == 200
    b = plan(client, "edit", "看看预算够不够", a)
    assert all(t["attempts"] == 0 and t["reused"] for t in b["tasks"])
    assert b["hotel_choice"]["profile_version"] == 2
    assert b["hotel_choice"]["recommended"] == "全季"
    assert a["hotel_choice"]["recommended"] == "亚朵"


def test_new_intent_rebuilds_graph_even_when_hotel_is_unchanged(client):
    put(client)
    a = plan(client, "first", COSTS + "，酒店按之前偏好")
    assert a["intents"] == ["trip_compare"]
    b = plan(client, "second", "看看预算够不够", a)
    assert b["tasks"][0]["depends_on"] == ["budget_estimate"]
    assert [t["attempts"] for t in b["tasks"]] == [1, 1]
    assert a["hotel_choice"]["recommended"] == b["hotel_choice"]["recommended"] == "亚朵"


def test_next_week_recalls_hotel_without_inventing_departure(client, monkeypatch):
    from travel.weather import OpenMeteo

    async def forbidden(*_):
        pytest.fail("Do not query weather for an invented date")

    monkeypatch.setattr(OpenMeteo, "__call__", forbidden)
    put(client)
    a = plan(client, "week", "下周去杭州出差，酒店还是按照我之前的偏好选择。")
    assert a["trip"]["city"] == "杭州" and a["trip"]["start_date"] is None
    assert a["trip"]["pending_week_start"] and a["hotel_choice"]["preferred"] == "亚朵"
    assert a["status"] == "WAITING_INPUT" and "hotels" in a["missing"]
    b = plan(client, "weather", "查天气", a)
    assert "departure" in b["missing"] and b["tasks"][-1]["attempts"] == 0
    assert "具体出发日期" in b["answer"]


def test_week_refinement_respects_price_scope():
    from datetime import date

    from travel.intents import Patch, Trip, merge

    today = date(2026, 12, 20)
    a = merge(
        Trip(),
        Patch(departure="下周", budget={"hotels": [{"name": "全季", "nightly": 380}]}),
        today,
    )
    assert a.pending_week_start == date(2026, 12, 21)
    b = merge(a, Patch(departure="2026-12-23"), today)
    assert b.pending_week_start is None and b.budget.hotels == a.budget.hotels
    c = merge(a, Patch(departure="2026-12-28"), today)
    assert c.pending_week_start is None and c.budget.hotels is None
