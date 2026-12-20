import json
import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest
from travel import skills
from travel.registry import Registry
from travel.runs import Journal

pytest.importorskip("opentelemetry.sdk.trace")
from evals import e2e
from evals.scenarios import CASES


def test_three_independent_regressions(monkeypatch):
    # A valid receipt with the wrong balance must fail even after it was persisted.
    original = skills.assess

    def wrong_amount(data):
        result = original(data)
        result.options[0].balance += Decimal(1)
        return result

    with monkeypatch.context() as m:
        m.setattr(skills, "assess", wrong_amount)
        report, _ = e2e.evaluate(CASES[:1])
        assert report["summary"]["failed_turns"] == {"outcome": 2, "trajectory": 0, "state": 0}

    # The task still reports one invocation, but the trace contains two.
    invoke = Registry.invoke

    async def duplicated(*args, **kwargs):
        await invoke(*args, **kwargs)
        return await invoke(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Registry, "invoke", duplicated)
        report, _ = e2e.evaluate(CASES[:1])
        assert report["summary"]["failed_turns"] == {"outcome": 0, "trajectory": 2, "state": 0}

    original_commit = Journal.commit

    def side_effect(self, *args, **kwargs):
        result = original_commit(self, *args, **kwargs)

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE travel_preferences SET hotel='意外改写'")
        return result

    with monkeypatch.context() as m:
        m.setattr(Journal, "commit", side_effect)
        case = next(c for c in CASES if c.name == "preference_under_cap")
        report, _ = e2e.evaluate((case,))
        assert report["summary"]["failed_turns"] == {"outcome": 0, "trajectory": 0, "state": 1}
        assert report["summary"]["task_pass_at_1"] == 0


def test_crash_is_not_removed_from_denominator(monkeypatch):
    original = e2e.run_case

    def crash_one(case, traces, models, mode, llm, **kwargs):
        if case == CASES[0]:
            raise RuntimeError("private text")
        return original(case, traces, models, mode, llm, **kwargs)

    monkeypatch.setattr(e2e, "run_case", crash_one)
    report, _ = e2e.evaluate(CASES[:2])
    assert report["summary"]["task_pass_at_1"] == 0.5
    assert report["summary"]["failed_cases"] == ["budget_boundary"]
    assert "private text" not in json.dumps(report)


def test_cli_exit_status_and_local_report(monkeypatch, tmp_path):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.common.trace_encoder")
    out = tmp_path / "results.json"
    report, spans = e2e.evaluate(CASES[:1])
    monkeypatch.setattr(e2e, "evaluate", lambda *_: (report, spans))
    monkeypatch.setenv("TRAVEL_TRACING", "1")
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.setattr("sys.argv", ["e2e", "--report", str(out)])
    assert e2e.main() == 0 and "langfuse" not in json.loads(out.read_text())
    monkeypatch.setattr("sys.argv", ["e2e", "--report", str(out), "--langfuse"])
    assert e2e.main() == 2
    saved = json.loads(out.read_text())
    assert saved["langfuse"]["stage"] == "configuration" and saved["summary"]["passed"] == 1
    report["summary"]["failed_cases"] = ["budget_boundary"]
    monkeypatch.setattr("sys.argv", ["e2e"])
    assert e2e.main() == 1


def test_hybrid_fallback_fails_even_when_lexical_answer_matches():
    class Offline:
        def dense(self, query, texts):
            raise RuntimeError("unavailable")

    case = next(c for c in CASES if c.name == "policy_followup")
    report, _ = e2e.evaluate((case,), Offline())
    assert report["summary"]["passed"] == 0
    second = report["cases"][0]["turns"][1]
    assert second["outcome"] == [] and second["trajectory"] == ["retrieval_mode"]
