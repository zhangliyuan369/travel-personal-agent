"""QWeather GeoAPI and local-time v1 forecasts."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .registry import SkillFailure
from .weather import Day, Forecast, Place, WeatherQuery

SOURCE = "和风天气 · https://developer.qweather.com/attribution.html"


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
    def __init__(self, client, host, key):
        if not re.fullmatch(r"(?:[a-z0-9-]+\.)+qweatherapi\.com", host) or not key:
            raise ValueError(
                "Set QWEATHER_HOST to the assigned *.qweatherapi.com and QWEATHER_API_KEY"
            )
        self.client = client
        self.base = "https://" + host
        self.key = key

    async def _get(self, path, **params):
        r = await self.client.get(
            self.base + path,
            params={"lang": "zh", **params},
            headers={"X-QW-Api-Key": self.key},
        )
        if not r.is_success:
            raise SkillFailure(
                502, "qweather_unavailable", "和风天气请求失败，请检查服务权限及配额"
            )
        return r.json()

    async def __call__(self, q: WeatherQuery):
        city = q.city.removesuffix("市")
        geo = await self._get("/geo/v2/city/lookup", location=city, number=10)
        if geo["code"] not in ("200", "204"):
            raise SkillFailure(502, "qweather_lookup", "和风城市查询失败")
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
        if len(places) != 1:
            return Forecast(
                status="WAITING_INPUT",
                candidates=[p.label for p, _ in places],
                source=SOURCE,
                retrieved_utc=datetime.now(UTC),
                answer="请核对城市和省州名称。",
            )
        place, tz = places[0]
        zone = ZoneInfo(tz)
        location = f"{place.latitude:.2f}/{place.longitude:.2f}"
        now, daily = await asyncio.gather(
            self._get("/weather/v1/current/" + location, localTime="true"),
            self._get("/weather/v1/daily/" + location, localTime="true", days=5),
        )
        observed = _local(now["validTime"], zone)
        days = []
        for i in range(5):
            d = daily["days"][i]
            day = Day(
                date_local=_local(d["forecastStartTime"], zone).date(),
                low_c=_celsius(d["temperatureMin"]),
                high_c=_celsius(d["temperatureMax"]),
                condition=d["daytime"]["condition"]["text"],
            )
            if day.low_c > day.high_c or day.date_local != observed.date() + timedelta(days=i):
                raise ValueError("Invalid daily range")
            days.append(day)
        temp = _celsius(now["temperature"])
        if not 0 <= now["humidity"] <= 1:
            raise ValueError("Invalid humidity")
        humidity = round(now["humidity"] * 100)
        condition = now["condition"]["text"]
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
