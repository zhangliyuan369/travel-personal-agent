import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from travel.extraction import AgentScopeExtractor
from travel.main import create_app


def completion(arguments):
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_validate(
        {
            "id": "test",
            "created": 1,
            "model": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "t",
                                "type": "function",
                                "function": {
                                    "name": "GenerateStructuredOutput",
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                }
            ],
        }
    )


def test_real_sdk_with_stubbed_completion(tmp_path, monkeypatch):
    pytest.importorskip("agentscope")
    extractor = AgentScopeExtractor("test", "test-only", "http://127.0.0.1:1/v1")
    create = AsyncMock(
        side_effect=[
            completion({"limit": 2500, "nights": 2}),
            completion({"limit": 9999}),
            completion({"nights": 3}),
            completion({}),
            RuntimeError("private provider detail"),
        ]
    )
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", create)
    with TestClient(create_app(tmp_path / "db", {"key": "me"}, extractor)) as client:

        def send(key, text):
            return client.post(
                "/api/v1/chat",
                json={"session_id": "s", "message": text},
                headers={"Authorization": "Bearer key", "Idempotency-Key": key},
            )

        assert send("rule", "预算2000元").status_code == 200
        assert not create.called
        response = send("a", "这趟我住2晚，预算上限是2500元")
        assert response.status_code == 200, response.text
        assert response.json()["budget"]["limit"] == "2500"
        assert send("a", "这趟我住2晚，预算上限是2500元").json() == response.json()
        assert send("a", "改预算啦").status_code == 409
        assert create.await_count == 1
        assert send("b", "大概花2500元").status_code == 422
        assert send("c", "出差3天").status_code == 422
        assert send("d", "天气怎么样").status_code == 422
        error = send("e", "请看看这笔钱")
        assert error.status_code == 502 and "private" not in error.text
        assert send("e", "住2晚").status_code == 200


def test_model_usage_privacy_and_call_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    pytest.importorskip("agentscope")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from travel.telemetry import Telemetry

    sink = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(sink))
    extractor = AgentScopeExtractor("test-model", "private-api-key", "http://127.0.0.1:1/v1")
    good = completion({"limit": 87654})
    from openai.types.completion_usage import CompletionUsage

    good.usage = CompletionUsage(prompt_tokens=67, completion_tokens=15, total_tokens=82)
    bad = completion({"nights": -1})
    create = AsyncMock(side_effect=[good, bad, RuntimeError("private-error")])
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", create)
    with TestClient(
        create_app(tmp_path / "db", {"key": "private-owner"}, extractor, Telemetry(provider))
    ) as client:

        def submit(key, text):
            return client.post(
                "/api/v1/chat",
                headers={"Authorization": "Bearer key", "Idempotency-Key": key},
                json={"session_id": "private-session", "message": text},
            )

        ok = submit("a", "private-text 总预算为87654元")
        assert ok.status_code == 200
        assert submit("b", "这次住几晚").status_code == 502
        assert create.await_count == 2
        assert submit("c", "请分析住宿费").status_code == 502
        assert create.await_count == 3
        for call in create.await_args_list:
            assert [t["function"]["name"] for t in call.kwargs["tools"]] == [
                "GenerateStructuredOutput"
            ]
        assert "private-text" not in str(create.await_args_list[1].kwargs["messages"])
        spans = sink.get_finished_spans()
        wire = repr([(s.name, s.attributes, s.events, s.status.description) for s in spans])
        for secret in (
            "private-api-key",
            "private-owner",
            "private-error",
            "private-session",
            "private-text",
            "87654",
        ):
            assert secret not in wire
        trace = {
            s.name: s for s in spans if s.context.trace_id == int(ok.headers["X-Trace-Id"], 16)
        }
        generation = trace["budget.model"]
        assert generation.parent.span_id == trace["budget.extract"].context.span_id
        assert generation.attributes["gen_ai.usage.input_tokens"] == 67
        assert generation.attributes["gen_ai.usage.output_tokens"] == 15
        assert generation.attributes["gen_ai.request.model"] == "test-model"
        assert (
            trace["travel.chat"].attributes["langfuse.observation.metadata.route"]
            == "agentscope"
        )


@pytest.mark.parametrize(
    "model,endpoint,expected",
    [
        (
            "qwen3.7-flash",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            {"enable_thinking": False},
        ),
        (
            "qwen3.7-plus",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            {"enable_thinking": False},
        ),
        ("qwen3.7-flash", "http://127.0.0.1:1/v1", None),
        ("other-model", "https://dashscope.aliyuncs.com/compatible-mode/v1", None),
    ],
)
def test_bailian_named_tool_mode(tmp_path, monkeypatch, model, endpoint, expected):
    pytest.importorskip("agentscope")
    extractor = AgentScopeExtractor(model, "fixture", endpoint)
    create = AsyncMock(return_value=completion({"limit": 2500}))
    monkeypatch.setattr(extractor.model.client.chat.completions, "create", create)
    with TestClient(create_app(tmp_path / "db", {"token": "alice"}, extractor)) as client:
        response = client.post(
            "/api/v1/chat",
            headers={"Authorization": "Bearer token", "Idempotency-Key": "sample"},
            json={"session_id": "s", "message": "这趟开销最多2500元"},
        )
        assert response.status_code == 200
    kwargs = create.await_args.kwargs
    assert kwargs.get("extra_body") == expected
    assert kwargs["tool_choice"]["function"]["name"] == "GenerateStructuredOutput"
