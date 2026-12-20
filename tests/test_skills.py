import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from travel.budget import Assessment, Budget
from travel.extraction import AgentScopeExtractor
from travel.main import create_app
from travel.registry import Registry, Skill, SkillFailure
from travel.telemetry import Telemetry

AUTH = {"Authorization": "Bearer demo"}
COSTS = {
    "limit": 3000,
    "nights": 2,
    "other_total": 1500,
    "nightly_cap": 400,
    "hotels": [{"name": "亚朵", "nightly": 480}, {"name": "全季", "nightly": 380}],
}
PLACES = [
    {
        "country": "中国",
        "admin1": "浙江",
        "name": "杭州",
        "latitude": 30.29,
        "longitude": 120.16,
    },
    {
        "country": "中国",
        "admin1": "四川",
        "name": "杭州",
        "latitude": 30.06,
        "longitude": 102.19,
    },
]


def sample():
    return {
        "timezone": "Asia/Shanghai",
        "current": {
            "time": "2026-12-20T11:15",
            "temperature_2m": 0.0,
            "relative_humidity_2m": 55,
            "weather_code": 0,
        },
        "daily": {
            "time": [f"2026-12-{i}" for i in range(20, 25)],
            "temperature_2m_min": [-2] * 5,
            "temperature_2m_max": [3] * 5,
            "weather_code": [0, 61, 63, 95, 1],
        },
    }


def client_for(tmp_path, transport, **kwargs):
    return TestClient(
        create_app(
            tmp_path / "db",
            {"demo": "local"},
            weather_transport=httpx.MockTransport(transport),
            **kwargs,
        )
    )


def test_grants_filter_catalog_and_enforce_calls(tmp_path):
    def forbidden(_):
        pytest.fail("not authorized")

    with client_for(
        tmp_path, forbidden, grants={"local": frozenset({"trip_compare"})}
    ) as client:
        assert client.get("/api/v1/skills").status_code == 401
        rows = client.get("/api/v1/skills", headers=AUTH).json()
        assert [r["name"] for r in rows] == ["trip_compare"]
        assert rows[0]["input"]["properties"]["hotels"]["minItems"] == 2
        for name in ["weather_query", "unknown", "budget_estimate"]:
            assert (
                client.post(
                    "/api/v1/skills/" + name, json={"city": "杭州"}, headers=AUTH
                ).status_code
                == 404
            )
        assert (
            client.post(
                "/api/v1/chat",
                headers={**AUTH, "Idempotency-Key": "k"},
                json={"session_id": "s", "message": "住2晚"},
            ).status_code
            == 403
        )
        assert (
            client.post("/api/v1/ask", json={"message": "查天气"}, headers=AUTH).status_code
            == 503
        )


def test_budget_comparison_and_no_persistence(tmp_path):
    with client_for(tmp_path, lambda _: pytest.fail("unexpected network")) as client:

        def compare(**changes):
            return client.post(
                "/api/v1/skills/trip_compare", json={**COSTS, **changes}, headers=AUTH
            )

        a = compare().json()["result"]
        assert a["price_spread"] == "200" and a["cheapest"] == ["全季"]
        assert a["within_both_limits"] == ["全季"]
        assert compare(limit=2200).json()["result"]["within_both_limits"] == []
        assert compare(nightly_cap=None).json()["result"]["within_both_limits"] is None
        assert compare(hotels=COSTS["hotels"][:1]).status_code == 422
        assert compare(
            hotels=[{"name": "甲", "nightly": 400}, {"name": "乙", "nightly": 400}]
        ).json()["result"]["cheapest"] == ["甲", "乙"]
        assert compare(nights=None).json()["result"]["status"] == "WAITING_INPUT"
        r = client.post("/api/v1/skills/budget_estimate", json=COSTS, headers=AUTH)
        assert r.json()["result"]["options"][0]["total"] == "2460"
        assert compare(role="admin").status_code == 422
        with sqlite3.connect(tmp_path / "db") as db:
            assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0


def test_weather_ambiguity_and_region(tmp_path):
    seen = []

    def handle(req):
        seen.append(req)
        if req.url.path == "/v1/search":
            assert req.url.params["name"] == "杭州"
            return httpx.Response(200, json={"results": PLACES})
        assert req.url.params["latitude"] == "30.29"
        return httpx.Response(200, json=sample())

    with client_for(tmp_path, handle) as client:

        def weather(**query):
            return client.post("/api/v1/skills/weather_query", json=query, headers=AUTH)

        assert weather(city="杭州", url="http://example.com").status_code == 422
        assert not seen
        r = weather(city="杭州").json()["result"]
        assert r["status"] == "WAITING_INPUT" and len(r["candidates"]) == 2
        assert weather(city="杭州", region="江苏").json()["result"]["days"] == []
        assert len(seen) == 2
        result = weather(city="杭州市", region="浙江省").json()["result"]
        assert result["status"] == "SUCCEEDED" and result["temperature_c"] == 0
        assert result["days"][1]["condition"] == "小雨"
        assert result["timezone"] == "Asia/Shanghai" and len(result["days"]) == 5


@pytest.mark.parametrize(
    "error, status", [("partial", 502), ("timeout", 504), ("upstream", 502), ("unknown", 200)]
)
def test_bad_weather_does_not_invent_data(tmp_path, error, status):
    def handle(req):
        if error == "timeout":
            raise httpx.ReadTimeout("private-url")
        if error == "upstream":
            return httpx.Response(503, text="private-url")
        if error == "unknown":
            return httpx.Response(200, json={"generationtime_ms": 1})
        if req.url.path == "/v1/search":
            return httpx.Response(200, json={"results": PLACES[:1]})
        data = sample()
        data["daily"]["temperature_2m_min"].pop()
        return httpx.Response(200, json=data)

    with client_for(tmp_path, handle) as client:
        r = client.post("/api/v1/skills/weather_query", headers=AUTH, json={"city": "杭州"})
        assert r.status_code == status and "private-url" not in r.text
        if status == 200:
            assert r.json()["result"]["status"] == "WAITING_INPUT"


def test_duplicate_registration_and_time_limit():
    async def slow(args):
        await asyncio.sleep(10)

    registry = Registry(Telemetry())
    skill = Skill("slow", "test", Budget, Assessment, slow, 0.01)
    registry.register(skill)
    with pytest.raises(ValueError):
        registry.register(skill)
    with pytest.raises(SkillFailure) as error:
        asyncio.run(registry.invoke("slow", {}, frozenset({"slow"})))
    assert error.value.status == 504


def test_agent_selection_toolkit_and_grounding(tmp_path, monkeypatch):
    pytest.importorskip("agentscope")
    from openai.types.chat import ChatCompletion

    def completion(*calls):
        blocks = [
            {
                "id": f"call{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            for i, (name, args) in enumerate(calls)
        ]
        return ChatCompletion.model_validate(
            {
                "id": "req",
                "created": 1,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {"role": "assistant", "tool_calls": blocks},
                    }
                ],
            }
        )

    def handle(req):
        if req.url.path == "/v1/search":
            return httpx.Response(200, json={"results": PLACES})
        return httpx.Response(200, json=sample())

    weather = ("weather_query", {"city": "杭州", "region": "浙江"})
    compare = ("trip_compare", COSTS)
    mock = AsyncMock(
        side_effect=[
            completion(compare),
            completion(weather),
            completion(weather),
            completion(compare, weather),
            completion(("budget_estimate", COSTS)),
            completion(compare),
        ]
    )
    ext = AgentScopeExtractor("test", "token", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(ext.model.client.chat.completions, "create", mock)
    with client_for(
        tmp_path,
        handle,
        extractor=ext,
        grants={"local": frozenset({"trip_compare", "weather_query"})},
    ) as client:

        def ask(text):
            return client.post("/api/v1/ask", json={"message": text}, headers=AUTH)

        msg = "预算3000元，住2晚，非住宿费用合计1500元，住宿标准400元，亚朵每晚480元与全季每晚380元"
        r = ask(msg)
        assert r.status_code == 200, r.text
        assert r.json()["result"]["price_spread"] == "200"
        assert {x["function"]["name"] for x in mock.call_args.kwargs["tools"]} == {
            "trip_compare",
            "weather_query",
        }
        assert ask("浙江杭州天气如何").json()["result"]["location"] == "中国 / 浙江 / 杭州"
        assert ask("北京天气").status_code == 422
        assert ask(msg + "，再查浙江杭州天气").status_code == 422
        assert ask(msg).status_code == 404
        assert ask(msg.replace("480", "450")).status_code == 422
        assert mock.await_count == 6
