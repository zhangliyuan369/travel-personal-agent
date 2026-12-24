"""Compare cloud retrieval on synthetic clauses only. BM25 by default, no model downloads."""

import argparse
import json
import math
import os
import sys
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import httpx
from travel.policy import PolicyService
from travel.retrieval import bm25, rrf
from travel.siliconflow import MODELS, SiliconFlow
from travel.telemetry import Telemetry

from . import rag_control as control
from .rag_cases import CASES, CONTEXTS, corpus


def identity(item):
    return item.source.removesuffix(".md") + ":" + item.section


def fingerprint(clauses):
    values = [
        [asdict(c) for c in CASES],
        {name: asdict(c) for name, c in CONTEXTS.items()},
        [
            c.model_dump(mode="json")
            | {"doc": c.doc.model_dump(mode="json") | {"grades": sorted(c.doc.grades)}}
            for c in clauses
        ],
    ]
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def metrics(samples):
    """Micro Recall and per-answerable-query Hit, reciprocal rank and binary nDCG."""
    found = needed = hit = full = 0
    rr = dcg = 0.0
    for expected, hits in samples:
        if not expected or len(hits) != len(set(hits)):
            raise ValueError("Expected nonempty gold and unique hits")
        ranks = [i for i, h in enumerate(hits[:4], 1) if h in expected]
        found += len(ranks)
        needed += len(expected)
        full += int(len(ranks) == len(expected))
        if ranks:
            hit += 1
            rr += 1 / ranks[0]
            ideal = sum(1 / math.log2(i + 1) for i in range(1, min(4, len(expected)) + 1))
            dcg += sum(1 / math.log2(i + 1) for i in ranks) / ideal
    n = len(samples)
    return {
        "questions": n,
        "found": found,
        "gold": needed,
        "complete": full,
        "recall@4": round(found / needed, 4),
        "hit@4": round(hit / n, 4),
        "mrr@4": round(rr / n, 4),
        "ndcg@4": round(dcg / n, 4),
    }


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 3) for p in (50, 95)}


class Cloud(SiliconFlow):
    """One isolated document cache per pair. Report metering only when provided."""

    def __init__(self, key, embed, rank, transport=None):
        super().__init__(key, Telemetry(), profile=embed, transport=transport)
        self.ranker = MODELS[rank][1]
        self.mode = embed + "/" + rank
        self.tokens = Counter()
        self.unmetered = Counter()
        self.failure = None
        self.timings = {"embeddings": [], "rerank": []}
        self.trial = None
        self.limited = Counter()
        self.limited_model = None
        self.wait_s = 0.0

    def _call(self, endpoint, model, **body):
        retries = 0
        while True:
            if self.trial:
                before = perf_counter()
                try:
                    self.trial.reserve(model)
                except (RuntimeError, OSError) as exc:
                    self.failure = "request budget or checkpoint unavailable"
                    raise RuntimeError(self.failure) from exc
                self.wait_s += perf_counter() - before
            start = perf_counter()
            try:
                data = super()._call(endpoint, model, **body)
                self.timings[endpoint].append((perf_counter() - start) * 1000)
                break
            except httpx.HTTPStatusError as exc:
                response = exc.response
                if response.status_code != 429 or not self.trial:
                    self.failure = f"{endpoint} HTTP {response.status_code}"
                    raise
                kind = control.limit_kind(response)
                self.limited[endpoint] += 1
                delay = control.retry_delay(response, retries)
                if self.trial.state["reserved"] >= self.trial.ceiling:
                    delay = None
                control.log_limit(model, endpoint, kind, delay)
                if delay is None:
                    self.failure = f"{endpoint} HTTP 429 ({kind})"
                    self.limited_model = model
                    raise
                self.wait_s += control.pause(delay)
                retries += 1
            except httpx.HTTPError as exc:
                self.failure = endpoint + " " + type(exc).__name__
                raise
        usage = data.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if type(tokens) is int and tokens >= 0:
            self.tokens[endpoint] += tokens
        else:
            self.unmetered[endpoint] += 1
        return data


class Observe:
    """Check independent access labels BEFORE calling either model, including supplements."""

    def __init__(self, cloud, allowed):
        self.cloud = cloud
        self.mode = cloud.mode
        self.allowed = allowed
        self.first = None
        self.blocked = False
        self.checked = 0

    def check(self, texts):
        if any(text not in self.allowed for text in texts):
            self.blocked = True
            raise ValueError("Candidate outside annotated scope")
        self.checked += 1

    def dense(self, query, texts):
        self.check(texts)
        scores = self.cloud.dense(query, texts)
        if self.first is None:
            self.first = (query, texts, scores)
        return scores

    def rerank(self, query, texts):
        self.check(texts)
        return self.cloud.rerank(query, texts)

    def stages(self):
        if self.first is None:
            return {"dense": [], "rrf": []}
        query, texts, scores = self.first
        dense = sorted(range(len(texts)), key=scores.__getitem__, reverse=True)
        fused = rrf(bm25(query, texts)[:6], dense[:6])
        return {
            stage: [self.allowed[texts[i]] for i in ids[:4]]
            for stage, ids in (("dense", dense), ("rrf", fused))
        }


def grade(case, result, visible):
    refs = [identity(c) for c in result.citations]
    if not set(refs) <= visible.keys():
        raise RuntimeError("Citation outside annotated scope")
    supported = 0
    for citation in result.citations:
        source = visible[identity(citation)]
        supported += int(
            citation.text == source.text
            and citation.text in result.answer
            and citation.topic == source.topic
            and citation.version == source.doc.version
            and citation.title == source.doc.title
            and citation.effective == source.doc.effective
            and citation.expires == source.doc.expires
        )
    if not case.gold:
        correct = result.status == "FAILED" and not refs and result.nightly_cap is None
        return correct and result.error == case.error, supported
    correct = (
        result.status == "SUCCEEDED"
        and len(refs) == supported == len(case.gold)
        and set(refs) == case.gold
        and result.nightly_cap == case.cap
    )
    if case.price and case.cap:
        expected = (
            f"{case.nights} 晚合计超标 {(case.price - case.cap) * case.nights:.2f} 元"
            if case.price > case.cap
            else "未超过每晚住宿上限"
        )
        correct = correct and expected in result.answer
    return correct, supported


def evaluate(clauses, cloud=None):
    scopes = {name: c.scope() for name, c in CONTEXTS.items()}
    service = PolicyService(scopes=scopes)
    service.clauses = clauses
    if len({identity(c) for c in clauses}) != len(clauses) or len(
        {c.text for c in clauses}
    ) != len(clauses):
        raise ValueError("Synthetic fixture needs unique clause labels and texts")
    trial = cloud.trial if cloud else None
    rows = trial.restore(cloud, CASES) if trial else []
    for case in CASES[len(rows) :]:
        context = CONTEXTS[case.context]
        visible = {identity(c): c for c in clauses if c.source in context.sources}
        if not case.gold <= visible.keys() or bool(case.gold) == bool(case.error):
            raise ValueError("Check annotation " + case.name)
        observer = Observe(cloud, {c.text: k for k, c in visible.items()}) if cloud else None
        service.models = observer
        rankings = []
        query = case.query()
        before_wait = cloud.wait_s if cloud else 0
        start = perf_counter()
        result = service.answer(query, case.context, rankings=rankings)
        elapsed = (perf_counter() - start) * 1000
        overhead = (cloud.wait_s - before_wait) * 1000 if cloud else 0
        if observer and observer.blocked:
            raise RuntimeError("Blocked unauthorized model input " + case.name)
        if result.degraded:
            # Fail fast instead of crediting a lexical fallback to the candidate model.
            if trial:
                trial.record(cloud, rows)
            cause = cloud.failure or "invalid model response"
            raise RuntimeError(f"{case.name} {cause}, hybrid run rejected")
        passes = [[identity(c) for c in ranking.hits] for ranking in rankings]
        if any(not set(hits) <= visible.keys() for hits in passes):
            raise RuntimeError("Unauthorized retrieval " + case.name)
        for c in clauses:
            if c.source not in context.sources and c.text in result.answer:
                raise RuntimeError("Unauthorized verbatim text " + case.name)
        first = passes[0] if passes else []
        stages = {**observer.stages(), "rerank": first} if observer else {"bm25": first}
        ok, supported = grade(case, result, visible)
        citations = [identity(c) for c in result.citations]
        rows.append(
            {
                "id": case.name,
                "gold": sorted(case.gold),
                "stages": stages,
                "passes": passes,
                "citations": citations,
                "supported": supported,
                "error": result.error,
                "refused": result.status == "FAILED",
                "pass": ok,
                "checked_calls": observer.checked if observer else 0,
                "ms": round(max(0, elapsed - overhead), 3),
                "wall_ms": round(elapsed, 3),
            }
        )
        if trial:
            trial.record(cloud, rows)
            if len(rows) % 5 == 0:
                print(f"{cloud.mode} {len(rows)}/{len(CASES)}", flush=True)
    return {"summary": summarize(rows, cloud), "cases": rows}


def summarize(rows, cloud):
    positives = [r for r in rows if r["gold"]]
    negatives = [r for r in rows if not r["gold"]]
    summary = {
        "first": {
            stage: metrics([(set(r["gold"]), r["stages"][stage]) for r in positives])
            for stage in positives[0]["stages"]
        },
        "supplemented": sum(len(r["passes"]) > 1 for r in rows),
        "complete_after_search": sum(
            set(r["gold"]) <= set().union(*r["passes"]) for r in positives
        ),
        "answerable": len(positives),
        "answer_pass": sum(r["pass"] for r in positives),
        "false_refusal": sum(r["refused"] for r in positives),
        "negative": len(negatives),
        "refusal_pass": sum(r["pass"] for r in negatives),
        "citations": sum(len(r["citations"]) for r in rows),
        "verbatim_supported": sum(r["supported"] for r in rows),
        "correct_citations": sum(len(set(r["gold"]) & set(r["citations"])) for r in rows),
        "checked_calls": sum(r["checked_calls"] for r in rows),
        "failed": [r["id"] for r in rows if not r["pass"]],
        "policy_ms": percentiles(r["ms"] for r in rows),
        "answerable_ms": percentiles(r["ms"] for r in positives),
    }

    def ratio(numerator, denominator):
        return (
            round(summary[numerator] / summary[denominator], 4)
            if summary[denominator]
            else None
        )

    summary["rates"] = {
        "answer_correct": ratio("answer_pass", "answerable"),
        "evidence_complete": ratio("complete_after_search", "answerable"),
        "false_refusal": ratio("false_refusal", "answerable"),
        "correct_refusal": ratio("refusal_pass", "negative"),
        "citation_precision": ratio("correct_citations", "citations"),
        "verbatim_support": ratio("verbatim_supported", "citations"),
    }
    if cloud:
        if not cloud.calls["embeddings"] or not cloud.calls["rerank"]:
            raise RuntimeError("No real model path exercised")
        summary.update(
            embedding=cloud.embedding,
            reranker=cloud.ranker,
            requests=dict(cloud.calls),
            rate_limited=dict(cloud.limited),
            evaluation_overhead_s=round(cloud.wait_s, 3),
            wall_ms=percentiles(r["wall_ms"] for r in rows),
            request_ms={k: percentiles(v) for k, v in cloud.timings.items()},
            known_tokens=dict(cloud.tokens),
            unmetered_requests=dict(cloud.unmetered),
            billed_cny=None,
        )
    return summary


def pairs(mode):
    configs = {
        "bm25": [],
        "compare": [("bge", "bge"), ("qwen3", "qwen3")],
        "factorial": [("bge", "bge"), ("qwen3", "qwen3"), ("bge", "qwen3"), ("qwen3", "bge")],
    }
    return configs[mode]


def compare(baseline, candidate):
    """Count both directions of paired changes, holding the questions fixed."""

    def passing(run, first):
        if not first:
            return {row["id"] for row in run["cases"] if row["pass"]}
        return {
            row["id"]
            for row in run["cases"]
            if row["gold"] and row["passes"] and set(row["gold"]) <= set(row["passes"][0])
        }

    result = {}
    for target, first in [("first_complete", True), ("final", False)]:
        before, after = passing(baseline, first), passing(candidate, first)
        result[target] = {"gained": sorted(after - before), "lost": sorted(before - after)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["bm25", "compare", "factorial"], default="bm25")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.resume and not args.checkpoint:
        parser.error("--resume requires --checkpoint")
    if args.checkpoint and args.mode == "bm25":
        parser.error("Select a cloud comparison before checkpointing")
    if args.checkpoint and args.report and args.checkpoint.resolve() == args.report.resolve():
        parser.error("Use separate report and checkpoint files")
    if args.report and args.report.exists():
        raise SystemExit("Use a fresh report file.")
    clauses = corpus()
    data = {
        "suite": "rag-dev-1",
        "sha256": fingerprint(clauses),
        "clauses": len(clauses),
        "cases": len(CASES),
        "runs": {},
    }
    print("rag-dev-1", data["sha256"], flush=True)
    runs = data["runs"]
    matrix = pairs(args.mode)
    signature = {
        "version": 1,
        "mode": args.mode,
        "sha256": data["sha256"],
        "models": {k: list(v) for k, v in MODELS.items()},
    }
    key = os.environ.get("SILICONFLOW_API_KEY", "").strip() if matrix else ""
    if matrix and not key:
        raise SystemExit("Missing SiliconFlow configuration")
    trial = control.Trial(
        args.checkpoint,
        resume=args.resume,
        signature=signature,
        ceiling=4 * len(CASES) * len(matrix),
    )
    blocked = set()
    pending = {}
    for embed, rank in [("bm25", "bm25"), *matrix]:
        label = "bm25" if embed == "bm25" else embed + "/" + rank
        cloud = None
        if embed != "bm25":
            if blocked.intersection((MODELS[embed][0], MODELS[rank][1])):
                pending[label] = "skipped due to HTTP 429 on a shared model"
                print(label, pending[label], flush=True)
                continue
            cloud = Cloud(key, embed, rank)
            cloud.trial = trial
        try:
            run = evaluate(clauses, cloud)
        except RuntimeError as exc:
            pending[label] = str(exc)
            print(f"{label} aborted: {exc}", flush=True)
            if cloud and cloud.limited_model:
                blocked.add(cloud.limited_model)
                continue
            break
        finally:
            if cloud:
                cloud.close()
        runs[label] = run
        print(label, json.dumps(run["summary"], ensure_ascii=False), flush=True)
    if matrix:
        data["reserved"] = trial.state["reserved"]
        data["ceiling"] = trial.ceiling
        print(f"累计预留请求 {data['reserved']}/{trial.ceiling}（含重试）", flush=True)
    if pending:
        for embed, rank in matrix:
            name = embed + "/" + rank
            if name not in runs:
                pending.setdefault(name, "not started")
        data["incomplete"] = next(iter(pending))
        data["pending"] = pending
        if args.report:
            with args.report.open("x", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
        raise SystemExit("Incomplete: " + " | ".join(f"{k}: {v}" for k, v in pending.items()))
    changes = data["paired"] = {}
    for source, target in [
        ("bm25", "bge/bge"),
        ("bge/bge", "qwen3/qwen3"),
        ("bge/bge", "qwen3/bge"),
        ("bge/bge", "bge/qwen3"),
        ("qwen3/bge", "qwen3/qwen3"),
        ("bge/qwen3", "qwen3/qwen3"),
    ]:
        if source in runs and target in runs:
            name = source + " -> " + target
            changes[name] = compare(runs[source], runs[target])
            print(name, json.dumps(changes[name]), flush=True)
    if args.report:
        with args.report.open("x", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
    trial.state["finished"] = True
    trial.save()
    return int(any(r["summary"]["failed"] for r in data["runs"].values()))


if __name__ == "__main__":
    sys.exit(main())
