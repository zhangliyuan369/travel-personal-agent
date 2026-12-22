import json
import sys
from collections import Counter
from hashlib import sha256
from unittest.mock import patch

import pytest

from evals import stratified, v2


def test_split_is_frozen_and_disjoint():
    dev, left = v2.frozen("dev")
    test, right = v2.frozen("test")
    assert (len(dev), len(test), left["turns"], right["turns"]) == (300, 150, 985, 530)
    assert (left["families"], right["families"]) == (60, 30)
    assert (left["model_allowed_turns"], right["model_allowed_turns"]) == (100, 50)
    cases = dev + test
    assert Counter(c.group for c in cases) == {
        "language": 150,
        "dialogue": 100,
        "constraints": 80,
        "reliability": 70,
        "safety": 50,
    }
    assert Counter(len(c.turns) for c in cases if c.group == "dialogue") == {
        5: 40,
        10: 40,
        20: 20,
    }
    assert not {c.turns[0].request for c in dev} & {c.turns[0].request for c in test}
    assert not {c.name.rsplit("_", 1)[0] for c in dev} & {
        c.name.rsplit("_", 1)[0] for c in test
    }
    previous = {tuple(t.request for t in row.case.turns) for row in stratified.samples()}
    current = {tuple(t.request for t in case.turns) for case in cases}
    assert len(current) == 450 and not previous & current
    assert all(t.expected or t.http >= 400 for case in cases for t in case.turns)


def test_export_is_reproducible(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["v2", "--out", str(tmp_path)])
    v2.main()
    for split in ("dev", "test"):
        content = (tmp_path / f"{split}.jsonl").read_bytes()
        assert sha256(content).hexdigest() == v2.frozen(split)[1]["sha256"]
    with pytest.raises(SystemExit):
        v2.main()


def test_mutation_invalidates_manifest(monkeypatch):
    monkeypatch.setitem(v2.LANGUAGE, "balance", v2.LANGUAGE["balance"] + "变更")
    with pytest.raises(ValueError, match="manifest"):
        v2.frozen("dev")


def test_development_grading(tmp_path, monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from evals import e2e

    data = tmp_path / "out.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "e2e",
            "--suite",
            "v2",
            "--split",
            "dev",
            "--case",
            "v2_both_slow_01",
            "--report",
            str(data),
        ],
    )
    with patch.object(e2e.Provider, "from_env", side_effect=AssertionError):
        assert e2e.main() == 0
    report = json.loads(data.read_text())
    assert report["dataset"]["split"] == "dev"
    assert report["summary"]["scenarios"] == 1
    assert report["summary"]["model_calls"] == 0
    assert [t["calls"].get("weather_query", 0) for t in report["cases"][0]["turns"]] == [
        2,
        0,
        1,
    ]
