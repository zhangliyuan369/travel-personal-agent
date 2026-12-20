"""Run one independent attempt per scenario against the real application in process."""

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
from fastapi.testclient import TestClient
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from travel.main import create_app
from travel.policy import PolicyService
from travel.telemetry import Telemetry

from .scenarios import CASES, Scenario, Turn

URL = "/api/v1/plans"
PROFILE = "/api/v1/preferences"
VERSION = "travel-e2e-v1"


def weather_transport(faults):
    failures = iter(faults)

    def handle(req):
        if req.url.path == "/v1/search":
            if code := next(failures, None):
                if code == "timeout":
                    raise httpx.ReadTimeout("fixture")
                return httpx.Response(code)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "杭州",
                            "admin1": "浙江",
                            "country": "中国",
                            "latitude": 30.2,
                            "longitude": 120,
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-12-20T10:30",
                    "temperature_2m": 8,
                    "weather_code": 0,
                    "relative_humidity_2m": 55,
                },
                "timezone": "Asia/Shanghai",
                "daily": {
                    "time": [f"2026-12-{i}" for i in range(20, 25)],
                    "weather_code": [0, 1, 2, 3, 61],
                    "temperature_2m_max": [12] * 5,
                    "temperature_2m_min": [4] * 5,
                },
            },
        )

    return httpx.MockTransport(handle)


def matches(data, path, expected):
    try:
        for part in path.split("."):
            data = data[int(part)] if isinstance(data, list) else data[part]
    except (TypeError, KeyError, IndexError, ValueError):
        return False
    return type(data) is type(expected) and data == expected


def grade(turn: Turn, response, spans, previous, mode):
    data = response.json()
    trace_id = response.headers.get("X-Trace-Id")
    roots = [s for s in spans if s.name == "travel.plan" and s.parent is None]
    tools = [s for s in spans if s.name.startswith("skill.")]
    actual = Counter(s.name.removeprefix("skill.") for s in tools)
    outcome, trajectory = [], []
    if len(roots) != 1 or any(f"{s.context.trace_id:032x}" != trace_id for s in spans):
        trajectory.append("trace")
    if actual != Counter(turn.calls):
        trajectory.append("skill_calls")
    if response.status_code != turn.http:
        outcome.append("http")
    elif turn.http == 200:
        steps = data["tasks"]
        by_name = {t["skill"]: t for t in steps}
        if data["status"] != turn.status:
            outcome.append("status")
        if not data["answer"] or any(t not in data["answer"] for t in turn.contains):
            outcome.append("answer")
        policy = by_name.get("policy_query", {}).get("result") or {}
        if policy.get("searches") and (policy.get("degraded") or policy.get("mode") != mode):
            trajectory.append("retrieval_mode")
        fields = {**data, **by_name}
        for path, expected in turn.expected.items():
            if not matches(fields, path, expected):
                errors = trajectory if path.endswith((".depends_on", ".reused")) else outcome
                errors.append(path)
        if turn.action == "replay":
            if data != previous:
                outcome.append("replay_changed")
        else:
            if sorted(data["intents"]) != sorted(turn.calls):
                trajectory.append("routing")
            if (
                len(steps) != len(turn.calls)
                or {t["skill"]: t["attempts"] for t in steps} != turn.calls
            ):
                trajectory.append("attempts")
            # Only constrain dependency edges, not the order of parallel siblings.
            for step in steps:
                for parent in step["depends_on"]:
                    if any(
                        a.end_time > b.start_time
                        for a in tools
                        for b in tools
                        if a.name == "skill." + parent and b.name == "skill." + step["skill"]
                    ):
                        trajectory.append("dependency_order")
    return {
        "trace_id": trace_id,
        "calls": dict(actual),
        "outcome": outcome,
        "trajectory": trajectory,
    }


def check_state(db_path, client, history, preference):
    errors = []
    with closing(sqlite3.connect(db_path)) as db:
        rows = db.execute(
            "SELECT owner,request_key,version,run_id,receipt FROM plan_turns ORDER BY version"
        ).fetchall()
        profiles = db.execute("SELECT owner,version,hotel FROM travel_preferences").fetchall()
        if db.execute("SELECT count(*) FROM turns").fetchone()[0]:
            errors.append("legacy_write")
    if profiles != ([("alice", 1, preference)] if preference else []):
        errors.append("preference_write")
    if client.get(PROFILE).json() != {"version": int(bool(preference)), "hotel": preference}:
        errors.append("preference_read")
    run_id = history[0][1]["run_id"] if history else None
    stored = [(owner, key, v, rid, json.loads(raw)) for owner, key, v, rid, raw in rows]
    expected = [("alice", key, v, run_id, data) for v, (key, data) in enumerate(history, 1)]
    if stored != expected or any(
        data["version"] != v or data["run_id"] != run_id or data["session_id"] != "fixture"
        for v, (_, data) in enumerate(history, 1)
    ):
        errors.append("journal")
    if history:
        path = f"{URL}/{run_id}"
        if client.get(path).json() != history[-1][1]:
            errors.append("readback")
        if client.get(path, headers={"Authorization": "Bearer second"}).status_code != 404:
            errors.append("cross_owner_read")
    return errors


def execute(case: Scenario, client, path, sink, mode):
    history, rows = [], []
    if case.preference:
        client.put(
            PROFILE,
            headers={"Idempotency-Key": "seed"},
            json={"hotel": case.preference, "expected_version": 0},
        ).raise_for_status()
    for number, turn in enumerate(case.turns, 1):
        key = f"turn-{number}"
        payload = {
            "session_id": "fixture",
            "message" if isinstance(turn.request, str) else "updates": turn.request,
        }
        headers = {}
        if turn.action in ("replay", "key_conflict"):
            key = history[0][0]
        elif history:
            payload.update(
                run_id=history[0][1]["run_id"],
                expected_version=1 if turn.action == "stale" else len(history),
            )
        if turn.action == "foreign":
            headers["Authorization"] = "Bearer second"
        headers["Idempotency-Key"] = key
        start = len(sink.get_finished_spans())
        before = perf_counter()
        response = client.post(URL, headers=headers, json=payload)
        elapsed = round(1000 * (perf_counter() - before), 3)
        spans = sink.get_finished_spans()[start:]
        result = grade(turn, response, spans, history[-1][1] if history else None, mode)
        if turn.action == "new" and turn.http == response.status_code == 200:
            history.append((key, response.json()))
        result["state"] = check_state(path, client, history, case.preference)
        result.update(turn=number, latency_ms=elapsed, http=response.status_code)
        rows.append(result)
        if response.status_code != turn.http:
            break
    return rows


def run_case(case, traces, models, mode):
    sink = InMemorySpanExporter()
    provider = TracerProvider(
        resource=Resource({"service.name": "travel-eval", "service.version": VERSION}),
        sampler=ALWAYS_ON,
        shutdown_on_exit=False,
    )
    provider.add_span_processor(SimpleSpanProcessor(sink))
    with TemporaryDirectory() as folder:
        path = Path(folder) / "test.db"
        app = create_app(
            path,
            {"first": "alice", "second": "bob"},
            telemetry=Telemetry(provider),
            policies=PolicyService(models=models),
            grants={"alice": frozenset({"budget_estimate"})} if case.denied else None,
            weather_transport=weather_transport(case.weather),
        )
        with TestClient(app, headers={"Authorization": "Bearer first"}) as client:
            rows = execute(case, client, path, sink, mode)
    traces.extend(sink.get_finished_spans())
    passed = len(rows) == len(case.turns) and all(
        not (r["outcome"] or r["trajectory"] or r["state"]) for r in rows
    )
    return {"name": case.name, "passed": passed, "turns": rows}


def evaluate(cases=CASES, models=None):
    mode = "bge_m3+bm25+rrf+reranker" if models is not None else "bm25"
    results, traces = [], []
    for case in cases:
        try:
            results.append(run_case(case, traces, models, mode))
        except Exception as exc:  # noqa: BLE001 - isolate each scenario
            # An unexpected crash counts as a failed task. Never export raw exception text.
            results.append(
                {"name": case.name, "passed": False, "turns": [], "error": type(exc).__name__}
            )
    rows = [row for case in results for row in case["turns"]]
    times = sorted(row["latency_ms"] for row in rows)
    passed = sum(c["passed"] for c in results)
    summary = {
        "scenarios": len(results),
        "passed": passed,
        "task_pass_at_1": passed / len(results),
        "turns": len(rows),
        "expected_turns": sum(len(c.turns) for c in cases),
        "failed_cases": [c["name"] for c in results if not c["passed"]],
        "skill_calls": sum(sum(r["calls"].values()) for r in rows),
        "failed_turns": {
            k: sum(bool(r[k]) for r in rows) for k in ("outcome", "trajectory", "state")
        },
        "request_ms": {
            f"p{p}": times[math.ceil(len(times) * p / 100) - 1] if times else None
            for p in (50, 95)
        },
    }
    return {"suite": VERSION, "retrieval": mode, "summary": summary, "cases": results}, traces


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=[case.name for case in CASES])
    parser.add_argument("--models", type=Path, help="Load local BGE encoder and reranker once")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--langfuse", action="store_true")
    args = parser.parse_args()
    models = None
    if args.models:
        from travel.bge import BGE

        models = BGE(args.models)
    selected = [case for case in CASES if not args.case or case.name == args.case]
    report, traces = evaluate(selected, models)
    if args.langfuse:
        from .publish import publish

        report["langfuse"] = publish(report, traces)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.report:
        args.report.parent.mkdir(exist_ok=True, parents=True)
        args.report.write_text(text + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2))
    else:
        print(text)
    if args.langfuse and not report["langfuse"]["ok"]:
        return 2
    return int(bool(report["summary"]["failed_cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
