"""Real application, isolated HTTP services for post-deploy checks."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_amap_weather import KEY, responses, transport
from travel.external import External
from travel.main import create_app
from travel.policy import PolicyService

from scripts import verify_external as checks


@pytest.mark.parametrize("degraded", [False, True])
def test_post_deploy_client(tmp_path, degraded, capsys):
    seen = []
    weather = transport(responses(), seen)
    calls = []

    async def respond(req):
        path = req.url.path
        calls.append(path)
        if path.startswith("/v3/"):
            return await weather.handle_async_request(req)
        if path == "/search":
            assert req.url.host == "api.tavily.com"
            assert req.headers["Authorization"] == "Bearer private"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "杭州", "url": "https://example.org/", "content": "private"}
                    ]
                },
            )
        assert req.url.params["key"] == KEY
        if path.endswith("/text"):
            name = req.url.params["keywords"]
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "id": name,
                            "name": name + "站房",
                            "location": "120.1,30.1" if name == "杭州东站" else "120.3,30.1",
                        }
                    ],
                },
            )
        assert path.endswith("/driving")
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {"paths": [{"distance": "30000", "cost": {"duration": "2400"}}]},
            },
        )

    def score(q, docs):
        if degraded:
            raise RuntimeError("private")
        return [0.1] * len(docs)

    app = create_app(
        tmp_path / "db",
        {"private": "local"},
        external=External(amap=KEY, weather_provider="amap", tavily="private"),
        policies=PolicyService(models=SimpleNamespace(dense=score, rerank=score)),
        weather_transport=httpx.MockTransport(respond),
    )
    with TestClient(app, headers={"Authorization": "Bearer private"}) as api:
        if degraded:
            with pytest.raises(SystemExit, match="降级"):
                checks.verify(api)
        else:
            checks.verify(api)
            assert calls.count("/v5/direction/driving") == 1 and calls.count("/search") == 1
    assert sorted(seen) == [0, 1, 2]
    output = capsys.readouterr().out
    assert KEY not in output and "private" not in output


@pytest.mark.parametrize("failure", [403, 502, 307])
def test_no_exception_payloads(failure):
    def fail(req):
        return httpx.Response(
            failure, text="private", headers={"Location": "https://example.org"}
        )

    with (
        httpx.Client(
            base_url="http://localhost", transport=httpx.MockTransport(fail)
        ) as client,
        pytest.raises(SystemExit) as exc,
    ):
        checks.verify(client)
    assert str(exc.value) == f"天气与预算 HTTP {failure}"


def test_require_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(checks.sys, "argv", ["probe"])
    with pytest.raises(SystemExit, match="--live"):
        checks.main()
    monkeypatch.setattr(checks.sys, "argv", ["probe", "--live"])
    monkeypatch.setenv("TRAVEL_AUTH_MODE", "accounts")
    with pytest.raises(SystemExit, match="单用户"):
        checks.main()
