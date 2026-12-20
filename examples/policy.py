"""Four local HTTP turns using fictional policies and prices."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
from travel.main import create_app
from travel.policy import PolicyService


def demo(client):
    session = uuid4().hex
    revision = {}
    turns = [
        "杭州出差住亚朵每晚480元，按照公司差旅政策能报销吗？如果超标，有没有其他合适的酒店？",
        "2026-12-21，住两晚",
        "预算3000元，非住宿费用合计1500元，比较亚朵和全季的住宿费用，全季每晚380元，看看预算够不够，这次住亚朵",
        "改去青岛，亚朵每晚480元，全季每晚380元，非住宿费用合计1500元",
    ]
    for i, message in enumerate(turns, 1):
        response = client.post(
            "/api/v1/plans",
            headers={"Idempotency-Key": uuid4().hex},
            json={"session_id": session, "message": message, **revision},
        )
        receipt = response.raise_for_status().json()
        print(f"\n第{i}轮 · {receipt['status']}\n{message}\n{receipt['answer']}")
        revision = {"run_id": receipt["run_id"], "expected_version": receipt["version"]}
        policy = next(task for task in receipt["tasks"] if task["skill"] == "policy_query")
        if i == 1:
            assert policy["missing"] == ["departure"]
        else:
            result = policy["result"]
            print(f"检索方式 {result['mode']}，检索 {result['searches']} 次")
            if os.getenv("TRAVEL_BGE_DIR"):
                assert "rrf" in result["mode"] and not result["degraded"]
        if i == 2:
            assert {c["section"] for c in result["citations"]} == {"H01", "A02"}
            assert "160.00" in result["answer"]
        if i == 3:
            assert receipt["hotel_choice"]["recommended"] == "全季"
        if i == 4:
            assert policy["error"] == "insufficient_evidence"
            assert receipt["hotel_choice"]["recommended"] is None
            assert "2460.00" in receipt["answer"]
    assert (
        client.get("/api/v1/plans/" + revision["run_id"]).raise_for_status().json() == receipt
    )


if __name__ == "__main__":
    models = None
    if model_dir := os.getenv("TRAVEL_BGE_DIR"):
        from travel.bge import BGE

        models = BGE(Path(model_dir))
    with TemporaryDirectory() as folder:
        app = create_app(
            Path(folder) / "demo.sqlite3",
            {"demo": "example"},
            policies=PolicyService(models=models),
        )
        with TestClient(app, headers={"Authorization": "Bearer demo"}) as client:
            demo(client)
