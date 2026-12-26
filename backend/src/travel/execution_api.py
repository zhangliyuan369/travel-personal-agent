"""Owner-scoped control-plane endpoints for durable executions."""

import asyncio
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse

from .durable_store import DurableStore
from .execution import ExecutionConflict
from .execution_manager import ExecutionManager
from .planning import PlanTurn
from .runs import Conflict, StorageUnavailable


def execution_router(
    store: DurableStore | None,
    authenticate,
    manager: ExecutionManager | None = None,
    policy=None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/executions", tags=["可恢复执行"])
    Owner = Annotated[str, Depends(authenticate)]

    def required_store() -> DurableStore:
        if store is None:
            raise HTTPException(503, "durable execution 未启用")
        return store

    def owned(run_id: UUID, owner: str):
        durable = required_store()
        try:
            run = durable.get(run_id)
        except KeyError:
            raise HTTPException(404, "未找到执行任务") from None
        if run.owner != owner:
            raise HTTPException(404, "未找到执行任务")
        return durable, run

    @router.post("")
    async def submit(
        turn: PlanTurn,
        owner: Owner,
        key: Annotated[
            str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
        ],
    ):
        if manager is None or policy is None:
            raise HTTPException(503, "durable execution 未启用")
        try:
            return await manager.submit(owner, key, turn, policy(owner))
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except StorageUnavailable:
            raise HTTPException(503, "执行存储暂不可用") from None

    @router.get("/{run_id}")
    def status(run_id: UUID, owner: Owner):
        durable, run = owned(run_id, owner)
        payload = run.model_dump(mode="json")
        payload["checkpoints"] = {
            node_id: checkpoint.model_dump(mode="json")
            for node_id, checkpoint in durable.checkpoints(run_id).items()
        }
        return payload

    @router.get("/{run_id}/events")
    def events(run_id: UUID, owner: Owner, after: int = 0):
        durable, _ = owned(run_id, owner)
        if after < 0:
            raise HTTPException(422, "after 必须是非负整数")
        return {
            "run_id": str(run_id),
            "after": after,
            "events": [event.model_dump(mode="json") for event in durable.events(run_id, after)],
        }

    @router.get("/{run_id}/events/stream")
    async def event_stream(run_id: UUID, owner: Owner, after: int = 0):
        durable, _ = owned(run_id, owner)
        if after < 0:
            raise HTTPException(422, "after 必须是非负整数")

        async def generate():
            cursor = after
            for _ in range(240):
                events = await asyncio.to_thread(durable.events, run_id, cursor)
                for event in events:
                    cursor = event.seq
                    payload = json.dumps(event.model_dump(mode="json"), ensure_ascii=False)
                    yield f"id: {cursor}\nevent: execution\ndata: {payload}\n\n"
                state = await asyncio.to_thread(durable.get, run_id)
                if state.status in {"DONE", "REVIEW", "CANCELLED", "WAITING"}:
                    payload = json.dumps({"status": state.status}, ensure_ascii=False)
                    yield f"event: done\ndata: {payload}\n\n"
                    return
                await asyncio.sleep(0.25)
            yield "event: timeout\ndata: {}\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    @router.post("/{run_id}/cancel")
    def cancel(run_id: UUID, owner: Owner):
        durable, _ = owned(run_id, owner)
        try:
            durable.cancel(run_id, actor=owner, owner=owner)
        except KeyError:
            raise HTTPException(404, "未找到执行任务") from None
        except ExecutionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        return {"run_id": str(run_id), "status": "CANCELLED"}

    return router
