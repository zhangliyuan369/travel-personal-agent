"""Turn-level model accounting and deterministic failure labels without raw payloads."""

import os
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlsplit

from travel.extraction import AgentScopeExtractor


@dataclass(frozen=True)
class Provider:
    model: str
    key: str = field(repr=False)
    url: str = field(repr=False)

    @classmethod
    def from_env(cls):
        model, key, url = (
            os.getenv(k, "").strip()
            for k in ("TRAVEL_MODEL", "TRAVEL_MODEL_KEY", "TRAVEL_MODEL_URL")
        )
        endpoint = urlsplit(url)
        local = endpoint.hostname in ("127.0.0.1", "localhost", "::1")
        if (
            not model
            or not key
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
            or not (endpoint.scheme == "https" or (local and endpoint.scheme == "http"))
        ):
            raise ValueError(
                "Set TRAVEL_MODEL, TRAVEL_MODEL_KEY and TRAVEL_MODEL_URL (HTTPS or local HTTP)"
            )
        return cls(model, key, url)

    def extractor(self):
        return AgentScopeExtractor(self.model, self.key, self.url)


def generation(span):
    """Whitelist metering fields only, never provider payloads or arbitrary attributes."""
    attrs = span.attributes
    prefix = "langfuse.observation.metadata."
    return {
        "model": attrs.get("gen_ai.request.model"),
        "latency_ms": round((span.end_time - span.start_time) / 1_000_000, 3),
        "input": attrs.get("gen_ai.usage.input_tokens"),
        "output": attrs.get("gen_ai.usage.output_tokens"),
        "cached_input_tokens": attrs.get(prefix + "cached_input_tokens"),
        "estimated_cost_cny": attrs.get(prefix + "estimated_cost_cny"),
        "price_version": attrs.get(prefix + "price_version"),
    }


def observe(spans):
    calls = [s for s in spans if s.name == "plan.model"]
    route = next(
        (
            s.attributes.get("langfuse.observation.metadata.route")
            for s in spans
            if s.name == "travel.plan"
        ),
        None,
    )
    prefix = "langfuse.observation.metadata."
    validations = {
        s.attributes.get(prefix + "attempt"): s.attributes
        for s in spans
        if s.name == "plan.validation"
    }
    first = validations.get("1", {})
    second = validations.get("2", {})
    repair = first.get(prefix + "result") == "repair" and len(calls) >= 2
    final = second if repair else first
    generations = [generation(s) for s in calls]
    known = [
        (g["input"], g["output"])
        for g in generations
        if g["input"] is not None and g["output"] is not None
    ]
    prices = [
        Decimal(g["estimated_cost_cny"])
        for g in generations
        if g["estimated_cost_cny"] is not None
    ]
    cached = [
        int(g["cached_input_tokens"])
        for g in generations
        if g["cached_input_tokens"] is not None
    ]
    return {
        "model_ms": round(sum(g["latency_ms"] for g in generations), 3) if calls else None,
        "estimated_cost_cny": format(sum(prices, Decimal(0)), "f")
        if len(prices) == len(calls)
        else None,
        "priced_calls": len(prices),
        "cached_input_tokens": sum(cached) if len(cached) == len(calls) else None,
        "route": route or ("agentscope" if calls else "rejected"),
        "model_calls": len(calls),
        "first_validation_pass": first.get(prefix + "result") == "accepted" if first else None,
        "first_rejection": first.get(prefix + "reason"),
        "first_field": first.get(prefix + "field"),
        "repair": repair,
        "repair_accepted": second.get(prefix + "result") == "accepted" if repair else None,
        "final_rejection": final.get(prefix + "reason"),
        "final_field": final.get(prefix + "field"),
        "model_errors": sum(s.status.status_code.name == "ERROR" for s in calls),
        "usage_missing": len(calls) - len(known),
        "input_tokens": sum(i for i, _ in known) if known else None,
        "output_tokens": sum(o for _, o in known) if known else None,
    }


def failure(row):
    """Return one observed failure per turn. Keep every individual check in the report."""
    if row["state"]:
        return "state"
    trail = row["trajectory"]
    if "model_budget" in trail:
        return "model_budget"
    if "http" in row["outcome"]:
        if row["http"] == 504:
            return "timeout"
        if row["model_errors"]:
            return "model_error"
        if row["http"] == 502 and row["model_calls"]:
            return "model_output"
        if row["http"] == 422:
            return "extraction_rejected" if row["model_calls"] else "unparsed"
        return "unexpected_http"
    if "routing" in trail:
        return "routing"
    if "retrieval_mode" in trail:
        return "retrieval"
    if any(k.startswith("trip.") or k == "missing" for k in row["outcome"]):
        return "slots"
    if trail:
        return "trajectory"
    if row["outcome"]:
        return "outcome"
    return None


def cost_summary(rows, *, complete):
    from travel.usage import PRICE_VERSION

    priced = sum(row["priced_calls"] for row in rows)
    amounts = [row["estimated_cost_cny"] for row in rows]
    known = complete and None not in amounts
    return {
        "price_version": PRICE_VERSION if priced else None,
        "priced_calls": priced,
        "unpriced_calls": sum(row["model_calls"] for row in rows) - priced,
        "estimated_cost_cny": format(sum(map(Decimal, amounts), Decimal(0)), "f")
        if known
        else None,
    }


def failures(cases):
    """One minimal, reproducible record per failed scenario, including early exits."""
    for case in cases:
        if case["passed"]:
            continue
        row = next((r for r in case["turns"] if r["failure"]), {})
        yield {
            "case": case["name"],
            "group": case["group"],
            "turn": row.get("turn"),
            "failure": case["failure"],
            "trace_id": row.get("trace_id"),
            "http": row.get("http"),
            "first_rejection": row.get("first_rejection"),
            "final_rejection": row.get("final_rejection"),
            "field": row.get("final_field"),
            "checks": {
                key: row[key] for key in ("outcome", "trajectory", "state") if row.get(key)
            },
        }
