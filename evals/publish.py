"""Explicit synchronous export for completed local runs only."""

from collections import Counter
from uuid import NAMESPACE_URL, uuid5

import httpx
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from travel.telemetry import langfuse_target


def scores(report):
    for case in report["cases"]:
        for row in case["turns"]:
            metrics = {
                key: ("BOOLEAN", int(not row[key]))
                for key in ("outcome", "trajectory", "state")
            }
            metrics["latency_ms"] = ("NUMERIC", row["latency_ms"])
            metrics["skill_calls"] = ("NUMERIC", sum(row["calls"].values()))
            if report["suite"].startswith(("travel-language-", "travel-stratified-")):
                metrics["model_calls"] = ("NUMERIC", row["model_calls"])
                if row.get("model_ms") is not None:
                    metrics["model_ms"] = ("NUMERIC", row["model_ms"])
                if row["model_calls"] and row.get("estimated_cost_cny") is not None:
                    metrics["estimated_cost_cny"] = (
                        "NUMERIC",
                        float(row["estimated_cost_cny"]),
                    )
                for key in ("first_validation_pass", "repair_accepted"):
                    if row[key] is not None:
                        metrics[key] = ("BOOLEAN", int(row[key]))
                for key in ("input_tokens", "output_tokens"):
                    if row[key] is not None:
                        metrics[key] = ("NUMERIC", row[key])
            if row.get("judge", {}).get("state") == "rated":
                for key in ("relevant", "grounded", "complete"):
                    metrics["judge_" + key] = ("BOOLEAN", int(row["judge"][key]))
            if row is case["turns"][-1]:
                metrics["task_pass"] = ("BOOLEAN", int(case["passed"]))
            for metric, (kind, value) in metrics.items():
                trace = row["trace_id"]
                name = "travel." + metric
                yield {
                    "id": str(uuid5(NAMESPACE_URL, f"{report['suite']}/{trace}/{name}")),
                    "traceId": trace,
                    "name": name,
                    "dataType": kind,
                    "value": value,
                    "comment": (
                        f"{report['suite']}/{report['parser']}/{report['retrieval']}/"
                        f"{case['name']}/{row['turn']}/{row['failure'] or 'ok'}"
                    ),
                }


def publish(report, spans):
    stage = "configuration"
    sent = 0
    try:
        base, headers = langfuse_target()
        stage = "trace_alignment"
        ids = [row["trace_id"] for case in report["cases"] for row in case["turns"]]
        roots = [
            f"{s.context.trace_id:032x}"
            for s in spans
            if s.name == "travel.plan" and s.parent is None
        ]
        if (
            not ids
            or len(ids) != report["summary"]["turns"]
            or any(not case["turns"] for case in report["cases"])
            or len(set(ids)) != len(ids)
            or Counter(ids) != Counter(roots)
            or any(f"{s.context.trace_id:032x}" not in ids for s in spans)
        ):
            raise ValueError("Incomplete trace set")
        with httpx.Client(
            base_url=base + "/api/public/", headers=headers, timeout=10, follow_redirects=False
        ) as client:
            stage = "traces"
            response = client.post(
                "otel/v1/traces",
                content=encode_spans(spans).SerializeToString(),
                headers={
                    "Content-Type": "application/x-protobuf",
                    "x-langfuse-ingestion-version": "4",
                },
            )
            response.raise_for_status()
            if response.content:
                if "application/json" in response.headers.get("content-type", ""):
                    rejected = int(
                        response.json().get("partialSuccess", {}).get("rejectedSpans", 0)
                    )
                else:
                    ack = ExportTraceServiceResponse.FromString(response.content)
                    rejected = ack.partial_success.rejected_spans
                if rejected:
                    raise ValueError("Partial OTLP ingestion")
            stage = "scores"
            payload = list(scores(report))
            for i in range(0, len(payload), 32):
                batch = payload[i : i + 32]
                response = client.post("scores", json=batch)
                response.raise_for_status()
                if response.status_code == 207 or (
                    response.content
                    and isinstance(data := response.json(), dict)
                    and data.get("errors")
                ):
                    raise ValueError("Partial score ingestion")
                sent += len(batch)
        return {"ok": True, "traces": len(ids), "scores": sent}
    except Exception as exc:  # noqa: BLE001 - keep local scores on export failure
        # Never copy request headers or a remote error body into the report.
        return {"ok": False, "stage": stage, "scores": sent, "error": type(exc).__name__}
