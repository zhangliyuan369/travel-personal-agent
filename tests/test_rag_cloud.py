"""No external calls, user configuration or local model weights required."""

import json
import os
import shutil
import subprocess
from math import log2
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from travel.main import from_env
from travel.siliconflow import MODELS

from evals import rag
from scripts import verify_external

ROOT = Path(__file__).resolve().parents[1]


def test_ranking_denominators_and_discount():
    scores = rag.metrics([({"a", "b"}, ["x", "b", "a"]), ({"x"}, [])])
    assert scores["recall@4"] == 0.6667 and scores["hit@4"] == 0.5
    assert scores["complete"] == 1 and scores["mrr@4"] == 0.25
    assert scores["ndcg@4"] == round((1 / log2(3) + 0.5) / (1 + 1 / log2(3)) / 2, 4)
    with pytest.raises(ValueError):
        rag.metrics([({"a"}, ["a", "a"])])


def test_frozen_cases_and_bm25_evidence():
    clauses = rag.corpus()
    assert (
        rag.fingerprint(clauses)
        == "5aac2537ede8d06762348a5dc5d8460a7e80e121c709594120cc5b9524fa487e"
    )
    result = rag.evaluate(clauses)
    rows = {r["id"]: r for r in result["cases"]}
    assert len(rows) == 40
    summary = result["summary"]
    assert summary["answer_pass"] == 26 and summary["refusal_pass"] == 14
    assert summary["correct_citations"] == summary["verbatim_supported"] == 39
    assert summary["first"]["bm25"]["found"] == 29
    assert summary["complete_after_search"] == 26
    assert rows["cross_year"]["error"] == "version_boundary"
    assert rows["no_tenant"]["passes"] == []
    assert rows["staff"]["citations"] != rows["north"]["citations"]
    assert summary["checked_calls"] == 0
    assert summary["rates"]["citation_precision"] == summary["rates"]["answer_correct"] == 1
    assert summary["rates"]["false_refusal"] == 0
    assert rag.percentiles(range(20)) == {"p50": 9, "p95": 18}


@pytest.mark.parametrize("embed,rank", rag.pairs("factorial"))
def test_matrix_routes_and_metering(embed, rank):
    seen = []

    def respond(req):
        body = json.loads(req.content)
        seen.append(body["model"])
        if req.url.path == "/v1/embeddings":
            assert body["model"] == MODELS[embed][0]
            data = [{"index": i, "embedding": [1, 2]} for i in range(len(body["input"]))]
            return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 10}})
        assert req.url.path == "/v1/rerank" and body["model"] == MODELS[rank][1]
        data = [{"index": i, "relevance_score": 0.5} for i in range(len(body["documents"]))]
        return httpx.Response(200, json={"results": data})

    model = rag.Cloud("fake", embed, rank, httpx.MockTransport(respond))
    try:
        data = rag.evaluate(rag.corpus(), model)
    finally:
        model.close()
    summary = data["summary"]
    assert set(summary["first"]) == {"dense", "rrf", "rerank"}
    assert len(seen) == summary["checked_calls"] <= 160
    assert summary["known_tokens"] == {"embeddings": model.calls["embeddings"] * 10}
    assert summary["unmetered_requests"] == {"rerank": model.calls["rerank"]}
    assert summary["billed_cny"] is None
    assert set(summary["request_ms"]) == {"embeddings", "rerank"}
    for stats in summary["request_ms"].values():
        assert stats["p95"] >= stats["p50"] >= 0
    assert "fake" not in json.dumps(data)


def test_model_error_is_not_credited_to_bm25():
    model = rag.Cloud(
        "test",
        "qwen3",
        "qwen3",
        httpx.MockTransport(lambda req: httpx.Response(429, text="private-provider-payload")),
    )
    try:
        with pytest.raises(RuntimeError, match="HTTP 429") as error:
            rag.evaluate(rag.corpus(), model)
        assert "private" not in str(error.value)
        assert model.calls == {"embeddings": 1}
    finally:
        model.close()


def test_acl_guard_triggers_before_sending_any_text(monkeypatch):
    from travel.retrieval import Clause

    monkeypatch.setattr(Clause, "visible", lambda *_: True)
    model = rag.Cloud(
        "test", "bge", "bge", httpx.MockTransport(lambda _: pytest.fail("egress"))
    )
    try:
        with pytest.raises(RuntimeError, match="Blocked unauthorized"):
            rag.evaluate(rag.corpus(), model)
        assert not model.calls
    finally:
        model.close()


def test_paired_changes_report_both_directions():
    good = {"id": "a", "gold": ["c"], "passes": [["c"]], "pass": True}
    bad = {"id": "b", "gold": ["c"], "passes": [[]], "pass": False}
    delta = rag.compare(
        {"cases": [good, bad]}, {"cases": [dict(good, id="b"), dict(bad, id="a")]}
    )
    assert delta["first_complete"] == delta["final"] == {"gained": ["b"], "lost": ["a"]}


def test_no_automatic_model_download_and_fallback(tmp_path, monkeypatch):
    for name in (
        "SILICONFLOW_API_KEY",
        "TRAVEL_MODEL",
        "TRAVEL_AUTH_MODE",
        "TRAVEL_ACCOUNTS",
        "TRAVEL_POSTGRES_DSN",
        "TRAVEL_REDIS_URL",
        "TRAVEL_JOURNAL_BACKEND",
        "TRAVEL_TRACING",
        "TRAVEL_WEATHER_PROVIDER",
        "QWEATHER_API_KEY",
        "QWEATHER_HOST",
        "AMAP_WEB_KEY",
        "TAVILY_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRAVEL_BGE_DIR", str(tmp_path / "no-such-weights"))
    monkeypatch.setenv("TRAVEL_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("TRAVEL_TOKEN", "test")
    with TestClient(from_env(), headers={"Authorization": "Bearer test"}) as api:
        response = api.post(
            "/api/v1/skills/policy_query",
            json={"city": "杭州", "as_of": "2026-12-21", "question": "住宿上限是多少"},
        )
        assert response.json()["result"]["mode"] == "bm25"
    for path in ["compose.yaml", "Dockerfile", "scripts/cloud_check.sh"]:
        content = (ROOT / path).read_text(encoding="utf-8")
        assert "download_bge" not in content and "/opt/travel/models" not in content


def test_live_requires_selected_reranker(monkeypatch):
    policy = {
        "degraded": False,
        "mode": "qwen3+bm25+rrf+reranker",
        "example": True,
        "nightly_cap": "400",
        "citations": [{"section": "H01", "version": "2026-B", "text": "400 元"}],
    }
    steps = {
        "policy_query": {"result": policy},
        "budget_estimate": {
            "depends_on": ["policy_query"],
            "result": {"options": [{"lodging_excess": "160", "within_budget": True}]},
        },
    }
    monkeypatch.setattr(verify_external, "plan", lambda *_: ({}, steps))
    verify_external.policy_budget(None, "qwen3")
    with pytest.raises(SystemExit, match="组合不符"):
        verify_external.policy_budget(None, "bge")


@pytest.mark.skipif(os.name != "posix", reason="Bash wrapper")
def test_isolated_wrapper(tmp_path):
    (tmp_path / "scripts").mkdir()
    script = "scripts/rag_cloud.sh"
    shutil.copy(ROOT / script, tmp_path / script)
    git = tmp_path / "git"
    git.write_text("#!/bin/bash\nif [[ $1 == rev-parse ]]; then echo fixture; fi\n")
    sudo = tmp_path / "sudo"
    sudo.write_text("""#!/bin/bash
set -eu
[[ $1 == docker ]]
case "$2" in
 inspect) printf 'sha256:%064d\\n' 0 ;;
 exec) printf 'fixture-key' ;;
 run)
    [[ "$*" == *"--read-only"* && "$*" == *"--mode factorial"* ]]
    [[ "$*" != *"fixture-key"* && "$*" != *".env.cloud"* && "$*" != *"--env-file"* ]]
    [[ "$*" == *"--checkpoint /reports/checkpoint.json"* ]]
    if [[ "$*" == *"--resume"* ]]; then
        [[ "$*" == *"--report /reports/resume."* ]]
    fi
    [[ "$(cat)" == "fixture-key" ]]
    echo ran
    ;;
 *) exit 1 ;;
esac
""")
    for f in (git, sudo):
        f.chmod(0o700)

    def run(*args):
        return subprocess.run(
            ["bash", script, *args],
            cwd=tmp_path,
            check=False,
            timeout=10,
            env={"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
            text=True,
            capture_output=True,
        )

    assert run().returncode == 2 and run("--bad").returncode == 2
    assert not (tmp_path / "var").exists()
    result = run("--factorial")
    assert result.returncode == 0 and "ran" in result.stdout
    assert "fixture-key" not in result.stdout + result.stderr
    (out,) = (tmp_path / "var" / "evals").iterdir()
    path = str(out.relative_to(tmp_path))
    assert run("--factorial", "--resume", "../wrong").returncode == 2
    assert run("--factorial", "--resume", path).returncode == 2
    (out / "checkpoint.json").write_text("{}")
    assert run("--compare", "--resume", path).returncode == 2
    assert run("--factorial", "--resume", path).returncode == 0
    assert len(list(out.glob("resume.*/summary.log"))) == 1
    (out / "candidate.commit").write_text("other")
    assert run("--factorial", "--resume", path).returncode == 2
    for f in (tmp_path / "var").rglob("*"):
        if f.is_file():
            assert "fixture-key" not in f.read_text()


def test_report_stops_on_degradation_and_keeps_previous_runs(tmp_path, monkeypatch):
    path = tmp_path / "rag.json"
    monkeypatch.setenv("SILICONFLOW_API_KEY", "synthetic-key-only")
    monkeypatch.setattr("sys.argv", ["rag", "--mode", "factorial", "--report", str(path)])
    cloud = rag.Cloud
    transport = httpx.MockTransport(
        lambda _: httpx.Response(429, text="provider-debug", headers={"Retry-After": "3600"})
    )
    monkeypatch.setattr(rag, "Cloud", lambda *args: cloud(*args, transport=transport))
    with pytest.raises(SystemExit, match="HTTP 429"):
        rag.main()
    contents = path.read_text(encoding="utf-8")
    data = json.loads(contents)
    assert data["incomplete"] == "bge/bge"
    assert list(data["runs"]) == ["bm25"] and "paired" not in data
    assert "synthetic-key-only" not in contents and "provider-debug" not in contents
    with pytest.raises(SystemExit, match="fresh report"):
        rag.main()
    assert path.read_text(encoding="utf-8") == contents
