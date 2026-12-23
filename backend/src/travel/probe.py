"""Live readiness probe with public examples. No user data or database connections."""

import asyncio
import json
import os
import sys

import httpx

from .amap_weather import AmapWeather
from .external import External
from .maps import Amap, AmapFailure, MapTransport, PlaceQuery
from .public_search import SearchQuery, Tavily
from .qweather import QWeather, WeatherFailure
from .siliconflow import SiliconFlow
from .telemetry import Telemetry
from .weather import WeatherQuery


async def verify(keys):
    name = "SiliconFlow embedding"
    try:
        if keys.siliconflow:
            models = SiliconFlow(keys.siliconflow, Telemetry(), profile=keys.profile)
            try:
                docs = ["出差住宿标准", "火车票改签"]
                query = "酒店住宿限额"
                models.dense(query, docs)
                print(name, "OK", flush=True)
                name = "SiliconFlow rerank"
                models.rerank(query, docs)
                print(name, "OK", flush=True)
            finally:
                models.close()
        async with httpx.AsyncClient(
            transport=MapTransport(keys.amap), timeout=5, trust_env=False
        ) as client:
            if keys.weather_provider == "amap":

                def stage(label):
                    nonlocal name
                    name = label

                forecast = await AmapWeather(client)(
                    WeatherQuery(city="杭州", region="浙江"), report=stage
                )
                if forecast.status != "SUCCEEDED":
                    raise SystemExit("Amap 杭州与浙江未唯一匹配")
                print(f"Amap weather OK（杭州实况及 {len(forecast.days)} 天预报）", flush=True)
            elif keys.amap:
                maps = Amap(client)
                name = "Amap POI"
                res = await maps.search(PlaceQuery(city="北京市", keyword="北京大学"))
                if not res.candidates:
                    raise ValueError("Missing candidates")
                print(name, "OK", flush=True)
                name = "Amap driving"
                await maps.estimate("116.434307,39.90909", "116.434446,39.92816")
                print(name, "OK", flush=True)
            if keys.qweather and keys.weather_provider == "auto":
                name = "QWeather"
                forecast = await QWeather(client, keys.host, keys.qweather, report=print)(
                    WeatherQuery(city="杭州", region="浙江")
                )
                if len(forecast.days) != 5:
                    raise WeatherFailure(
                        "城市定位", f"杭州未唯一匹配，候选数 {len(forecast.candidates)}"
                    )
                print(name, "OK", flush=True)
            if keys.tavily:
                name = "Tavily"
                web = await Tavily(client, keys.tavily)(SearchQuery(query="杭州西湖景区 官网"))
                if not web.results:
                    raise ValueError("No public results")
                print(name, "OK", flush=True)
    except AmapFailure as exc:
        raise SystemExit(f"{name} infocode {exc.infocode}") from None
    except WeatherFailure as exc:
        raise SystemExit(exc.diagnostic) from None
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"{name} HTTP {exc.response.status_code}") from None
    except Exception:  # noqa: BLE001 - hide credentials, provider payloads and request URLs
        raise SystemExit(f"{name} 未通过，请检查密钥、服务权限、额度或网络。") from None


if __name__ == "__main__":
    if "--stdin" in sys.argv:
        os.environ.update(json.load(sys.stdin))
    asyncio.run(verify(External.from_env()))
