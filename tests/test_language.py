import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("opentelemetry.sdk.trace")
from travel.intents import ModelPatch

from evals import e2e, holdout, language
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
            completion({"intents": ["weather_query"], "city": "杭州"}),
        ],
    )
    assert report["summary"]["failure_counts"] == {
        "extraction_rejected": 2,
        "model_error": 1,
    }
    first, failed, last = (c["turns"][0] for c in report["cases"])
    assert first["first_rejection"] == "ungrounded" and not first["repair"]
    assert failed["first_validation_pass"] is None and not failed["repair"]
    assert last["first_rejection"] == last["final_rejection"] == "missing_budget"
    assert last["repair"] and not last["repair_accepted"]
    assert last["http"] == 422 and not last["calls"] and not last["state"]
    assert report["summary"]["usage_missing"] == 4 and report["summary"]["input_tokens"] is None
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


def test_model_repair_metrics(monkeypatch):
    pytest.importorskip("agentscope")
    from test_model import completion

    from evals.publish import scores

    days = next(c for c in language.PROBES if c.name == "days_not_nights")
    report = run_stub(
        monkeypatch,
        [scenario("weather_and_limit"), days, scenario("temperature")],
        [
            completion({"intents": ["budget_estimate"], "budget": {"limit": 3000}}),
            completion(
                {
                    "intents": ["weather_query", "budget_estimate"],
                    "city": "杭州",
                    "budget": {"limit": 3000},
                }
            ),
            completion(
                {
                    "intents": ["budget_estimate"],
                    "days": 4,
                    "budget": {"limit": 2200, "nights": 3},
                }
            ),
            completion({"intents": ["budget_estimate"], "days": 4, "budget": {"limit": 2200}}),
            completion({"intents": ["weather_query"], "city": "杭州", "days": -1}),
            completion({"intents": ["weather_query"], "city": "杭州"}),
        ],
    )
    summary = report["summary"]
    assert summary["first_rejections"] == {
        "missing_weather": 1,
        "unsupported_nights": 1,
        "schema": 1,
    }
    assert summary["passed"] == summary["first_validations"] == 3
    assert summary["first_validation_passed"] == 0
    assert summary["repairs"] == summary["repair_accepted"] == 3
    assert summary["skill_calls"] == 2 and summary["model_calls"] == 6
    assert all(c["turns"][0]["final_rejection"] is None for c in report["cases"])
    items = list(scores(report))
    assert [s["value"] for s in items if s["name"] == "travel.first_validation_pass"] == [0] * 3
    assert [s["value"] for s in items if s["name"] == "travel.repair_accepted"] == [1] * 3


def test_comparison_budget_is_a_constraint(monkeypatch):
    pytest.importorskip("agentscope")
    from test_model import completion

    compare = next(c for c in language.PROBES if c.name == "compare_alternatives")
    report = run_stub(
        monkeypatch,
        [compare],
        [
            completion(
                {
                    "intents": ["trip_compare", "budget_estimate"],
                    "budget": {"limit": 1900, "nights": 3, "other_total": 600},
                }
            )
        ],
    )
    assert report["summary"]["passed"] == 1
    assert report["cases"][0]["turns"][0]["calls"] == {"trip_compare": 1}


def test_holdout_partition_and_deterministic_turns():
    assert len({c.name for c in holdout.CASES}) == len(holdout.CASES) == 12
    assert not {c.name for c in holdout.CASES}.intersection(
        c.name for c in language.CASES + language.PROBES
    )
    fixed = [c for c in holdout.CASES if not any(t.allow_model for t in c.turns)]
    report, _ = e2e.evaluate(fixed, suite=holdout.VERSION)
    assert report["summary"]["passed"] == len(fixed) == 6
    assert report["summary"]["first_validations"] == report["summary"]["model_calls"] == 0


def test_context_is_allowlisted_and_counts_are_grounded():
    from travel.budget import Budget
    from travel.extraction import UnsupportedInput, check_budget_source
    from travel.intents import _prompt, _validate_output

    prompt = _prompt(
        ["trip_compare", "policy_query"], ["hotels.保密酒店", "travel.内部会场", "nights"]
    )
    assert "已有任务：trip_compare" in prompt and "待填字段：hotels,nights" in prompt
    assert not any(value in prompt for value in ("保密酒店", "内部会场", "policy_query"))
    check_budget_source(Budget(nights=2), "只安排两晚")
    with pytest.raises(UnsupportedInput):
        check_budget_source(Budget(nights=2), "住十二晚")
    with pytest.raises(UnsupportedInput):
        check_budget_source(Budget(limit=4), "全程4天")
    patch = _validate_output(
        {"intents": ["weather_query"], "departure": "下周五"}, "下周五天气比较冷吗", ()
    )
    assert patch.days is None


def test_deadline_includes_repair(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from travel import intents
    from travel.extraction import AgentScopeExtractor
    from travel.telemetry import Telemetry

    calls = []
    budgets = []

    def deadline(seconds):
        budgets.append(seconds)
        return asyncio.timeout(0.1)

    async def structured(*args):
        calls.append(args[0])
        if len(calls) == 1:
            return {"intents": ["weather_query"], "city": "杭州"}
        await asyncio.sleep(1)
        pytest.fail("repair outlived the extraction deadline")

    monkeypatch.setattr(intents, "asyncio", SimpleNamespace(timeout=deadline))
    extractor = object.__new__(AgentScopeExtractor)
    monkeypatch.setattr(extractor, "structured", structured)
    text = scenario("weather_and_limit").turns[0].request
    with pytest.raises(TimeoutError):
        asyncio.run(intents.extract_patch(text, set(), [], extractor, Telemetry()))
    assert budgets == [25] and calls == [text, text]


def test_repair_rechecks_source_and_never_schedules_invalid_output(monkeypatch):
    pytest.importorskip("agentscope")
    from test_model import completion

    report = run_stub(
        monkeypatch,
        [scenario("weather_and_limit")],
        [
            completion({"intents": ["weather_query"], "city": "杭州"}),
            completion(
                {
                    "intents": ["weather_query", "budget_estimate"],
                    "city": "杭州",
                    "budget": {"limit": 9999},
                }
            ),
        ],
    )
    row = report["cases"][0]["turns"][0]
    assert row["first_rejection"] == "missing_budget"
    assert row["final_rejection"] == "ungrounded" and row["final_field"] == "budget"
    assert row["http"] == 422 and row["repair_accepted"] is False
    assert not row["calls"] and not row["state"]


@pytest.mark.parametrize(
    ("message", "days", "nights"),
    [
        ("出行8天，总预算4600元，帮我做个估算", 8, None),
        ("要停留三天，入住一晚，总预算4600元，帮我估算", 3, 1),
        ("第二天有会，住宿两晚，总预算4600元，帮我核算", None, 2),
    ],
)
def test_restore_explicit_durations(message, days, nights):
    from travel.intents import _validate_output

    patch = _validate_output(
        {"intents": ["budget_estimate"], "budget": {"limit": 4600}}, message, ()
    )
    assert patch.days == days and patch.budget.nights == nights


def test_do_not_pick_between_conflicting_durations():
    from travel.intents import Rejected, _validate_output

    with pytest.raises(Rejected) as error:
        _validate_output(
            {"intents": ["budget_estimate"]}, "出差4天还是出差7天？总开销是多少", ()
        )
    assert error.value.reason == "missing_days"
