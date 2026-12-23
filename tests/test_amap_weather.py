"""Amap weather contracts. All requests are intercepted locally."""

import asyncio
import logging
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from travel import probe
from travel.amap_weather import ZONE
from travel.external import External
from travel.intents import Trip
from travel.main import create_app
from travel.maps import MapTransport
from travel.planning import _weather
from travel.weather import Forecast

from scripts import configure_external as config

KEY = "AmapWeatherFixture"
SETTINGS = External(amap=KEY, weather_provider="amap")


def responses(count=4):
    now = datetime.now(ZONE)
    geo = {"adcode": "330100", "name": "杭州市", "level": "city"}
    live = {
        "adcode": "330100",
        "province": "浙江",
        "weather": "晴",
        "temperature": "12",
        "humidity": "67",
        "reporttime": now.strftime("%Y-%m-%d %H:%M:%S"),
    }
    casts = [
        {
            "date": str(now.date() + timedelta(days=i)),
            "dayweather": "晴",
            "nightweather": "阴",
            "daytemp": "12",
            "nighttemp": "6",
        }
        for i in range(count)
    ]
    return [
        {"status": "1", "districts": [geo]},
        {"status": "1", "lives": [live]},
        {"status": "1", "forecasts": [{"adcode": "330100", "casts": casts}]},
    ]


def transport(data, seen):
    def respond(r):
        p = r.url.params
        assert r.url.host == "restapi.amap.com" and p["key"] == KEY
        if r.url.path == "/v3/config/district":
            assert p["keywords"] == "杭州" and p["subdistrict"] == "0"
            index = 0
        else:
            assert r.url.path == "/v3/weather/weatherInfo" and p["city"] == "330100"
            index = {"base": 1, "all": 2}[p["extensions"]]
        seen.append(index)
        return httpx.Response(200, json=data[index])

    return httpx.MockTransport(respond)


def query(tmp_path, data, seen, region="浙江省"):
    app = create_app(
        tmp_path / "db",
        {"token": "u"},
        external=SETTINGS,
        weather_transport=transport(data, seen),
    )
    with TestClient(app) as c:
        return c.post(
            "/api/v1/skills/weather_query",
            headers={"Authorization": "Bearer token"},
            json={"city": "杭州", "region": region},
        )


@pytest.mark.parametrize("count", [3, 4])
def test_actual_dates_and_partial_coverage(tmp_path, caplog, count):
    caplog.set_level(logging.INFO, logger="httpx")
    seen = []
    result = query(tmp_path, responses(count), seen)
    assert result.status_code == 200 and sorted(seen) == [0, 1, 2]
    assert KEY not in result.text + caplog.text
    forecast = Forecast.model_validate(result.json()["result"])
    assert forecast.source.startswith("高德天气") and forecast.humidity_pct == 67
    assert forecast.days[0].low_c == 6 and len(forecast.days) == count
    step = _weather(forecast, Trip(start_date=forecast.days[0].date_local, days=5))
    assert step.status == "PARTIAL" and len(step.result["days"]) == count
    assert f"仅覆盖 {count} 天" in step.summary and "五日预报" not in step.summary


@pytest.mark.parametrize(
    "issue", ["wrong_region", "ambiguous", "invalid_day", "wrong_code", "stale"]
)
def test_reject_unsafe_weather(tmp_path, issue):
    data = responses()
    seen = []
    if issue == "wrong_region":
        data[1]["lives"][0]["province"] = "四川"
    if issue == "ambiguous":
        data[0]["districts"].append({"adcode": "990000", "name": "杭州", "level": "city"})
    if issue == "invalid_day":
        data[2]["forecasts"][0]["casts"][1]["date"] = "2000-01-02"
    if issue == "wrong_code":
        data[2]["forecasts"][0]["adcode"] = "110000"
    if issue == "stale":
        data[1]["lives"][0]["reporttime"] = "2000-01-01 00:00:00"
    r = query(tmp_path, data, seen)
    if issue in {"wrong_region", "ambiguous"}:
        assert r.json()["result"]["status"] == "WAITING_INPUT"
        if issue == "ambiguous":
            assert seen == [0]
    else:
        assert r.status_code == 502


@pytest.mark.parametrize(
    "index,stage", [(0, "城市定位"), (1, "实况"), (2, "逐日预报"), (None, "")]
)
def test_isolated_probe(monkeypatch, capsys, index, stage):
    data = responses()
    seen = []
    monkeypatch.setattr(
        probe, "MapTransport", lambda key: MapTransport(key, transport(data, seen))
    )
    if index is not None:
        data[index] = {"status": "0", "infocode": "10003", "info": KEY}
        with pytest.raises(SystemExit) as exc:
            asyncio.run(probe.verify(SETTINGS))
        assert str(exc.value) == f"Amap {stage} infocode 10003" and seen == list(
            range(index + 1)
        )
    else:
        asyncio.run(probe.verify(SETTINGS))
        assert seen == [0, 1, 2] and "Amap weather OK" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["fail", "save", "check"])
def test_stored_key_only(monkeypatch, tmp_path, mode, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "scripts" / "configure_external.py"))
    monkeypatch.setattr(config.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    args = ["probe", "--amap-weather"]
    if mode != "check":
        args.append("--save")
    monkeypatch.setattr(config.sys, "argv", args)
    monkeypatch.setattr(config, "deployed_image", lambda: "image")
    original = f"TRAVEL_TOKEN=old\nAMAP_WEB_KEY={KEY}\nQWEATHER_API_KEY=other\n"
    config.ENV.write_text(original)

    def verify(image, updates):
        assert updates == {"AMAP_WEB_KEY": KEY, "TRAVEL_WEATHER_PROVIDER": "amap"}
        if mode == "fail":
            raise subprocess.CalledProcessError(1, ["probe"])

    monkeypatch.setattr(config, "probe", verify)
    if mode == "fail":
        with pytest.raises(subprocess.CalledProcessError):
            config.main()
    else:
        config.main()
    assert KEY not in capsys.readouterr().out
    assert config.ENV.read_text() == original + (
        "TRAVEL_WEATHER_PROVIDER=amap\n" if mode == "save" else ""
    )


def test_requires_explicit_provider_and_valid_key(monkeypatch):
    monkeypatch.setenv("AMAP_WEB_KEY", KEY)
    monkeypatch.delenv("TRAVEL_WEATHER_PROVIDER", raising=False)
    assert External.from_env().weather_provider == "auto"
    monkeypatch.setenv("TRAVEL_WEATHER_PROVIDER", "amap")
    assert External.from_env().weather_provider == "amap"
    monkeypatch.delenv("AMAP_WEB_KEY")
    with pytest.raises(ValueError):
        External.from_env()
    for original in ("", f"AMAP_WEB_KEY={KEY}\n" * 2, "AMAP_WEB_KEY=$OTHER"):
        with pytest.raises(SystemExit):
            config.amap_weather("image", original, False)
