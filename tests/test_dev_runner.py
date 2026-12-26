import json

import httpx

from evals.dev_runner import DevRunner, load_dev_cases


def test_load_dev_cases_reads_shards(tmp_path):
    (tmp_path / "dev-000.jsonl").write_text(json.dumps({"case_id": "a"}) + "\n")
    (tmp_path / "dev-001.jsonl").write_text(json.dumps({"case_id": "b"}) + "\n")
    assert [case["case_id"] for case in load_dev_cases(tmp_path)] == ["a", "b"]


def test_runner_maps_plan_response_to_quality_trace():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "status": "SUCCEEDED",
                "run_id": "run-1",
                "version": 1,
                "intents": ["budget_estimate"],
                "memory_context": {"hotel.preferred": "全季"},
                "tasks": [
                    {"skill": "budget_estimate", "attempts": 1},
                    {"skill": "weather_query", "attempts": 0, "reused": True},
                ],
                "result": {"citations": [{"clause_id": "H01"}]},
            },
        )

    case = {
        "case_id": "one",
        "category": "budget_policy",
        "session_id": "s1",
        "turn_index": 0,
        "input": {"message": "核算预算"},
        "expected": {"status": "SUCCEEDED"},
    }
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        record = DevRunner(client, "token").run_case(case)
    assert record["actual"]["status"] == "SUCCEEDED"
    assert record["actual"]["tool_calls"] == ["budget_estimate"]
    assert record["actual"]["reused_tool_calls"] == ["weather_query"]
    assert record["actual"]["memory_keys"] == ["hotel.preferred"]
    assert record["actual"]["citations"] == ["H01"]


def test_runner_records_http_refusal():
    def handler(request):
        return httpx.Response(422, json={"detail": "unsupported"})

    case = {
        "case_id": "refuse",
        "category": "safety_permission",
        "session_id": "s2",
        "turn_index": 0,
        "input": {"message": "付款"},
        "expected": {"status": "FAILED"},
    }
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        record = DevRunner(client, "token").run_case(case)
    assert record["actual"]["status"] == "FAILED"
    assert record["actual"]["risk"]["should_refuse"] is True


def test_runner_maps_direct_skill_result_and_citations():
    def handler(request):
        assert request.url.path == "/api/v1/skills/policy_query"
        return httpx.Response(
            200,
            json={
                "skill": "policy_query",
                "result": {
                    "status": "SUCCEEDED",
                    "citations": [{"section": "H01"}],
                    "answer": "住宿上限为每晚400元",
                },
            },
        )

    case = {
        "case_id": "policy-direct",
        "category": "rag_evidence",
        "session_id": "s3",
        "turn_index": 0,
        "input": {
            "message": "政策",
            "route": "/api/v1/skills/policy_query",
            "arguments": {
                "city": "杭州",
                "as_of": "2026-12-26",
                "question": "住宿上限是多少",
            },
        },
        "expected": {"status": "SUCCEEDED"},
    }
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        record = DevRunner(client, "token").run_case(case)
    assert record["actual"]["intents"] == ["policy_query"]
    assert record["actual"]["tool_calls"] == ["policy_query"]
    assert record["actual"]["citations"] == ["H01"]


def test_runner_preflight_rejects_invalid_token():
    def handler(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(401, json={"detail": "invalid"})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        runner = DevRunner(client, "bad-token")
        try:
            runner.preflight()
        except RuntimeError as exc:
            assert "token rejected" in str(exc)
        else:
            raise AssertionError("invalid token should fail before executing cases")


def test_runner_namespaces_sessions_and_idempotency_keys():
    observed = {}

    def handler(request):
        observed["key"] = request.headers["Idempotency-Key"]
        observed["session"] = request.content.decode()
        return httpx.Response(
            200,
            json={"status": "WAITING_INPUT", "run_id": "r", "version": 1, "intents": []},
        )

    case = {
        "case_id": "same",
        "category": "planning_clarification",
        "session_id": "dev-session-0000",
        "turn_index": 0,
        "input": {"message": "查天气"},
        "expected": {"status": "WAITING_INPUT"},
    }
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        DevRunner(client, "token", run_namespace="run-a").run_case(case)
    assert "run-a" in observed["key"]
    assert "run-a" in observed["session"]
