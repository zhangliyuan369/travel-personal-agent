"""Cross-skill regression. Only the two weather HTTP responses are fixtures."""

import sqlite3
from contextlib import closing

import httpx
from fastapi.testclient import TestClient
from test_skills import PLACES, sample
from travel.main import create_app


def schedule(end):
    return {
        "activities": [
            {"name": "会议", "place": "会展中心", "day": 2, "start": "14:00", "end": "16:00"},
            {
                "name": "参观",
                "place": "西湖",
                "day": 2,
                "start": "16:00",
                "end": end,
                "duration": 60,
            },
        ],
        "transfers": [{"origin": "会展中心", "destination": "西湖", "minutes": 30}],
    }


def test_hotel_policy_timing_and_incremental_replan(tmp_path):
    path = tmp_path / "trips.db"
    requests = []

    def weather(request):
        requests.append(request.url.path)
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"results": PLACES})
        assert request.url.path == "/v1/forecast"
        return httpx.Response(200, json=sample())

    app = create_app(path, {"test": "alice"}, weather_transport=httpx.MockTransport(weather))
    with TestClient(app, headers={"Authorization": "Bearer test"}) as client:
        preference = (
            client.put(
                "/api/v1/preferences",
                headers={"Idempotency-Key": "save"},
                json={"hotel": "亚朵", "expected_version": 0},
            )
            .raise_for_status()
            .json()
        )

        def submit(key, updates, previous=None):
            body = {"session_id": "hangzhou", "updates": updates}
            if previous:
                body.update(run_id=previous["run_id"], expected_version=previous["version"])
            else:
                body.update(hotel_request={"mode": "saved"})
            result = (
                client.post("/api/v1/plans", headers={"Idempotency-Key": key}, json=body)
                .raise_for_status()
                .json()
            )
            return result, {s["skill"]: s for s in result["tasks"]}

        initial = {
            "intents": [
                "weather_query",
                "policy_query",
                "budget_estimate",
                "trip_compare",
                "itinerary_plan",
            ],
            "city": "杭州",
            "region": "浙江",
            "departure": "2026-12-21",
            "days": 3,
            "itinerary": schedule("17:20"),
            "policy_question": "住宿上限是多少",
            "budget": {
                "limit": 3000,
                "nights": 2,
                "other_total": 1500,
                "hotels": [
                    {"name": "亚朵", "nightly": 480},
                    {"name": "全季", "nightly": 380},
                ],
            },
        }
        first, steps = submit("start", initial)
        assert first["status"] == "PARTIAL"
        assert steps["itinerary_plan"]["error"] == "infeasible"
        assert "还差 10 分钟" in steps["itinerary_plan"]["summary"]
        assert steps["budget_estimate"]["depends_on"] == ["policy_query"]
        assert steps["trip_compare"]["depends_on"] == ["budget_estimate"]
        evidence = steps["policy_query"]["result"]["citations"]
        assert {e["section"] for e in evidence} == {"H01", "A02"}
        options = {o["name"]: o for o in steps["budget_estimate"]["result"]["options"]}
        assert (
            options["亚朵"]["balance"] == "540" and options["亚朵"]["lodging_excess"] == "160"
        )
        assert options["全季"]["total"] == "2260" and options["全季"]["lodging_excess"] == "0"
        assert first["hotel_choice"]["recommended"] == "全季"

        second, steps = submit("extend", {"itinerary": schedule("17:30")}, first)
        assert second["status"] == "SUCCEEDED"
        meeting, visit = steps["itinerary_plan"]["result"]["visits"]
        assert (meeting["end"], visit["start"], visit["end"]) == ("16:00", "16:30", "17:30")

        edit = {"budget": {"limit": 2200}}
        third, steps = submit("lower", edit, second)
        assert third["status"] == "SUCCEEDED" and third["version"] == 3
        assert third["hotel_choice"]["recommended"] is None
        assert steps["trip_compare"]["result"]["within_both_limits"] == []
        assert [o["balance"] for o in steps["trip_compare"]["result"]["options"]] == [
            "-60",
            "-260",
        ]
        for name in ("weather_query", "itinerary_plan"):
            assert steps[name]["reused"] and steps[name]["attempts"] == 0
        for name in ("policy_query", "budget_estimate", "trip_compare"):
            assert not steps[name]["reused"] and steps[name]["attempts"] == 1

        assert submit("lower", edit, second)[0] == third
        assert requests == ["/v1/search", "/v1/forecast"]
        assert client.get("/api/v1/preferences").json() == preference
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version FROM plan_turns ORDER BY version").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]
