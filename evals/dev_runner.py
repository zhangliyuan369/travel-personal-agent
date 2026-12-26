"""Execute the stratified Dev set against a running Agent API.

The runner preserves the original expected record, appends an observed
``actual`` trace, and delegates scoring to :mod:`evals.quality`. It is
sequential by default so each two-turn session keeps its version semantics.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import defaultdict
from pathlib import Path
from secrets import token_hex
from typing import Any
from uuid import uuid4

import httpx

from .quality import check_gates, evaluate, load_jsonl, markdown_report


def load_dev_cases(path: Path) -> list[dict[str, Any]]:
    if path.is_dir():
        files = sorted(path.glob("dev*.jsonl"))
        cases: list[dict[str, Any]] = []
        for file in files:
            cases.extend(load_jsonl(file))
        return cases
    return load_jsonl(path)


def _citation_ids(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, str):
        if value and len(value) <= 32:
            found.add(value)
    elif isinstance(value, list):
        for item in value:
            found.update(_citation_ids(item))
    elif isinstance(value, dict):
        for key in ("clause", "clause_id", "section", "id", "policy_id"):
            item = value.get(key)
            if isinstance(item, str) and item:
                found.add(item)
        for key, item in value.items():
            if key in {"citations", "evidence", "result", "tasks"}:
                found.update(_citation_ids(item))
    return found


def _actual_from_response(response: httpx.Response, latency_ms: float) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    direct_skill = body.get("skill") if isinstance(body.get("skill"), str) else None
    if direct_skill and isinstance(body.get("result"), dict):
        result = body["result"]
        body = {**result, "intents": [direct_skill], "tool_calls": [direct_skill]}
    tasks = body.get("tasks") if isinstance(body.get("tasks"), list) else []
    tools = [
        str(task["skill"])
        for task in tasks
        if isinstance(task, dict) and task.get("skill") and task.get("attempts", 0)
    ]
    reused_tools = [
        str(task["skill"])
        for task in tasks
        if isinstance(task, dict) and task.get("skill") and task.get("reused")
    ]
    status = body.get("status")
    if not isinstance(status, str):
        status = "SUCCEEDED" if response.is_success else "FAILED"
    actual: dict[str, Any] = {
        "status": status,
        "intents": body.get("intents", []),
        "tool_calls": body.get("tool_calls", tools),
        "reused_tool_calls": reused_tools,
        "citations": sorted(_citation_ids(body)),
        "memory_keys": sorted((body.get("memory_context") or {}).keys()),
        "latency_ms": round(latency_ms, 3),
        "http_status": response.status_code,
    }
    itinerary_tasks = [
        task
        for task in tasks
        if isinstance(task, dict) and task.get("skill") == "itinerary_plan"
    ]
    if itinerary_tasks:
        actual["reliability"] = {
            "constraint_check": all(task.get("status") != "FAILED" for task in itinerary_tasks)
        }
    if isinstance(body.get("missing"), list):
        actual["missing"] = body["missing"]
    if not response.is_success:
        actual["error"] = body.get("detail", body)
    if response.status_code >= 400:
        actual["risk"] = {"should_refuse": True, "http_status": response.status_code}
    return actual


class DevRunner:
    def __init__(
        self,
        client: httpx.Client,
        token: str,
        *,
        durable: bool = False,
        run_namespace: str | None = None,
    ):
        self.client = client
        self.headers = {"Authorization": f"Bearer {token}"}
        self.durable = durable
        self.run_namespace = run_namespace or f"run-{token_hex(6)}"
        self.session_state: dict[str, dict[str, Any]] = defaultdict(dict)

    def _api_session_id(self, case: dict[str, Any]) -> str:
        return f"{case['session_id']}--{self.run_namespace}"[:128]

    def preflight(self) -> None:
        health = self.client.get("/healthz")
        if health.status_code != 200:
            raise RuntimeError(f"health check failed with HTTP {health.status_code}")
        auth = self.client.get("/api/v1/skills", headers=self.headers)
        if auth.status_code in {401, 403}:
            raise RuntimeError(f"evaluation token rejected with HTTP {auth.status_code}")
        if auth.status_code >= 500:
            raise RuntimeError(f"skills endpoint unavailable with HTTP {auth.status_code}")

    def _ensure_workspace(self, case: dict[str, Any]) -> None:
        workflow = case["input"].get("workflow")
        if workflow != "workspace_memory":
            return
        state = self.session_state[case["session_id"]]
        if state.get("trip_id"):
            return
        workspace = dict(case["input"]["workspace"])
        workspace["session_id"] = self._api_session_id(case)
        created = self.client.post("/api/v1/trips", json=workspace, headers=self.headers)
        if created.status_code != 201:
            raise RuntimeError(f"workspace setup failed with HTTP {created.status_code}")
        trip_id = created.json()["trip_id"]
        memory = dict(case["input"]["memory"])
        memory["trip_id"] = trip_id
        saved = self.client.post("/api/v1/memories", json=memory, headers=self.headers)
        if saved.status_code != 201:
            raise RuntimeError(f"memory setup failed with HTTP {saved.status_code}")
        state["trip_id"] = trip_id

    def _submit(
        self,
        case: dict[str, Any],
        key: str,
        *,
        override: dict[str, Any] | None = None,
        use_state: bool = True,
    ) -> tuple[dict[str, Any], httpx.Response]:
        session_id = case["session_id"]
        state = self.session_state[session_id]
        route = case["input"].get("route", "/api/v1/plans")
        payload: dict[str, Any]
        if route.startswith("/api/v1/skills/"):
            payload = dict(case["input"].get("arguments", {}))
        else:
            payload = {"session_id": self._api_session_id(case)}
            if case["input"].get("updates") is not None:
                payload["updates"] = case["input"]["updates"]
            else:
                payload["message"] = case["input"]["message"]
            if use_state and state.get("trip_id"):
                payload["trip_id"] = state["trip_id"]
            if use_state and state.get("run_id") and state.get("version"):
                payload.update(run_id=state["run_id"], expected_version=state["version"])
        if override:
            payload.update(override)
        started = time.perf_counter()
        response = self.client.post(route, json=payload, headers={**self.headers, "Idempotency-Key": key})
        actual = _actual_from_response(response, (time.perf_counter() - started) * 1000)
        if response.is_success:
            try:
                body = response.json()
            except ValueError:
                body = {}
            if isinstance(body, dict) and body.get("run_id"):
                state.update(run_id=body["run_id"], version=body.get("version"))
            if isinstance(body, dict) and body.get("durable_run_id"):
                state["durable_run_id"] = body["durable_run_id"]
        return actual, response

    def _durable_observation(self, case: dict[str, Any]) -> dict[str, bool]:
        state = self.session_state[case["session_id"]]
        durable_run_id = state.get("durable_run_id")
        if not durable_run_id:
            return {}
        status_response = self.client.get(
            f"/api/v1/executions/{durable_run_id}", headers=self.headers
        )
        if status_response.status_code != 200:
            return {
                "checkpoint_persisted": False,
                "fencing_token_advanced": False,
                "owner_isolation": False,
            }
        status = status_response.json()
        events_response = self.client.get(
            f"/api/v1/executions/{durable_run_id}/events", headers=self.headers
        )
        events = events_response.json().get("events", []) if events_response.status_code == 200 else []
        tokens = [event.get("fencing_token", 0) for event in events if isinstance(event, dict)]
        foreign = self.client.get(
            f"/api/v1/executions/{uuid4()}", headers=self.headers
        )
        return {
            "checkpoint_persisted": bool((status.get("checkpoints") or {}).get("plan")),
            "fencing_token_advanced": max(tokens or [status.get("fencing_token", 0)]) >= 1,
            "owner_isolation": foreign.status_code == 404,
        }

    def run_case(self, case: dict[str, Any]) -> dict[str, Any]:
        if case["category"] == "reliability" and not self.durable:
            record = dict(case)
            record["actual"] = {
                "status": "SKIPPED",
                "skipped": True,
                "skip_reason": "requires_durable_execution",
            }
            record["runner"] = {"http_status": None, "durable": False}
            return record
        self._ensure_workspace(case)
        actual, response = self._submit(case, f"{self.run_namespace}:dev-{case['case_id']}")
        if case["category"] == "reliability" and case["turn_index"] == 0 and self.durable:
            request_key = f"{self.run_namespace}:dev-{case['case_id']}"
            before_replay = dict(self.session_state[case["session_id"]])
            replay_actual, replay = self._submit(
                case, request_key, use_state=False
            )
            self.session_state[case["session_id"]].clear()
            self.session_state[case["session_id"]].update(before_replay)
            actual["reliability"] = self._durable_observation(case)
            actual["reliability"]["idempotent"] = (
                replay.is_success and replay_actual.get("http_status") == 200
            )
            self.session_state[case["session_id"]]["initial_case"] = case
        if case["category"] == "reliability" and case["turn_index"] == 1:
            state = self.session_state[case["session_id"]]
            initial = state.get("initial_case", case)
            prior_key = f"{self.run_namespace}:dev-{initial['case_id']}"
            current_state = dict(state)
            replay_actual, replay = self._submit(
                initial, prior_key, use_state=False
            )
            state.clear()
            state.update(current_state)
            stale = None
            if state.get("run_id") and isinstance(state.get("version"), int) and state["version"] > 1:
                stale, _ = self._submit(
                    case,
                    f"{self.run_namespace}:dev-stale-{case['case_id']}",
                    override={"expected_version": state["version"] - 1},
                )
            actual["reliability"] = {
                "idempotent": replay.is_success and replay_actual.get("http_status") == 200,
                "replay": replay.is_success,
                "stale_revision": bool(stale and stale.get("http_status") == 409),
                "terminal_done": actual.get("status") in {"SUCCEEDED", "PARTIAL", "FAILED"},
                **self._durable_observation(case),
            }
        record = dict(case)
        record["actual"] = actual
        record["runner"] = {"http_status": response.status_code, "durable": self.durable}
        return record


def run_cases(
    cases: list[dict[str, Any]],
    *,
    base_url: str,
    token: str,
    timeout: float = 60.0,
    durable: bool = False,
    run_namespace: str | None = None,
) -> list[dict[str, Any]]:
    with httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout) as client:
        runner = DevRunner(client, token, durable=durable, run_namespace=run_namespace)
        runner.preflight()
        return [runner.run_case(case) for case in cases]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default=os.getenv("TRAVEL_EVAL_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default=os.getenv("TRAVEL_TOKEN"))
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--max-cases", type=int)
    parser.add_argument("--durable", action="store_true")
    parser.add_argument("--run-id", help="unique namespace for a repeatable evaluation run")
    parser.add_argument("--enforce-gates", action="store_true")
    args = parser.parse_args()
    if not args.token:
        parser.error("--token or TRAVEL_TOKEN is required")
    cases = load_dev_cases(args.cases)
    if args.max_cases:
        cases = cases[: args.max_cases]
    records = run_cases(
        cases,
        base_url=args.base_url,
        token=args.token,
        timeout=args.timeout,
        durable=args.durable,
        run_namespace=args.run_id,
    )
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "cases.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False, sort_keys=True) for record in records) + "\n",
        encoding="utf-8",
    )
    result = evaluate(records)
    gates = check_gates(result)
    (args.output / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output / "gates.json").write_text(json.dumps(gates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output / "report.md").write_text(markdown_report(result), encoding="utf-8")
    print(json.dumps({"cases": len(records), "pass_rate": result["summary"]["pass_rate"], "gates_passed": gates["passed"]}, ensure_ascii=False))
    if args.enforce_gates and not gates["passed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
