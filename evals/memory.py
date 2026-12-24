"""Deterministic memory and preference evaluation with no model or external API calls."""

import argparse
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from fastapi.testclient import TestClient
from travel.main import create_app

PROFILE = "/api/v1/preferences"
PLANS = "/api/v1/plans"
COSTS = (
    "预算3000元，住2晚，非住宿费用合计1500元，比较亚朵和全季的住宿费用，"
    "亚朵每晚480元，全季每晚380元，住宿标准每晚500元"
)


@dataclass(frozen=True)
class Case:
    name: str
    category: str
    run: object


def auth(token):
    return {"Authorization": "Bearer " + token}


def save(client, token="a", key="save", version=0, hotel="亚朵"):
    return client.put(
        PROFILE,
        headers={**auth(token), "Idempotency-Key": key},
        json={"hotel": hotel, "expected_version": version},
    )


def plan(client, token="a", key="plan", message=COSTS, session="S", old=None):
    body = {"message": message, "session_id": session}
    if old:
        body.update(run_id=old["run_id"], expected_version=old["version"])
    return client.post(PLANS, headers={**auth(token), "Idempotency-Key": key}, json=body)


def new_client(folder):
    return TestClient(create_app(Path(folder) / "journal.sqlite3", {"a": "alice", "b": "bob"}))


def long_term(folder, index):
    with new_client(folder) as client:
        assert save(client, key=f"save-{index}").json() == {"version": 1, "hotel": "亚朵"}
    with new_client(folder) as client:
        result = plan(client, key=f"read-{index}", message=COSTS + "，酒店按之前的偏好")
        assert result.status_code == 200
        assert result.json()["hotel_choice"]["preferred"] == "亚朵"
        assert result.json()["hotel_choice"]["source"] == "saved"


def idempotency(folder, index):
    with new_client(folder) as client:
        first = save(client, key=f"same-{index}")
        replay = save(client, key=f"same-{index}")
        conflict = save(client, key=f"other-{index}", hotel="全季")
        assert first.status_code == replay.status_code == 200
        assert first.json() == replay.json() == {"version": 1, "hotel": "亚朵"}
        assert conflict.status_code == 409


def isolation(folder, index):
    with new_client(folder) as client:
        assert save(client, token="a", key=f"alice-{index}").status_code == 200
        assert client.get(PROFILE, headers=auth("b")).json() == {"hotel": None, "version": 0}
        result = plan(
            client, token="b", key=f"bob-plan-{index}", message=COSTS + "，酒店按之前偏好"
        )
        assert result.status_code == 200
        assert result.json()["hotel_choice"]["preferred"] is None
        assert "preferred_hotel" in result.json()["missing"]


def short_term(folder, index):
    with new_client(folder) as client:
        base = plan(client, key=f"base-{index}", session=f"S-{index}")
        assert base.status_code == 200
        chosen = plan(
            client,
            key=f"chosen-{index}",
            message="这次住全季",
            session=f"S-{index}",
            old=base.json(),
        )
        assert chosen.status_code == 200
        recent = plan(
            client,
            key=f"recent-{index}",
            message=COSTS + "，还是住刚才那家",
            session=f"S-{index}",
            old=chosen.json(),
        )
        other = plan(
            client,
            key=f"other-session-{index}",
            message=COSTS + "，还是住刚才那家",
            session=f"other-{index}",
        )
        assert recent.status_code == other.status_code == 200
        assert recent.json()["hotel_choice"]["preferred"] == "全季"
        assert other.json()["hotel_choice"]["preferred"] is None


def concurrency(folder, index):
    with new_client(folder) as client:

        def write(n):
            return save(client, key=f"race-{index}-{n}", hotel=f"酒店{n}")

        with ThreadPoolExecutor(max_workers=5) as pool:
            replies = list(pool.map(write, range(5)))
        assert sorted(reply.status_code for reply in replies) == [200, 409, 409, 409, 409]
        winner = next(reply.json() for reply in replies if reply.status_code == 200)
        assert winner["version"] == 1
        assert client.get(PROFILE, headers=auth("a")).json() == winner


def clear_and_override(folder, index):
    with new_client(folder) as client:
        assert save(client, key=f"saved-{index}").status_code == 200
        temporary = plan(
            client, key=f"temp-{index}", message="这次住全季", session=f"S-{index}"
        )
        assert temporary.status_code == 200
        assert temporary.json()["hotel_choice"]["source"] == "temporary"
        cleared = save(client, key=f"clear-{index}", version=1, hotel=None)
        assert cleared.json() == {"version": 2, "hotel": None}
        result = plan(
            client,
            key=f"after-clear-{index}",
            message=COSTS + "，酒店按之前偏好",
            session=f"after-{index}",
        )
        assert result.status_code == 200
        assert result.json()["hotel_choice"]["preferred"] is None


def cases():
    definitions = [
        ("long_term", "lifecycle", long_term),
        ("idempotency", "consistency", idempotency),
        ("isolation", "authorization", isolation),
        ("short_term", "recall_scope", short_term),
        ("concurrency", "consistency", concurrency),
        ("clear_override", "lifecycle", clear_and_override),
    ]
    return [
        Case(f"{name}-{i:02d}", category, fn)
        for name, category, fn in definitions
        for i in range(6)
    ]


def evaluate():
    rows = []
    with tempfile.TemporaryDirectory(prefix="travel-memory-eval-") as root:
        for case in cases():
            folder = Path(root) / case.name
            folder.mkdir()
            try:
                case.run(folder, int(case.name.rsplit("-", 1)[1]))
            except (AssertionError, OSError, RuntimeError, ValueError) as exc:
                rows.append(
                    {
                        "id": case.name,
                        "category": case.category,
                        "pass": False,
                        "error": type(exc).__name__,
                    }
                )
            else:
                rows.append(
                    {"id": case.name, "category": case.category, "pass": True, "error": None}
                )
    categories = {}
    for category in sorted({row["category"] for row in rows}):
        subset = [row for row in rows if row["category"] == category]
        categories[category] = {
            "total": len(subset),
            "passed": sum(row["pass"] for row in subset),
        }
    summary = {
        "total": len(rows),
        "passed": sum(row["pass"] for row in rows),
        "categories": categories,
    }
    return {"suite": "memory-dev-1", "summary": summary, "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = evaluate()
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return int(result["summary"]["passed"] != result["summary"]["total"])


if __name__ == "__main__":
    raise SystemExit(main())
