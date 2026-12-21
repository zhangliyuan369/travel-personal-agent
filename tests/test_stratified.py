"""Validate the v1 split, sealed data, grader isolation, and real HTTP harness."""

import json
from collections import Counter
from dataclasses import replace

import httpx
import pytest

from evals import judge, stratified
from evals.scenarios import CASES


def test_stratified_contract_and_split():
    dev, left = stratified.frozen("dev")
    test, right = stratified.frozen("test")
    assert (len(dev), len(test), left["turns"], right["turns"]) == (400, 100, 540, 150)
    assert Counter(c.group for c in dev + test) == stratified.COUNTS
    assert not {c.name.rsplit("_", 1)[0] for c in dev} & {
        c.name.rsplit("_", 1)[0] for c in test
    }
    assert not set(map(stratified.normalized, dev)) & set(map(stratified.normalized, test))
    assert len({tuple(t.request for t in c.turns) for c in dev + test}) == 500
    assert left["model_allowed_turns"] == right["model_allowed_turns"] == 20
    assert all(
        c.turns and all(t.expected or t.http != 200 for t in c.turns) for c in dev + test
    )


def test_dataset_cannot_silently_change(monkeypatch):
    monkeypatch.setattr(stratified, "CAP_WORDS", ("重写{}元", *stratified.CAP_WORDS[1:]))
    with pytest.raises(ValueError, match="Frozen dataset"):
        stratified.frozen("dev")


def test_judge_targets_prespecified_no_replay_or_http_failure():
    cases, _ = stratified.frozen("dev")
    targets = judge.select(cases, 2)
    assert targets == judge.select(list(reversed(cases)), 2)
    assert Counter(c.group for c in cases if c.name in targets) == {
        k: 2 for k in stratified.COUNTS
    }
    for c in cases:
        if c.name in targets:
            turn = c.turns[targets[c.name] - 1]
            assert turn.action == "new" and turn.http == 200
    assert judge.select([CASES[-1]], 1) == {}


@pytest.fixture
def grader(monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from evals.diagnostics import Provider

    provider = Provider("fixture", "private-credential", "http://localhost:1234/v1")
    monkeypatch.setattr(Provider, "extractor", lambda self: None)
    return provider


def test_judge_cannot_override_rule_or_leak_data(monkeypatch, grader):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.common.trace_encoder")
    from evals.e2e import evaluate
    from evals.publish import scores

    sent = []

    def post(url, **kwargs):
        body = kwargs["json"]
        request = json.loads(body["messages"][1]["content"])
        assert set(request) == {
            "requests",
            "answer",
            "expected",
            "expected_status",
            "tools",
            "preference",
        }
        assert "private-credential" not in str(body) and "run_id" not in request
        assert request["answer"] and len(request["requests"]) == 2
        sent.append(request)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"relevant": True, "grounded": True, "complete": True}
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 97, "completion_tokens": 18},
            },
        )

    monkeypatch.setattr(httpx, "post", post)
    case = CASES[0]
    bad = replace(
        case, turns=(case.turns[0], replace(case.turns[1], expected={"version": 999}))
    )
    report, _ = evaluate([bad], llm=grader, suite="travel-stratified-v1-dev", judge_per_group=1)
    summary = report["summary"]
    assert summary["task_pass_at_1"] == 0 and summary["model_calls"] == 0
    assert summary["judge"]["rated"] == 1 and summary["judge"]["input_tokens"] == 97
    assert len(sent) == 1 and sent[0]["answer"] not in json.dumps(report, ensure_ascii=False)
    assert len([s for s in scores(report) if s["name"].startswith("travel.judge_")]) == 3


@pytest.mark.parametrize("invalid", ["provider", "extra", "type", "malformed", "unexpected"])
def test_judge_failure_not_a_task_failure(monkeypatch, grader, invalid):
    from evals.e2e import evaluate

    def post(url, **kwargs):
        if invalid == "unexpected":
            raise RuntimeError("sensitive-details")
        if invalid == "provider":
            raise httpx.ReadTimeout("sensitive-details")
        body = {"relevant": True, "complete": True, "grounded": True}
        if invalid == "extra":
            body["free_text"] = "sensitive-details"
        if invalid == "type":
            body["grounded"] = "yes"
        content = "sensitive-details" if invalid == "malformed" else json.dumps(body)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": content}}]},
        )

    monkeypatch.setattr(httpx, "post", post)
    report, _ = evaluate(CASES[:1], llm=grader, judge_per_group=1)
    assert report["summary"]["task_pass_at_1"] == 1
    result = report["summary"]["judge"]
    assert (
        result["errors"] == 1 and result["rated"] == 0 and result["estimated_cost_cny"] is None
    )
    assert "sensitive-details" not in json.dumps(report)


def test_parallel_isolation_and_order():
    pytest.importorskip("opentelemetry.sdk.trace")
    from evals.e2e import evaluate

    cases = [
        s.case
        for s in stratified.variants(0)
        if s.family in {"no_profile", "preferred", "isolation", "replay", "stale"}
    ]
    report, _ = evaluate(cases, workers=3)
    assert report["summary"]["passed"] == len(cases) == 5
    assert [c["name"] for c in report["cases"]] == [c.name for c in cases]
    assert (
        len({r["trace_id"] for c in report["cases"] for r in c["turns"]})
        == report["summary"]["turns"]
    )


def test_split_cli_requires_explicit_flags(monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from evals.e2e import main

    for args in (
        ["--suite", "stratified"],
        ["--split", "test"],
        ["--suite", "stratified", "--split", "dev", "--judge-per-group", "1"],
        ["--workers", "5"],
    ):
        monkeypatch.setattr("sys.argv", ["e2e", *args])
        with pytest.raises(SystemExit, match="2"):
            main()
