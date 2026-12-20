from datetime import date
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from travel.itinerary import ItineraryInput, solve, validate_visits
from travel.main import create_app
from travel.registry import SkillFailure

URL = "/api/v1/plans"
AUTH = {"Authorization": "Bearer test"}
MEET = {"name": "会议", "place": "会展中心", "day": 2, "start": "14:00", "end": "16:00"}
LAKE = {
    "name": "西湖",
    "place": "西湖",
    "day": 2,
    "start": "16:00",
    "end": "18:00",
    "duration": 60,
}
TRIP = "2026-12-21从北京去杭州出差三天"
BUDGET = "预算3000元，住2晚，非住宿费用合计1500元，比较亚朵和全季的住宿费用，亚朵每晚480元，全季每晚380元，住宿标准每晚500元"


def schedule(*activities, **kwargs):
    return ItineraryInput(
        start_date="2026-12-21", days=3, activities=list(activities), **kwargs
    )


def send(client, key, text=None, old=None, updates=None, expected=200):
    body = {"session_id": "s"}
    if text is not None:
        body["message"] = text
    if updates is not None:
        body["updates"] = updates
    if old:
        body.update(run_id=old["run_id"], expected_version=old["version"])
    r = client.post(URL, json=body, headers={**AUTH, "Idempotency-Key": key})
    assert r.status_code == expected, r.text
    return r.json()


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db", {"test": "alice"})) as c:
        yield c


def test_repair_unchanged_meeting_and_replay(client):
    a = send(client, "a", TRIP + "，第二天下午两点到四点开会，有空去趟西湖")
    assert a["missing"] == ["place.会议", "window.西湖"]
    assert not a["trip"]["itinerary"]["activities"][1]["required"]
    b = send(client, "b", "会议地点是会展中心，第二天16:00-17:20必去西湖60分钟", a)
    assert b["missing"] == ["travel.会展中心→西湖"]
    assert b["tasks"][0]["result"]["visits"] == []
    c = send(client, "c", "会展中心到西湖通勤30分钟", b)
    assert c["status"] == "FAILED" and c["tasks"][0]["error"] == "infeasible"
    assert "还差 10 分钟" in c["answer"]
    d = send(client, "d", "第二天16:00-18:00必去西湖60分钟", c)
    assert d["status"] == "SUCCEEDED" and d["version"] == 4
    meeting, lake = d["tasks"][0]["result"]["visits"]
    assert meeting["start"] == "14:00" and meeting["end"] == "16:00"
    assert lake["date_local"] == "2026-12-22" and lake["start"] == "16:30"
    assert lake["end"] == "17:30" and lake["travel_before"] == 30
    assert send(client, "c", "会展中心到西湖通勤30分钟", b) == c
    assert client.get(URL + "/" + a["run_id"], headers=AUTH).json() == d
    send(client, "stale", "通勤40分钟", c, expected=409)


def test_isolated_missing_and_incremental_changes(client):
    msg = (
        TRIP
        + "，第二天14:00-16:00在会展中心开会，第二天16:00-18:00必去西湖60分钟，"
        + BUDGET
        + "，这次住亚朵"
    )
    a = send(client, "a", msg)
    assert a["status"] == "WAITING_INPUT" and a["hotel_choice"]["recommended"] == "亚朵"
    assert a["tasks"][0]["status"] == "SUCCEEDED"
    b = send(client, "b", "通勤30分钟", a)
    assert [t["attempts"] for t in b["tasks"]] == [0, 1]
    c = send(client, "c", "预算改成2200元", b)
    assert [t["attempts"] for t in c["tasks"]] == [1, 0]
    assert c["tasks"][1]["reused"] and c["hotel_choice"]["recommended"] is None
    d = send(client, "d", "通勤90分钟", c)
    assert d["status"] == "PARTIAL" and d["tasks"][1]["error"] == "infeasible"
    assert d["tasks"][0]["reused"] and "超预算" in d["answer"]
    e = send(client, "e", "第二天10:00-12:00开会", d)
    assert e["status"] == "SUCCEEDED" and e["tasks"][0]["reused"]
    assert e["tasks"][1]["result"]["visits"][0]["place"] == "会展中心"
    f = send(client, "f", "改去上海", e)
    assert f["trip"]["itinerary"] is None and "activities" in f["missing"]


def test_structured_days_missing_and_new_date(client):
    a = send(client, "a", "安排行程")
    assert a["tasks"][0]["attempts"] == 0
    assert set(a["missing"]) == {"city", "days", "departure", "activities"}
    b = send(
        client,
        "b",
        old=a,
        updates={
            "city": "杭州",
            "departure": "下周",
            "days": 3,
            "itinerary": {"activities": [MEET]},
        },
    )
    assert b["missing"] == ["departure"]
    c = send(client, "c", old=b, updates={"departure": b["trip"]["pending_week_start"]})
    assert c["status"] == "SUCCEEDED"
    d = send(client, "d", "改成2028-12-01", c)
    assert d["missing"] == ["activities"] and "会展中心" not in d["answer"]


def test_standalone_skill_and_permissions(client, tmp_path):
    url = "/api/v1/skills/itinerary_plan"
    data = schedule(MEET, LAKE, transfer_minutes=30).model_dump(mode="json")
    result = client.post(url, headers=AUTH, json=data).json()["result"]
    assert result["visits"][1]["start"] == "16:30"
    assert (
        client.post(url, headers=AUTH, json={**data, "activities": [LAKE, LAKE]}).status_code
        == 422
    )
    with TestClient(
        create_app(tmp_path / "db2", {"test": "a"}, grants={"a": frozenset({"weather_query"})})
    ) as restricted:
        assert restricted.post(url, headers=AUTH, json=data).status_code == 404
        send(restricted, "x", TRIP + "，安排行程", expected=403)


@pytest.mark.parametrize(
    "change",
    [
        {"day": 0},
        {"duration": True},
        {"end": "25:00"},
        {"start": "17:00"},
        {"start": "12:30", "end": None},
    ],
)
def test_bad_inputs_no_write(client, change):
    send(client, "x", updates={"itinerary": {"activities": [{**MEET, **change}]}}, expected=422)
    assert send(client, "x", "安排行程")["version"] == 1


def test_optional_and_conflict():
    tight = {**LAKE, "end": "17:15"}
    a = solve(schedule(MEET, {**tight, "required": False}, transfer_minutes=30))
    assert a.skipped == ["西湖"] and [v.name for v in a.visits] == ["会议"]
    b = solve(schedule(MEET, {**LAKE, "start": "15:30", "end": "16:30"}))
    assert b.error == "infeasible" and "重叠" in b.answer and "还差 30 分钟" in b.answer
    assert "仅有 30 分钟" in solve(schedule({**LAKE, "end": "16:30"})).answer
    assert solve(schedule({**MEET, "day": 4})).error == "infeasible"


def test_direction_and_adjacent_legs_only():
    last = {"name": "晚餐", "place": "餐厅", "day": 2, "start": "18:00", "end": "19:00"}
    next_day = {**MEET, "name": "返程", "place": "机场", "day": 3}
    paths = [
        {"origin": "西湖", "destination": "会展中心", "minutes": 20},
        {"origin": "西湖", "destination": "餐厅", "minutes": 15},
    ]
    assert solve(schedule(MEET, LAKE, transfers=paths)).missing == ["travel.会展中心→西湖"]
    paths.append({"origin": "会展中心", "destination": "西湖", "minutes": 45})
    a = solve(schedule(last, MEET, next_day, LAKE, transfers=paths))
    assert a.status == "SUCCEEDED"
    assert [v.travel_before for v in a.visits] == [0, 45, 15, 0]
    assert a.visits[1].end == "17:45"
    assert solve(schedule(MEET, {**LAKE, "place": "会展中心"})).visits[1].travel_before == 0


def test_independent_validation_rejects_tampering():
    data = schedule(MEET, LAKE, transfer_minutes=30)
    first, second = solve(data).visits
    for bad in [[first], [second, first], [first, first, second]]:
        with pytest.raises(ValueError):
            validate_visits(data, bad)
    for edit in [
        {"start": "16:20", "end": "17:20"},
        {"end": "17:29"},
        {"place": "另一地点"},
        {"date_local": date(2026, 12, 23)},
        {"travel_before": 0},
        {"name": "虚构活动"},
    ]:
        with pytest.raises(ValueError):
            validate_visits(data, [first, second.model_copy(update=edit)])


def test_timeout_not_infeasible_and_bad_validation_not_released(monkeypatch):
    from travel import itinerary

    with monkeypatch.context() as m:
        m.setattr(
            itinerary.cp_model.CpSolver, "solve", Mock(return_value=itinerary.cp_model.UNKNOWN)
        )
        with pytest.raises(SkillFailure) as error:
            solve(schedule(MEET))
        assert error.value.code == "solver_timeout"
    monkeypatch.setattr(itinerary, "validate_visits", Mock(side_effect=ValueError("bad")))
    with pytest.raises(SkillFailure) as error:
        solve(schedule(MEET))
    assert error.value.code == "invalid_itinerary"


def test_cross_check_small_cases():
    from evals.itinerary_cases import run

    result = run(30)
    assert result["matched"] == 30 and result["feasible"] and result["infeasible"]


def test_all_four_intents_and_persisted_trajectory(tmp_path):
    import httpx
    from test_skills import PLACES, sample

    def handle(req):
        data = {"results": PLACES[:1]} if req.url.path == "/v1/search" else sample()
        return httpx.Response(200, json=data)

    path = tmp_path / "db"
    msg = (
        TRIP
        + "，查天气，"
        + BUDGET
        + "，看看预算够不够，第二天14:00-16:00在会展中心开会，第二天16:00-18:00必去西湖60分钟，统一通勤30分钟"
    )
    with TestClient(
        create_app(path, {"test": "alice"}, weather_transport=httpx.MockTransport(handle))
    ) as c:
        a = send(c, "all", msg)
        assert a["status"] == "SUCCEEDED"
        assert set(a["intents"]) == {
            "itinerary_plan",
            "budget_estimate",
            "weather_query",
            "trip_compare",
        }
    with TestClient(
        create_app(path, {"test": "alice"}, weather_transport=httpx.MockTransport(handle))
    ) as c:
        assert send(c, "all", msg) == a
        b = send(c, "adjust", "通勤改为45分钟", a)
        assert {t["skill"] for t in b["tasks"] if t["attempts"]} == {"itinerary_plan"}
        assert "16:45" in b["answer"] and "2460.00" in b["answer"]


def test_duplicate_activities_and_ambiguous_text_do_not_commit(client):
    send(client, "same", TRIP + "，第二天14:00-16:00开会，第二天13:00-15:00开会", expected=422)
    send(
        client, "same", TRIP + "，第二天14:00-16:00在会展中心开会，会议地点是机场", expected=422
    )
    a = send(client, "same", TRIP + "，第二天14:00-16:00在会展中心开会")
    assert a["status"] == "SUCCEEDED" and a["version"] == 1


def test_unknown_duration_is_never_a_returned_transfer():
    # Both orders fit, only one direction has a confirmed duration.
    a = {**MEET, "start": "09:00", "end": "16:00", "duration": 30}
    b = {**LAKE, "start": "09:00"}
    route = {"origin": "西湖", "destination": "会展中心", "minutes": 15}
    result = solve(schedule(a, b, transfers=[route]))
    assert [v.name for v in result.visits] == ["西湖", "会议"]
    assert result.visits[1].travel_before == 15


def test_clarification_preserves_duration_and_priority(client):
    a = send(client, "a", TRIP + "，必去西湖60分钟")
    assert a["missing"] == ["window.西湖"]
    b = send(client, "b", "第二天16:00-18:00必去西湖", a)
    assert b["tasks"][0]["result"]["visits"][0]["end"] == "17:00"
    assert b["trip"]["itinerary"]["activities"][0]["required"]
    c = send(client, "c", "可选西湖", b)
    assert not c["trip"]["itinerary"]["activities"][0]["required"]
    assert c["tasks"][0]["result"]["visits"] == b["tasks"][0]["result"]["visits"]
