import json
import sys

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from evals import v2, v2_stability
from scripts import v2_review


def test_replay_only_frozen_failed_dev_cases(tmp_path, monkeypatch, capsys):
    cases, dataset = v2.frozen("dev")
    name = "v2_weather_and_sum_03"
    rows = [{"name": c.name, "passed": True, "turns": []} for c in cases]
    row = next(r for r in rows if r["name"] == name)
    row.update(
        passed=False,
        failure="extraction_rejected",
        turns=[
            {
                "failure": "extraction_rejected",
                "final_rejection": "ungrounded",
                "final_field": "budget",
                "trace_id": "private",
            }
        ],
    )
    prior = tmp_path / "prior.json"
    prior.write_text(
        json.dumps(
            {
                "suite": dataset["version"] + "-dev",
                "dataset": dataset,
                "summary": {"passed": len(rows) - 1},
                "cases": rows,
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["review", str(prior), "--select-failures"])
    v2_review.main()
    selection = capsys.readouterr().out
    assert json.loads(selection) == {name: "extraction_rejected/ungrounded/budget"}
    (tmp_path / "selection.json").write_text(selection)
    assert v2_stability.main(tmp_path, use_model=False) == 1
    result = json.loads((tmp_path / "stability.json").read_bytes())
    assert result["results"] == {name: ["unparsed"] * 3}
    assert result["model_calls"] == result["passed_every_run"] == 0
    assert len(list(tmp_path.glob("round-*.json"))) == 3


@pytest.mark.parametrize(
    "names",
    [
        [],
        ["v2_unknown_01"],
        ["v2_both_slow_01"],
        ["v2_weather_and_sum_03"] * 2,
        ["v2_weather_and_sum_03"] * 11,
    ],
)
def test_reject_unexpected_subset(tmp_path, names):
    with pytest.raises(ValueError):
        v2_stability.replay(names, tmp_path, None)


def test_original_weather_cost_inputs_accept_grounded_model_results(monkeypatch):
    pytest.importorskip("agentscope")
    from test_language import run_stub
    from test_model import completion

    from evals.scenarios import B, W

    by_name = {c.name: c for c in v2.frozen("dev")[0]}
    cases = [by_name["v2_weather_and_sum_03"], by_name["v2_weather_and_sum_04"]]
    results = [
        completion(
            {
                "city": "杭州",
                "intents": [W, B],
                "budget": {
                    "limit": limit,
                    "nights": nights,
                    "other_total": other,
                    "hotels": [{"name": hotel, "nightly": rate}],
                },
            }
        )
        for limit, nights, other, hotel, rate in [
            (1356, 3, 209, "雨巷", 359),
            (1882, 4, 470, "星舟", 378),
        ]
    ]
    report = run_stub(monkeypatch, cases, results)
    assert report["summary"]["passed"] == 2
    assert report["summary"]["repairs"] == 0


def test_quote_gap_reports_generic_fallback_without_names(monkeypatch):
    pytest.importorskip("agentscope")
    from test_language import run_stub
    from test_model import completion

    from evals.scenarios import C

    case = next(c for c in v2.frozen("dev")[0] if c.name == "v2_quote_gap_03")
    result = completion(
        {"intents": [C], "budget": {"limit": 1356, "nights": 3, "other_total": 209}}
    )
    report = run_stub(monkeypatch, [case], [result])
    row = report["cases"][0]["turns"][0]
    assert row["missing_diff"] == "omitted=1,extra=1,generic_quotes=1"
    assert "景和" not in json.dumps(report, ensure_ascii=False)
