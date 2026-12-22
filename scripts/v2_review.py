"""Summarize a full V2 development report locally, without user text or trace IDs."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "evals" / "data" / "v2" / "manifest.json"


def review(report):
    frozen = json.loads(MANIFEST.read_bytes())["dev"]
    rows = report["cases"]
    passed = {row["name"]: row["passed"] for row in rows}
    if (
        report["suite"] != frozen["version"] + "-dev"
        or report["dataset"]["sha256"] != frozen["sha256"]
        or len(rows) != len(passed)
        or len(passed) != frozen["scenarios"]
        or not all(re.fullmatch(r"v2_[a-z_]+_0[1-5]", name) for name in passed)
        or not all(type(value) is bool for value in passed.values())
        or sum(passed.values()) != report["summary"]["passed"]
    ):
        raise ValueError("Expected a complete V2 dev run")
    reasons = Counter()
    families = Counter()
    failed = {}
    repairs = [t for row in rows for t in row["turns"] if t.get("repair")]
    for row in rows:
        if row["passed"]:
            continue
        turn = next((r for r in row["turns"] if r["failure"]), {})
        issue = row["failure"]
        if issue == "extraction_rejected":
            issue += "/" + str(turn["final_rejection"]) + "/" + str(turn["final_field"])
        elif issue in ("slots", "routing"):
            issue += "/" + ",".join(turn["outcome"] + turn["trajectory"])
        failed[row["name"]] = issue
        reasons[issue] += 1
        families[row["name"].rsplit("_", 1)[0][3:] + " " + issue] += 1
    return passed, {
        "passed": sum(passed.values()),
        "repairs": len(repairs),
        "repairs_accepted": sum(t["repair_accepted"] is True for t in repairs),
        "failed": failed,
        "reasons": dict(reasons.most_common()),
        "by_family": dict(families.most_common()),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--before", type=Path)
    options.add_argument("--select-failures", action="store_true")
    args = parser.parse_args()
    try:
        after, result = review(json.loads(args.report.read_bytes()))
        if args.select_failures:
            names = [name for name, passed in after.items() if not passed]
            if not 1 <= len(names) <= 10:
                raise SystemExit("仅支持 1 至 10 条开发集口语失败样本。")
            previous = {
                name: label
                if label
                in {
                    "extraction_rejected/ungrounded/intents.trip_compare",
                    "extraction_rejected/ungrounded/intents.weather_query",
                    "extraction_rejected/ungrounded/budget",
                    "slots/missing",
                }
                else "other_failure"
                for name, label in result["failed"].items()
            }
            print(json.dumps(previous))
            return
        if args.before:
            before, _ = review(json.loads(args.before.read_bytes()))
            if before.keys() != after.keys():
                raise ValueError("Different cases")
            result["new_passes"] = sum(v and not before[k] for k, v in after.items())
            result["regressions"] = [k for k, v in after.items() if before[k] and not v]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("请提供同一版本的完整 V2 开发集报告。") from None
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
