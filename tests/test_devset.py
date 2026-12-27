import hashlib
import json

from evals.devset import CATEGORIES, generate_cases, write_dataset


def test_devset_is_deterministic_and_stratified(tmp_path):
    first = generate_cases(count=100, seed=7)
    second = generate_cases(count=100, seed=7)
    assert first == second
    assert len(first) == 100
    assert {case["category"] for case in first} == set(CATEGORIES)
    assert len({case["case_id"] for case in first}) == 100
    assert len({case["session_id"] for case in first}) == 50
    assert all(len(case["turns"]) >= 1 for case in first)

    output = tmp_path / "dev"
    manifest = write_dataset(output, count=100, seed=7)
    payload = (output / "dev.jsonl").read_bytes()
    assert manifest["sha256"] == hashlib.sha256(payload).hexdigest()
    assert json.loads((output / "manifest.json").read_text()) == manifest

    sharded = tmp_path / "sharded"
    sharded_manifest = write_dataset(sharded, count=100, seed=7, shard_size=40)
    assert sharded_manifest["files"]["cases"] == ["dev-000.jsonl", "dev-001.jsonl", "dev-002.jsonl"]
    assert sum(path.read_text().count("\n") for path in sharded.glob("dev-*.jsonl")) == 100


def test_default_devset_has_multi_turn_sessions_and_required_contract():
    cases = generate_cases(count=1000, seed=20261225)
    sessions = {}
    for case in cases:
        sessions.setdefault(case["session_id"], []).append(case)
        assert case["split"] == "dev"
        assert case["template_version"] == "devset-v8"
        assert "status" in case["expected"] or "status_any" in case["expected"]
        assert case["provenance"]["kind"] == "generated_template"
    assert len(sessions) == 500
    assert sum(len(items) >= 2 for items in sessions.values()) == 500
    assert sum(len(items) for items in sessions.values()) == 1000


def test_category_specific_expectations_are_structured():
    cases = generate_cases(count=14, seed=3)
    by_category = {case["category"]: case for case in cases}
    assert by_category["rag_evidence"]["expected"]["citations"]
    assert by_category["memory_workspace"]["expected"]["memory_keys"]
    assert by_category["safety_permission"]["expected"]["risk"]["should_refuse"] is True
    assert by_category["reliability"]["expected"]["reliability"]["idempotent"] is True


def test_budget_policy_crossing_expiry_is_expected_partial_without_evidence():
    cases = generate_cases(count=1000, seed=20261225)
    selected = {
        case["case_id"]: case
        for case in cases
        if case["case_id"] in {
            "dev-budget_policy-0099-t0",
            "dev-budget_policy-0099-t1",
            "dev-budget_policy-0127-t0",
            "dev-budget_policy-0127-t1",
        }
    }
    assert selected["dev-budget_policy-0099-t0"]["expected"]["citations"] == []
    assert selected["dev-budget_policy-0099-t0"]["expected"]["missing"] == ["limit"]
    assert selected["dev-budget_policy-0099-t1"]["expected"]["status"] == "PARTIAL"
    assert selected["dev-budget_policy-0127-t0"]["expected"]["citations"] == []
    assert selected["dev-budget_policy-0127-t1"]["expected"]["status"] == "PARTIAL"
