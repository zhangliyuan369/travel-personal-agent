import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.jev_replay import dataset, replay


def fixture(split, losses):
    digest, cases = dataset(split)
    rows = []
    for index, (name, (_, gold)) in enumerate(cases.items()):
        rows.append(
            {
                "case": name,
                "expected": gold,
                "rules": None if index < 20 else gold,
                "jev": {
                    "intents": [] if 20 <= index < 20 + losses else gold,
                    "latency_ms": index,
                },
            }
        )
    n = len(rows)
    return {
        "dataset_sha256": digest,
        "provider": "jevmodel",
        "model": "jev-latest",
        "split": split,
        "rubric": "travel-jev-route-v1",
        "rows": rows,
        "summary": {
            "cases": n,
            "rules_rejected": 20,
            "rules_exact": n - 20,
            "jev": {
                "calls": n,
                "valid": n,
                "errors": 0,
                "not_run": 0,
                "exact": n - losses,
                "gained": 20,
                "lost": losses,
            },
        },
    }


def test_offline_replay(tmp_path):
    for split, losses in [("dev", 9), ("test", 5)]:
        (tmp_path / f"{split}.json").write_text(json.dumps(fixture(split, losses)))
    script = Path(__file__).resolve().parents[1] / "scripts" / "jev_replay.py"
    raw = subprocess.check_output([sys.executable, "-I", "-S", str(script), str(tmp_path)])
    result = json.loads(raw)
    assert result["dev"]["replay_exact"] == 70
    assert result["test"]["replay_exact"] == 40
    assert result["dev"]["fallback_request_ms"] == {"p50": 9, "p95": 18}
    assert sum(result["test"]["jev_errors_by_family"].values()) == 5


def test_no_gold_oracle():
    report = fixture("test", 5)
    report["rows"][0]["rules"] = []
    report["summary"]["rules_rejected"] -= 1
    result = replay(report, "test")
    assert result["replay_exact"] == 39
    assert result["replay_jev_calls"] == 19


@pytest.mark.parametrize("issue", ["duplicate", "partial", "digest", "error", "summary"])
def test_reject_invalid_report(issue):
    report = fixture("dev", 9)
    if issue == "duplicate":
        report["rows"][1] = report["rows"][0]
    elif issue == "partial":
        report["rows"].pop()
    elif issue == "digest":
        report["dataset_sha256"] = "other"
    elif issue == "error":
        report["rows"][0]["jev"] = {"error": "http_401"}
    else:
        report["summary"]["jev"]["lost"] = 2
    with pytest.raises((ValueError, KeyError)):
        replay(report, "dev")
