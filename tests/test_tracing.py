"""Exercise the wire format without a Langfuse account or external requests."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from travel.main import from_env


def configure(monkeypatch, tmp_path):
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.setenv("TRAVEL_TOKEN", "private-token")
    monkeypatch.setenv("TRAVEL_DB", str(tmp_path / "db"))
    monkeypatch.delenv("TRAVEL_MODEL", raising=False)
    monkeypatch.setenv("TRAVEL_TRACING", "1")
    monkeypatch.setenv("LANGFUSE_PROJECT_ID", "test-project")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")


def post(client, key="private-key", message="预算87654元"):
    return client.post(
        "/api/v1/chat",
        headers={"Authorization": "Bearer private-token", "Idempotency-Key": key},
        json={"session_id": "private-session", "message": message},
    )


@pytest.mark.parametrize("base", ["", "http://remote.example", "https://user@remote.example"])
def test_disabled_on_invalid_config(monkeypatch, tmp_path, base):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("LANGFUSE_BASE_URL", base)
    with TestClient(from_env()) as client:
        assert client.get("/healthz").json()["tracing"] is False
        response = post(client)
        assert response.status_code == 200
        assert "x-trace-id" not in response.headers


@pytest.fixture
def collector(monkeypatch, tmp_path):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    calls = []

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.path, self.headers, body))
            code = self.server.code
            if self.path == "/api/public/scores":
                code = getattr(self.server, "scores_code", code)
            self.send_response(code)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as server:
        server.code = 200
        monkeypatch.setenv("LANGFUSE_BASE_URL", f"http://127.0.0.1:{server.server_port}/")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server, calls
        finally:
            server.shutdown()
            thread.join()


def test_langfuse_otlp_wire_and_redaction(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        assert client.get("/healthz").json()["tracing"]
        first = post(client)
        replay = post(client)
        conflict = post(client, message="住3晚")
        assert first.json() == replay.json()
        assert conflict.status_code == 409

    # Provider shutdown drains the queue. Inspect every exported span.
    spans = []
    assert calls
    for path, headers, body in calls:
        assert path == "/api/public/otel/v1/traces"
        assert headers["Authorization"] == "Bearer test-secret"
        assert headers["langfuse-project-id"] == "test-project"
        assert headers["x-langfuse-ingestion-version"] == "4"
        assert headers["Content-Type"] == "application/x-protobuf"
        for private in [
            "private-token",
            "private-session",
            "87654",
            "private-key",
            "test-secret",
        ]:
            assert private.encode() not in body
        packet = ExportTraceServiceRequest.FromString(body)
        for resource in packet.resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)

    def by_trace(response):
        trace_id = response.headers["X-Trace-Id"]
        return {s.name: s for s in spans if s.trace_id.hex() == trace_id}

    main = by_trace(first)
    assert main["budget.assess"].parent_span_id == main["turn.commit"].span_id
    assert main["turn.commit"].parent_span_id == main["travel.chat"].span_id
    assert set(by_trace(replay)) == {"turn.preflight", "travel.chat"}
    assert by_trace(conflict)["travel.chat"].status.code == 2
    assert all(not s.events for s in spans)
    assert len({s.trace_id for s in spans}) == 3


def test_export_failure_does_not_change_receipts(collector):
    server, calls = collector
    server.code = 401
    with TestClient(from_env()) as client:
        first = post(client)
        assert first.status_code == 200
        assert post(client).json() == first.json()
    assert calls


def test_unsampled_turn_has_no_lookup_id(collector, monkeypatch):
    _, calls = collector
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_off")
    with TestClient(from_env()) as client:
        result = post(client)
        assert result.status_code == 200 and "x-trace-id" not in result.headers
    assert calls == []


def test_skill_trace_has_no_arguments_or_output(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        response = client.post(
            "/api/v1/skills/budget_estimate",
            headers={"Authorization": "Bearer private-token"},
            json={
                "nights": 2,
                "other_total": 5,
                "limit": 1200,
                "hotels": [{"name": "Private Lodge", "nightly": "234.56"}],
            },
        )
        assert response.json()["result"]["options"][0]["total"] == "474.12"
    spans = []
    for _, _, body in calls:
        packet = ExportTraceServiceRequest.FromString(body)
        for resource in packet.resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)
    assert {s.name for s in spans} == {"travel.skills", "skill.budget_estimate"}
    assert all(s.trace_id.hex() == response.headers["X-Trace-Id"] for s in spans)
    attrs = str([s.attributes for s in spans])
    assert "Private Lodge" not in attrs and "474.12" not in attrs and "234.56" not in attrs


def test_plan_spans_exclude_quote_names_and_user_message(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        result = client.post(
            "/api/v1/plans",
            headers={"Authorization": "Bearer private-token", "Idempotency-Key": "secret-plan"},
            json={
                "session_id": "hidden-session",
                "message": "预算3000元，比较甲方酒店和乙方酒店的住宿费用，再看看预算够不够",
            },
        )
        assert result.status_code == 200, result.text
    spans = []
    for _, _, body in calls:
        for value in ["secret-plan", "甲方酒店", "乙方酒店", "hidden-session"]:
            assert value.encode() not in body
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)
    assert len([s for s in spans if s.name == "plan.task"]) == 2
    assert all(s.trace_id.hex() == result.headers["X-Trace-Id"] for s in spans)


def test_plan_trace_contains_dependencies_and_attempts(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        response = client.post(
            "/api/v1/plans",
            headers={"Authorization": "Bearer private-token", "Idempotency-Key": "plan-key"},
            json={
                "session_id": "hidden-session",
                "message": "比较亚朵和全季的住宿费用，看看预算够不够，预算3000元，住两晚，其他费用合计1500元，亚朵每晚480元，全季每晚380元",
            },
        )
        assert response.json()["status"] == "SUCCEEDED"
    spans = []
    for _, _, body in calls:
        assert "全季".encode() not in body
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)
    root = next(s for s in spans if s.name == "travel.plan")
    nodes = [s for s in spans if s.name == "plan.task"]
    assert len(nodes) == 2
    for node in nodes:
        assert node.parent_span_id == root.span_id
        values = {a.key.rsplit(".", 1)[-1]: a.value.string_value for a in node.attributes}
        assert values["attempts"] == "1" and float(values["duration_ms"]) >= 0
        if values["skill"] == "trip_compare":
            assert values["depends_on"] == "budget_estimate"
        tool = next(s for s in spans if s.name == "skill." + values["skill"])
        assert tool.parent_span_id == node.span_id


def test_hotel_choice_trace_contains_source_only(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        headers = {"Authorization": "Bearer private-token", "Idempotency-Key": "private-key"}
        saved = client.put(
            "/api/v1/preferences",
            headers=headers,
            json={"hotel": "Private Lodge", "expected_version": 0},
        )
        assert saved.status_code == 200
        r = client.post(
            "/api/v1/plans",
            headers=headers,
            json={"session_id": "hidden-session", "message": "酒店按之前的偏好"},
        )
        assert r.json()["hotel_choice"]["preferred"] == "Private Lodge"
    spans = []
    for _, _, body in calls:
        for value in [b"Private Lodge", b"private-key", b"hidden-session"]:
            assert value not in body
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)
    memory = next(s for s in spans if s.name == "plan.memory")
    assert any(
        a.key.endswith(".source") and a.value.string_value == "saved" for a in memory.attributes
    )


def test_policy_metadata_omits_question_evidence_and_identity(collector):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    _, calls = collector
    with TestClient(from_env()) as client:
        r = client.post(
            "/api/v1/skills/policy_query",
            headers={"Authorization": "Bearer private-token"},
            json={
                "city": "杭州",
                "as_of": "2026-12-21",
                "question": "酒店住宿政策 confidential-question",
            },
        )
        assert r.json()["result"]["nightly_cap"] == "400"
    spans = []
    for _, _, body in calls:
        for secret in ["confidential-question", "杭州", "private-token", "住宿费上限", "hz.md"]:
            assert secret.encode() not in body
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                spans.extend(scope.spans)
    retrieval = next(s for s in spans if s.name == "policy.retrieve")
    assert (
        retrieval.parent_span_id
        == next(s for s in spans if s.name == "skill.policy_query").span_id
    )
    assert any(
        a.key.endswith(".citations") and a.value.string_value == "1"
        for a in retrieval.attributes
    )


def test_evaluation_scores_match_actual_otlp_traces(collector):
    import json

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    from evals.e2e import evaluate
    from evals.publish import publish, scores

    _, calls = collector
    report, spans = evaluate()
    assert not calls
    summary = report["summary"]
    assert summary["passed"] == summary["scenarios"] == 16, report
    assert summary["turns"] == 34 and summary["skill_calls"] == 41
    assert summary["request_ms"]["p95"] >= summary["request_ms"]["p50"] > 0
    assert publish(report, spans) == {"ok": True, "traces": 34, "scores": 186}
    path, _, body = calls[0]
    assert path == "/api/public/otel/v1/traces"
    traces = {
        span.trace_id.hex()
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
        if span.name == "travel.plan"
    }
    assert len(traces) == 34
    sent = []
    for path, headers, body in calls:
        assert headers["Authorization"] == "Bearer test-secret"
        assert headers["langfuse-project-id"] == "test-project"
        for text in ("亚朵", "杭州", "private-token", "test-secret", "预算3000元"):
            assert text.encode() not in body
        if path == "/api/public/scores":
            sent.extend(json.loads(body))
    assert sent == list(scores(report))
    assert len({s["id"] for s in sent}) == len(sent) == 186
    assert {s["traceId"] for s in sent} == traces
    assert sum(s["value"] for s in sent if s["name"] == "travel.task_pass") == 16


def test_evaluation_export_failure(collector):
    from evals.e2e import evaluate
    from evals.publish import publish
    from evals.scenarios import CASES

    server, calls = collector
    report, spans = evaluate(CASES[:1])
    assert publish(report, [])["stage"] == "trace_alignment"
    assert not calls
    server.code = 401
    assert publish(report, spans)["stage"] == "traces"
    assert len(calls) == 1
    assert report["summary"]["passed"] == 1

    server.code = 200
    server.scores_code = 207
    rejected = publish(report, spans)
    assert rejected["stage"] == "scores" and not rejected["ok"]
    assert rejected["scores"] == 0
    assert report["summary"]["passed"] == 1


def test_language_scores_on_early_failure(collector):
    import json

    from evals import language
    from evals.e2e import evaluate
    from evals.publish import publish
    from evals.scenarios import Scenario

    _, calls = collector
    unknown = next(c for c in language.CASES if c.name == "temperature").turns[0]
    report, spans = evaluate(
        [Scenario("early_stop", (unknown, unknown))], suite=language.VERSION
    )
    assert report["summary"]["turns"] == 1 and report["summary"]["expected_turns"] == 2
    assert report["summary"]["passed"] == 0
    assert publish(report, spans) == {"ok": True, "traces": 1, "scores": 7}
    scores = json.loads(calls[-1][2])
    assert any(s["name"] == "travel.task_pass" and s["value"] == 0 for s in scores)
    assert all(s["comment"].endswith("/unparsed") for s in scores)
