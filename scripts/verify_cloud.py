"""Run inside the API container. One synthetic turn, or read back an existing trace."""

import os
import re
import sys
import time
from uuid import uuid4

import httpx
from travel.extraction import parse_explicit
from travel.runs import Receipt
from travel.telemetry import langfuse_target

MESSAGE = (
    "帮我算算这趟还剩多少钱？总预算3000元，准备住2晚，亚朵每晚480元，非住宿费用合计1500元。"
)


def submit(client):
    if parse_explicit(MESSAGE) is not None:
        raise SystemExit("样例已被规则覆盖，请更换样例。")
    key = "cloud-check-" + uuid4().hex
    response = client.post(
        "/api/v1/chat",
        headers={
            "Authorization": "Bearer " + os.environ["TRAVEL_TOKEN"],
            "Idempotency-Key": key,
        },
        json={"session_id": key, "message": MESSAGE},
    )
    print("API HTTP", response.status_code)
    if response.status_code != 200:
        raise SystemExit("预算请求失败，请检查 API 与模型配置。")
    receipt = Receipt.model_validate_json(response.content)
    if receipt.status != "SUCCEEDED" or len(receipt.options) != 1:
        raise SystemExit("测试未完成预算核算。")
    option = receipt.options[0]
    if (option.name, option.lodging, option.total, option.balance) != ("亚朵", 960, 2460, 540):
        raise SystemExit("预算核算与预期不符。")
    print("预算核验通过，住宿 960 元，总计 2460 元，余额 540 元。")
    return response.headers.get("X-Trace-Id", "")


def verify(trace):
    if not re.fullmatch("[0-9a-f]{32}", trace):
        raise SystemExit("缺少有效的 Trace ID，请检查采样配置。")
    print("Trace ID", trace)
    base, headers = langfuse_target()
    params = {
        "traceId": trace,
        "fields": "core,basic,model,usage,metrics,metadata",
        "limit": 100,
    }
    with httpx.Client(headers=headers, timeout=10, follow_redirects=False) as client:
        for delay in (2, 3, 5, 10, 10):
            time.sleep(delay)
            response = client.get(base + "/api/public/v2/observations", params=params)
            if response.status_code != 200:
                raise SystemExit(f"Langfuse 查询失败 HTTP {response.status_code}")
            items = [i for i in response.json()["data"] if i["traceId"] == trace]
            nodes = {i["name"]: i for i in items}
            if (
                not {"travel.chat", "budget.extract", "budget.model", "budget.assess"}
                <= nodes.keys()
            ):
                continue
            model = nodes["budget.model"]
            if (
                model.get("type") != "GENERATION"
                or model.get("model") != os.environ["TRAVEL_MODEL"]
                or model.get("parentObservationId") != nodes["budget.extract"]["id"]
                or model.get("level") == "ERROR"
            ):
                raise SystemExit("Langfuse 已回读，模型节点与预期不符。")
            print("Langfuse 回读通过，模型", model["model"])
            return
    raise SystemExit("Langfuse 节点尚未齐全。稍后传入上述 Trace ID 仅重查追踪。")


def main():
    if len(sys.argv) == 2:
        trace = sys.argv[1]
    elif len(sys.argv) == 1:
        with httpx.Client(base_url="http://127.0.0.1:8000", timeout=35, trust_env=False) as api:
            trace = submit(api)
    else:
        raise SystemExit("只接受一个可选的 Trace ID。")
    verify(trace)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise SystemExit(f"检查中止，错误类型 {type(exc).__name__}") from None
