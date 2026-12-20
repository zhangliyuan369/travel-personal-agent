import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from travel.extraction import AgentScopeExtractor
from travel.intents import Patch, Trip, merge, resolve_date
from travel.main import create_app

URL = "/api/v1/plans"
QUERY = "2026-12-21从北京去杭州出差三天，预算3000元，帮我查一下天气，比较亚朵和全季的住宿费用，再看看预算够不够。"
FIRST = "浙江省，住2晚，非住宿费用合计1500元，亚朵每晚480元"
SECOND = "全季每晚380元，住宿标准每晚400元"
AUTH = {"Authorization": "Bearer one"}


@pytest.fixture
def requests_seen():
    return []


@pytest.fixture
def make_client(tmp_path, requests_seen):
    def handle(req):
        requests_seen.append(req)
        if req.url.path == "/v1/search":
            city = req.url.params["name"]
            regions = ["浙江", "四川"] if city == "杭州" else ["上海"]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": city,
                            "country": "中国",
                            "admin1": r,
                            "latitude": 30.2,
                            "longitude": 120,
                        }
                        for r in regions
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-12-20T10:30",
                    "temperature_2m": 8,
                    "weather_code": 0,
                    "relative_humidity_2m": 55,
                },
                "timezone": "Asia/Shanghai",
                "daily": {
                    "time": [f"2026-12-{i}" for i in range(20, 25)],
                    "weather_code": [0, 1, 2, 3, 61],
                    "temperature_2m_max": [12] * 5,
                    "temperature_2m_min": [4] * 5,
                },
            },
        )

    def factory(handler=handle, **options):
        return TestClient(
            create_app(
                tmp_path / "db",
                {"one": "alice", "two": "bob"},
                weather_transport=httpx.MockTransport(handler),
                **options,
            )
        )

    return factory


def send(client, key, body, previous=None, session="s", token="one"):
    data = {"session_id": session}
    if previous:
        data.update(run_id=previous["run_id"], expected_version=previous["version"])
    if isinstance(body, str):
        data["message"] = body
    else:
        data["updates"] = body
    return client.post(
        URL, headers={"Authorization": "Bearer " + token, "Idempotency-Key": key}, json=data
    )


def test_three_turns_restart_replay_and_change(make_client, requests_seen):
    with make_client() as client:
        a = send(client, "k1", QUERY).json()
        assert a["status"] == "WAITING_INPUT"
        assert a["trip"]["origin"] == "北京" and a["trip"]["city"] == "杭州"
        assert a["trip"]["days"] == 3 and a["trip"]["budget"]["nights"] is None
        assert a["intents"] == ["weather_query", "trip_compare", "budget_estimate"]
        assert set(a["missing"]) == {
            "region",
            "nights",
            "other_total",
            "hotels.全季",
            "hotels.亚朵",
        }
        assert send(client, "k1", QUERY).json() == a
        assert len(requests_seen) == 1
        b = send(client, "k2", FIRST, a).json()
        assert b["missing"] == ["hotels.全季"]
        assert [task["status"] for task in b["tasks"]] == [
            "SUCCEEDED",
            "WAITING_INPUT",
            "SUCCEEDED",
        ]
        assert [day["date_local"] for day in b["tasks"][0]["result"]["days"]] == [
            "2026-12-21",
            "2026-12-22",
            "2026-12-23",
        ]
    with make_client() as client:
        c = send(client, "k3", SECOND, b).json()
        assert c["tasks"][0]["reused"] and len(requests_seen) == 3
        assert c["status"] == "SUCCEEDED" and c["run_id"] == a["run_id"] and c["version"] == 3
        ranking = c["tasks"][1]["result"]
        assert ranking["within_both_limits"] == ["全季"] and ranking["price_spread"] == "200"
        assert "相差 200 元" in c["answer"]
        assert send(client, "k2", FIRST, a).json() == b
        assert client.get(URL + "/" + a["run_id"], headers=AUTH).json() == c
        d = send(client, "k4", "预算改成2200元", c).json()
        assert d["tasks"][1]["result"]["within_both_limits"] == [] and len(requests_seen) == 3
        e = send(client, "k5", "改去上海", d).json()
        assert not e["tasks"][0]["reused"] and len(requests_seen) == 5
        assert e["trip"]["region"] is None
        assert e["trip"]["budget"]["hotels"] is None and "other_total" in e["missing"]
        assert e["trip"]["budget"]["nightly_cap"] is None


def test_new_task_isolated_from_chat_and_sessions(make_client):
    with make_client() as client:
        a = send(client, "key", "天气").json()
        assert a["missing"] == ["city"]
        assert send(client, "key", "住2晚").status_code == 409
        assert send(client, "edit", "城市杭州", a, session="other").status_code == 404
        assert send(client, "edit", "城市杭州", a, token="two").status_code == 404
        assert (
            client.get(
                URL + "/" + a["run_id"], headers={"Authorization": "Bearer two"}
            ).status_code
            == 404
        )
        assert client.get("/api/v1/runs/" + a["run_id"], headers=AUTH).status_code == 404
        assert send(client, "edit", "城市杭州", a).status_code == 200
        assert send(client, "stale", "城市上海", a).status_code == 409
        assert (
            client.post(
                "/api/v1/chat",
                json={"session_id": "s", "message": "住2晚"},
                headers={**AUTH, "Idempotency-Key": "key"},
            ).status_code
            == 200
        )


def test_concurrent_retries_race_and_storage(make_client, tmp_path, requests_seen):
    with make_client() as client, ThreadPoolExecutor(max_workers=6) as pool:
        receipts = list(pool.map(lambda _: send(client, "one", QUERY).json(), range(6)))
        assert all(x == receipts[0] for x in receipts)
        assert len(requests_seen) == 1
        statuses = list(
            pool.map(
                lambda i: send(client, f"r{i}", "住2晚", receipts[0]).status_code, range(6)
            )
        )
        assert sorted(statuses) == [200] + [409] * 5
        with sqlite3.connect(tmp_path / "db") as db:
            assert db.execute("SELECT count(*) FROM plan_turns").fetchone()[0] == 2


def test_access_check_before_calls_and_before_replay(make_client, requests_seen):
    grants = {"alice": frozenset({"weather_query"})}
    with make_client(grants=grants) as client:
        assert send(client, "k", QUERY).status_code == 403
        assert not requests_seen
        a = send(client, "k", "杭州天气").json()
        grants.clear()
        assert send(client, "k", "杭州天气").status_code == 403
        assert client.get(URL + "/" + a["run_id"], headers=AUTH).status_code == 404
        assert len(requests_seen) == 1


def test_failure_local_and_retry(make_client):
    def unavailable(req):
        return httpx.Response(503, text="private-error")

    with make_client(unavailable) as client:
        a = send(
            client,
            "a",
            {
                "city": "上海",
                "intents": ["weather_query", "budget_estimate"],
                "budget": {
                    "limit": 1000,
                    "other_total": 100,
                    "hotels": [{"name": "甲", "nightly": 450}],
                    "nights": 2,
                },
            },
        ).json()
        assert (
            a["status"] == "PARTIAL" and a["tasks"][1]["result"]["options"][0]["balance"] == "0"
        )
        assert a["tasks"][0]["error"] == "weather_unavailable" and "private-error" not in str(a)
    with make_client() as client:
        b = send(client, "b", "查天气", a).json()
        assert b["status"] == "SUCCEEDED" and not b["tasks"][0]["reused"]


@pytest.mark.parametrize("departure,covered", [("2026-12-24", 1), ("2027-01-01", 0)])
def test_outside_weather_window(make_client, departure, covered):
    with make_client() as client:
        a = send(
            client,
            "a",
            {"city": "上海", "intents": ["weather_query"], "departure": departure, "days": 3},
        ).json()
        assert a["status"] == "PARTIAL"
        assert len(a["tasks"][0]["result"]["days"]) == covered
        assert "temperature_c" not in a["tasks"][0]["result"]


@pytest.mark.parametrize(
    "message",
    [
        "请订票",
        "预算3000元，预算4000元",
        "明天去北京，改去上海，查天气",
        "2026-02-30去杭州，查天气",
        {"intents": ["unknown"]},
        {"intents": ["weather_query"], "user_id": "x"},
        {},
    ],
)
def test_invalid_no_commit(make_client, requests_seen, message):
    with make_client() as client:
        assert send(client, "a", message).status_code == 422
        assert send(client, "a", "预算2000元").json()["version"] == 1
        assert not requests_seen


def test_relative_dates():
    sunday = date(2026, 12, 20)
    assert resolve_date("下周一", sunday) == date(2026, 12, 21)
    assert resolve_date("下周一", sunday + timedelta(days=1)) == date(2026, 12, 28)
    assert resolve_date("明天", date(2026, 12, 31)) == date(2027, 1, 1)
    first = merge(Trip(), Patch(departure="明天"), sunday)
    assert (
        merge(first, Patch(region="浙江"), sunday + timedelta(days=1)).start_date
        == first.start_date
    )


def test_agent_fallback_one_schema_and_reject_invented_data(
    monkeypatch, make_client, requests_seen
):
    pytest.importorskip("agentscope")
    from test_model import completion

    extractor = AgentScopeExtractor("test", "stub", "http://127.0.0.1:1/v1")
    model = AsyncMock(
        side_effect=[
            completion(
                {
                    "intents": ["weather_query", "budget_estimate"],
                    "city": "上海",
                    "budget": {"limit": 3000},
                }
            ),
            completion({"intents": ["weather_query"], "city": "北京"}),
            completion({"intents": ["budget_estimate"], "budget": {"limit": 9999}}),
        ]
    )
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", model)
    with make_client(extractor=extractor) as client:
        assert send(client, "a", QUERY).status_code == 200
        assert not model.called
        r = send(client, "b", "想了解上海气温和能否控制在3000元内")
        assert r.status_code == 200, r.text
        assert r.json()["intents"] == ["weather_query", "budget_estimate"]
        assert r.json()["missing"] == ["nights", "other_total", "hotels"]
        count = len(requests_seen)
        assert send(client, "c", "看看上海最近的气温吧").status_code == 422
        assert send(client, "d", "差旅总开销能否控制在1000元").status_code == 422
        assert len(requests_seen) == count and model.await_count == 3


def test_contextual_answers(make_client, requests_seen):
    with make_client() as client:
        empty = send(client, "ask", "明天天气").json()
        assert empty["missing"] == ["city"] and not requests_seen
        a = send(client, "name", "杭州", empty).json()
        assert a["missing"] == ["region"]
        b = send(client, "province", "浙江", a).json()
        assert b["trip"]["region"] == "浙江"
        c = send(
            client,
            "b1",
            "比较亚朵和全季的住宿费用，预算2500元，住两晚，其他费用合计1500元，亚朵每晚480元",
        ).json()
        assert c["missing"] == ["hotels.全季"]
        d = send(client, "b2", "380元", c).json()
        assert d["tasks"][0]["result"]["price_spread"] == "200"


def test_weather_cache_boundary(make_client):
    from datetime import datetime

    from travel.planning import Plan, _cached_weather

    with make_client() as client:
        plan = Plan.model_validate(send(client, "start", "上海天气").json())
    cached = plan.tasks[0].result
    cached["retrieved_utc"] = "2026-12-20T11:00:00+00:00"
    start = datetime.fromisoformat(cached["retrieved_utc"])
    assert _cached_weather(plan, plan.trip, start + timedelta(minutes=29)).reused
    assert _cached_weather(plan, plan.trip, start + timedelta(minutes=30)) is None
    cached["retrieved_utc"] = "2026-12-20T15:59:00+00:00"
    assert (
        _cached_weather(plan, plan.trip, datetime.fromisoformat("2026-12-20T16:00:00+00:00"))
        is None
    )


FULL = {
    "intents": ["weather_query", "trip_compare", "budget_estimate"],
    "city": "上海",
    "budget": {
        "limit": 3000,
        "nights": 2,
        "other_total": 1500,
        "nightly_cap": 400,
        "hotels": [{"name": "亚朵", "nightly": 480}, {"name": "全季", "nightly": 380}],
    },
}


def test_no_wave_barrier_and_one_cost_calculation(make_client, monkeypatch):
    import asyncio

    from travel import skills
    from travel.weather import OpenMeteo

    events = []
    in_flight, ranked = asyncio.Event(), asyncio.Event()
    weather, estimate, compare = OpenMeteo.__call__, skills._estimate, skills._compare

    async def hold_weather(self, args):
        events.append("started")
        in_flight.set()
        await asyncio.wait_for(ranked.wait(), 2)
        events.append("released")
        return await weather(self, args)

    async def calculate(args):
        await asyncio.wait_for(in_flight.wait(), 1)
        events.append("costed")
        return await estimate(args)

    async def consume(args, upstream):
        assert upstream.options[0].total == 2460
        events.append("ranked")
        result = await compare(args, upstream)
        ranked.set()
        return result

    monkeypatch.setattr(OpenMeteo, "__call__", hold_weather)
    monkeypatch.setattr(skills, "_estimate", calculate)
    monkeypatch.setattr(skills, "_compare", consume)
    monkeypatch.setattr(skills, "compare", lambda _: pytest.fail("duplicate assessment"))
    with make_client() as client:
        a = send(client, "all", FULL).json()
        assert a["status"] == "SUCCEEDED"
        assert events == ["started", "costed", "ranked", "released"]
        assert [task["skill"] for task in a["tasks"]] == FULL["intents"]
        weather_step, ranking, cost = a["tasks"]
        assert ranking["depends_on"] == ["budget_estimate"]
        assert not cost["depends_on"] and not weather_step["depends_on"]
        assert ranking["result"]["cheapest"] == ["全季"]
        assert all(t["attempts"] == 1 and t["duration_ms"] >= 0 for t in a["tasks"])
        assert 0 <= cost["start_ms"] <= ranking["start_ms"] <= a["execution_ms"]


def test_failed_parent_blocks_only_its_dependent(make_client, monkeypatch):
    from travel import skills

    async def fail(args):
        raise RuntimeError("private backend error")

    monkeypatch.setattr(skills, "_estimate", fail)
    with make_client() as client:
        a = send(client, "error", FULL).json()
        weather, comparison, estimate = a["tasks"]
        assert a["status"] == "PARTIAL" and weather["status"] == "SUCCEEDED"
        assert estimate["attempts"] == 1 and estimate["error"] == "failed"
        assert comparison["attempts"] == 0 and comparison["error"] == "dependency_failed"
        assert comparison["result"] is None and "private" not in str(a)


def test_standalone_comparison_does_not_require_budget_skill(make_client):
    grants = {"alice": frozenset({"trip_compare"})}
    with make_client(grants=grants) as client:
        a = send(client, "only", {**FULL, "intents": ["trip_compare"]}).json()
        assert a["status"] == "SUCCEEDED" and len(a["tasks"]) == 1
        assert a["tasks"][0]["depends_on"] == []
        assert a["tasks"][0]["result"]["price_spread"] == "200"


def test_incremental_reuse_invalidation_and_restart(make_client, requests_seen):
    with make_client() as client:
        a = send(client, "all", FULL).json()
        assert a["status"] == "SUCCEEDED"
    with make_client() as client:
        b = send(client, "repeat", "查天气", a).json()
        assert all(t["reused"] and t["attempts"] == 0 for t in b["tasks"])
        assert len(requests_seen) == 2
        c = send(client, "lower", "预算改成2200元", b).json()
        assert [t["attempts"] for t in c["tasks"]] == [0, 1, 1]
        assert c["tasks"][1]["result"]["within_both_limits"] == []
        assert send(client, "lower", "预算改成2200元", b).json() == c
        d = send(client, "new", "改去杭州", c).json()
        assert [t["attempts"] for t in d["tasks"]] == [1, 0, 0]
        assert not any(t["reused"] for t in d["tasks"])
        assert d["status"] == "WAITING_INPUT" and "2260" not in d["answer"]


@pytest.mark.parametrize("fault", ["timeout", "network", "503"])
def test_weather_recovers_once_without_repeating_other_skills(make_client, monkeypatch, fault):
    monkeypatch.setattr("travel.planning.RETRY_DELAY_S", 0)
    calls = []

    def transient(req):
        calls.append(req)
        if len(calls) == 1:
            if fault == "timeout":
                raise httpx.ReadTimeout("private")
            if fault == "network":
                raise httpx.ConnectError("private")
            return httpx.Response(503)
        return httpx.Response(200, json={"results": []})

    with make_client(transient) as client:
        a = send(client, "key", FULL).json()
        assert a["status"] == "WAITING_INPUT" and a["missing"] == ["city"]
        assert [t["attempts"] for t in a["tasks"]] == [2, 1, 1]
        assert a["tasks"][0]["error"] is None
        assert send(client, "key", FULL).json() == a and len(calls) == 2


@pytest.mark.parametrize(
    "code,headers,count",
    [(503, {}, 2), (503, {"Retry-After": "30"}, 1), (400, {}, 1), (429, {}, 1), (200, {}, 1)],
)
def test_weather_retry_limits(make_client, monkeypatch, code, headers, count):
    monkeypatch.setattr("travel.planning.RETRY_DELAY_S", 0)
    calls = []

    def unavailable(req):
        calls.append(req)
        return httpx.Response(code, headers=headers, text="private")

    with make_client(unavailable) as client:
        a = send(client, "fault", FULL).json()
        assert len(calls) == a["tasks"][0]["attempts"] == count
        assert a["status"] == "PARTIAL" and "private" not in str(a)
        assert a["tasks"][1]["result"]["price_spread"] == "200"


def test_deadline_cancels_weather_and_preserves_costs(make_client, monkeypatch):
    import asyncio

    monkeypatch.setattr("travel.planning.WEATHER_BUDGET_S", 0.03)
    cancelled = []

    async def hang(req):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    with make_client(hang) as client:
        a = send(client, "slow", FULL).json()
        assert a["status"] == "PARTIAL" and cancelled == [True]
        assert a["tasks"][0]["error"] == "timeout" and a["tasks"][0]["attempts"] == 1
        assert a["tasks"][1]["result"]["price_spread"] == "200"


def test_latency_report_excludes_replay_cache_hits_and_legacy_rows(make_client, tmp_path):
    from evals.plan_metrics import distribution, report

    with make_client() as client:
        a = send(client, "first", FULL).json()
        assert send(client, "first", FULL).json() == a
        b = send(client, "next", "查天气", a).json()
        assert all(t["reused"] for t in b["tasks"])
        send(client, "missing", "预算3000元")
    with sqlite3.connect(tmp_path / "db") as db:
        db.execute("INSERT INTO plan_turns VALUES ('old', 'old', 'old', 'old', 1, '{}')")
    result = report(tmp_path / "db")
    assert result["dag"]["with_calls"]["count"] == 1
    assert result["dag"]["without_calls"]["count"] == 2
    assert result["legacy_rows_excluded"] == 1
    assert result["tasks"]["budget_estimate"]["skipped"] == 1
    assert all(t["executed"]["count"] == t["reused"] == 1 for t in result["tasks"].values())
    assert distribution(list(range(1, 101))) == {"count": 100, "p50_ms": 50, "p95_ms": 95}
    assert "亚朵" not in str(result)


def test_budget_edit_does_not_restart_failed_weather(
    make_client, monkeypatch, requests_seen, tmp_path
):
    from evals.plan_metrics import report

    monkeypatch.setattr("travel.planning.RETRY_DELAY_S", 0)
    failures = []

    def down(req):
        failures.append(req)
        return httpx.Response(503)

    with make_client(down) as client:
        a = send(client, "first", FULL).json()
        b = send(client, "budget", "预算改成2200元", a).json()
        assert len(failures) == 2 and b["status"] == "PARTIAL"
        assert [t["attempts"] for t in b["tasks"]] == [0, 1, 1]
        assert b["tasks"][0]["error"] == "previous_failure" and not b["tasks"][0]["reused"]
        assert "查天气" in b["answer"] and "超预算 60.00 元" in b["answer"]
        metrics = report(tmp_path / "db")["tasks"]["weather_query"]
        assert metrics["failed"] == metrics["skipped"] == metrics["retries"] == 1
    with make_client() as client:
        c = send(client, "again", "查天气", b).json()
        assert c["status"] == "SUCCEEDED" and len(requests_seen) == 2
        assert [t["attempts"] for t in c["tasks"]] == [1, 0, 0]
        assert c["tasks"][1]["reused"] and c["tasks"][2]["reused"]
        d = send(client, "move", "改去杭州", b, session="s")
        assert d.status_code == 409
        moved = send(client, "move", "改去杭州", c).json()
        assert moved["tasks"][0]["attempts"] == 1


def test_v05_receipt_can_be_read_and_extended(make_client, tmp_path, requests_seen):
    import json

    with make_client() as client:
        original = send(client, "first", FULL).json()
    original.pop("execution_ms")
    for task in original["tasks"]:
        for key in ("depends_on", "attempts", "start_ms", "duration_ms"):
            task.pop(key)
    with sqlite3.connect(tmp_path / "db") as db:
        db.execute("UPDATE plan_turns SET receipt=?", (json.dumps(original),))
    with make_client() as client:
        assert send(client, "first", FULL).json()["answer"] == original["answer"]
        result = send(client, "second", "预算改成2200元", original).json()
        assert result["version"] == 2 and len(requests_seen) == 2
        assert [t["attempts"] for t in result["tasks"]] == [0, 1, 1]
        assert result["tasks"][1]["depends_on"] == ["budget_estimate"]


def test_repair_privacy_and_replay(monkeypatch, make_client):
    pytest.importorskip("agentscope")
    from test_model import completion

    extractor = AgentScopeExtractor("test", "stub", "http://127.0.0.1:1/v1")
    model = AsyncMock(
        side_effect=[
            completion(
                {
                    "intents": ["budget_estimate"],
                    "budget": {"nights": -1},
                    "city": "未通过的内容",
                }
            ),
            completion({"intents": ["budget_estimate"], "budget": {"nights": 3}}),
        ]
    )
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", model)
    with make_client(extractor=extractor) as client:
        old = send(client, "first", "预算4132元，松亭每晚510元，其他费用合计1320元").json()
        assert old["missing"] == ["nights"]
        message = "我最后决定住3晚，帮我看看结余"
        new = send(client, "next", message, old).json()
        assert (
            new["version"] == 2 and new["tasks"][0]["result"]["options"][0]["balance"] == "1282"
        )
        assert send(client, "next", message, old).json() == new
        assert model.await_count == 2
        for call in model.await_args_list:
            messages = str(call.kwargs["messages"])
            assert "已有任务：budget_estimate" in messages and "待填字段：nights" in messages
            assert all(
                k not in messages for k in ("松亭", "4132", old["run_id"], "未通过的内容")
            )
        assert "上次校验失败" in str(model.await_args_list[1].kwargs["messages"])


def test_exhaustion_preserves_key_and_old_version(monkeypatch, make_client):
    pytest.importorskip("agentscope")
    from test_model import completion

    extractor = AgentScopeExtractor("test", "stub", "http://127.0.0.1:1/v1")
    bad = completion({"intents": ["budget_estimate"], "budget": {"limit": 2100, "nights": 3}})
    model = AsyncMock(
        side_effect=[
            bad,
            bad,
            completion({"intents": ["budget_estimate"], "days": 4, "budget": {"limit": 2100}}),
        ]
    )
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", model)
    with make_client(extractor=extractor) as client:
        old = send(client, "a", "预算2300元").json()
        message = "出行4天，这趟总预算2100元，估一下"
        assert send(client, "b", message, old).status_code == 422
        assert model.await_count == 2
        new = send(client, "b", message, old).json()
        assert new["version"] == 2 and new["trip"]["budget"]["nights"] is None
        assert model.await_count == 3
