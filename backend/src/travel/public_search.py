"""Opt-in, direct-only public web search. Never feed results into policy or memory."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field

from .budget import StrictModel


class SearchQuery(StrictModel):
    query: str = Field(min_length=2, max_length=200, description="只提交可公开的查询词")


class Hit(StrictModel):
    title: str
    url: str
    snippet: str


class SearchResults(StrictModel):
    status: Literal["SUCCEEDED", "FAILED"]
    results: list[Hit]
    source: str = "Tavily"
    answer: str = "外部网页摘录，仅供参考，无法作为企业差旅政策依据。"


class Tavily:
    def __init__(self, client, key):
        self.client, self.key = client, key

    async def __call__(self, q: SearchQuery):
        response = await self.client.post(
            "https://api.tavily.com/search",
            headers={"Authorization": "Bearer " + self.key},
            json={
                "query": q.query,
                "search_depth": "basic",
                "max_results": 3,
                "include_answer": False,
                "include_raw_content": False,
            },
        )
        response.raise_for_status()
        hits = []
        for row in response.json()["results"][:3]:
            url = urlsplit(row["url"])
            if url.scheme == "https" and url.hostname and not url.username and not url.password:
                hits.append(
                    Hit(title=row["title"][:200], url=row["url"], snippet=row["content"][:400])
                )
        return SearchResults(status="SUCCEEDED" if hits else "FAILED", results=hits)
