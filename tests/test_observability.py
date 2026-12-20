import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from travel.usage import ENDPOINT, estimate_cny

pytest.importorskip("opentelemetry.exporter.otlp.proto.common.trace_encoder")
from langfuse_sink import receiver

from evals import e2e, language
from evals.diagnostics import Provider
from evals.publish import publish, scores
from evals.scenarios import CASES
from evals.verify import main, observations, verify


@pytest.fixture
def exported(monkeypatch):
    with receiver() as sink:
        for key, value in {
            "LANGFUSE_BASE_URL": sink.url,
            "LANGFUSE_PROJECT_ID": "fixture",
            "LANGFUSE_SECRET_KEY": "test-only",
            "NO_PROXY": "localhost,127.0.0.1",
            "no_proxy": "localhost,127.0.0.1",
        }.items():
            monkeypatch.setenv(key, value)
        report, spans = e2e.evaluate(CASES[:1])
        report["observations"] = observations(spans)
        report["langfuse"] = publish(report, spans)
        assert report["langfuse"]["ok"]
        yield sink, report


def test_readback_and_late_arrival(exported, tmp_path, monkeypatch):
    sink, report = exported
    count = len(sink.posts)
    sink.paginate = True
    result = verify(report)
    assert result["status"] == "verified"
    assert result["observations_found"] == len(sink.observations)
    assert result["scores_found"] == len(sink.scores)
    score, span = sink.scores.pop(), sink.observations.pop()
    pending = verify(report)
    assert pending["scores_missing"] == pending["observations_missing"] == 1
    assert pending["status"] == "pending"
    assert span["traceId"] in pending["affected_traces"]
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    monkeypatch.setattr("sys.argv", ["verify", "--report", str(path)])
    assert main() == 1
    sink.scores.append(score)
    sink.observations.append(span)
    assert main() == 0
    assert len(sink.posts) == count


def test_readback_checks_tree_subject_and_typed_score(exported):
    sink, report = exported
    sink.observations[0]["parentObservationId"] = "not-the-parent"
    sink.scores[0]["subject"]["id"] = "foreign"
    sink.scores[1]["value"] = not sink.scores[1]["value"]
    sink.scores[2]["value"] = 1
    sink.scores[3]["value"] += 10
    result = verify(report)
    assert result["status"] == "mismatch" and result["mismatches"] == 5
    assert "foreign" not in str(result)


def test_readback_errors_are_bounded_and_redacted(exported):
    sink, report = exported
    sink.paginate = sink.repeat = True
    result = verify(report)
    assert result["status"] == "error" and result["stage"] == "observations"
    sink.code = 401
    result = verify(report)
    assert result["http"] == 401
    assert not any(v in str(result) for v in ("test-only", "private-error", sink.url))
    report["langfuse"]["ok"] = False
    assert verify(report)["stage"] == "report"


def test_only_price_supported_calls():
    args = ["qwen3.7-flash", ENDPOINT, 1000, 50, 200]
    assert estimate_cny(*args) == Decimal("0.000208")
    assert estimate_cny(*args, created=10) is None
    for i, wrong in enumerate(("other", ENDPOINT + ".invalid", 32001, -1, 1001)):
        altered = args.copy()
        altered[i] = wrong
        assert estimate_cny(*altered) is None


@pytest.mark.parametrize("missing", [True, False])
def test_usage_includes_repair_and_never_prices_partial_turns(monkeypatch, missing):
    pytest.importorskip("agentscope")
    from openai.types.completion_usage import CompletionUsage
    from test_model import completion

    class Fixture(Provider):
        def extractor(self):
            instance = super().extractor()
            bad = completion({"intents": ["weather_query"], "city": "杭州"})
            good = completion(
                {
                    "intents": ["weather_query", "budget_estimate"],
                    "city": "杭州",
                    "budget": {"limit": 3000},
                }
            )
            good.usage = CompletionUsage(
                prompt_tokens=1000,
                completion_tokens=50,
                total_tokens=1050,
                prompt_tokens_details={"cached_tokens": 200},
            )
            if not missing:
                bad.usage = good.usage
            monkeypatch.setattr(
                instance.model.client.chat.completions,
                "create",
                AsyncMock(side_effect=[bad, good]),
            )
            return instance

    case = next(c for c in language.CASES if c.name == "weather_and_limit")
    report, spans = e2e.evaluate(
        [case],
        llm=Fixture("qwen3.7-flash", "never-publish-me", ENDPOINT),
        suite=language.VERSION,
    )
    summary = report["summary"]
    assert summary["passed"] == summary["repairs"] == 1
    assert summary["model_calls"] == 2 and summary["unpriced_calls"] == int(missing)
    assert summary["estimated_cost_cny"] == (None if missing else "0.000416")
    amounts = [s["value"] for s in scores(report) if s["name"] == "travel.estimated_cost_cny"]
    assert amounts == ([] if missing else [0.000416])
    root = next(s for s in spans if s.name == "travel.plan")
    assert (
        root.attributes["langfuse.observation.metadata.evaluation_id"]
        == report["evaluation_id"]
    )
    report["observations"] = observations(spans)
    generations = [
        spec["generation"]
        for nodes in report["observations"].values()
        for spec in nodes.values()
        if "generation" in spec
    ]
    total = round(sum(g["latency_ms"] for g in generations), 3)
    assert len(generations) == 2 and summary["model_turns"] == 1
    assert summary["model_ms"] == {"p50": total, "p95": total}
    assert summary["model_request_ms"]["p50"] >= total > 0
    with receiver() as sink:
        monkeypatch.setenv("LANGFUSE_BASE_URL", sink.url)
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "local-test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "fixture")
        monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
        monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
        report["langfuse"] = publish(report, spans)
        result = verify(report)
        assert result["status"] == "verified" and result["generations_checked"] == 2
        assert [s["value"] for s in sink.scores if s["name"] == "travel.model_ms"] == [total]
        generation = [row for row in sink.observations if row["name"] == "plan.model"][-1]
        generation["model"] = "unexpected"
        generation["latency"] += 0.025
        generation["usageDetails"]["output"] += 1
        generation["metadata"]["estimated_cost_cny"] = "123"
        bad = verify(report)
        assert bad["status"] == "mismatch" and bad["mismatches"] == 1
        assert bad["generation_mismatches"][generation["traceId"]][generation["id"]] == [
            "model",
            "latency_ms",
            "output",
            "estimated_cost_cny",
        ]
        assert "unexpected" not in str(bad)
        del report["observations"][generation["traceId"]][generation["id"]]["generation"]
        assert verify(report)["stage"] == "report"
    payload = json.dumps(report, ensure_ascii=False) + str([s.attributes for s in spans])
    assert not any(k in payload for k in ("never-publish-me", "杭州", ENDPOINT))


def test_failed_selection_is_local_and_preserves_prior_report(tmp_path, monkeypatch):
    prior = tmp_path / "before.json"
    out = tmp_path / "after.json"
    case = next(c for c in language.CASES if c.name == "temperature")
    report, _ = e2e.evaluate([language.CASES[0], case], suite=language.VERSION)
    assert report["failures"][0]["case"] == case.name
    assert report["failures"][0]["failure"] == "unparsed"
    assert report["failures"][0]["checks"] == {
        "outcome": ["http"],
        "trajectory": ["skill_calls"],
    }
    prior.write_text(json.dumps(report))
    args = ["e2e", "--suite", "language", "--failed-from", str(prior), "--report"]
    monkeypatch.setattr("sys.argv", args + [str(out)])
    assert e2e.main() == 1
    new = json.loads(out.read_text())
    assert new["selection"] == "prior_failures"
    assert new["rerun"] == {"now_passing": [], "still_failing": ["temperature"]}
    assert new["summary"]["scenarios"] == 1 and new["cases"][0]["name"] == case.name
    assert report["evaluation_id"] != new["evaluation_id"]
    for argv in (
        args + [str(prior)],
        ["e2e", "--suite", "holdout", "--failed-from", str(prior)],
    ):
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit, match="2"):
            e2e.main()
    assert json.loads(prior.read_text()) == report


def test_limited_page_resumes_at_same_cursor(monkeypatch):
    import httpx

    from evals.verify import pages

    cursors, waits = [], []

    def handler(request):
        assert request.method == "GET"
        cursors.append(request.url.params.get("cursor"))
        if len(cursors) == 1:
            return httpx.Response(200, json={"data": [1], "meta": {"cursor": "page2"}})
        if len(cursors) == 2:
            return httpx.Response(429, headers={"Retry-After": "12"})
        return httpx.Response(200, json={"data": [2]})

    monkeypatch.setattr("evals.verify.time.sleep", waits.append)
    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        assert list(pages(client, "v2/observations", traceId="local")) == [1, 2]
    assert cursors == [None, "page2", "page2"] and waits == [12]


@pytest.mark.parametrize(
    ("delay", "expected"), [("66", []), ("invalid", []), ("0", [1]), ("58", [58])]
)
def test_read_retry_is_bounded(monkeypatch, delay, expected):
    import httpx

    from evals.verify import read_page

    calls, waits = [], []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(429, headers={"Retry-After": delay})

    monkeypatch.setattr("evals.verify.time.sleep", waits.append)
    with (
        httpx.Client(
            base_url="https://example.invalid", transport=httpx.MockTransport(handler)
        ) as client,
        pytest.raises(httpx.HTTPStatusError),
    ):
        read_page(client, "v3/scores", {})
    assert waits == expected and calls == ["GET"] * (1 + len(expected))
