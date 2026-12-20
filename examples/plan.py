"""Run four real turns against a local server. Hotel prices are user-provided examples."""

import os
from uuid import uuid4

import httpx


def main():
    token = os.environ.get("TRAVEL_TOKEN")
    if not token:
        raise SystemExit("请在当前终端设置和本地服务一致的 TRAVEL_TOKEN。")
    session = str(uuid4())
    messages = [
        "明天从北京去杭州出差三天，预算3000元，帮我查一下天气，比较亚朵和全季的住宿费用，再看看预算够不够。",
        "省份浙江，住2晚，非住宿费用合计1500元，亚朵每晚480元",
        "全季每晚380元，住宿标准每晚400元",
        "预算改成2200元",
    ]
    with httpx.Client(
        base_url="http://127.0.0.1:8000/api/v1/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=45,
        trust_env=False,
    ) as client:
        revision = {}
        for message in messages:
            response = client.post(
                "plans",
                json={"session_id": session, "message": message, **revision},
                headers={"Idempotency-Key": str(uuid4())},
            )
            response.raise_for_status()
            plan = response.json()
            revision = {"run_id": plan["run_id"], "expected_version": plan["version"]}
            print(f"\n第 {plan['version']} 轮 · {plan['status']}\n{message}\n{plan['answer']}")
            print(f"任务执行耗时 {plan['execution_ms']} ms")
            for task in plan["tasks"]:
                reused = "（复用）" if task["reused"] else ""
                dependencies = ", ".join(task["depends_on"]) or "无"
                print(
                    f"  {task['skill']}  {task['status']}{reused}  依赖 {dependencies}  "
                    f"调用 {task['attempts']} 次  开始 +{task['start_ms']} ms  "
                    f"耗时 {task['duration_ms']} ms"
                )
        print(f"\n查询结果 GET /api/v1/plans/{revision['run_id']}")


if __name__ == "__main__":
    main()
