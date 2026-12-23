"""QWeather GeoAPI and local-time v1 forecasts."""

import asyncio
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .registry import SkillFailure
from .weather import Day, Forecast, Place, WeatherQuery

SOURCE = "和风天气 · https://developer.qweather.com/attribution.html"


# Only emit known reason codes and field names. Provider details may contain credentials.
REASONS = {
    "invalid-parameters",
    "invalid-parameter",
    "missing-parameter",
    "missing-parameters",
    "no-such-location",
    "data-not-available",
    "unauthorized",
    "no-credit",
    "overdue",
    "security-restriction",
    "invalid-host",
    "account-suspension",
    "deprecated",
    "forbidden",
    "not-found",
    "method-not-allowed",
    "too-many-requests",
    "over-monthly-limit",
    "unknown-error",
}
PARAMS = {"location", "lang", "number", "adm", "days", "localTime", "latitude", "longitude"}


class WeatherFailure(SkillFailure):
    def __init__(self, stage, reason):
        super().__init__(502, "qweather_unavailable", "和风天气服务暂不可用")
        self.diagnostic = f"QWeather {stage} {reason}"


def _reason(data):
    if not isinstance(data, dict) or not isinstance(data.get("error"), dict):
        return ""
    error = data["error"]
    kind = str(error.get("type", "")).rsplit("#", 1)[-1].lower()
    if kind not in REASONS:
        kind = str(error.get("title", "")).lower().replace(" ", "-")
    result = " " + kind if kind in REASONS else ""
    invalid = error.get("invalidParams")
    if isinstance(invalid, list):
        fields = sorted(PARAMS.intersection(p for p in invalid if isinstance(p, str)))
        if fields:
            result += " 参数 " + ",".join(fields)
    return result


@contextmanager
def _stage(name):
    try:
        yield
    except ZoneInfoNotFoundError:
        raise WeatherFailure(name, "时区不可用") from None
    except httpx.TimeoutException:
        raise WeatherFailure(name, "请求超时") from None
    except httpx.ConnectError:
        raise WeatherFailure(name, "连接失败，请检查域名、DNS 和 TLS") from None
    except httpx.HTTPError:
        raise WeatherFailure(name, "网络或响应解码失败") from None
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
        raise WeatherFailure(name, "响应字段缺失或格式异常") from None


def _celsius(temp):
    if temp["unit"] != "°C":
        raise ValueError("Unexpected temperature unit")
    return temp["value"]


def _local(text, zone):
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError("Missing time offset")
    return dt.astimezone(zone)


class QWeather:
    def __init__(self, client, host, key, *, report=None):
        if not re.fullmatch(r"(?:[a-z0-9-]+\.)+qweatherapi\.com", host) or not key:
            raise ValueError(
                "Set QWEATHER_HOST to the assigned *.qweatherapi.com and QWEATHER_API_KEY"
            )
        self.client = client
        self.base = "https://" + host
        self.key = key
        self.report = report

    async def _get(self, stage, path, **params):
        with _stage(stage):
            r = await self.client.get(
                self.base + path,
                params={"lang": "zh", **params},
                headers={"X-QW-Api-Key": self.key},
            )
            status = f"HTTP {r.status_code}"
            if stage == "城市定位" and r.status_code == 204:
                return {"code": "204", "location": []}
            try:
                data = r.json()
            except ValueError:
                raise WeatherFailure(stage, status + " 响应不是 JSON") from None
            if not r.is_success or not isinstance(data, dict) or data.get("error"):
                raise WeatherFailure(stage, status + _reason(data))
            code = str(data.get("code", ""))
            if code and code not in ("200", "204"):
                safe = code if re.fullmatch(r"[0-9]{3}", code) else "异常"
                raise WeatherFailure(stage, f"{status} 业务码 {safe}")
            if self.report:
                self.report(f"QWeather {stage} {status}")
            return data

    async def _lookup(self, q):
        city = q.city.removesuffix("市")
        geo = await self._get("城市定位", "/geo/v2/city/lookup", location=city, number=10)
        if "location" not in geo and str(geo.get("code")) != "204":
            raise WeatherFailure("城市定位", "缺少候选列表")
        places = []
        for row in geo.get("location", []):
            if row["name"].removesuffix("市").casefold() != city.casefold():
                continue
            if (
                q.region
                and row["adm1"].removesuffix("省").casefold()
                != q.region.removesuffix("省").casefold()
            ):
                continue
            place = Place(
                name=row["name"],
                admin1=row["adm1"],
                country=row["country"],
                latitude=row["lat"],
                longitude=row["lon"],
            )
            places.append((place, row["tz"]))
        return places

    async def __call__(self, q: WeatherQuery):
        with _stage("城市定位"):
            places = await self._lookup(q)
        if len(places) != 1:
            return Forecast(
                status="WAITING_INPUT",
                candidates=[p.label for p, _ in places],
                source=SOURCE,
                retrieved_utc=datetime.now(UTC),
                answer="请核对城市和省州名称。",
            )
        place, tz = places[0]
        with _stage("城市定位"):
            zone = ZoneInfo(tz)
        location = f"{place.latitude:.2f}/{place.longitude:.2f}"
        now, daily = await asyncio.gather(
            self._get("实况", "/weather/v1/current/" + location, localTime="true"),
            self._get("五日预报", "/weather/v1/daily/" + location, localTime="true", days=5),
        )
        with _stage("实况"):
            observed = _local(now["validTime"], zone)
            temp = _celsius(now["temperature"])
            if not 0 <= now["humidity"] <= 1:
                raise WeatherFailure("实况", "湿度超出 0 到 1 范围")
            humidity = round(now["humidity"] * 100)
            condition = now["condition"]["text"]
        with _stage("五日预报"):
            days = []
            if len(daily["days"]) < 5:
                raise WeatherFailure("五日预报", "不足五天")
            for i in range(5):
                d = daily["days"][i]
                day = Day(
                    date_local=_local(d["forecastStartTime"], zone).date(),
                    low_c=_celsius(d["temperatureMin"]),
                    high_c=_celsius(d["temperatureMax"]),
                    condition=d["daytime"]["condition"]["text"],
                )
                if day.low_c > day.high_c:
                    raise WeatherFailure("五日预报", "最低温高于最高温")
                if day.date_local != observed.date() + timedelta(days=i):
                    raise WeatherFailure("五日预报", "日期不连续或起始日与实况不符")
                days.append(day)
        with _stage("实况"):
            return Forecast(
                status="SUCCEEDED",
                location=place.label,
                timezone=tz,
                observed_local=observed,
                retrieved_utc=datetime.now(UTC),
                temperature_c=temp,
                humidity_pct=humidity,
                condition=condition,
                days=days,
                source=SOURCE,
                answer=f"{place.label} 当地时间 {observed:%Y-%m-%d %H:%M}，{condition}，气温 {temp}°C，相对湿度 {humidity}%。",
            )
