"""Domestic city forecasts using the same restricted transport as Amap routes."""

import asyncio
import re
from datetime import UTC, datetime, timedelta, timezone

from .maps import Amap
from .weather import Day, Forecast, WeatherQuery

SOURCE = "高德天气 · https://lbs.amap.com/api/webservice/guide/api/weatherinfo"
ZONE = timezone(timedelta(hours=8))
WEATHER = "/v3/weather/weatherInfo"


def _clarify():
    return Forecast(
        status="WAITING_INPUT",
        retrieved_utc=datetime.now(UTC),
        source=SOURCE,
        answer="请核对国内城市和省份，使用完整的中文城市名。",
    )


def _condition(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing weather description")
    return value.strip()


def _forecast(live, daily, name):
    observed = datetime.strptime(live["reporttime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZONE)
    now = datetime.now(UTC)
    today = now.astimezone(ZONE).date()
    if not -timedelta(minutes=10) <= now - observed <= timedelta(hours=6):
        raise ValueError("Stale observation")
    casts = daily["casts"]
    if not 3 <= len(casts) <= 5:
        raise ValueError("Invalid forecast length")
    days = []
    for i, row in enumerate(casts):
        a, b = _condition(row["dayweather"]), _condition(row["nightweather"])
        low, high = sorted((float(row["daytemp"]), float(row["nighttemp"])))
        day = Day(
            date_local=row["date"],
            low_c=low,
            high_c=high,
            condition=a if a == b else f"白天{a}，夜间{b}",
        )
        if day.date_local != today + timedelta(days=i):
            raise ValueError("Missing or stale forecast date")
        days.append(day)
    condition = _condition(live["weather"])
    temp, humidity = float(live["temperature"]), int(live["humidity"])
    return Forecast(
        status="SUCCEEDED",
        source=SOURCE,
        location=name,
        timezone="Asia/Shanghai",
        observed_local=observed,
        retrieved_utc=now,
        temperature_c=temp,
        humidity_pct=humidity,
        condition=condition,
        days=days,
        answer=f"{name} 当地时间 {observed:%Y-%m-%d %H:%M}，{condition}，气温 {temp:g}°C，相对湿度 {humidity}%。",
    )


class AmapWeather(Amap):
    async def __call__(self, query: WeatherQuery, *, report=None):
        city = query.city.removesuffix("市")
        if report:
            report("Amap 城市定位")
        geo = await self._get(
            "/v3/config/district", keywords=query.city, subdistrict=0, extensions="base"
        )
        matches = {
            (row["adcode"], row["name"])
            for row in geo["districts"]
            if row["name"].removesuffix("市") == city
            and (
                row["level"] == "city"
                or (row["level"] == "province" and city in {"北京", "天津", "上海", "重庆"})
            )
        }
        if len(matches) != 1:
            return _clarify()
        code, name = matches.pop()
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("Invalid district code")

        async def fetch(kind, field):
            payload = await self._get(WEATHER, city=code, extensions=kind)
            (item,) = payload[field]
            if item["adcode"] != code:
                raise ValueError("Weather location mismatch")
            return item

        if report:
            # Sequential checks identify a failing endpoint without printing URLs.
            report("Amap 实况")
            live = await fetch("base", "lives")
            report("Amap 逐日预报")
            daily = await fetch("all", "forecasts")
        else:
            live, daily = await asyncio.gather(
                fetch("base", "lives"), fetch("all", "forecasts")
            )
        if query.region and query.region.rstrip("省市") != live["province"].rstrip("省市"):
            return _clarify()
        if report:
            report("Amap 实况及预报数据校验")
        return _forecast(live, daily, name)
