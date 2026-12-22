import pytest
from fastapi.testclient import TestClient
from travel.budget import Change
from travel.main import create_app
from travel.telemetry import from_env

pytest.importorskip("opentelemetry.exporter.otlp.proto.common.trace_encoder")
from langfuse_sink import receiver

from scripts import verify_cloud


class Extractor:
    async def extract(self, message, telemetry):
        assert message == verify_cloud.MESSAGE
        with telemetry.span("budget.model", "generation") as span:
            span.set_attribute("gen_ai.request.model", "test-model")
        return Change(
            limit=3000, nights=2, other_total=1500, hotels=[{"name": "亚朵", "nightly": 480}]
        )

    async def close(self):
        pass


def test_cloud_verify(monkeypatch, tmp_path):
    with receiver() as sink:
        for key, value in {
            "LANGFUSE_BASE_URL": sink.url,
            "LANGFUSE_PROJECT_ID": "fixture",
            "LANGFUSE_SECRET_KEY": "test-only",
            "TRAVEL_MODEL": "test-model",
            "TRAVEL_TOKEN": "test-token",
            "TRAVEL_TRACING": "1",
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
            "OTEL_TRACES_SAMPLER": "always_on",
        }.items():
            monkeypatch.setenv(key, value)
        app = create_app(tmp_path / "test.db", {"test-token": "user"}, Extractor(), from_env())
        with TestClient(app) as client:
            trace = verify_cloud.submit(client)
        monkeypatch.setattr(verify_cloud.time, "sleep", lambda _: None)
        monkeypatch.setattr(verify_cloud.sys, "argv", ["verify_cloud.py", trace])
        verify_cloud.main()
        monkeypatch.setenv("TRAVEL_MODEL", "wrong-model")
        with pytest.raises(SystemExit, match="不符"):
            verify_cloud.verify(trace)
        with pytest.raises(SystemExit, match="尚未齐全"):
            verify_cloud.verify("0" * 32)
        sink.code = 401
        with pytest.raises(SystemExit, match="HTTP 401"):
            verify_cloud.verify(trace)
