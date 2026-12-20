"""Estimate online text calls in CNY. Never infer prices from a model name alone."""

from decimal import Decimal

from .telemetry import metadata

# https://help.aliyun.com/zh/model-studio/qwen3-7-flash
# Standard Beijing text rates per million tokens, conservative short-context bound.
PRICE_VERSION = "bailian-beijing-flash-text-20261220"
ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def estimate_cny(model, endpoint, inputs, outputs, cached, created=0):
    if (
        model != "qwen3.7-flash"
        or endpoint.rstrip("/") != ENDPOINT
        or any(type(n) is not int or n < 0 for n in (inputs, outputs, cached, created))
        or cached > inputs
        or inputs > 32000
        or created
    ):
        return None
    return (
        (inputs - cached) * Decimal("0.2") + cached * Decimal("0.04") + outputs * Decimal("0.8")
    ) / 1_000_000


def record_usage(span, model, usage):
    if usage is None:
        return
    inputs = usage.input_tokens
    outputs = usage.output_tokens
    cached = getattr(usage, "cache_input_tokens", 0)
    for name, value in (("input_tokens", inputs), ("output_tokens", outputs)):
        if type(value) is int and value >= 0:
            span.set_attribute("gen_ai.usage." + name, value)
    if type(cached) is int and cached >= 0:
        metadata(span, cached_input_tokens=cached)
    # Check the resolved endpoint locally. It must never appear in the trace.
    endpoint = str(getattr(getattr(model, "client", None), "base_url", ""))
    amount = estimate_cny(
        model.model,
        endpoint,
        inputs,
        outputs,
        cached,
        getattr(usage, "cache_creation_input_tokens", 0),
    )
    if amount is not None:
        metadata(span, estimated_cost_cny=format(amount, "f"), price_version=PRICE_VERSION)
