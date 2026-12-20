"""Audit the V1 grading rule offline. Never calls a model or prints user text."""

import argparse
import json
from collections import Counter
from pathlib import Path


def expected(case: dict) -> set[str]:
    agents = case.get("expect_agents") or case.get("expect_agent") or []
    return set(agents if isinstance(agents, list) else [agents])


def legacy_pass(case: dict, routed: set[str], answer: str) -> bool:
    # V1 tests/eval/run_eval.py:129–138, assuming no execution error.
    required = expected(case)
    return (
        bool(required)
        and required <= routed
        and all(k in answer for k in case.get("must_contain") or [])
        and "请求失败" not in answer
        and "执行失败" not in answer
    )


def audit(data: dict) -> dict:
    cases = data["cases"]
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("评测集为空或用例 ID 重复")
    accepted = sum(
        legacy_pass(case, expected(case) | {"unrelated_skill"}, "我不知道。") for case in cases
    )
    return {
        "single_turn": len(cases),
        "multi_turn_scenarios": len(data.get("multi_turn", [])),
        "intent_counts": dict(Counter(case["intent"] for case in cases)),
        "multi_target": sum(len(expected(case)) > 1 for case in cases),
        "explicit_pre_state": sum("pre_state" in case for case in cases),
        "no_required_keywords": sum(not case.get("must_contain") for case in cases),
        "negative_control_passed": accepted,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="V1 tests/eval/cases.json")
    args = parser.parse_args()
    print(json.dumps(audit(json.loads(args.cases.read_text(encoding="utf-8"))), indent=2))
