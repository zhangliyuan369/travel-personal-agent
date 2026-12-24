"""Explicit release probes. Only --check runs on the host (Python 3.6+)."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def check_config(env, active):
    # Only output fixed labels and validated enums. The input includes secret values.
    journal = env.get("TRAVEL_JOURNAL_BACKEND", "sqlite")
    require(journal in ("sqlite", "postgres"), "任务库类型未知。")
    require(
        active == "legacy/" + journal
        and env.get("TRAVEL_AUTH_MODE") == "legacy"
        and not env.get("TRAVEL_ACCOUNTS"),
        "当前或拟部署的鉴权模式不是单用户，或任务库将改变。请单独核对迁移计划。",
    )
    required = (
        "TRAVEL_TOKEN",
        "TRAVEL_POSTGRES_DSN",
        "TRAVEL_REDIS_URL",
        "TRAVEL_MODEL",
        "TRAVEL_MODEL_KEY",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_PROJECT_ID",
        "LANGFUSE_SECRET_KEY",
        "AMAP_WEB_KEY",
        "TAVILY_API_KEY",
        "SILICONFLOW_API_KEY",
    )
    missing = [key for key in required if not env.get(key, "").strip()]
    require(not missing, "缺少验收配置 " + ", ".join(missing))
    require(
        env.get("TRAVEL_WEATHER_PROVIDER") == "amap"
        and env.get("TRAVEL_RAG_PROFILE") == "bge"
        and env.get("TRAVEL_TRACING") == "1",
        "验收要求高德天气、BGE-M3 与 BGE-Reranker-v2-M3 以及追踪开关。",
    )
    print("单用户验收配置齐全，任务库 " + journal + "。尚未验证凭据或外部服务。")


def probe_cache(cache, sample, ttl):
    # Never reference an actual profile's generation or change its preference.
    generation = "probe-" + uuid4().hex
    key = cache.key(generation)
    require(not cache.client.exists(key), "临时缓存键冲突。")
    try:
        cache.put(generation, sample)
        require(cache.get(generation) == sample, "偏好缓存未读回测试值。")
        require(0 < cache.client.ttl(key) <= ttl, "偏好缓存有效期异常。")
    finally:
        cache.discard(generation)
    require(not cache.client.exists(key), "临时缓存未清理。")


def storage_dependencies(env):
    import psycopg
    from travel.preferences import TTL, PreferenceCache, Profile

    with psycopg.connect(env["TRAVEL_POSTGRES_DSN"], connect_timeout=5) as db:
        db.execute("SET TRANSACTION READ ONLY")
        db.execute("SET LOCAL statement_timeout = '5s'")
        db.execute("SELECT version, generation FROM travel_preferences LIMIT 0")
    cache = PreferenceCache(env["TRAVEL_REDIS_URL"])
    with closing(cache.client):
        probe_cache(cache, Profile(version=1, hotel="验收样例"), TTL)
    print("偏好表可读，Redis 独立测试键读写、有效期和清理通过。")


def journal_rows(env, run_id):
    if env["TRAVEL_JOURNAL_BACKEND"] == "postgres":
        import psycopg

        with psycopg.connect(env["TRAVEL_POSTGRES_DSN"], connect_timeout=5) as db:
            db.execute("SET TRANSACTION READ ONLY")
            db.execute("SET LOCAL statement_timeout = '5s'")
            return db.execute(
                "SELECT version, request_key, receipt FROM travel_plan_turns "
                "WHERE owner = %s AND run_id = %s ORDER BY version",
                ("local", run_id),
            ).fetchall()
    path = Path(env["TRAVEL_DB"]).absolute().as_uri()
    with closing(sqlite3.connect(path + "?mode=ro", uri=True, timeout=5)) as db:
        return db.execute(
            "SELECT version, request_key, receipt FROM plan_turns "
            "WHERE owner = ? AND run_id = ? ORDER BY version",
            ("local", run_id),
        ).fetchall()


def check_cost(result, balance):
    require(result["status"] == "SUCCEEDED", "预算技能未成功。")
    (option,) = result["options"]
    require(
        option["name"] == "亚朵"
        and Decimal(option["lodging"]) == 960
        and Decimal(option["total"]) == 2460
        and Decimal(option["balance"]) == balance
        and option["within_budget"] is (balance >= 0),
        "预算结果与合成样例不符。",
    )


def verify_tool(api):
    result = (
        api.post(
            "/api/v1/ask",
            json={
                "message": "帮我核算总预算3000元，住2晚，亚朵每晚480元，非住宿费用合计1500元。"
            },
        )
        .raise_for_status()
        .json()
    )
    require(result["skill"] == "budget_estimate", "模型未选择预算技能。")
    check_cost(result["result"], 540)
    print("单工具选择及 AgentScope Toolkit 预算执行通过。")


def verify_state(api, env):
    session = "state-" + uuid4().hex
    path = "/api/v1/plans"
    keys = [uuid4().hex, uuid4().hex]

    def post(key, body):
        return api.post(path, headers={"Idempotency-Key": key}, json=body)

    first = {
        "session_id": session,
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
    one = post(keys[0], first).raise_for_status().json()
    run = str(UUID(one["run_id"]))
    edit = {
        "session_id": session,
        "run_id": run,
        "expected_version": 1,
        "updates": {"budget": {"limit": 2300}},
    }
    two = post(keys[1], edit).raise_for_status().json()
    for version, receipt, balance in [(1, one, 540), (2, two, -160)]:
        (task,) = receipt["tasks"]
        require(
            receipt["run_id"] == run
            and receipt["session_id"] == session
            and receipt["version"] == version
            and receipt["status"] == "SUCCEEDED"
            and task["skill"] == "budget_estimate"
            and task["attempts"] == 1
            and not task["reused"],
            "任务标识、版本或执行次数异常。",
        )
        check_cost(task["result"], balance)

    changed = dict(edit, updates={"budget": {"limit": 2200}})
    require(post(keys[0], first).raise_for_status().json() == one, "旧回执重放失败。")
    require(post(keys[1], edit).raise_for_status().json() == two, "新回执重放失败。")
    # The payload below has no expected_version, so only the key can conflict.
    different = dict(first, session_id="other-" + uuid4().hex)
    require(post(keys[0], different).status_code == 409, "同键异参未被拒绝。")
    require(post(uuid4().hex, changed).status_code == 409, "旧版本写入未被拒绝。")
    latest = api.get(path + "/" + run).raise_for_status().json()
    require(latest == two, "冲突后最新回执发生变化。")
    rows = journal_rows(env, run)
    require(
        [(v, k, json.loads(r)) for v, k, r in rows] == [(1, keys[0], one), (2, keys[1], two)],
        "任务库中的版本、请求键或实际回执不匹配。",
    )
    print("两轮预算、历史重放和两种 409 通过，核实任务库仅有两条对应回执。")


def main(args):
    if len(args) == 2 and args[0] == "--check":
        return check_config(json.load(sys.stdin)["services"]["api"]["environment"], args[1])
    require(args in (["--state"], ["--tool"]), "必须明确指定验收类型。")
    env = os.environ
    require(
        env.get("TRAVEL_AUTH_MODE", "legacy") == "legacy" and env.get("TRAVEL_TOKEN"),
        "仅支持单用户验收。",
    )
    import httpx

    if args == ["--state"]:
        require(env.get("TRAVEL_JOURNAL_BACKEND") in ("postgres", "sqlite"), "任务库未知。")
        storage_dependencies(env)
        print("本次验收任务库 " + env["TRAVEL_JOURNAL_BACKEND"])
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        timeout=35,
        trust_env=False,
        follow_redirects=False,
        headers={"Authorization": "Bearer " + env["TRAVEL_TOKEN"]},
    ) as api:
        if args == ["--state"]:
            verify_state(api, env)
        else:
            verify_tool(api)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:  # noqa: BLE001 - sanitize all driver errors at CLI boundary
        # Provider and database errors may include credentials or actual response bodies.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        suffix = " HTTP " + str(status) if type(status) is int else ""
        raise SystemExit("验收中止 " + type(exc).__name__ + suffix) from None
