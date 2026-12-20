"""Deterministic one-day cases. Exhaustively check all visit orders, independent of CP-SAT."""

import argparse
import json
from collections import Counter
from datetime import date
from itertools import permutations
from random import Random
from time import perf_counter

from travel.itinerary import Activity, ItineraryInput, Transfer, solve


def _clock(t):
    h, m = divmod(t, 60)
    return f"{h:02d}:{m:02d}"


def _minutes(text):
    h, m = map(int, text.split(":"))
    return 60 * h + m


def sample(rng: Random) -> ItineraryInput:
    items = []
    for i in range(rng.randint(2, 6)):
        start = rng.randrange(8 * 60, 15 * 60, 15)
        duration = rng.choice([30, 45, 60, 90])
        slack = rng.choice([0, 0, 30, 60, 120])
        items.append(
            Activity(
                name=f"活动{i}",
                place=f"地点{i}",
                day=1,
                start=_clock(start),
                end=_clock(start + duration + slack),
                duration=duration,
                required=rng.random() < 0.65,
            )
        )
    transfers = [
        Transfer(origin=a.place, destination=b.place, minutes=rng.choice([5, 15, 30, 45]))
        for a in items
        for b in items
        if a != b
    ]
    return ItineraryInput(
        start_date=date(2026, 12, 21), days=1, activities=items, transfers=transfers
    )


def best_count(case: ItineraryInput) -> int:
    """For each order, earliest possible placement maximizes remaining time."""
    legs = {(r.origin, r.destination): r.minutes for r in case.transfers}
    must = {a.name for a in case.activities if a.required}
    for n in range(len(case.activities), len(must) - 1, -1):
        for order in permutations(case.activities, n):
            if not must.issubset(a.name for a in order):
                continue
            end = 0
            prev = None
            for a in order:
                arrival = end + (legs[prev, a.place] if prev else 0)
                end = max(_minutes(a.start), arrival) + a.duration
                if end > _minutes(a.end):
                    break
                prev = a.place
            else:
                return n
    return -1


def run(count: int = 100, seed: int = 8) -> dict:
    rng = Random(seed)
    totals = Counter()
    errors = []
    elapsed = []
    for i in range(count):
        case = sample(rng)
        expected = best_count(case)
        started = perf_counter()
        outcome = solve(case)
        elapsed.append((perf_counter() - started) * 1000)
        totals["infeasible" if expected < 0 else "feasible"] += 1
        ok = (
            outcome.status == "FAILED" and outcome.error == "infeasible" and expected == -1
        ) or (outcome.status == "SUCCEEDED" and len(outcome.visits) == expected)
        if not ok:
            errors.append(i)
    return {
        "seed": seed,
        "cases": count,
        **totals,
        "matched": count - len(errors),
        "mismatch_indices": errors,
        "mean_solver_and_validation_ms": round(sum(elapsed) / count, 3),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--seed", type=int, default=8)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    report = run(args.count, args.seed)
    print(json.dumps(report, indent=2))
    raise SystemExit(bool(report["mismatch_indices"]))
