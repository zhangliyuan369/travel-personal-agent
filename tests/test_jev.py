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
    monkeypatch.setenv("JEVMODEL_API_KEY", "unused")

    def offline(_):
        pytest.fail("unexpected network request")

    report = jev.compare(test[:4], transport=httpx.MockTransport(offline))
    assert report["summary"] == {"cases": 4, "rules_exact": 2, "rules_rejected": 2}
    assert all("jev" not in row for row in report["rows"])


def test_shadow_comparison_never_sends_gold():
    cases = jev.samples("test")[0][:4]
    outputs = iter([decision(B), decision(B), decision(B, C, W), decision(B, C)])

    def handle(request):
        assert str(request.url) == "https://jevmodel.org/v1/systemone"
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
    "reason",
    [
        "transport",
        "http_401",
        "http_402",
        "http_429",
        "invalid_response",
        "missing_or_unknown_question",
    ],
)
def test_failure_stops_spending_and_preserves_rules(reason):
    def handle(request):
        if reason == "transport":
            raise httpx.ReadTimeout("sensitive")
        if reason.startswith("http_"):
            return httpx.Response(int(reason.split("_")[1]), text="sensitive")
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
    monkeypatch.delenv("JEVMODEL_API_KEY", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "other-credential")
    monkeypatch.setenv("TRAVEL_MODEL_KEY", "unused")
    monkeypatch.setattr("sys.argv", ["jev", "--split", "dev", "--live"])
    with pytest.raises(SystemExit, match="2"):
        jev.main()


@pytest.mark.parametrize(
    "provider,host,key",
    [
        ([], "jevmodel.org", "fixture-jev-provider"),
        (["--provider", "typesafe"], "api.typesafe.ai", "fixture-ts-provider"),
    ],
)
def test_cli_provider_uses_only_its_own_credentials(monkeypatch, tmp_path, provider, host, key):
    path = tmp_path / "result.json"
    monkeypatch.setenv("TYPESAFE_API_KEY", "fixture-ts-provider")
    monkeypatch.setenv("JEVMODEL_API_KEY", "fixture-jev-provider")
    monkeypatch.setattr(
        "sys.argv",
        ["jev", "--split", "dev", "--live", "--limit", "1", "--report", str(path), *provider],
    )
    requests = []

    def mock_send(self, request, **kwargs):
        assert str(request.url) == f"https://{host}/v1/systemone"
        assert request.headers["authorization"] == "Bearer " + key
        assert not kwargs["follow_redirects"]
        requests.append(request)
        return httpx.Response(200, json={**decision(B), "model": "jev-1.14.0"})

    monkeypatch.setattr(httpx.Client, "send", mock_send)
    monkeypatch.setattr(jev, "rules", lambda _: [B])
    assert jev.main() == 0
    assert len(requests) == 1
    report = json.loads(path.read_text())
    assert report["provider"] == ("typesafe" if provider else "jevmodel")
    assert report["rows"][0]["jev"]["model"] == "jev-1.14.0"
    assert report["summary"]["jev"]["exact"] == 1
    assert "fixture-" not in path.read_text()


def test_redirect_does_not_forward_authorization():
    urls = []

    def handle(request):
        urls.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://example.invalid/redirect"})

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        assert jev.predict(client, "fixture", "查天气") == {"error": "http_307"}
    assert urls == ["https://jevmodel.org/v1/systemone"]


def test_html_403_stops_before_second_request_and_omits_page_content():
    def blocked(request):
        return httpx.Response(
            403,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<title>Site Unavailable</title>untrusted-content",
        )

    report = jev.compare(
        jev.samples("dev")[0][:2], key="fixture", transport=httpx.MockTransport(blocked)
    )
    summary = report["summary"]["jev"]
    assert summary["first_error"] == "http_403_html"
    assert (summary["calls"], summary["valid"], summary["not_run"]) == (1, 0, 1)
    assert "untrusted-content" not in json.dumps(report)


def test_progress_counts_pilot_once_and_reports_stop(monkeypatch, capsys):
    cases = jev.samples("dev")[0][:12]
    monkeypatch.setattr(jev, "rules", lambda _: [B])
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 11:
            return httpx.Response(401, text="untrusted-content")
        return httpx.Response(200, json=decision(B))

    report = jev.compare(
        cases, key="private-fixture", transport=httpx.MockTransport(handle), progress=True
    )
    assert len(calls) == report["summary"]["jev"]["calls"] == 11
    assert report["summary"]["jev"]["not_run"] == 1
    assert capsys.readouterr().err.splitlines() == [
        "JevModel 1/12 valid",
        "JevModel 10/12 valid",
        "JevModel 11/12 http_401",
    ]
