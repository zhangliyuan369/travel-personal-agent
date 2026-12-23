"""Remote retrieval for the authorized clause set. Only document vectors are cached."""

import math
from collections import Counter, OrderedDict
from hashlib import sha256
from threading import Lock

import httpx

from .telemetry import Telemetry, metadata

MODELS = {
    "bge": ("BAAI/bge-m3", "BAAI/bge-reranker-v2-m3"),
    "qwen3": ("Qwen/Qwen3-Embedding-8B", "Qwen/Qwen3-Reranker-8B"),
}


def _ordered(items, count, field):
    if not isinstance(items, list) or len(items) != count:
        raise ValueError("Unexpected result count")
    result = [None] * count
    for item in items:
        i = item["index"]
        if (
            type(i) is not int
            or not 0 <= i < count
            or result[i] is not None
            or item[field] is None
        ):
            raise ValueError("Invalid result index or value")
        result[i] = item[field]
    return result


def _finite(x):
    return type(x) in (float, int) and math.isfinite(x)


def _unit(vec):
    if not isinstance(vec, list) or not vec or not all(map(_finite, vec)):
        raise ValueError("Invalid embedding")
    norm = math.hypot(*vec)
    if not norm or not math.isfinite(norm):
        raise ValueError("Invalid norm")
    return tuple(x / norm for x in vec)


class SiliconFlow:
    """Used in PolicyService's worker thread. Never hold cache locks across I/O."""

    def __init__(self, key: str, tracing: Telemetry, *, profile="bge", transport=None):
        if not key.strip():
            raise ValueError("Missing SILICONFLOW_API_KEY")
        if profile not in MODELS:
            raise ValueError("Unknown TRAVEL_RAG_PROFILE")
        self.embedding, self.ranker = MODELS[profile]
        self.mode = ("bge_m3" if profile == "bge" else profile) + "+bm25+rrf+reranker"
        self.calls = Counter()
        self.tracing = tracing
        self.client = httpx.Client(
            base_url="https://api.siliconflow.cn/v1/",
            headers={"Authorization": "Bearer " + key},
            timeout=httpx.Timeout(2.8, connect=1.5, pool=0.5),
            limits=httpx.Limits(max_connections=6),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )
        self.cache = OrderedDict()
        self.lock = Lock()

    def close(self):
        self.client.close()

    def _call(self, endpoint, model, **body):
        with self.tracing.span("siliconflow." + endpoint) as span:
            metadata(span, model=model, items=len(body.get("input", body.get("documents", []))))
            with self.lock:
                self.calls[endpoint] += 1
            response = self.client.post(endpoint, json={"model": model, **body})
            metadata(span, status=response.status_code)
            response.raise_for_status()
            return response.json()

    def dense(self, query: str, texts: list[str]) -> list[float]:
        keys = [sha256(t.encode()).digest() for t in texts]
        with self.lock:
            vectors = {k: self.cache[k] for k in keys if k in self.cache}
            for k in vectors:
                self.cache.move_to_end(k)
        missing = {k: t for k, t in zip(keys, texts, strict=True) if k not in vectors}
        batch = [query, *missing.values()]
        # Bound per-request fan-out on unexpected corpus growth.
        if len(batch) > 32:
            raise ValueError("Pre-index the larger policy corpus")
        data = self._call("embeddings", self.embedding, input=batch, encoding_format="float")
        q, *new = [_unit(v) for v in _ordered(data["data"], len(batch), "embedding")]
        vectors.update(zip(missing, new, strict=True))
        if any(len(v) != len(q) for v in vectors.values()):
            raise ValueError("Mismatched embedding dimensions")
        with self.lock:
            for k in missing:
                self.cache[k] = vectors[k]
            while len(self.cache) > 2048:
                self.cache.popitem(last=False)
        return [math.fsum(x * y for x, y in zip(q, vectors[k], strict=True)) for k in keys]

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        data = self._call(
            "rerank",
            self.ranker,
            query=query,
            documents=texts,
            top_n=len(texts),
            return_documents=False,
        )
        scores = _ordered(data["results"], len(texts), "relevance_score")
        if not all(map(_finite, scores)):
            raise ValueError("Invalid scores")
        return scores
