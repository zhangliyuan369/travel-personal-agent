"""Local wire fixture. Decode the two POST payloads independently of the verifier."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


class Sink(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        srv = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        srv.posts.append(body)
        if self.path == "/api/public/otel/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        srv.observations.append(
                            {
                                "id": span.span_id.hex(),
                                "traceId": span.trace_id.hex(),
                                "parentObservationId": span.parent_span_id.hex() or None,
                                "name": span.name,
                            }
                        )
                        if span.name in {"plan.model", "budget.model"}:
                            attrs = {a.key: a.value for a in span.attributes}
                            srv.observations[-1].update(
                                type=attrs["langfuse.observation.type"].string_value.upper(),
                                model=attrs["gen_ai.request.model"].string_value,
                                latency=(
                                    span.end_time_unix_nano // 1_000_000
                                    - span.start_time_unix_nano // 1_000_000
                                )
                                / 1000,
                                usageDetails={
                                    kind: attrs[key].int_value
                                    for kind in ("input", "output")
                                    if (key := "gen_ai.usage." + kind + "_tokens") in attrs
                                },
                                metadata={
                                    k.removeprefix(
                                        "langfuse.observation.metadata."
                                    ): v.string_value
                                    for k, v in attrs.items()
                                    if k.startswith("langfuse.observation.metadata.")
                                },
                            )
            return self.send_json(200, {})
        if self.path == "/api/public/scores":
            scores = json.loads(body)
            for score in scores:
                score["subject"] = {"kind": "trace", "id": score.pop("traceId")}
                if score["dataType"] == "BOOLEAN":
                    score["value"] = bool(score["value"])
                srv.scores.append(score)
            return self.send_json(202, {"accepted": len(scores), "rejected": 0})
        return self.send_json(404, {})

    def do_GET(self):
        srv = self.server
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if srv.code != 200:
            return self.send_json(srv.code, {"message": "private-error"})
        if url.path == "/api/public/v2/observations" and query["fields"] in (
            ["core,basic"],
            ["core,basic,model,usage,metrics,metadata"],
        ):
            data = [s for s in srv.observations if s["traceId"] == query["traceId"][0]]
        elif url.path == "/api/public/v3/scores" and query["fields"] == ["subject"]:
            data = [s for s in srv.scores if s["id"] in query["id"][0].split(",")]
        else:
            return self.send_json(404, {})
        if srv.paginate and ("cursor" not in query or srv.repeat):
            return self.send_json(200, {"data": [], "meta": {"cursor": "next"}})
        return self.send_json(200, {"data": data, "meta": {}})


@contextmanager
def receiver():
    with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as srv:
        srv.observations, srv.scores, srv.posts = [], [], []
        srv.code, srv.paginate, srv.repeat = 200, False, False
        srv.url = f"http://127.0.0.1:{srv.server_port}"
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            thread.join()
