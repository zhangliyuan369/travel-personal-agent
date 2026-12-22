import json
import sys

import pytest

from evals import v2
from scripts import v2_review


@pytest.fixture
def report():
    cases, dataset = v2.frozen("dev")
    rows = [{"name": c.name, "passed": True, "turns": []} for c in cases]
    return {
        "suite": dataset["version"] + "-dev",
        "dataset": dataset,
        "cases": rows,
        "summary": {"passed": len(rows)},
    }


def test_diagnostics_and_comparison(report, tmp_path, monkeypatch, capsys):
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    before.write_text(json.dumps(report))
    report["summary"]["passed"] -= 2
    failures = [
        {
            "failure": "extraction_rejected",
            "final_rejection": "ungrounded",
            "final_field": "intents",
        },
        {
            "failure": "slots",
            "outcome": ["missing"],
            "trajectory": [],
            "repair": True,
            "repair_accepted": True,
        },
    ]
    for row, turn in zip(report["cases"], failures):
        row.update(
            passed=False, failure=turn["failure"], turns=[dict(turn, trace_id="private")]
        )
    after.write_text(json.dumps(report))
    monkeypatch.setattr(sys, "argv", ["review", str(after), "--before", str(before)])
    v2_review.main()
    output = capsys.readouterr().out
    assert "private" not in output
    data = json.loads(output)
    assert data["reasons"] == {"extraction_rejected/ungrounded/intents": 1, "slots/missing": 1}
    assert data["repairs"] == data["repairs_accepted"] == 1
    assert data["new_passes"] == 0
    assert data["regressions"] == [row["name"] for row in report["cases"][:2]]


def test_reject_incompatible_or_partial_run(report):
    report["dataset"] = dict(report["dataset"], sha256="wrong")
    with pytest.raises(ValueError):
        v2_review.review(report)
    report["dataset"] = v2.frozen("dev")[1]
    report["cases"].pop()
    with pytest.raises(ValueError):
        v2_review.review(report)
