import json

import httpx
import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from evals import jev
from evals.scenarios import B, C, W


def decision(*present):
    return {
        "answers": {
            k: {
                "type": "choice",
                "choice": "present" if k in present else "absent",
                "confidence": 0.95,
                "probabilities": {},
            }
            for k in (B, C, W)
        },
        "usage": {"input_tokens": 45, "output_tokens": 9},
    }


def test_shadow_scope_and_no_network_by_default(monkeypatch):
    dev, _ = jev.samples("dev")
    test, _ = jev.samples("test")
    assert (len(dev), len(test)) == (70, 40)
    assert {c.name for c in dev}.isdisjoint(c.name for c in test)
    monkeypatch.setenv("TYPESAFE_API_KEY", "unused")

    def offline(_):
        pytest.fail("unexpected network request")

    report = jev.compare(test[:4], transport=httpx.MockTransport(offline))
    assert report["summary"] == {"cases": 4, "rules_exact": 2, "rules_rejected": 2}
    assert all("jev" not in row for row in report["rows"])


def test_shadow_comparison_never_sends_gold():
    cases = jev.samples("test")[0][:4]
    outputs = iter([decision(B), decision(B), decision(B, C, W), decision(B, C)])

    def handle(request):
        assert str(request.url) == jev.ENDPOINT
        assert request.headers["authorization"] == "Bearer private-fixture"
        body = json.loads(request.content)
        assert set(body) == {"model", "questions", "state"}
        assert body["state"] in [case.turns[0].request for case in cases]
        assert set(body["questions"]) == {B, C, W}
        for question in body["questions"].values():
            assert question["type"] == "choice"
            assert set(question["criteria"]) == {"present", "absent"}
        return httpx.Response(200, json=next(outputs))

    report = jev.compare(cases, key="private-fixture", transport=httpx.MockTransport(handle))
    assert "private-fixture" not in json.dumps(report)
    summary = report["summary"]["jev"]
    assert (summary["gained"], summary["lost"], summary["exact"]) == (2, 1, 3)
    assert summary["tokens"] == {"input_tokens": 180, "output_tokens": 36}
    assert report["rows"][0]["rules"] is None
    assert report["rows"][2]["jev"]["intents"] == sorted([B, C, W])


@pytest.mark.parametrize(
    "reason", ["transport", "http_401", "invalid_response", "missing_or_unknown_question"]
)
def test_failure_stops_spending_and_preserves_rules(reason):
    def handle(request):
        if reason == "transport":
            raise httpx.ReadTimeout("sensitive")
        if reason == "http_401":
            return httpx.Response(401, text="sensitive")
        data = decision(B)
        if reason == "invalid_response":
            data["answers"][B]["confidence"] = 1.1
        else:
            del data["answers"][C]
        return httpx.Response(200, json=data)

    report = jev.compare(
        jev.samples("test")[0][:2], key="sensitive", transport=httpx.MockTransport(handle)
    )
    assert "sensitive" not in json.dumps(report)
    assert report["rows"][0]["jev"]["error"] == reason
    assert report["rows"][1]["rules_exact"]
    summary = report["summary"]["jev"]
    assert (summary["calls"], summary["errors"], summary["not_run"], summary["valid"]) == (
        1,
        1,
        1,
        0,
    )
    assert summary["tokens"] is None


def test_live_requires_separate_key(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("TRAVEL_MODEL_KEY", "unused")
    monkeypatch.setattr("sys.argv", ["jev", "--split", "dev", "--live"])
    with pytest.raises(SystemExit, match="2"):
        jev.main()
