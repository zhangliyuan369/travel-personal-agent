import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("opentelemetry.sdk.trace")
from travel.intents import ModelPatch

from evals import e2e, language
from evals.diagnostics import Provider


def scenario(name):
    return next(c for c in language.CASES if c.name == name)


def test_opt_in_and_strata(monkeypatch):
    monkeypatch.setenv("TRAVEL_MODEL", "unused")
    monkeypatch.setenv("TRAVEL_MODEL_KEY", "no-call")
    monkeypatch.setattr(Provider, "extractor", lambda self: pytest.fail("unexpected model"))
    report, _ = e2e.evaluate(language.CASES, suite=language.VERSION)
    summary = report["summary"]
    assert len({c.name for c in language.CASES}) == summary["scenarios"] == 18
    assert len(summary["groups"]) == 6 and all(
        g["total"] == 3 for g in summary["groups"].values()
    )
    assert summary["groups"]["guard"]["passed"] == 3
    assert summary["groups"]["explicit"]["passed"] == 3
    assert sum(summary["failure_counts"].values()) + summary["passed"] == 18
    assert summary["model_calls"] == 0 and summary["input_tokens"] is None
    assert report["parser"] == "rules"


def test_minimal_contract_and_config(monkeypatch):
    schema = ModelPatch.model_json_schema()
    assert (
        "itinerary" not in schema["properties"]
        and "policy_question" not in schema["properties"]
    )
    assert set(schema["properties"]["intents"]["items"]["enum"]) == {
        "weather_query",
        "budget_estimate",
        "trip_compare",
    }
    monkeypatch.setenv("TRAVEL_MODEL", "local")
    monkeypatch.setenv("TRAVEL_MODEL_KEY", "hidden-key")
    for url in ("", "http://example.com/v1", "https://user@host/v1", "https://host/v1?key=abc"):
        monkeypatch.setenv("TRAVEL_MODEL_URL", url)
        with pytest.raises(ValueError):
            Provider.from_env()
    monkeypatch.setenv("TRAVEL_MODEL_URL", "http://127.0.0.1:18081/v1")
    assert "hidden-key" not in repr(Provider.from_env())


def run_stub(monkeypatch, cases, results):
    pytest.importorskip("agentscope")
    config = Provider("fixture", "unpublished-key", "http://127.0.0.1:1/v1")
    factory = Provider.extractor
    completion = AsyncMock(side_effect=results)

    def fake(self):
        extractor = factory(self)
        monkeypatch.setattr(extractor.model.client.chat.completions, "create", completion)
        return extractor

    monkeypatch.setattr(Provider, "extractor", fake)
    report, _ = e2e.evaluate(cases, llm=config, suite=language.VERSION)
    assert "unpublished-key" not in json.dumps(report)
    assert completion.await_count == report["summary"]["model_calls"] == len(results)
    return report


def test_usage_model_path_and_unneeded_calls(monkeypatch):
    pytest.importorskip("agentscope")
    from openai.types.completion_usage import CompletionUsage
    from test_model import completion

    ok = completion({"intents": ["weather_query"], "city": "杭州"})
    ok.usage = CompletionUsage(prompt_tokens=42, completion_tokens=9, total_tokens=51)
    positive = scenario("temperature")
    restricted = replace(positive, turns=(replace(positive.turns[0], allow_model=False),))
    report = run_stub(
        monkeypatch,
        [scenario("explicit_budget"), positive, restricted, scenario("reject_payment")],
        [ok, ok],
    )
    summary = report["summary"]
    assert summary["input_tokens"] == 84 and summary["output_tokens"] == 18
    assert summary["usage_missing"] == 0 and summary["failure_counts"] == {"model_budget": 1}
    assert report["cases"][1]["turns"][0]["route"] == "agentscope"
    assert summary["passed"] == 3


def test_attribution_and_redaction(monkeypatch):
    from test_model import completion

    pytest.importorskip("agentscope")
    report = run_stub(
        monkeypatch,
        [scenario("total_limit"), scenario("temperature"), scenario("weather_and_limit")],
        [
            completion({"intents": ["budget_estimate"], "budget": {"limit": 987654}}),
            RuntimeError("secret-provider-response"),
            completion({"intents": ["weather_query"], "city": "杭州"}),
        ],
    )
    assert report["summary"]["failure_counts"] == {
        "extraction_rejected": 1,
        "model_error": 1,
        "routing": 1,
    }
    assert report["summary"]["usage_missing"] == 3 and report["summary"]["input_tokens"] is None
    assert not any(
        s in json.dumps(report, ensure_ascii=False)
        for s in ("secret-provider-response", "杭州", "987654")
    )


def test_restore_quotes_and_conflicts():
    from travel.budget import Budget
    from travel.extraction import UnsupportedInput, check_budget_source
    from travel.intents import Patch, _restore_quotes

    patch = Patch(intents=["budget_estimate"], budget=Budget(limit=1600))
    _restore_quotes(patch, "请核算，预算1600元，锦江每晚370元，住宿标准每晚400元")
    assert [(h.name, h.nightly) for h in patch.budget.hotels] == [("锦江", 370)]
    assert patch.budget.nightly_cap is None
    with pytest.raises(UnsupportedInput):
        _restore_quotes(patch, "锦江每晚400元")
    with pytest.raises(UnsupportedInput):
        check_budget_source(Budget(nightly_cap=370), "锦江每晚370元")
    with pytest.raises(UnsupportedInput):
        check_budget_source(Budget(nightly_cap=370), "锦江每晚370元，住宿标准每晚400元")
    check_budget_source(Budget(nightly_cap=400), "锦江每晚370元，住宿标准每晚400元")


def test_language_scores_leave_missing_usage_unknown():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.common.trace_encoder")
    from evals.publish import scores

    report, _ = e2e.evaluate(
        [scenario("clarify_city"), scenario("temperature")], suite=language.VERSION
    )
    items = list(scores(report))
    assert all("tokens" not in s["name"] for s in items)
    assert sum(s["name"] == "travel.model_calls" for s in items) == 3
    assert [s["value"] for s in items if s["name"] == "travel.task_pass"] == [1, 0]
    assert any(s["comment"].endswith("/unparsed") for s in items)


def test_probe_partition_and_local_cli(monkeypatch, tmp_path):
    assert len(language.PROBES) == 8
    assert not {c.name for c in language.PROBES}.intersection(c.name for c in language.CASES)
    out = tmp_path / "test.json"
    monkeypatch.setattr(
        "sys.argv", ["e2e", "--suite", "probes", "--case", "rain_on_date", "--report", str(out)]
    )
    assert e2e.main() == 1
    data = json.loads(out.read_text())
    assert data["suite"] == "travel-language-probes-v1" and data["summary"]["scenarios"] == 1
    assert data["summary"]["model_calls"] == 0
