"""Exercise hotel memory with isolated data and no external model or weather calls."""

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
from travel.main import create_app


def demo(client):
    def submit(text, session, previous=None):
        body = {"session_id": session, "message": text}
        if previous:
            body.update(run_id=previous["run_id"], expected_version=previous["version"])
        response = client.post(
            "/api/v1/plans", json=body, headers={"Idempotency-Key": uuid4().hex}
        )
        plan = response.raise_for_status().json()
        print(f"\n{session} · {text}\n{plan['answer']}")
        return plan

    assert client.get("/api/v1/preferences").raise_for_status().json()["version"] == 0
    profile = (
        client.put(
            "/api/v1/preferences",
            headers={"Idempotency-Key": uuid4().hex},
            json={"expected_version": 0, "message": "请记住，我以后出差优先住亚朵"},
        )
        .raise_for_status()
        .json()
    )
    print("保存长期偏好", profile)
    base = "去杭州出差三天，预算3000元，住2晚，非住宿费用合计1500元，比较亚朵和全季的住宿费用，亚朵每晚480元，全季每晚380元，酒店按之前的偏好"
    a = submit(base + "，住宿标准每晚500元", "S1")
    assert a["hotel_choice"]["recommended"] == "亚朵"
    b = submit("这次住全季", "S1", a)
    assert b["hotel_choice"]["recommended"] == "全季" and b["tasks"][0]["reused"]
    c = submit("还是住刚才那家", "S1")
    assert c["hotel_choice"]["preferred"] == "全季" and not c["trip"]["budget"]["hotels"]
    d = submit(base + "，住宿标准每晚400元", "S2")
    assert (
        d["hotel_choice"]["preferred"] == "亚朵" and d["hotel_choice"]["recommended"] == "全季"
    )
    assert client.get("/api/v1/preferences").raise_for_status().json() == profile
    print("\n重新读取长期偏好，仍为亚朵。")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        app = create_app(Path(folder) / "demo.sqlite3", {"demo": "example"})
        with TestClient(app, headers={"Authorization": "Bearer demo"}) as http:
            demo(http)
