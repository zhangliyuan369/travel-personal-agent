"""Owner-scoped control-plane endpoints for durable executions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from .durable_store import DurableStore
from .execution import ExecutionConflict


def execution_router(store: DurableStore | None, authenticate) -> APIRouter:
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

    @router.get("/{run_id}")
    def status(run_id: UUID, owner: Owner):
        _, run = owned(run_id, owner)
        return run.model_dump(mode="json")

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
