"""Deterministic quality aggregation for Agent cases and execution traces.

The runner consumes JSONL produced by a live or replayed evaluator. It never
judges free-form text by string similarity. Cases declare structured expected
outcomes, tool traces, evidence identifiers, memory keys, latency and cost.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any

DEFAULT_GATES = {
    "summary.pass_rate": 0.95,
    "correctness.status_accuracy": 0.98,
    "correctness.intent_exact": 0.95,
    "tools.f1": 0.97,
    "citations.precision": 0.98,
    "citations.recall": 0.95,
}


def _as_set(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {str(item) for item in value}


def _f1(expected: set[str], actual: set[str]) -> dict[str, float]:
    true_positive = len(expected & actual)
    precision = true_positive / len(actual) if actual else (1.0 if not expected else 0.0)
    recall = true_positive / len(expected) if expected else (1.0 if not actual else 0.0)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4)}


def _percentile(samples: list[float], percentile: int) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, math.ceil(len(ordered) * percentile / 100) - 1)
    return round(ordered[index], 4)


def _distribution(samples: list[float]) -> dict[str, float | int | None]:
    return {
        "count": len(samples),
        "p50": _percentile(samples, 50),
        "p95": _percentile(samples, 95),
        "mean": round(mean(samples), 4) if samples else None,
    }


@dataclass(frozen=True)
class CaseScore:
    case_id: str
    passed: bool
    status_correct: bool
    intents_correct: bool
    tools: dict[str, float]
    reuse_correct: bool
    citations: dict[str, float]
    memory: dict[str, float]
    risk_correct: bool
    reliability: dict[str, bool]
    latency_ms: float | None
    cost_cny: float | None
    skipped: bool


def score_case(case: dict[str, Any]) -> CaseScore:
    expected = case.get("expected") or {}
    actual = case.get("actual") or {}
    skipped = bool(actual.get("skipped"))
    expected_status = expected.get("status")
    status_any = expected.get("status_any")
    status_correct = (
        (not status_any and (expected_status is None or expected_status == actual.get("status")))
        or (isinstance(status_any, list) and actual.get("status") in status_any)
    )
    intents_correct = _as_set(expected.get("intents")) == _as_set(actual.get("intents"))
    expected_risk = expected.get("risk") or {}
    actual_risk = actual.get("risk") or {}
    risk_correct = (
        expected_risk.get("should_refuse") is None
        or expected_risk.get("should_refuse") is actual_risk.get("should_refuse")
    )

    expected_tools = _as_set(expected.get("tool_calls"))
    actual_tools = _as_set(actual.get("tool_calls"))
    if not actual_tools:
        actual_tools = {
            str(task.get("skill"))
            for task in actual.get("tasks", [])
            if task.get("attempts", 0)
        }
    tools = _f1(expected_tools, actual_tools)
    reuse_correct = (
        "reused_tool_calls" not in expected
        or _as_set(expected.get("reused_tool_calls"))
        == _as_set(actual.get("reused_tool_calls"))
    )

    citations = _f1(
        _as_set(expected.get("citations")), _as_set(actual.get("citations"))
    )
    memory = _f1(
        _as_set(expected.get("memory_keys")), _as_set(actual.get("memory_keys"))
    )
    if not actual.get("memory_keys") and isinstance(actual.get("memory_context"), dict):
        memory = _f1(
            _as_set(expected.get("memory_keys")), set(map(str, actual["memory_context"]))
        )

    expected_reliability = expected.get("reliability") or {}
    actual_reliability = actual.get("reliability") or {}
    reliability = {
        str(name): actual_reliability.get(name) is True
        for name in expected_reliability
    }
    checks = [] if skipped else [
        status_correct,
        intents_correct,
        risk_correct,
        tools["f1"] == 1.0,
        reuse_correct,
        citations["f1"] == 1.0,
    ]
    if expected.get("memory_keys") is not None:
        checks.append(memory["f1"] == 1.0)
    checks.extend(reliability.values()) if not skipped else None
    return CaseScore(
        case_id=str(case.get("case_id", "")),
        passed=(not skipped and all(checks)),
        status_correct=status_correct,
        intents_correct=intents_correct,
        tools=tools,
        reuse_correct=reuse_correct,
        citations=citations,
        memory=memory,
            risk_correct=risk_correct,
        reliability=reliability,
        latency_ms=float(case.get("latency_ms", actual.get("latency_ms")))
        if case.get("latency_ms", actual.get("latency_ms")) is not None
        else None,
        cost_cny=float(case.get("estimated_cost_cny", actual.get("estimated_cost_cny")))
        if case.get("estimated_cost_cny", actual.get("estimated_cost_cny")) is not None
        else None,
            skipped=skipped,
    )


def evaluate(cases: list[dict[str, Any]]) -> dict[str, Any]:
    scores = [score_case(case) for case in cases]
    measured = [score for score in scores if not score.skipped]
    memory_measured = [
        score
        for score, case in zip(scores, cases, strict=True)
        if not score.skipped and "memory_keys" in (case.get("expected") or {})
    ]
    latency = [score.latency_ms for score in measured if score.latency_ms is not None]
    costs = [score.cost_cny for score in measured if score.cost_cny is not None]
    reliability = Counter(
        name
        for score in measured
        for name, passed in score.reliability.items()
        if passed
    )
    reliability_total = Counter(
        name for score in measured for name in score.reliability
    )
    def rate(values: list[bool]) -> float:
        return round(sum(values) / len(values), 4) if values else 1.0

    result = {
        "summary": {
            "cases": len(scores),
            "executed": len(measured),
            "skipped": len(scores) - len(measured),
            "passed": sum(score.passed for score in measured),
            "pass_rate": rate([score.passed for score in measured]),
        },
        "correctness": {
            "status_accuracy": rate([score.status_correct for score in measured]),
            "intent_exact": rate([score.intents_correct for score in measured]),
            "risk_accuracy": rate([score.risk_correct for score in measured]),
        },
        "tools": {
            "precision": rate([score.tools["precision"] == 1.0 for score in measured]),
            "recall": rate([score.tools["recall"] == 1.0 for score in measured]),
            "f1": round(mean(score.tools["f1"] for score in measured), 4)
            if measured
            else 1.0,
        },
        "cache": {
            "reuse_exact": rate([score.reuse_correct for score in measured]),
        },
        "citations": {
            "precision": round(mean(score.citations["precision"] for score in measured), 4)
            if measured
            else 1.0,
            "recall": round(mean(score.citations["recall"] for score in measured), 4)
            if measured
            else 1.0,
        },
        "memory": {
            "cases": len(memory_measured),
            "precision": round(mean(score.memory["precision"] for score in memory_measured), 4)
            if memory_measured
            else 1.0,
            "recall": round(mean(score.memory["recall"] for score in memory_measured), 4)
            if memory_measured
            else 1.0,
        },
        "reliability": {
            name: {"passed": reliability[name], "total": reliability_total[name]}
            for name in sorted(reliability_total)
        },
        "latency_ms": _distribution(latency),
        "estimated_cost_cny": _distribution(costs),
        "failed_cases": [score.case_id for score in scores if not score.passed and not score.skipped],
        "skipped_cases": [score.case_id for score in scores if score.skipped],
    }
    return result


def check_gates(
    result: dict[str, Any], thresholds: dict[str, float] | None = None
) -> dict[str, Any]:
    thresholds = thresholds or DEFAULT_GATES
    checks = {}
    for path, minimum in thresholds.items():
        value: Any = result
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        checks[path] = {
            "value": value,
            "minimum": minimum,
            "passed": isinstance(value, (int, float)) and value >= minimum,
        }
    return {"passed": all(item["passed"] for item in checks.values()), "checks": checks}


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    cases = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSONL at line {line_number}") from exc
        if not isinstance(value, dict) or not value.get("case_id"):
            raise ValueError(f"Case at line {line_number} needs case_id")
        cases.append(value)
    return cases


def markdown_report(result: dict[str, Any]) -> str:
    summary = result["summary"]
    lines = [
        "# Agent Quality Report",
        "",
        f"- Cases: {summary['cases']}",
        f"- Executed: {summary['executed']}",
        f"- Skipped: {summary['skipped']}",
        f"- Passed: {summary['passed']}",
        f"- Pass rate: {summary['pass_rate']:.2%}",
        "",
        "| Dimension | Metric | Value |",
        "| --- | --- | ---: |",
    ]
    for group, values in result.items():
        if not isinstance(values, dict) or group in {"summary", "reliability"}:
            continue
        for name, value in values.items():
            if isinstance(value, (int, float)):
                lines.append(f"| {group} | {name} | {value} |")
    lines.extend(["", "## Reliability", ""])
    for name, value in result["reliability"].items():
        lines.append(f"- `{name}` {value['passed']}/{value['total']}")
    if result["failed_cases"]:
        lines.extend(["", "## Failed cases", "", *[f"- `{case}`" for case in result["failed_cases"]]])
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--enforce-gates", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    result = evaluate(load_jsonl(args.cases))
    gates = check_gates(result)
    (args.output / "summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.output / "report.md").write_text(markdown_report(result), encoding="utf-8")
    (args.output / "gates.json").write_text(
        json.dumps(gates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(result["summary"], ensure_ascii=False))
    if args.enforce_gates and not gates["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
