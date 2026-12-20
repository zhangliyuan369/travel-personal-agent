"""Private tracer provider with an explicit Langfuse OTLP destination."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.context import Context

LOG = logging.getLogger(__name__)


class Telemetry:
    def __init__(
        self, provider: trace.TracerProvider | None = None, *, evaluation_id: str | None = None
    ):
        self.evaluation_id = evaluation_id
        self.provider = provider
        self.tracer = (provider or trace.NoOpTracerProvider()).get_tracer("travel")

    @contextmanager
    def span(
        self, name: str, kind: str = "span", *, root: bool = False
    ) -> Iterator[trace.Span]:
        # Don't inherit incoming baggage or attach exception messages/stack traces.
        with self.tracer.start_as_current_span(
            name,
            context=Context() if root else None,
            attributes={"langfuse.observation.type": kind},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            if root and self.evaluation_id:
                metadata(span, evaluation_id=self.evaluation_id)
            try:
                yield span
            except BaseException:
                span.set_status(trace.StatusCode.ERROR)
                raise

    def shutdown(self) -> None:
        if self.provider is not None:
            self.provider.shutdown()


def metadata(span: trace.Span, **fields: str | int) -> None:
    for key, value in fields.items():
        span.set_attribute(f"langfuse.observation.metadata.{key}", str(value))


def langfuse_target() -> tuple[str, dict[str, str]]:
    base = os.environ["LANGFUSE_BASE_URL"].strip().rstrip("/")
    project = os.environ["LANGFUSE_PROJECT_ID"].strip()
    secret = os.environ["LANGFUSE_SECRET_KEY"].strip()
    url = urlsplit(base)
    local = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not project
        or not secret
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not (url.scheme == "https" or (url.scheme == "http" and local))
    ):
        raise ValueError("Invalid Langfuse configuration")
    return base, {"Authorization": f"Bearer {secret}", "langfuse-project-id": project}


def from_env() -> Telemetry:
    """Explicit opt-in. No global OTel instrumentation or automatic payload capture."""
    if os.getenv("TRAVEL_TRACING") != "1":
        return Telemetry()
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        base, headers = langfuse_target()
        exporter = OTLPSpanExporter(
            endpoint=base + "/api/public/otel/v1/traces",
            headers={
                **headers,
                "x-langfuse-ingestion-version": "4",
            },
            timeout=3,
        )
        provider = TracerProvider(
            resource=Resource({"service.name": "travel-personal-agent"}),
            shutdown_on_exit=False,
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                max_queue_size=1024,
                max_export_batch_size=64,
                schedule_delay_millis=1000,
            )
        )
        return Telemetry(provider)
    except (ImportError, KeyError, ValueError, TypeError):
        LOG.warning("Tracing disabled. Check trace dependencies and Langfuse settings.")
        return Telemetry()
