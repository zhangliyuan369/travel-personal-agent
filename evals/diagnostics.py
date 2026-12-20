"""Turn-level model accounting and deterministic failure labels without raw payloads."""

import os
from dataclasses import dataclass, field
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
    usage = [
        (
            s.attributes.get("gen_ai.usage.input_tokens"),
            s.attributes.get("gen_ai.usage.output_tokens"),
        )
        for s in calls
    ]
    known = [(i, o) for i, o in usage if i is not None and o is not None]
    return {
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
