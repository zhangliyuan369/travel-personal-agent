"""Run against the deployed single-user demo API. No raw responses or credentials in logs."""

import os
import sys
from datetime import date, timedelta
from uuid import uuid4

import httpx

PLANS = "/api/v1/plans"
BUDGET = {
    "limit": 3000,
    "nights": 2,
    "other_total": 1500,
    "hotels": [{"name": "示例酒店", "nightly": 480}],
}


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def post(api, path, body, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return api.post(path, json=body, headers=headers).raise_for_status().json()


def plan(api, updates, previous=None):
    body = {"session_id": "check-" + uuid4().hex, "updates": updates}
    if previous:
        body.update(
            session_id=previous["session_id"],
            run_id=previous["run_id"],
            expected_version=previous["version"],
        )
    key = uuid4().hex
    result = post(api, PLANS, body, key)
    if result["status"] != "SUCCEEDED":
        details = ", ".join(
            f"{step.get('skill')}={step.get('status')}"
            + (f"({step.get('error')})" if step.get("error") else "")
            for step in result.get("tasks", [])
        )
        require(
            False,
            f"计划未完整执行，status={result.get('status')}，tasks=[{details}]。",
        )
    if previous:
        require(
            post(api, PLANS, body, key) == result
            and api.get(PLANS + "/" + result["run_id"]).raise_for_status().json() == result,
            "幂等重放或任务回读不一致。",
        )
    return result, {step["skill"]: step for step in result["tasks"]}


def weather_budget(api):
    first, steps = plan(
        api,
        {
            "intents": ["weather_query", "budget_estimate"],
            "city": "杭州",
            "region": "浙江",
            "budget": BUDGET,
        },
    )
    forecast = steps["weather_query"]["result"]
    dates = [date.fromisoformat(d["date_local"]) for d in forecast["days"]]
    require(
        forecast["source"].startswith("高德天气")
        and forecast["location"] in {"杭州", "杭州市"}
        and forecast["temperature_c"] is not None
        and len(dates) >= 3
        and all(day == dates[0] + timedelta(days=i) for i, day in enumerate(dates)),
        "未获得高德杭州实况和连续预报。",
    )
    (option,) = steps["budget_estimate"]["result"]["options"]
    require((option["total"], option["balance"]) == ("2460", "540"), "首轮金额不符。")
    print(f"高德杭州实况及 {len(dates)} 天预报通过，首轮结余 540 元。")
    second, steps = plan(api, {"budget": {"limit": 2300}}, first)
    weather = steps["weather_query"]
    cost = steps["budget_estimate"]
    (option,) = cost["result"]["options"]
    require(
        second["run_id"] == first["run_id"]
        and second["version"] == first["version"] + 1
        and weather["reused"]
        and weather["attempts"] == 0
        and weather["result"] == forecast
        and not cost["reused"]
        and option["total"] == "2460"
        and option["balance"] == "-160"
        and option["within_budget"] is False,
        "预算重算或天气复用不符合预期。",
    )
    print("预算改为 2300 元后超支 160 元，天气复用、幂等重放和回读通过。")


MODES = {"bge": "bge_m3+bm25+rrf+reranker", "qwen3": "qwen3+bm25+rrf+reranker"}


def policy_budget(api, profile="bge"):
    _, steps = plan(
        api,
        {
            "intents": ["policy_query", "budget_estimate"],
            "city": "杭州",
            "departure": "2026-12-21",
            "policy_question": "住宿上限是多少",
            "budget": BUDGET,
        },
    )
    policy = steps["policy_query"]["result"]
    require(
        policy["degraded"] is False and policy["mode"] == MODES[profile],
        "检索已降级或模型组合不符，未通过云端检索验收。",
    )
    require(
        policy["example"]
        and policy["nightly_cap"] == "400"
        and any(
            c["section"] == "H01" and c["version"] == "2026-B" and "400 元" in c["text"]
            for c in policy["citations"]
        ),
        "示例政策限额或引用版本不符。",
    )
    cost = steps["budget_estimate"]
    (option,) = cost["result"]["options"]
    require(
        cost["depends_on"] == ["policy_query"]
        and option["lodging_excess"] == "160"
        and option["within_budget"] is True,
        "未正确区分总预算和政策限额。",
    )
    print(f"{profile} 混合检索和重排通过，示例政策 H01 每晚 400 元，两晚超标 160 元。")


def skill(api, name, **body):
    return post(api, "/api/v1/skills/" + name, body)["result"]


def maps(api):
    args = {"city": "杭州", "origin": "杭州东站", "destination": "杭州西站"}
    route = skill(api, "driving_route", **args)
    if route["status"] == "WAITING_INPUT":
        for side, rows in [("origin", "starts"), ("destination", "ends")]:
            matches = [p for p in route[rows] if p["name"].startswith(args[side])]
            require(matches, "未找到杭州东站或杭州西站候选，未完成路线验证。")
            args[side + "_id"] = matches[0]["id"]
        route = skill(api, "driving_route", **args)
    require(
        route["status"] == "SUCCEEDED"
        and route["source"] == "高德地图"
        and route["distance_m"] > 0
        and route["transfer"]["minutes"] > 0
        and route["starts"][0]["name"].startswith("杭州东站")
        and route["ends"][0]["name"].startswith("杭州西站"),
        "高德驾车结果不完整。",
    )
    print("高德地点匹配及驾车耗时通过。")


def web(api):
    result = skill(api, "web_search", query="杭州西湖景区 官网")
    require(
        result["status"] == "SUCCEEDED"
        and result["source"] == "Tavily"
        and result["results"]
        and all(item["url"].startswith("https://") for item in result["results"]),
        "Tavily 未返回可用的 HTTPS 来源。",
    )
    print("Tavily 公开搜索通过。")


def verify(api, profile="bge"):
    for name, check in [
        ("天气与预算", weather_budget),
        ("政策与预算", lambda api: policy_budget(api, profile)),
        ("高德路线", maps),
        ("公开搜索", web),
    ]:
        print("正在验收", name, flush=True)
        try:
            check(api)
        except httpx.HTTPStatusError as exc:
            raise SystemExit(f"{name} HTTP {exc.response.status_code}") from None
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            raise SystemExit(f"{name} 未通过，错误类型 {type(exc).__name__}") from None


def main():
    require(sys.argv[1:] == ["--live"], "真实验收可能计费，需指定 --live。")
    require(
        os.getenv("TRAVEL_AUTH_MODE", "legacy") == "legacy" and os.getenv("TRAVEL_TOKEN"),
        "此验收仅适用于默认单用户示例部署。",
    )
    require(
        os.getenv("TRAVEL_WEATHER_PROVIDER") == "amap"
        and os.getenv("TRAVEL_RAG_PROFILE") in MODES
        and all(
            os.getenv(k) for k in ("SILICONFLOW_API_KEY", "AMAP_WEB_KEY", "TAVILY_API_KEY")
        ),
        "容器尚未加载高德天气、硅基流动检索或 Tavily 配置。",
    )
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        timeout=35,
        trust_env=False,
        follow_redirects=False,
        headers={"Authorization": "Bearer " + os.environ["TRAVEL_TOKEN"]},
    ) as api:
        verify(api, os.environ["TRAVEL_RAG_PROFILE"])


if __name__ == "__main__":
    main()
