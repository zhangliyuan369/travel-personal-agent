"""Aggregate committed plan timings locally without printing trip data."""

import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path


def distribution(samples: list[float]) -> dict:
    ordered = sorted(samples)
    count = len(ordered)
    return {
        "count": count,
        **{
            f"p{p}_ms": ordered[math.ceil(count * p / 100) - 1] if count else None
            for p in (50, 95)
        },
    }


def report(path: Path) -> dict:
    plans = defaultdict(list)
    elapsed = defaultdict(list)
    counts = defaultdict(Counter)
    skipped = 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for (receipt,) in db.execute("SELECT receipt FROM plan_turns"):
            plan = json.loads(receipt)
            if "execution_ms" not in plan:
                skipped += 1
                continue
            active = any(t["attempts"] for t in plan["tasks"])
            group = "with_calls" if active else "without_calls"
            plans[group].append(plan["execution_ms"])
            for task in plan["tasks"]:
                name = task["skill"]
                count = counts[name]
                if task["attempts"]:
                    elapsed[name].append(task["duration_ms"])
                    count["retries"] += task["attempts"] - 1
                    if task["status"] == "FAILED":
                        count["failed"] += 1
                elif task["reused"]:
                    count["reused"] += 1
                else:
                    count["skipped"] += 1
    return {
        "legacy_rows_excluded": skipped,
        "dag": {group: distribution(plans[group]) for group in ("with_calls", "without_calls")},
        "tasks": {
            name: {
                "executed": distribution(elapsed[name]),
                **{key: count[key] for key in ("retries", "reused", "skipped", "failed")},
            }
            for name, count in counts.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    print(json.dumps(report(parser.parse_args().database), indent=2))
