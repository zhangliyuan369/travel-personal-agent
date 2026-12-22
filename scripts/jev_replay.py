"""Read-only, standard-library replay of completed JevModel shadow reports."""

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "evals" / "data" / "v1"
LABELS = {"weather_query", "budget_estimate", "trip_compare"}


def require(condition):
    if not condition:
        raise ValueError("incomplete or incompatible report")


def dataset(split):
    raw = (DATA / f"{split}.jsonl").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    require(digest == json.loads((DATA / "manifest.json").read_bytes())[split]["sha256"])
    cases = {}
    for line in raw.splitlines():
        item = json.loads(line)
        case = item["case"]
        if case["group"] in {"single", "multi"} and len(case["turns"]) == 1:
            calls = case["turns"][0]["calls"]
            if calls and calls.keys() <= LABELS:
                cases[case["name"]] = (item["family"], sorted(calls))
    require(len(cases) == {"dev": 70, "test": 40}[split])
    return digest, cases


def replay(report, split):
    digest, cases = dataset(split)
    require(
        report["split"] == split
        and report["dataset_sha256"] == digest
        and report["provider"] == "jevmodel"
        and report["rubric"] == "travel-jev-route-v1"
        and report["model"] == "jev-latest"
    )
    counts = Counter()
    mistakes = Counter()
    delays = []
    for row in report["rows"]:
        family, gold = cases.pop(row["case"])
        baseline = row["rules"]
        response = row["jev"]
        prediction = response["intents"]
        require(row["expected"] == gold and "error" not in response)
        require(isinstance(prediction, list) and prediction == sorted(set(prediction) & LABELS))
        require(baseline is None or isinstance(baseline, list))
        # Select by rule abstention only. Never inspect gold when picking the route.
        selected = prediction if baseline is None else baseline
        if baseline is None:
            ms = response["latency_ms"]
            require(type(ms) in (int, float) and math.isfinite(ms) and ms >= 0)
            delays.append(ms)
        counts["cases"] += 1
        counts["rules_exact"] += baseline == gold
        counts["jev_exact"] += prediction == gold
        counts["replay_exact"] += selected == gold
        counts["gained"] += baseline != gold and prediction == gold
        counts["lost"] += baseline == gold and prediction != gold
        if prediction != gold:
            missing = ",".join(sorted(set(gold) - set(prediction))) or "-"
            extra = ",".join(sorted(set(prediction) - set(gold))) or "-"
            mistakes[f"{family} missing={missing} extra={extra}"] += 1
    require(not cases)
    summary = report["summary"]
    jev = summary["jev"]
    require(
        jev["valid"] == jev["calls"] == summary["cases"] == counts["cases"]
        and jev["errors"] == jev["not_run"] == 0
        and summary["rules_exact"] == counts["rules_exact"]
        and summary["rules_rejected"] == len(delays)
        and jev["exact"] == counts["jev_exact"]
        and all(jev[k] == counts[k] for k in ("gained", "lost"))
    )
    delays.sort()
    return {
        **counts,
        "replay_jev_calls": len(delays),
        "fallback_request_ms": {
            f"p{p}": delays[math.ceil(len(delays) * p / 100) - 1] for p in (50, 95)
        }
        if delays
        else {},
        "jev_errors_by_family": dict(mistakes.most_common()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    result = {}
    for split in ("dev", "test"):
        try:
            report = json.loads((args.directory / f"{split}.json").read_bytes())
            result[split] = replay(report, split)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            raise SystemExit(
                f"{split} 报告缺失、不完整或与冻结数据不符，已停止回放。"
            ) from None
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
