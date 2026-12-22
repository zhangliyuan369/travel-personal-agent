"""Three fresh runs of a small, preselected V2 development failure set."""

import json
from pathlib import Path

from . import e2e, v2
from .diagnostics import cost_summary

REPEATS = 3


def replay(names, folder: Path, llm):
    dev, manifest = v2.frozen("dev")
    cases = [
        case
        for case in dev
        if case.name in names and case.group == "language" and len(case.turns) == 1
    ]
    if not 1 <= len(names) <= 10 or len(cases) != len(names):
        raise ValueError("Expected 1-10 distinct single-turn V2 development language cases")
    results = {case.name: [] for case in cases}
    rows = []
    complete = True
    for index in range(1, REPEATS + 1):
        report, _ = e2e.evaluate(cases, llm=llm, suite=v2.VERSION + "-dev", workers=2)
        report.update(
            dataset={**manifest, "split": "dev", "workers": 2},
            selection="stability_subset",
            repetition=index,
        )
        with (folder / f"round-{index}.json").open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False)
        for case in report["cases"]:
            rows.extend(case["turns"])
            if case.get("error") or not case["turns"]:
                complete = False
                results[case["name"]].append("exception")
                continue
            turn = case["turns"][0]
            label = case["failure"] or ("pass_after_repair" if turn["repair"] else "pass")
            if label == "extraction_rejected":
                label += "/" + str(turn["final_rejection"]) + "/" + str(turn["final_field"])
            if "missing_diff" in turn:
                label += "/" + turn["missing_diff"]
            results[case["name"]].append(label)
    consistently_passed = sum(
        all(label in {"pass", "pass_after_repair"} for label in labels)
        for labels in results.values()
    )
    return {
        "selection": "prior_failures_only",
        "cases": len(cases),
        "repeats": REPEATS,
        "passed_every_run": consistently_passed,
        "results": results,
        "model_calls": sum(t["model_calls"] for t in rows),
        "repairs": sum(t["repair"] for t in rows),
        "estimated_cost_cny": cost_summary(rows, complete=complete)["estimated_cost_cny"],
    }


def main(folder: Path, *, use_model: bool):
    prior = json.loads((folder / "selection.json").read_bytes())
    result = replay(list(prior), folder, e2e.Provider.from_env() if use_model else None)
    result["prior_failures"] = prior
    with (folder / "stability.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    return int(result["passed_every_run"] != result["cases"])
