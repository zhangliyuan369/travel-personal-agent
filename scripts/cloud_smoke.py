"""Restart the API against the disposable services created by cloud_check.sh only."""

import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psycopg
import redis
from travel.preferences import PreferenceCache


@contextmanager
def serve(config):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "travel.main:from_env",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
            "--no-proxy-headers",
            "--log-level",
            "warning",
        ],
        env=config,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15
        ) as c:
            for _ in range(240):
                if process.poll() is not None:
                    raise RuntimeError("API exited during startup")
                try:
                    if c.get("/healthz").status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError("API did not become healthy")
            assert c.get("/api/v1/preferences").status_code == 401
            c.headers["Authorization"] = "Bearer " + config["TRAVEL_TOKEN"]
            yield c
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def verify(directory):
    config = {
        "PATH": os.environ["PATH"],
        "TRAVEL_TOKEN": secrets.token_hex(32),
        "TRAVEL_DB": str(Path(directory) / "journal.sqlite3"),
        "TRAVEL_POSTGRES_DSN": os.environ["TRAVEL_TEST_POSTGRES_DSN"],
        "TRAVEL_REDIS_URL": os.environ["TRAVEL_TEST_REDIS_URL"],
        "TRAVEL_BGE_DIR": os.environ["TRAVEL_TEST_BGE_DIR"],
    }
    preferences = "/api/v1/preferences"
    plans = "/api/v1/plans"
    payload = {
        "session_id": "smoke",
        "message": "预算315元，住1晚，其他费用合计0元，春汀每晚315元，看看预算够不够",
    }
    headers = {"Idempotency-Key": "smoke-plan"}
    with serve(config) as c:
        assert c.get(preferences).json()["version"] == 0
        saved = (
            c.put(
                preferences,
                headers={"Idempotency-Key": "smoke-pref"},
                json={"hotel": "春汀", "expected_version": 0},
            )
            .raise_for_status()
            .json()
        )
        assert saved == c.get(preferences).json() == {"hotel": "春汀", "version": 1}
        with psycopg.connect(config["TRAVEL_POSTGRES_DSN"]) as db:
            generation, hotel = db.execute(
                "SELECT generation,hotel FROM travel_preferences WHERE owner=%s", ("local",)
            ).fetchone()
            assert hotel == "春汀"
        cache = redis.Redis.from_url(config["TRAVEL_REDIS_URL"])
        cache_key = PreferenceCache.key(generation)
        assert cache.ttl(cache_key) > 0
        assert cache.delete(cache_key) == 1
        plan = c.post(plans, headers=headers, json=payload).raise_for_status().json()
        assert plan["status"] == "SUCCEEDED"
    with serve(config) as c:
        assert c.get(preferences).json() == saved
        assert cache.ttl(cache_key) > 0
        assert c.get(f"{plans}/{plan['run_id']}").json() == plan
        assert c.post(plans, headers=headers, json=payload).json() == plan
        result = (
            c.post(
                "/api/v1/skills/policy_query",
                json={"city": "杭州", "as_of": "2026-12-21", "question": "住宿上限是多少"},
            )
            .raise_for_status()
            .json()["result"]
        )
        assert (
            result["nightly_cap"] == "400"
            and "rrf" in result["mode"]
            and not result["degraded"]
        )
        cache.close()
    print(
        "Uvicorn restart, auth, PostgreSQL, Redis refill, receipt replay and hybrid retrieval passed"
    )


if __name__ == "__main__":
    if os.getenv("TRAVEL_DISPOSABLE_STACK") != "1":
        raise SystemExit("Run via scripts/cloud_check.sh on isolated services")
    with TemporaryDirectory() as folder:
        verify(folder)
