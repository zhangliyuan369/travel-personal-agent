"""No API calls. Reproduce a throttled 25th case and recover with the same budget."""

import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from evals import rag
from evals import rag_control as control


@pytest.fixture
def clock(monkeypatch):
    waits = []
    timer = SimpleNamespace(monotonic=lambda: sum(waits), time=lambda: 0, sleep=waits.append)
    monkeypatch.setattr(control, "time", timer)
    monkeypatch.setattr(control.random, "uniform", lambda *_: 0)
    monkeypatch.setattr(rag, "perf_counter", timer.monotonic)
    return waits


def test_http_dates_and_long_limits(clock):
    assert control.retry_after("Thu, 01 Jan 1970 00:00:12 GMT") == 12
    assert control.retry_after("invalid") is None
    for code in ("TPD", "RPD", "RPH"):
        assert control.retry_delay(httpx.Response(429, text=code), 0) is None
    assert control.retry_delay(httpx.Response(429, headers={"Retry-After": "121"}), 0) is None
    assert control.retry_delay(httpx.Response(429, headers={"Retry-After": "8"}), 0) == 8
    assert control.retry_delay(httpx.Response(429), 2) is None


def test_pace_is_per_model_and_reservation_survives_restart(tmp_path, clock):
    path = tmp_path / "state.json"
    args = {"signature": {"version": 1}, "ceiling": 3}
    trial = control.Trial(path, resume=False, **args)
    for name in ["embed", "rank", "embed"]:
        trial.reserve(name)
    assert clock == [3.1]
    restored = control.Trial(path, resume=True, **args)
    with pytest.raises(RuntimeError, match="budget"):
        restored.reserve("embed")
    with pytest.raises(SystemExit, match="Incompatible"):
        control.Trial(path, resume=True, signature={"version": 2}, ceiling=3)


def success(req):
    body = json.loads(req.content)
    if req.url.path.endswith("embeddings"):
        items = [{"index": i, "embedding": [1, 2]} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": items, "usage": {"total_tokens": 10}})
    items = [{"index": i, "relevance_score": 0.1} for i in range(len(body["documents"]))]
    return httpx.Response(200, json={"results": items})


def simulated_model(responder):
    cloud = rag.Cloud("synthetic", "bge", "bge", transport=httpx.MockTransport(responder))
    cloud.trial = control.Trial(None, resume=False, signature={}, ceiling=160)
    return cloud


def test_throttle_wait_excluded_and_attempts_included(clock, capsys):
    n = 0

    def respond(req):
        nonlocal n
        n += 1
        if n == 1:
            return httpx.Response(
                429, text="RPM private-response", headers={"Retry-After": "8"}
            )
        if n == 2:
            return httpx.Response(429)
        return success(req)

    cloud = simulated_model(respond)
    try:
        result = rag.evaluate(rag.corpus(), cloud)
    finally:
        cloud.close()
    assert clock[:2] == [8, 60]
    first = result["cases"][0]
    # Flat scores trigger a second search, also subject to the per-model gap.
    assert len(first["passes"]) == 2
    assert first["wall_ms"] == 68000 + control.MODEL_GAP * 1000 and first["ms"] == 0
    stats = result["summary"]
    assert stats["rate_limited"] == {"embeddings": 2}
    assert sum(stats["requests"].values()) == stats["checked_calls"] + 2 == n
    assert stats["known_tokens"]["embeddings"] == (cloud.calls["embeddings"] - 2) * 10
    log = capsys.readouterr().err
    assert "RPM" in log and "private-response" not in log


@pytest.mark.parametrize("code", [400, 401, 402, 403, 500])
def test_non_429_stops_without_retry(code, clock):
    cloud = simulated_model(lambda _: httpx.Response(code, text="internal-data"))
    try:
        with pytest.raises(RuntimeError, match=f"HTTP {code}") as caught:
            rag.evaluate(rag.corpus(), cloud)
    finally:
        cloud.close()
    assert "internal-data" not in str(caught.value)
    assert cloud.calls == {"embeddings": 1} and not clock
    assert not cloud.limited_model


def test_four_throttled_resume_and_profile_isolation(tmp_path, monkeypatch, clock, capsys):
    case = rag.CASES[24]
    assert case.name == "four"
    stop = True
    counts = Counter()
    evaluated = []
    answer = rag.PolicyService.answer

    def observe(service, q, owner, **kwargs):
        if service.models:
            evaluated.append((service.models.mode, owner, q.question))
        return answer(service, q, owner, **kwargs)

    monkeypatch.setattr(rag.PolicyService, "answer", observe)
    original = rag.Cloud

    def model(key, embed, rank):
        def respond(req):
            body = json.loads(req.content)
            query = body["input"][0] if "input" in body else body["query"]
            counts[embed, rank, query] += 1
            if stop and embed == rank == "bge" and query == case.text and "input" in body:
                return httpx.Response(429, json={"message": "TPM sensitive-upstream-data"})
            return success(req)

        return original(key, embed, rank, httpx.MockTransport(respond))

    monkeypatch.setattr(rag, "Cloud", model)
    monkeypatch.setenv("SILICONFLOW_API_KEY", "private-synthetic")
    path = tmp_path / "checkpoint.json"

    def run(report, *flags):
        args = ["rag", "--mode", "factorial", "--checkpoint", str(path)]
        monkeypatch.setattr("sys.argv", [*args, "--report", str(tmp_path / report), *flags])
        return rag.main()

    with pytest.raises(SystemExit, match="HTTP 429"):
        run("partial.json")
    partial = json.loads((tmp_path / "partial.json").read_text())
    state = json.loads(path.read_text())
    bge = state["profiles"]["bge/bge"]
    assert len(bge["rows"]) == 24 and bge["limited"] == {"embeddings": 3}
    assert counts["bge", "bge", case.text] == 3
    assert set(partial["runs"]) == {"bm25", "qwen3/qwen3", "qwen3/bge"}
    assert set(partial["pending"]) == {"bge/bge", "bge/qwen3"}
    assert partial["reserved"] == sum(counts.values())
    assert all("sensitive-upstream-data" not in p.read_text() for p in tmp_path.iterdir())
    assert "private-synthetic" not in path.read_text()
    assert "sensitive-upstream-data" not in capsys.readouterr().err

    stop = False
    prev = counts.copy()
    evaluated.clear()
    assert run("complete.json", "--resume") in {0, 1}
    complete = json.loads((tmp_path / "complete.json").read_text())
    assert "incomplete" not in complete and len(complete["paired"]) == 6
    assert complete["reserved"] == sum(counts.values()) <= 640
    assert len(complete["runs"]["bge/bge"]["cases"]) == 40
    assert complete["runs"]["bge/bge"]["summary"]["rate_limited"] == {"embeddings": 3}
    # The same wording can occur under different policy scopes.
    assert [(owner, question) for mode, owner, question in evaluated if mode == "bge/bge"] == [
        (c.context, c.text) for c in rag.CASES[24:]
    ]
    assert complete["runs"]["bge/bge"]["cases"][:24] == bge["rows"]
    assert not any(embed == "qwen3" for embed, rank, query in (counts - prev))
    assert complete["runs"]["qwen3/qwen3"] == partial["runs"]["qwen3/qwen3"]
    assert json.loads((tmp_path / "partial.json").read_text()) == partial
    with pytest.raises(SystemExit, match="completed"):
        run("new.json", "--resume")


def test_budget_runs_out_before_an_extra_paid_attempt(clock):
    cloud = simulated_model(lambda req: httpx.Response(429))
    cloud.trial.ceiling = 2
    try:
        with pytest.raises(RuntimeError, match="HTTP 429"):
            rag.evaluate(rag.corpus(), cloud)
    finally:
        cloud.close()
    assert cloud.trial.state["reserved"] == cloud.calls["embeddings"] == 2
    assert clock == [10]


def test_interruption_during_a_case_is_not_a_completed_answer(tmp_path, clock):
    path = tmp_path / "progress.json"
    config = {"signature": {"version": 1}, "ceiling": 160}
    calls = 0

    def interrupt(req):
        nonlocal calls
        calls += 1
        # Flat scores give two passes for staff. Interrupt manager before rerank returns.
        if calls == 6:
            raise KeyboardInterrupt()
        return success(req)

    cloud = simulated_model(interrupt)
    cloud.trial = control.Trial(path, resume=False, **config)
    try:
        with pytest.raises(KeyboardInterrupt):
            rag.evaluate(rag.corpus(), cloud)
    finally:
        cloud.close()
    state = json.loads(path.read_text())
    assert state["reserved"] == 6
    profile = state["profiles"]["bge/bge"]
    assert [row["id"] for row in profile["rows"]] == ["staff"]
    assert len(profile["timings"]["embeddings"]) == profile["requests"]["embeddings"] == 2
    recovered = simulated_model(success)
    recovered.trial = control.Trial(path, resume=True, **config)
    try:
        result = rag.evaluate(rag.corpus(), recovered)
    finally:
        recovered.close()
    assert len(result["cases"]) == 40
    assert result["cases"][0] == profile["rows"][0]
    assert sum(result["summary"]["requests"].values()) + 2 == recovered.trial.state["reserved"]
