"""Preflight, receipt consistency, real SDK dispatch and optional disposable services."""

import ast
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from travel.extraction import AgentScopeExtractor
from travel.main import create_app
from travel.preferences import Preferences

from scripts import verify_release as probe

DSN = os.getenv("TRAVEL_TEST_POSTGRES_DSN")
CACHE = os.getenv("TRAVEL_TEST_REDIS_URL")
AUTH = {"Authorization": "Bearer test-only"}


def config():
    settings = dict.fromkeys(
        [
            "TRAVEL_TOKEN",
            "TRAVEL_MODEL",
            "TRAVEL_MODEL_KEY",
            "TRAVEL_POSTGRES_DSN",
            "TRAVEL_REDIS_URL",
            "LANGFUSE_BASE_URL",
            "LANGFUSE_PROJECT_ID",
            "LANGFUSE_SECRET_KEY",
            "AMAP_WEB_KEY",
            "TAVILY_API_KEY",
            "SILICONFLOW_API_KEY",
        ],
        "private-marker",
    )
    return dict(
        settings,
        TRAVEL_AUTH_MODE="legacy",
        TRAVEL_JOURNAL_BACKEND="sqlite",
        TRAVEL_WEATHER_PROVIDER="amap",
        TRAVEL_RAG_PROFILE="bge",
        TRAVEL_TRACING="1",
    )


@pytest.mark.parametrize("profile", ["bge", "qwen3"])
def test_check_live_uses_host_syntax_and_no_values(capsys, profile):
    ast.parse(Path(probe.__file__).read_text(encoding="utf-8"), feature_version=(3, 6))
    probe.check_config({**config(), "TRAVEL_RAG_PROFILE": profile}, "legacy/sqlite")
    output = capsys.readouterr().out
    assert "sqlite" in output and "private-marker" not in output


@pytest.mark.parametrize(
    "active,patch",
    [
        ("legacy/postgres", {}),
        ("other", {}),
        ("legacy/sqlite", {"TRAVEL_ACCOUNTS": "[]"}),
        ("legacy/sqlite", {"SILICONFLOW_API_KEY": ""}),
        ("legacy/sqlite", {"TRAVEL_RAG_PROFILE": "unknown"}),
        ("legacy/sqlite", {"TRAVEL_TRACING": "0"}),
        ("legacy/sqlite", {"TRAVEL_WEATHER_PROVIDER": "auto"}),
    ],
)
def test_stop_before_rollout(active, patch):
    with pytest.raises(SystemExit) as error:
        probe.check_config({**config(), **patch}, active)
    assert "private-marker" not in str(error.value)


def test_reject_unrequested_calls_and_accounts(monkeypatch):
    monkeypatch.setenv("TRAVEL_AUTH_MODE", "accounts")
    for args in ([], ["--state"], ["--tool"]):
        with pytest.raises(SystemExit):
            probe.main(args)


def test_cache_cleanup_even_when_ttl_is_missing():
    cache = Mock()
    cache.key.side_effect = lambda name: "prefix:" + name
    cache.get.return_value = "sample"
    cache.client.exists.return_value = False
    cache.client.ttl.return_value = -1
    with pytest.raises(SystemExit, match="有效期"):
        probe.probe_cache(cache, "sample", 300)
    name = cache.put.call_args.args[0]
    assert name.startswith("probe-")
    cache.discard.assert_called_once_with(name)


def test_receipts_match_actual_sqlite_and_reject_wrong_store(tmp_path):
    path = tmp_path / "run.db"
    env = {"TRAVEL_DB": str(path), "TRAVEL_JOURNAL_BACKEND": "sqlite"}
    with TestClient(create_app(path, {"test-only": "local"}), headers=AUTH) as api:
        probe.verify_state(api, env)
        wrong = tmp_path / "missing.db"
        with pytest.raises(sqlite3.OperationalError):
            probe.journal_rows({**env, "TRAVEL_DB": str(wrong)}, "absent")
        assert not wrong.exists()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM plan_turns").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM travel_preferences").fetchone() == (0,)


def test_readback_must_correspond_to_persisted_data(tmp_path, monkeypatch):
    path = tmp_path / "run.db"
    monkeypatch.setattr(probe, "journal_rows", lambda *_: [])
    with (
        TestClient(create_app(path, {"test-only": "local"}), headers=AUTH) as api,
        pytest.raises(SystemExit, match="任务库"),
    ):
        probe.verify_state(api, {})


@pytest.mark.skipif(not (DSN and CACHE), reason="requires disposable PostgreSQL and Redis")
def test_real_cache_and_postgres_receipts(tmp_path):
    path = tmp_path / "unused.db"
    env = {
        "TRAVEL_JOURNAL_BACKEND": "postgres",
        "TRAVEL_POSTGRES_DSN": DSN,
        "TRAVEL_REDIS_URL": CACHE,
    }
    app = create_app(
        path, {"test-only": "local"}, journal_dsn=DSN, preferences=Preferences(path, DSN, CACHE)
    )
    with TestClient(app, headers=AUTH) as api:
        probe.storage_dependencies(env)
        probe.verify_state(api, env)
    assert not path.exists()


def test_ask_via_sdk_with_stubbed_model(tmp_path, monkeypatch):
    pytest.importorskip("agentscope")
    from openai.types.chat import ChatCompletion

    arguments = {
        "limit": 3000,
        "nights": 2,
        "other_total": 1500,
        "hotels": [{"name": "亚朵", "nightly": 480}],
    }
    block = {
        "id": "call",
        "type": "function",
        "function": {"name": "budget_estimate", "arguments": json.dumps(arguments)},
    }
    answer = ChatCompletion.model_validate(
        {
            "id": "req",
            "created": 1,
            "model": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "tool_calls": [block]},
                }
            ],
        }
    )
    ext = AgentScopeExtractor("test", "test-only", "http://127.0.0.1:1/v1")
    generate = AsyncMock(return_value=answer)
    monkeypatch.setattr(ext.model.client.chat.completions, "create", generate)
    app = create_app(tmp_path / "db", {"test-only": "local"}, extractor=ext)
    with TestClient(app, headers=AUTH) as api:
        probe.verify_tool(api)
    generate.assert_awaited_once()


def test_reject_wrong_selected_tool():
    api = Mock()
    api.post.return_value.raise_for_status.return_value.json.return_value = {
        "skill": "trip_compare"
    }
    with pytest.raises(SystemExit, match="未选择"):
        probe.verify_tool(api)


@pytest.mark.skipif(os.name != "posix", reason="Linux deployment process smoke test")
def test_committed_replay_after_process_restart(tmp_path):
    from uuid import uuid4

    from travel import __file__ as installed

    from scripts.cloud_smoke import serve

    config = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(Path(installed).resolve().parents[1]),
        "TRAVEL_TOKEN": uuid4().hex,
        "TRAVEL_DB": str(tmp_path / "restart.db"),
    }
    body = {
        "session_id": "restart",
        "updates": {
            "intents": ["budget_estimate"],
            "budget": {
                "limit": 3000,
                "nights": 2,
                "other_total": 1500,
                "hotels": [{"name": "亚朵", "nightly": 480}],
            },
        },
    }
    headers = {"Idempotency-Key": "restart-test"}
    with serve(config) as api:
        old = api.post("/api/v1/plans", json=body, headers=headers).raise_for_status().json()
        assert old["status"] == "SUCCEEDED"
    with serve(config) as api:
        assert api.get("/api/v1/plans/" + old["run_id"]).raise_for_status().json() == old
        assert (
            api.post("/api/v1/plans", json=body, headers=headers).raise_for_status().json()
            == old
        )
    with closing(sqlite3.connect(config["TRAVEL_DB"])) as db:
        assert db.execute("SELECT count(*) FROM plan_turns").fetchone() == (1,)


@pytest.mark.skipif(os.name != "posix", reason="Linux deployment wrapper")
@pytest.mark.parametrize("journal,should_pass", [("sqlite", True), ("postgres", False)])
def test_wrapper_checks_active_backend_before_up(tmp_path, journal, should_pass):
    import shutil
    import subprocess

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for filename in ("deploy.sh", "verify_release.py"):
        shutil.copy(Path(probe.__file__).parent / filename, scripts / filename)
    envfile = tmp_path / ".env.cloud"
    envfile.write_text("MARKER=private-marker\n")
    manifest = {"services": {"api": {"environment": config()}}}
    (tmp_path / "fixture.json").write_text(json.dumps(manifest))
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
set -eu
case "$*" in
  *"config --quiet") exit 0 ;;
  *"exec -T api python -c "*) TRAVEL_JOURNAL_BACKEND="$ACTIVE" python3 -c "${!#}" ;;
  *"config --format json") cat fixture.json ;;
  *) exit 15 ;;
esac
""")
    docker.chmod(0o700)
    result = subprocess.run(
        ["bash", "scripts/deploy.sh", "check-live"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "TRAVEL_JOURNAL_BACKEND": "discard-me",
            "ACTIVE": journal,
        },
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) == should_pass
    if not should_pass:
        assert "任务库将改变" in result.stderr
    assert "private-marker" not in result.stderr + result.stdout
    assert envfile.read_text() == "MARKER=private-marker\n"
