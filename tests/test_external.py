"""Provider contracts without billable traffic."""

import json
import logging
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from travel.external import External
from travel.main import create_app, from_env
from travel.policy import PolicyQuery, PolicyService
from travel.siliconflow import SiliconFlow
from travel.telemetry import Telemetry

from scripts import configure_external as config

AUTH = {"Authorization": "Bearer user"}
SKILLS = "/api/v1/skills/"
ROUTE = {"city": "杭州", "origin": "杭州东站", "destination": "西湖"}
KEYS = External(
    siliconflow="embedding-fixture",
    amap="amap-fixture",
    qweather="weather-fixture",
    host="test.xy.qweatherapi.com",
    tavily="web-fixture",
)


def test_cache_and_index_remapping():
    calls = []

    def respond(r):
        assert (
            r.url.host == "api.siliconflow.cn"
            and r.headers["Authorization"] == "Bearer embedding-fixture"
        )
        body = json.loads(r.content)
        if r.url.path == "/v1/rerank":
            assert body["documents"] == ["一", "二"]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 1, "relevance_score": 0.7},
                        {"index": 0, "relevance_score": 0.1},
                    ]
                },
            )
        calls.append(body["input"])
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [0, 2] if t == "一" else [3, 0]}
                    for i, t in reversed(list(enumerate(body["input"])))
                ]
            },
        )

    m = SiliconFlow(KEYS.siliconflow, Telemetry(), transport=httpx.MockTransport(respond))
    try:
        assert m.dense("问", ["一", "二", "一"]) == [0, 1, 0]
        assert m.dense("问", ["二", "一"]) == [1, 0]
        assert calls == [["问", "一", "二"], ["问"]]
        assert m.rerank("问", ["一", "二"]) == [0.1, 0.7]
    finally:
        m.close()


@pytest.mark.parametrize(
    "failure",
    ["unauthorized", "overload", "timeout", "duplicate", "zero", "nan", "dim", "redirect"],
)
def test_model_failure_uses_authorized_keywords_only(failure):
    seen = []

    def respond(r):
        seen.append(json.loads(r.content))
        if failure == "timeout":
            raise httpx.ReadTimeout("provider timeout")
        if failure in {"unauthorized", "overload", "redirect"}:
            return httpx.Response(
                {"unauthorized": 401, "overload": 429, "redirect": 302}[failure],
                headers={"Location": "https://example.invalid/"},
            )
        if "input" in seen[-1]:
            rows = [{"index": i, "embedding": [1, 2]} for i in range(len(seen[-1]["input"]))]
            if failure == "zero":
                rows[0]["embedding"] = [0, 0]
            if failure == "dim":
                rows[0]["embedding"] = [1]
            return httpx.Response(200, json={"data": rows})
        rows = [
            {
                "index": 0 if failure == "duplicate" else i,
                "relevance_score": float("nan") if failure == "nan" else 1,
            }
            for i in range(len(seen[-1]["documents"]))
        ]
        return httpx.Response(200, content=json.dumps({"results": rows}))

    m = SiliconFlow(KEYS.siliconflow, Telemetry(), transport=httpx.MockTransport(respond))
    try:
        result = PolicyService(models=m).answer(
            PolicyQuery(city="杭州", as_of="2026-12-21", question="住宿上限是多少"), "u"
        )
        assert result.degraded and result.mode == "bm25" and result.nightly_cap == 400
        assert "550 元" not in str(seen) and "上海" not in str(seen)
        assert len(seen) == (2 if failure in {"duplicate", "nan"} else 1)
    finally:
        m.close()


def providers(req):
    h = req.headers
    path = req.url.path
    p = req.url.params
    if req.url.host == "restapi.amap.com":
        assert p["key"] == KEYS.amap and "authorization" not in h and "X-QW-Api-Key" not in h
        if path.endswith("/text"):
            assert p["region"] == "杭州" and p["city_limit"] == "true"
            name = p["keywords"]
            if name == "错误":
                return httpx.Response(200, json={"status": "0", "info": KEYS.amap})
            pois = [{"id": name, "name": name, "location": "120.2,30.3"}]
            if name == "西湖":
                pois = [{"id": i, "name": "西湖", "location": "120.1,30.2"} for i in ["a", "b"]]
            return httpx.Response(200, json={"status": "1", "pois": pois})
        assert (
            p["show_fields"] == "cost"
            and p["origin"] == "120.2,30.3"
            and p["destination"] == "120.1,30.2"
        )
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {"paths": [{"distance": "1300", "cost": {"duration": "301"}}]},
            },
        )
    if req.url.host == KEYS.host:
        assert (
            h["X-QW-Api-Key"] == KEYS.qweather and "key" not in p and "authorization" not in h
        )
        if path == "/geo/v2/city/lookup":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "location": [
                        {
                            "name": "杭州",
                            "adm1": "浙江省",
                            "country": "中国",
                            "lat": "30.289",
                            "lon": "120.158",
                            "tz": "Asia/Shanghai",
                        }
                    ],
                },
            )
        assert p["localTime"] == "true" and path.endswith("/30.29/120.16")
        c = {"value": 12, "unit": "°C"}
        if "/current/" in path:
            return httpx.Response(
                200,
                json={
                    "validTime": "2026-12-19T17:00Z",
                    "condition": {"text": "阴"},
                    "temperature": c,
                    "humidity": 0.67,
                },
            )
        return httpx.Response(
            200,
            json={
                "days": [
                    {
                        "forecastStartTime": f"2026-12-{day}T16:00Z",
                        "temperatureMax": c,
                        "temperatureMin": c,
                        "daytime": {"condition": {"text": "晴"}},
                    }
                    for day in range(19, 24)
                ]
            },
        )
    assert req.url.host == "api.tavily.com" and h["Authorization"] == "Bearer " + KEYS.tavily
    assert "key" not in p and "X-QW-Api-Key" not in h
    assert json.loads(req.content)["query"] == "杭州景点"
    return httpx.Response(
        200,
        json={
            "results": [
                {"url": "javascript:alert(0)"},
                {"url": "https://example.org/", "title": "公开信息", "content": "外部内容"},
            ]
        },
    )


def client(tmp_path, **kwargs):
    return TestClient(
        create_app(
            tmp_path / "db",
            {"user": "local"},
            external=External(
                amap=KEYS.amap, qweather=KEYS.qweather, host=KEYS.host, tavily=KEYS.tavily
            ),
            weather_transport=httpx.MockTransport(providers),
            **kwargs,
        )
    )


def test_api_maps_weather_search_and_redaction(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    with client(tmp_path) as c:

        def post(name, body):
            res = c.post(SKILLS + name, json=body, headers=AUTH)
            assert res.status_code == 200, res.text
            return res.json()["result"]

        assert (
            post("place_search", {"city": "杭州", "keyword": "杭州东站"})["candidates"][0][
                "name"
            ]
            == "杭州东站"
        )
        assert post("driving_route", ROUTE)["status"] == "WAITING_INPUT"
        assert post("driving_route", {**ROUTE, "destination_id": "forged"})["transfer"] is None
        routed = post("driving_route", {**ROUTE, "destination_id": "b"})
        assert routed["transfer"] == {"origin": "杭州东站", "destination": "西湖", "minutes": 6}
        assert routed["distance_m"] == 1300
        r = c.post(
            SKILLS + "place_search", headers=AUTH, json={"city": "杭州", "keyword": "错误"}
        )
        assert r.status_code == 502 and KEYS.amap not in r.text
        forecast = post("weather_query", {"city": "杭州", "region": "浙江"})
        assert (
            forecast["days"][0]["date_local"] == "2026-12-20" and forecast["humidity_pct"] == 67
        )
        assert (
            post("weather_query", {"city": "杭州", "region": "四川"})["status"]
            == "WAITING_INPUT"
        )
        results = post("web_search", {"query": "杭州景点"})["results"]
        assert len(results) == 1 and results[0]["url"] == "https://example.org/"
    assert KEYS.amap not in caplog.text and KEYS.tavily not in caplog.text


def test_configured_and_granted_only(tmp_path, monkeypatch):
    with client(tmp_path, grants={"local": frozenset({"weather_query"})}) as c:
        assert c.post(SKILLS + "driving_route", headers=AUTH, json=ROUTE).status_code == 404
    monkeypatch.setenv("TRAVEL_DB", str(tmp_path / "next"))
    monkeypatch.setenv("TRAVEL_BGE_DIR", "missing")
    monkeypatch.setenv("SILICONFLOW_API_KEY", KEYS.siliconflow)
    monkeypatch.setenv("TRAVEL_TOKEN", "user")
    for name in (
        "TRAVEL_MODEL",
        "TRAVEL_TRACING",
        "AMAP_WEB_KEY",
        "TAVILY_API_KEY",
        "TRAVEL_POSTGRES_DSN",
        "TRAVEL_REDIS_URL",
        "TRAVEL_AUTH_MODE",
        "TRAVEL_ACCOUNTS",
        "TRAVEL_JOURNAL_BACKEND",
        "QWEATHER_HOST",
        "QWEATHER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    with TestClient(from_env()) as c:
        names = {s["name"] for s in c.get(SKILLS[:-1], headers=AUTH).json()}
        assert (
            "policy_query" in names
            and not {"web_search", "place_search", "driving_route"} & names
        )


def test_host_and_duplicate_guard(tmp_path):
    with pytest.raises(SystemExit):
        config.check_values("", {"AMAP_WEB_KEY": "tvly-wrong"})
    with pytest.raises(ValueError):
        External(amap="same", tavily="same")
    with pytest.raises(ValueError):
        create_app(
            tmp_path / "db",
            {"a": "x"},
            external=External(host="qweatherapi.com.invalid", qweather="abc"),
        )
    with pytest.raises(SystemExit):
        config.check_values("JEVMODEL_API_KEY=already", {"SILICONFLOW_API_KEY": "already"})


@pytest.mark.parametrize("success", [False, True])
def test_private_probe_before_save(monkeypatch, tmp_path, success, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "scripts" / "configure_external.py"))
    monkeypatch.setattr(config.sys, "argv", ["probe", "--save"])
    monkeypatch.setattr(config.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    config.ENV.write_text("TRAVEL_TOKEN=old\n")
    monkeypatch.setattr(config, "prompt", lambda label, _: label.split()[0] + "-fixture")

    def inspect_image(cmd, *, universal_newlines):
        assert universal_newlines is True and cmd[:3] == ["sudo", "docker", "inspect"]
        return "sha256:" + "0" * 64 + "\n"

    monkeypatch.setattr(config.subprocess, "check_output", inspect_image)

    def run(cmd, **kwargs):
        updates = json.loads(kwargs["input"])
        assert set(updates) == {"AMAP_WEB_KEY", "SILICONFLOW_API_KEY", "TRAVEL_RAG_PROFILE"}
        assert "fixture" not in str(cmd) and "--stdin" in cmd
        assert "fixture" not in config.ENV.read_text()
        if not success:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(config.subprocess, "run", run)
    if success:
        config.main()
        assert "AMAP_WEB_KEY=" in config.ENV.read_text()
        assert config.ENV.stat().st_mode & 0o777 == 0o600
    else:
        with pytest.raises(subprocess.CalledProcessError):
            config.main()
        assert config.ENV.read_text() == "TRAVEL_TOKEN=old\n"
    assert "fixture" not in capsys.readouterr().out


def test_qwen_profile_and_single_retrieval_per_search():
    from travel.retrieval import search

    from evals.policy_cases import evaluate

    def cloud(r):
        body = json.loads(r.content)
        if "input" in body:
            assert body["model"] == "Qwen/Qwen3-Embedding-8B"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [1, 2]} for i in range(len(body["input"]))
                    ]
                },
            )
        assert body["model"] == "Qwen/Qwen3-Reranker-8B"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 1} for i in range(len(body["documents"]))
                ]
            },
        )

    models = SiliconFlow(
        "fixture", Telemetry(), profile="qwen3", transport=httpx.MockTransport(cloud)
    )
    try:
        report = evaluate(models)
        assert 22 <= report["requests"]["embeddings"] == report["requests"]["rerank"] < 45
        assert report["degradations"] == 0
        assert report["policy_ms"]["p95"] >= report["policy_ms"]["p50"]
        assert search("住宿", PolicyService().clauses[:2], models).mode.startswith("qwen3+")
    finally:
        models.close()


def test_probe_uses_selected_services_only(monkeypatch, capsys):
    import asyncio

    from travel import probe

    seen = []

    def respond(r):
        seen.append(r.url.path)
        if r.url.host == "api.siliconflow.cn":
            if r.url.path.endswith("embeddings"):
                return httpx.Response(
                    200, json={"data": [{"index": i, "embedding": [1, 1]} for i in range(3)]}
                )
            return httpx.Response(
                200, json={"results": [{"index": i, "relevance_score": 1} for i in range(2)]}
            )
        if r.url.host == "restapi.amap.com":
            assert r.url.params["key"] == KEYS.amap
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [{"location": "116,40", "name": "北京大学", "id": "a"}],
                    "route": {"paths": [{"cost": {"duration": 90}, "distance": "500"}]},
                },
            )
        if r.url.host == "api.tavily.com":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"url": "https://example.org", "title": "abc", "content": "abc"}
                    ]
                },
            )
        return providers(r)

    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond)
    )
    real = httpx.Client

    def fake(**kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "Client", fake)
    asyncio.run(probe.verify(KEYS))
    assert len(seen) == 8 and capsys.readouterr().out.count("OK") == 6


def test_agent_can_select_only_grounded_map_queries(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    pytest.importorskip("agentscope")
    from openai.types.chat import ChatCompletion
    from travel.extraction import AgentScopeExtractor

    def completion(name, data):
        return ChatCompletion.model_validate(
            {
                "id": "r",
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
                                    "id": "x",
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(data)},
                                }
                            ],
                        },
                    }
                ],
            }
        )

    model = AgentScopeExtractor("test", "token", "http://127.0.0.1:1/v1")
    fake = AsyncMock(
        side_effect=[
            completion("driving_route", ROUTE),
            completion("driving_route", ROUTE),
            completion("place_search", {"city": "杭州", "keyword": "杭州东站"}),
        ]
    )
    monkeypatch.setattr(model.model.client.chat.completions, "create", fake)
    with client(tmp_path, extractor=model) as c:

        def ask(msg):
            return c.post("/api/v1/ask", headers=AUTH, json={"message": msg})

        assert ask("杭州从杭州东站到西湖驾车多久").json()["result"]["status"] == "WAITING_INPUT"
        assert ask("杭州从西湖到杭州东站驾车多久").status_code == 422
        assert ask("高德查询杭州东站").json()["result"]["source"] == "高德地图"
        assert "web_search" not in {
            tool["function"]["name"] for tool in fake.call_args.kwargs["tools"]
        }


@pytest.mark.parametrize("prefix", ["pk-", "sk-"])
def test_show_input_all_services(tmp_path, monkeypatch, prefix):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "scripts" / "configure_external.py"))
    args = ["probe", "--siliconflow", "--amap", "--qweather", "--tavily", "--show-input"]
    monkeypatch.setattr(config.sys, "argv", args)
    monkeypatch.setattr(config.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    config.ENV.write_text("TRAVEL_TOKEN=old\n")
    keys = [prefix + "a" * 24, "b" * 32, KEYS.host, "c" * 20, "tvly-" + "d" * 24]
    answers = iter([*keys[:2], "wrong-host", *keys[2:]])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(config.getpass, "getpass", lambda _: pytest.fail("hidden prompt"))
    checked = {}
    monkeypatch.setattr(config, "deployed_image", lambda: "image")
    monkeypatch.setattr(config, "probe", lambda image, values: checked.update(values))
    config.main()
    assert [v for k, v in checked.items() if k != "TRAVEL_RAG_PROFILE"] == keys
    assert config.ENV.read_text() == "TRAVEL_TOKEN=old\n"


def test_siliconflow_hidden_accepts_pk_without_rewriting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "scripts" / "configure_external.py"))
    monkeypatch.setattr(config.sys, "argv", ["probe", "--siliconflow", "--save"])
    monkeypatch.setattr(config.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    config.ENV.write_text("TRAVEL_TOKEN=old\n")
    key = "pk-" + "a" * 48
    answers = iter(["pk-lf-" + "b" * 24, key])
    monkeypatch.setattr(config.getpass, "getpass", lambda _: next(answers))
    checked = {}
    monkeypatch.setattr(config, "deployed_image", lambda: "image")
    monkeypatch.setattr(config, "probe", lambda image, values: checked.update(values))
    config.main()
    assert checked["SILICONFLOW_API_KEY"] == key
    assert "SILICONFLOW_API_KEY=" + key in config.ENV.read_text().splitlines()
    for field in ("AMAP_WEB_KEY", "QWEATHER_API_KEY"):
        with pytest.raises(SystemExit):
            config.check_values("", {field: key})


def test_image_check_precedes_all_secret_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "scripts" / "configure_external.py"))
    monkeypatch.setattr(config.sys, "argv", ["probe", "--save", "--show-input"])
    monkeypatch.setattr(config.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    config.ENV.write_text("TRAVEL_TOKEN=old\n")
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("prompt before Docker check"))

    def unavailable(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(config.subprocess, "check_output", unavailable)
    with pytest.raises(SystemExit, match="Docker"):
        config.main()
    assert config.ENV.read_text() == "TRAVEL_TOKEN=old\n"


@pytest.mark.parametrize(
    ("path", "error", "expected"),
    [
        ("/lookup", 401, "城市定位 HTTP 401"),
        ("/lookup", 403, "城市定位 HTTP 403 invalid-host"),
        ("/lookup", "business", "城市定位 HTTP 200 业务码 402"),
        ("/lookup", "timeout", "城市定位 请求超时"),
        ("/lookup", "zone", "城市定位 时区不可用"),
        ("/current/", 403, "实况 HTTP 403 invalid-host"),
        ("/current/", "invalid", "实况 HTTP 200 响应不是 JSON"),
        ("/daily/", 429, "五日预报 HTTP 429"),
        ("/daily/", 400, "五日预报 HTTP 400 invalid-parameters 参数 days"),
        ("/daily/", "short", "五日预报 不足五天"),
        ("/daily/", "date", "五日预报 日期不连续"),
    ],
)
def test_weather_diagnostics_are_safe(monkeypatch, capsys, path, error, expected):
    import asyncio

    from travel import probe

    def respond(r):
        if path not in r.url.path:
            return providers(r)
        if error == "timeout":
            raise httpx.ReadTimeout(KEYS.qweather)
        if error == "invalid":
            return httpx.Response(200, text=KEYS.qweather)
        if error == "business":
            return httpx.Response(200, json={"code": "402", "message": KEYS.qweather})
        if error in ("short", "date", "zone"):
            data = providers(r).json()
            if error == "short":
                data["days"].pop()
            elif error == "zone":
                data["location"][0]["tz"] = "Missing/City"
            else:
                data["days"][2] = data["days"][1]
            return httpx.Response(200, json=data)
        reason = {403: "invalid-host", 400: "invalid-parameters"}.get(error, KEYS.qweather)
        return httpx.Response(
            error,
            json={
                "error": {
                    "type": "https://example.org/#" + reason,
                    "invalidParams": ["days", KEYS.qweather],
                    "title": KEYS.host,
                    "detail": KEYS.qweather,
                }
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond)
    )
    with pytest.raises(SystemExit) as exc:
        asyncio.run(probe.verify(External(host=KEYS.host, qweather=KEYS.qweather)))
    log = capsys.readouterr().out + str(exc.value)
    assert expected in str(exc.value)
    assert KEYS.qweather not in log and KEYS.host not in log


def test_save_passed_continues_after_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    original = (
        "TRAVEL_TOKEN=kept\nQWEATHER_HOST=old.xy.qweatherapi.com\nQWEATHER_API_KEY=old-key\n"
    )
    config.ENV.write_text(original)
    calls = []

    def simulate(image, values):
        calls.append(set(values))
        if "QWEATHER_API_KEY" in values:
            raise subprocess.CalledProcessError(1, ["docker"])

    monkeypatch.setattr(config, "probe", simulate)
    with pytest.raises(SystemExit, match="--qweather --save-passed"):
        config.save_passed(
            "image",
            original,
            {
                "SILICONFLOW_API_KEY": "model",
                "TRAVEL_RAG_PROFILE": "bge",
                "AMAP_WEB_KEY": "maps",
                "QWEATHER_HOST": KEYS.host,
                "QWEATHER_API_KEY": "failed-key",
                "TAVILY_API_KEY": "web",
            },
        )
    assert calls == [
        {"SILICONFLOW_API_KEY", "TRAVEL_RAG_PROFILE"},
        {"AMAP_WEB_KEY"},
        {"QWEATHER_HOST", "QWEATHER_API_KEY"},
        {"TAVILY_API_KEY"},
    ]
    saved = config.ENV.read_text()
    assert original in saved and "failed-key" not in saved and KEYS.host not in saved
    assert "TAVILY_API_KEY=web" in saved and "AMAP_WEB_KEY=maps" in saved
    assert "SILICONFLOW_API_KEY=model" in saved and "TRAVEL_RAG_PROFILE=bge" in saved
    assert config.ENV.stat().st_mode & 0o777 == 0o600
