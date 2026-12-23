"""Amap POI search and directed driving estimates for explicitly named locations."""

import asyncio
from math import ceil
from typing import Literal

import httpx
from pydantic import Field

from .budget import Label, StrictModel
from .itinerary import Transfer
from .registry import SkillFailure

HOST = "https://restapi.amap.com"


class MapTransport(httpx.AsyncBaseTransport):
    """Inject the query-string key below HTTPX's URL logger, only for Amap."""

    def __init__(self, key, transport=None):
        self.key = key
        self.inner = transport or httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        if request.url.host == "restapi.amap.com" and request.url.scheme == "https":
            url = request.url.copy_merge_params({**request.extensions["amap"], "key": self.key})
            request = httpx.Request(
                "GET", url, extensions={"timeout": request.extensions["timeout"]}
            )
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


class PlaceQuery(StrictModel):
    city: Label
    keyword: Label


class RouteQuery(StrictModel):
    city: Label
    origin: Label
    destination: Label
    origin_id: Label | None = None
    destination_id: Label | None = None


class POI(StrictModel):
    id: Label
    name: str = Field(min_length=1)
    address: str
    location: str = Field(pattern=r"^-?\d+(\.\d+)?,-?\d+(\.\d+)?$")


class Places(StrictModel):
    status: Literal["SUCCEEDED", "WAITING_INPUT"]
    candidates: list[POI]
    source: str = "高德地图"
    answer: str


class Route(StrictModel):
    status: Literal["SUCCEEDED", "WAITING_INPUT"]
    starts: list[POI]
    ends: list[POI]
    distance_m: int | None = None
    transfer: Transfer | None = None
    source: str = "高德地图"
    answer: str


def _select(places, name, poi_id):
    matches = [p for p in places if (p.id == poi_id if poi_id else p.name == name)]
    return matches[0] if len(matches) == 1 else None


class AmapFailure(SkillFailure):
    def __init__(self, code):
        super().__init__(
            502, "amap_unavailable", "高德请求未通过，请检查 Web 服务密钥、权限和配额"
        )
        self.infocode = (
            code if len(code) == 5 and code.isascii() and code.isdigit() else "unknown"
        )


class Amap:
    def __init__(self, client):
        self.client = client

    async def _get(self, path, **params):
        response = await self.client.get(HOST + path, extensions={"amap": params})
        response.raise_for_status()
        data = response.json()
        if data.get("status") != "1":
            raise AmapFailure(str(data.get("infocode", "")))
        return data

    async def _places(self, city, keyword):
        data = await self._get(
            "/v5/place/text", region=city, city_limit="true", keywords=keyword, page_size=5
        )
        places = []
        for row in data["pois"][:5]:
            address = " ".join(
                s
                for s in (row.get("cityname"), row.get("adname"), row.get("address"))
                if isinstance(s, str)
            )
            poi = POI(id=row["id"], name=row["name"], address=address, location=row["location"])
            lon, lat = map(float, poi.location.split(","))
            if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError("Invalid coordinates")
            places.append(poi)
        return places

    async def search(self, q: PlaceQuery):
        items = await self._places(q.city, q.keyword)
        return Places(
            status="SUCCEEDED" if items else "WAITING_INPUT",
            candidates=items,
            answer="、".join(p.name for p in items) or "未找到候选，请补充城市和地点全名。",
        )

    async def estimate(self, origin, destination):
        data = await self._get(
            "/v5/direction/driving", origin=origin, destination=destination, show_fields="cost"
        )
        path = data["route"]["paths"][0]
        distance = int(path["distance"])
        seconds = int(path["cost"]["duration"])
        if distance <= 0 or seconds <= 0:
            raise ValueError("Invalid route")
        return distance, ceil(seconds / 60)

    async def driving(self, q: RouteQuery):
        starts, ends = await asyncio.gather(
            self._places(q.city, q.origin), self._places(q.city, q.destination)
        )
        a = _select(starts, q.origin, q.origin_id)
        b = _select(ends, q.destination, q.destination_id)
        if not a or not b or a.id == b.id or q.origin == q.destination:
            return Route(
                status="WAITING_INPUT",
                starts=starts,
                ends=ends,
                answer="请核对起终点，提供不同的地点全名或候选编号。",
            )
        distance, minutes = await self.estimate(a.location, b.location)
        leg = Transfer(origin=q.origin, destination=q.destination, minutes=minutes)
        return Route(
            status="SUCCEEDED",
            starts=[a],
            ends=[b],
            distance_m=distance,
            transfer=leg,
            answer=f"{a.name}至{b.name}驾车约 {leg.minutes} 分钟，距离 {distance} 米。仅为当前估算。",
        )
