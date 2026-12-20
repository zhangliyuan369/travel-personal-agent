"""Read back one published evaluation. Never upload, rerun the agent or log remote bodies."""

import argparse
import json
import math
import re
import time
from pathlib import Path

import httpx
from travel.telemetry import langfuse_target

from .diagnostics import generation
from .publish import scores


def observations(spans):
    """Save enough of the OTLP hierarchy to compare future reads, without payloads."""
    result = {}
    for span in spans:
        trace = f"{span.context.trace_id:032x}"
        key = f"{span.context.span_id:016x}"
        parent = f"{span.parent.span_id:016x}" if span.parent else None
        result.setdefault(trace, {})[key] = {"name": span.name, "parent": parent}
        if span.name == "plan.model":
            result[trace][key]["generation"] = generation(span)
    return result


def generation_errors(expected, actual):
    """Compare only locally known measurements. Langfuse timestamps have ms precision."""
    errors = []
    if actual.get("type") != "GENERATION":
        errors.append("type")
    if expected["model"] != actual.get("model"):
        errors.append("model")
    seconds = actual.get("latency")
    if type(seconds) not in (float, int) or not math.isclose(
        seconds * 1000, expected["latency_ms"], abs_tol=1.001
    ):
        errors.append("latency_ms")
    usage = actual.get("usageDetails") or {}
    for field in ("input", "output"):
        if expected[field] is not None and (
            type(usage.get(field)) is not int or usage[field] != expected[field]
        ):
            errors.append(field)
    metadata = actual.get("metadata") or {}
    for field in ("cached_input_tokens", "estimated_cost_cny", "price_version"):
        if expected[field] is not None and str(metadata.get(field)) != str(expected[field]):
            errors.append(field)
    return errors


def retry_seconds(response):
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 8:
        return int(raw)
    return None


def read_page(client, path, params):
    """Retry only the interrupted read, never a POST or a full evaluation."""
    response = client.get(path, params=params)
    if response.status_code == 429:
        delay = retry_seconds(response)
        if delay is not None and delay <= 65:
            time.sleep(max(1, delay))
            response = client.get(path, params=params)
    response.raise_for_status()
    return response.json()


def pages(client, path, **params):
    seen = set()
    for _ in range(100):
        body = read_page(client, path, params)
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
        # V0.13 manifests only contained the hierarchy. New reports must account
        # for every model call, even those that ended without a token count.
        if "model_turns" in report["summary"]:
            for case in report["cases"]:
                for row in case["turns"]:
                    nodes = manifest[row["trace_id"]].values()
                    generations = [node for node in nodes if node["name"] == "plan.model"]
                    if len(generations) != row["model_calls"] or any(
                        "generation" not in node for node in generations
                    ):
                        raise ValueError("Incomplete generation manifest")
        stage = "configuration"
        base, headers = langfuse_target()
        missing = mismatched = checked = 0
        generations_checked = 0
        generation_mismatches = {}
        affected = set()
        with httpx.Client(
            base_url=base + "/api/public/", headers=headers, timeout=10, follow_redirects=False
        ) as client:
            stage = "observations"
            for trace, wanted in manifest.items():
                seen = set()
                fields = "core,basic"
                if any("generation" in spec for spec in wanted.values()):
                    fields += ",model,usage,metrics,metadata"
                for item in pages(
                    client, "v2/observations", traceId=trace, fields=fields, limit=100
                ):
                    key = item["id"]
                    if key not in wanted:
                        continue
                    errors = []
                    if "generation" in wanted[key]:
                        generations_checked += 1
                        errors = generation_errors(wanted[key]["generation"], item)
                        if errors:
                            generation_mismatches.setdefault(trace, {})[key] = errors
                    if (
                        errors
                        or key in seen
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
            "generations_checked": generations_checked,
            "generation_mismatches": generation_mismatches,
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
            if result["http"] == 429:
                result["retry_after_s"] = retry_seconds(exc.response)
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
