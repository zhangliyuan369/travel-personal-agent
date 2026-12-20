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
                                    "name": "generate_structured_output",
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
