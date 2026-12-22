"""Run inside the API container. One synthetic turn, or read back an existing trace."""

import asyncio
import logging
import os
import re
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from uuid import uuid4

import httpx
from travel.extraction import AgentScopeExtractor, parse_explicit
from travel.runs import Receipt
from travel.telemetry import Telemetry, langfuse_target
from travel.usage import ENDPOINT

MESSAGE = (
    "帮我算算这趟还剩多少钱？总预算3000元，准备住2晚，亚朵每晚480元，非住宿费用合计1500元。"
)


async def diagnose(result):
    """Probe the same extraction path in this process, without storage or OTLP."""
    model = os.environ["TRAVEL_MODEL"]
    key = os.environ["TRAVEL_MODEL_KEY"].strip()
    url = os.environ["TRAVEL_MODEL_URL"].rstrip("/")
    if url != ENDPOINT or model != "qwen3.7-flash" or not key or key.startswith("sk-lf-"):
        raise SystemExit("当前配置不符合百炼北京 qwen3.7-flash 诊断条件，未发出请求。")

    async def guard(request):
        if result["attempted"] or str(request.url) != ENDPOINT + "/chat/completions":
            raise RuntimeError("Unexpected model request")
        result["attempted"] = True

    async def observe(response):
        result["http"] = response.status_code
        if response.is_error:
            await response.aread()
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                return
            # Do not echo arbitrary strings, provider messages or request IDs.
            if isinstance(code, str) and code.lower() in {
                "invalidapikey",
                "invalid_api_key",
                "accessdenied",
                "access_denied",
                "modelnotfound",
                "model_not_found",
                "invalidparameter",
                "invalid_parameter",
                "invalid_request_error",
                "insufficient_quota",
                "arrearage",
                "allocationquota.freetieronly",
                "throttling",
                "rate_limit_exceeded",
                "datainspectionfailed",
                "invalidinput",
            }:
                result["code"] = code

    extractor = AgentScopeExtractor(model, key, url)
    try:
        # Only the fresh diagnostic client's HTTP hooks are modified.
        transport = extractor.model.client._client
        transport.follow_redirects = False
        transport.event_hooks["request"].append(guard)
        transport.event_hooks["response"].append(observe)
        async with asyncio.timeout(25):
            change = await extractor.extract(MESSAGE, Telemetry())
        hotels = [(h.name, h.nightly) for h in change.hotels or []]
        result["match"] = (change.limit, change.nights, change.other_total, hotels) == (
            3000,
            2,
            1500,
            [("亚朵", 480)],
        )
    finally:
        await extractor.close()


def report_probe():
    result = {"attempted": False}
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            asyncio.run(diagnose(result))
    except Exception as exc:  # noqa: BLE001 - never expose SDK messages in this CLI
        chain = []
        while exc is not None and len(chain) < 5:
            chain.append(type(exc).__name__)
            exc = exc.__cause__ or exc.__context__
        result["errors"] = chain
    finally:
        logging.disable(previous)
    print("百炼 HTTP", result.get("http", "无响应" if result["attempted"] else "未发出"))
    if "code" in result:
        print("错误码", result["code"])
    if "errors" in result:
        print("异常类型", " / ".join(result["errors"]))
    if not result.get("match") or result.get("http") != 200 or "errors" in result:
        raise SystemExit("AgentScope 预算提取未通过。")
    print("AgentScope 预算提取通过。")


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
        trace = response.headers.get("X-Trace-Id", "")
        if re.fullmatch("[0-9a-f]{32}", trace):
            print("Trace ID", trace)
        if response.status_code == 502:
            raise SystemExit("预算提取失败，可用 --diagnose 单独检查千问。")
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
    if sys.argv[1:] == ["--diagnose"]:
        return report_probe()
    if len(sys.argv) == 2:
        trace = sys.argv[1]
    elif len(sys.argv) == 1:
        with httpx.Client(base_url="http://127.0.0.1:8000", timeout=35, trust_env=False) as api:
            trace = submit(api)
    else:
        raise SystemExit("可选参数为 Trace ID 或 --diagnose。")
    verify(trace)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise SystemExit(f"检查中止，错误类型 {type(exc).__name__}") from None
