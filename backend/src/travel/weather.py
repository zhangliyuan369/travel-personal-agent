"""Open-Meteo geocoding and five local calendar days, ported from V1 query-info."""

from datetime import UTC, date, datetime, timedelta
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .budget import StrictModel
from .registry import SkillFailure

GEO = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER = "https://api.open-meteo.com/v1/forecast"
CODES = {
    0: "晴",
    1: "基本晴",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "强毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷雨",
    96: "雷雨伴冰雹",
    99: "雷雨伴强冰雹",
}


class WeatherQuery(StrictModel):
    city: str = Field(min_length=2, max_length=60, pattern=r"^[a-zA-Z一-龥 .'-]+$")
    region: str | None = Field(
        default=None, min_length=1, max_length=60, description="省或州名，例：浙江"
    )


class Day(StrictModel):
    date_local: date
    low_c: float = Field(allow_inf_nan=False)
    high_c: float = Field(allow_inf_nan=False)
    condition: str


class Forecast(StrictModel):
    status: Literal["SUCCEEDED", "WAITING_INPUT"]
    location: str | None = None
    candidates: list[str] = Field(default_factory=list)
    timezone: str | None = None
    observed_local: datetime | None = None
    retrieved_utc: datetime
    temperature_c: float | None = Field(default=None, allow_inf_nan=False)
    humidity_pct: int | None = Field(default=None, ge=0, le=100)
    condition: str | None = None
    days: list[Day] = Field(default_factory=list)
    answer: str
    source: str = "Open-Meteo · https://open-meteo.com/"


class Place(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    name: str
    admin1: str = ""
    country: str = ""
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)

    @property
    def label(self) -> str:
        return " / ".join(filter(None, (self.country, self.admin1, self.name)))


def _condition(code: int) -> str:
    if not isinstance(code, int):
        raise TypeError("Missing weather code")
    return CODES.get(code, f"WMO {code}")


def _forecast(place: Place, data: dict) -> Forecast:
    cur, daily = data["current"], data["daily"]
    observed = datetime.fromisoformat(cur["time"])
    days = []
    for i in range(5):
        day = Day(
            date_local=daily["time"][i],
            low_c=daily["temperature_2m_min"][i],
            high_c=daily["temperature_2m_max"][i],
            condition=_condition(daily["weather_code"][i]),
        )
        if day.low_c > day.high_c or day.date_local != observed.date() + timedelta(days=i):
            raise ValueError("Invalid forecast range")
        days.append(day)
    condition = _condition(cur["weather_code"])
    temp, humidity = cur["temperature_2m"], cur["relative_humidity_2m"]
    if temp is None or humidity is None:
        raise ValueError("Missing current weather")
    return Forecast(
        status="SUCCEEDED",
        location=place.label,
        timezone=data["timezone"],
        observed_local=observed,
        retrieved_utc=datetime.now(UTC),
        temperature_c=temp,
        humidity_pct=humidity,
        condition=condition,
        days=days,
        answer=f"{place.label} 当地时间 {observed:%Y-%m-%d %H:%M}，{condition}，气温 {temp}°C，相对湿度 {humidity}%。",
    )


class OpenMeteo:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str, params: dict) -> dict:
        try:
            response = await self.client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except httpx.TimeoutException as exc:
            raise TimeoutError() from exc
        except httpx.HTTPError as exc:
            transient = isinstance(exc, httpx.NetworkError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code in {502, 503, 504}
                and "retry-after" not in exc.response.headers
            )
            raise SkillFailure(
                502, "weather_unavailable", "天气服务暂不可用", retryable=transient
            ) from exc

    async def __call__(self, query: WeatherQuery) -> Forecast:
        city = query.city.removesuffix("市")
        geo = await self._get(GEO, {"name": city, "count": 3, "language": "zh"})
        places = [Place.model_validate(p) for p in geo.get("results", [])]
        exact = [p for p in places if p.name.removesuffix("市").casefold() == city.casefold()]
        # Never silently accept a near match or an unrelated province.
        if query.region:
            exact = [
                p
                for p in exact
                if p.admin1.removesuffix("省").casefold()
                == query.region.removesuffix("省").casefold()
            ]
        if len(exact) != 1:
            return Forecast(
                status="WAITING_INPUT",
                retrieved_utc=datetime.now(UTC),
                candidates=[p.label for p in exact or places],
                answer="请补充省或州名以区分同名城市。"
                if exact
                else "未找到匹配的城市，请核对城市和省州名称。",
            )
        place = exact[0]
        data = await self._get(
            WEATHER,
            {
                "latitude": place.latitude,
                "longitude": place.longitude,
                "current": "temperature_2m,relative_humidity_2m,weather_code",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                "timezone": "auto",
                "forecast_days": 5,
            },
        )
        return _forecast(place, data)
