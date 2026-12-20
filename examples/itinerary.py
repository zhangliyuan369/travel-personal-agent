"""Run the Hangzhou example in isolation. No model, route API or persistent user data."""

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
from travel.main import create_app


def demo(client):
    session = uuid4().hex
    revision = {}
    turns = [
        (
            "2026-12-21从北京去杭州出差三天，第二天下午两点到四点开会，有空去趟西湖",
            "WAITING_INPUT",
        ),
        ("会议地点是会展中心，第二天16:00-17:20必去西湖60分钟", "WAITING_INPUT"),
        ("会展中心到西湖通勤30分钟", "FAILED"),
        ("第二天16:00-18:00必去西湖60分钟", "SUCCEEDED"),
    ]
    for message, expected in turns:
        response = client.post(
            "/api/v1/plans",
            headers={"Idempotency-Key": uuid4().hex},
            json={"session_id": session, "message": message, **revision},
        )
        receipt = response.raise_for_status().json()
        print(
            f"\n第{receipt['version']}轮 · {receipt['status']}\n{message}\n{receipt['answer']}"
        )
        assert receipt["status"] == expected
        revision = {"run_id": receipt["run_id"], "expected_version": receipt["version"]}
    saved = client.get("/api/v1/plans/" + revision["run_id"]).raise_for_status().json()
    assert saved == receipt
    meeting, lake = saved["tasks"][0]["result"]["visits"]
    assert (meeting["start"], meeting["end"]) == ("14:00", "16:00")
    assert (lake["start"], lake["end"], lake["travel_before"]) == ("16:30", "17:30", 30)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        app = create_app(Path(folder) / "demo.sqlite3", {"demo": "example"})
        with TestClient(app, headers={"Authorization": "Bearer demo"}) as client:
            demo(client)
