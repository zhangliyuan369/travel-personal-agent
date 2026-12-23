"""Small, local clause index. Only authorized clauses enter a query's candidate set."""

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal, Protocol, Self

from pydantic import Field, model_validator

from .budget import Label, StrictModel

Topic = Literal["lodging", "exception", "invoice", "rail", "meal", "taxi", "flight", "deadline"]


class Scope(StrictModel):
    tenant: Label
    grade: Label
    documents: frozenset[Label]


class Document(StrictModel):
    tenant: Label
    document: Label
    title: Label
    version: Label
    city: Label
    grades: frozenset[Label] = Field(min_length=1)
    effective: date
    expires: date

    @model_validator(mode="after")
    def valid_dates(self) -> Self:
        if self.effective > self.expires:
            raise ValueError("政策日期范围错误")
        return self


class Clause(StrictModel):
    doc: Document
    section: str = Field(pattern=r"^[A-Za-z0-9._-]{1,32}$")
    topic: Topic
    text: str = Field(min_length=1, max_length=400)
    source: str

    def visible(self, scope: Scope, city: str, when: date) -> bool:
        d = self.doc
        return (
            d.tenant == scope.tenant
            and d.document in scope.documents
            and scope.grade in d.grades
            and d.city in ("*", city.removesuffix("市"))
            and d.effective <= when <= d.expires
        )


def load_clauses(root: Path) -> list[Clause]:
    result = []
    for path in sorted(root.glob("*.md")):
        header, content = path.read_text(encoding="utf-8").split("\n", 1)
        doc = Document.model_validate_json(header)
        parts = re.split(r"(?m)^## ", content)
        if parts[0].strip() or len(parts) < 2:
            raise ValueError(f"无有效条款标题 {path.name}")
        for part in parts[1:]:
            title, text = part.split("\n", 1)
            section, topic = title.split()
            result.append(
                Clause(doc=doc, section=section, topic=topic, text=text, source=path.name)
            )
    if not result:
        raise ValueError("政策目录中没有可用条款")
    if len({(c.source, c.section) for c in result}) != len(result):
        raise ValueError("条款编号在同一文件中重复")
    return result


def tokens(text: str) -> list[str]:
    units = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.lower())
    return [
        word
        for u in units
        for word in (
            [u] if u.isascii() or len(u) == 1 else [u[i : i + 2] for i in range(len(u) - 1)]
        )
    ]


def bm25(query: str, texts: list[str]) -> list[int]:
    if not texts:
        return []
    docs = [Counter(tokens(t)) for t in texts]
    n = len(docs)
    mean = sum(doc.total() for doc in docs) / n or 1
    df = Counter(key for doc in docs for key in doc)
    keys = set(tokens(query))
    scores = {}
    for i, doc in enumerate(docs):
        norm = 1.2 * (0.25 + 0.75 * doc.total() / mean)
        score = sum(
            math.log1p((n - df[k] + 0.5) / (df[k] + 0.5)) * doc[k] * 2.2 / (doc[k] + norm)
            for k in sorted(keys.intersection(doc))
        )
        if score > 0:
            scores[i] = score
    return sorted(scores, key=scores.get, reverse=True)


def rrf(*rankings: list[int]) -> list[int]:
    scores = Counter()
    for ranking in rankings:
        for rank, item in enumerate(ranking, 1):
            scores[item] += 1 / (60 + rank)
    return sorted(scores, key=lambda i: (-scores[i], i))


class Models(Protocol):
    def dense(self, query: str, texts: list[str]) -> list[float]: ...
    def rerank(self, query: str, texts: list[str]) -> list[float]: ...


@dataclass
class Ranking:
    hits: list[Clause]
    mode: str
    degraded: bool = False


def search(
    query: str, eligible: list[Clause], models: Models | None, limit: int = 4
) -> Ranking:
    texts = [c.text for c in eligible]
    lexical = bm25(query, texts)
    if models and texts:
        try:
            dense = models.dense(query, texts)
            if len(dense) != len(texts) or not all(map(math.isfinite, dense)):
                raise ValueError("向量输出无效")
            semantic = sorted(range(len(texts)), key=dense.__getitem__, reverse=True)
            shortlist = rrf(lexical[:6], semantic[:6])[:6]
            scores = models.rerank(query, [texts[i] for i in shortlist])
            if len(scores) != len(shortlist) or not all(map(math.isfinite, scores)):
                raise ValueError("重排输出无效")
            order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
            return Ranking(
                [eligible[shortlist[i]] for i in order[:limit]],
                getattr(models, "mode", "bge_m3+bm25+rrf+reranker"),
            )
        except Exception:  # noqa: BLE001 - isolate model backend errors at this boundary
            # Never expand the access scope on model failure.
            return Ranking([eligible[i] for i in lexical[:limit]], "bm25", degraded=True)
    return Ranking([eligible[i] for i in lexical[:limit]], "bm25")
