import json

from evals.quality import check_gates, evaluate, load_jsonl, markdown_report, score_case


def test_quality_scores_structured_agent_case():
    score = score_case(
        {
            "case_id": "ok",
            "expected": {
                "status": "SUCCEEDED",
                "intents": ["budget_estimate"],
                "tool_calls": ["budget_estimate"],
                "citations": ["H01"],
                "memory_keys": ["hotel.preferred"],
                "reliability": {"idempotent": True},
            },
            "actual": {
                "status": "SUCCEEDED",
                "intents": ["budget_estimate"],
                "tool_calls": ["budget_estimate"],
                "citations": ["H01"],
                "memory_context": {"hotel.preferred": "全季"},
                "reliability": {"idempotent": True},
            },
            "latency_ms": 120,
            "estimated_cost_cny": 0.02,
        }
    )
    assert score.passed
    assert score.tools["f1"] == 1.0


def test_quality_scores_refusal_risk_and_observed_latency():
    score = score_case(
        {
            "case_id": "refusal",
            "expected": {"status": "FAILED", "intents": [], "risk": {"should_refuse": True}},
            "actual": {
                "status": "FAILED",
                "intents": [],
                "risk": {"should_refuse": True},
                "latency_ms": 12,
            },
        }
    )
    assert score.passed
    assert score.latency_ms == 12


def test_quality_excludes_capability_skips_from_pass_rate():
    result = evaluate(
        [
            {"case_id": "ok", "expected": {"status": "SUCCEEDED", "intents": []}, "actual": {"status": "SUCCEEDED", "intents": []}},
            {"case_id": "durable", "expected": {"status": "SUCCEEDED", "intents": []}, "actual": {"status": "SKIPPED", "skipped": True}},
        ]
    )
    assert result["summary"]["pass_rate"] == 1.0
    assert result["skipped_cases"] == ["durable"]


def test_memory_metrics_only_score_cases_with_memory_expectations():
    result = evaluate(
        [
            {
                "case_id": "ordinary",
                "expected": {"status": "SUCCEEDED", "intents": []},
                "actual": {
                    "status": "SUCCEEDED",
                    "intents": [],
                    "memory_keys": ["hotel.preferred"],
                },
            },
            {
                "case_id": "memory",
                "expected": {
                    "status": "SUCCEEDED",
                    "intents": [],
                    "memory_keys": ["hotel.preferred"],
                },
                "actual": {
                    "status": "SUCCEEDED",
                    "intents": [],
                    "memory_keys": ["hotel.preferred"],
                },
            },
        ]
    )
    assert result["memory"] == {"cases": 1, "precision": 1.0, "recall": 1.0}


def test_quality_aggregates_failures_latency_cost_and_reliability():
    result = evaluate(
        [
            {
                "case_id": "ok",
                "expected": {"status": "SUCCEEDED", "intents": []},
                "actual": {"status": "SUCCEEDED", "intents": []},
                "latency_ms": 10,
                "estimated_cost_cny": 0.1,
            },
            {
                "case_id": "bad",
                "expected": {
                    "status": "WAITING_INPUT",
                    "intents": ["weather_query"],
                    "reliability": {"replay": True},
                },
                "actual": {
                    "status": "FAILED",
                    "intents": [],
                    "reliability": {"replay": False},
                },
                "latency_ms": 30,
                "estimated_cost_cny": 0.3,
            },
        ]
    )
    assert result["summary"] == {
        "cases": 2,
        "executed": 2,
        "skipped": 0,
        "passed": 1,
        "pass_rate": 0.5,
    }
    assert result["latency_ms"]["p95"] == 30.0
    assert result["estimated_cost_cny"]["mean"] == 0.2
    assert result["failed_cases"] == ["bad"]
    assert result["reliability"]["replay"] == {"passed": 0, "total": 1}


def test_quality_jsonl_and_markdown_report(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text(
        json.dumps(
            {
                "case_id": "one",
                "expected": {"status": "SUCCEEDED", "intents": []},
                "actual": {"status": "SUCCEEDED", "intents": []},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = evaluate(load_jsonl(path))
    report = markdown_report(result)
    assert "Agent Quality Report" in report
    assert "Pass rate: 100.00%" in report


def test_quality_gates_report_each_release_threshold():
    result = evaluate(
        [{"case_id": "one", "expected": {"status": "SUCCEEDED", "intents": []}, "actual": {"status": "SUCCEEDED", "intents": []}}]
    )
    gates = check_gates(result, {"summary.pass_rate": 1.0, "tools.f1": 1.0})
    assert gates["passed"]
    assert gates["checks"]["summary.pass_rate"]["minimum"] == 1.0
