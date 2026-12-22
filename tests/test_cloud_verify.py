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


@pytest.mark.parametrize(
    "status, expected",
    [
        (200, "提取通过"),
        (401, "InvalidApiKey"),
        (403, "PermissionDeniedError"),
        (429, "RateLimitError"),
        (307, "HTTP 307"),
        (0, "ConnectError"),
        (201, "提取未通过"),
    ],
)
def test_probe(monkeypatch, capsys, status, expected):
    pytest.importorskip("agentscope")
    import httpx2 as httpx
    from openai import DefaultAsyncHttpxClient
    from test_model import completion

    calls = []
    monkeypatch.setattr(verify_cloud, "ENDPOINT", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("TRAVEL_MODEL", "qwen3.7-flash")
    monkeypatch.setenv("TRAVEL_MODEL_URL", verify_cloud.ENDPOINT)
    monkeypatch.setenv("TRAVEL_MODEL_KEY", "private-fixture-key")
    monkeypatch.setattr(verify_cloud.sys, "argv", ["verify_cloud.py", "--diagnose"])

    async def fake(self, request):
        calls.append(str(request.url))
        if status == 0:
            raise httpx.ConnectError("private-fixture-network", request=request)
        if status in (200, 201):
            data = completion(
                {
                    "limit": 3000,
                    "nights": 2,
                    "other_total": 1500,
                    "hotels": [{"name": "亚朵", "nightly": 480}],
                }
                if status == 200
                else {"limit": 999}
            ).model_dump()
            return httpx.Response(200, json=data, request=request)
        return httpx.Response(
            status,
            request=request,
            headers={"location": "https://example.invalid"},
            json={
                "error": {
                    "code": "InvalidApiKey" if status == 401 else "private-fixture-key",
                    "message": "private-fixture-detail",
                }
            },
        )

    monkeypatch.setattr(DefaultAsyncHttpxClient, "_send_single_request", fake)
    if status == 200:
        verify_cloud.main()
        reason = ""
    else:
        with pytest.raises(SystemExit) as stopped:
            verify_cloud.main()
        reason = str(stopped.value)
    output = capsys.readouterr()
    text = output.out + output.err + reason
    assert "private-fixture" not in text
    assert calls == [verify_cloud.ENDPOINT + "/chat/completions"]
    assert expected in text
