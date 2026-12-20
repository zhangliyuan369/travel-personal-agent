"""Read back one published evaluation. Never upload, rerun the agent or log remote bodies."""

import argparse
import json
import math
import re
from pathlib import Path

import httpx
from travel.telemetry import langfuse_target

from .publish import scores


def observations(spans):
    """Save enough of the OTLP hierarchy to compare future reads, without payloads."""
    result = {}
    for span in spans:
        trace = f"{span.context.trace_id:032x}"
        key = f"{span.context.span_id:016x}"
        parent = f"{span.parent.span_id:016x}" if span.parent else None
        result.setdefault(trace, {})[key] = {"name": span.name, "parent": parent}
    return result


def pages(client, path, **params):
    seen = set()
    for _ in range(100):
        response = client.get(path, params=params)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body["data"], list):
            raise TypeError("Missing page")
        yield from body["data"]
        cursor = body.get("meta", {}).get("cursor")
        if not cursor:
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise ValueError("Invalid cursor")
        params["cursor"] = cursor
        seen.add(cursor)
    raise ValueError("Page limit reached")


def matches_score(expected, actual):
    subject = actual.get("subject") or {}
    value = actual.get("value")
    if (
        subject.get("kind") != "trace"
        or subject.get("id") != expected["traceId"]
        or actual.get("name") != expected["name"]
        or actual.get("dataType") != expected["dataType"]
    ):
        return False
    if expected["dataType"] == "BOOLEAN":
        return value is bool(expected["value"])
    return type(value) in (int, float) and math.isclose(
        value, expected["value"], rel_tol=1e-9, abs_tol=1e-12
    )


def verify(report):
    stage = "report"
    try:
        published = report["langfuse"]
        manifest = report["observations"]
        expected = {s["id"]: s for s in scores(report)}
        traces = {s["traceId"] for s in expected.values()}
        if (
            published["ok"] is not True
            or not traces
            or set(manifest) != traces
            or len(traces) != published["traces"]
            or len(expected) != published["scores"]
            or any(not re.fullmatch("[0-9a-f]{32}", key) or not manifest[key] for key in traces)
        ):
            raise ValueError("Incomplete report")
        stage = "configuration"
        base, headers = langfuse_target()
        missing = mismatched = checked = 0
        affected = set()
        with httpx.Client(
            base_url=base + "/api/public/", headers=headers, timeout=10, follow_redirects=False
        ) as client:
            stage = "observations"
            for trace, wanted in manifest.items():
                seen = set()
                for item in pages(
                    client, "v2/observations", traceId=trace, fields="core,basic", limit=100
                ):
                    key = item["id"]
                    if key not in wanted:
                        continue
                    if (
                        key in seen
                        or item["traceId"] != trace
                        or item.get("name") != wanted[key]["name"]
                        or item.get("parentObservationId") != wanted[key]["parent"]
                    ):
                        mismatched += 1
                        affected.add(trace)
                    seen.add(key)
                if unseen := wanted.keys() - seen:
                    affected.add(trace)
                    missing += len(unseen)
                checked += len(seen)
            stage = "scores"
            ids = list(expected)
            seen_scores = set()
            for i in range(0, len(ids), 32):
                batch = ids[i : i + 32]
                for item in pages(
                    client, "v3/scores", id=",".join(batch), fields="subject", limit=100
                ):
                    key = item["id"]
                    if key not in batch:
                        continue
                    if key in seen_scores or not matches_score(expected[key], item):
                        mismatched += 1
                        affected.add(expected[key]["traceId"])
                    seen_scores.add(key)
            absent = expected.keys() - seen_scores
            affected.update(expected[key]["traceId"] for key in absent)
        return {
            "status": "mismatch" if mismatched else "pending" if affected else "verified",
            "observations_found": checked,
            "observations_missing": missing,
            "scores_found": len(seen_scores),
            "scores_missing": len(absent),
            "mismatches": mismatched,
            "affected_traces": sorted(affected),
        }
    except (KeyError, ValueError, TypeError, AttributeError, httpx.HTTPError) as exc:
        result = {"status": "error", "stage": stage, "error": type(exc).__name__}
        if isinstance(exc, httpx.HTTPStatusError):
            result["http"] = exc.response.status_code
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parser.error("Cannot read evaluation report")
    result = verify(report)
    print(json.dumps(result, indent=2))
    return {"verified": 0, "pending": 1, "error": 2, "mismatch": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
