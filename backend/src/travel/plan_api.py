"""Versioned multi-intent runs kept separate from legacy budget receipts."""

import sqlite3
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from .extraction import UnsupportedInput
from .planning import Forbidden, Plan, Planner, PlanTurn
from .runs import Conflict, NotFound, StorageUnavailable
from .runtime import ModelUnavailable


def plan_router(planner: Planner, authenticate, policy) -> APIRouter:
    router = APIRouter(prefix="/api/v1/plans", tags=["多意图差旅任务"])
    Owner = Annotated[str, Depends(authenticate)]

    @router.get("/{run_id}")
    def latest(run_id: UUID, owner: Owner) -> Plan:
        try:
            return planner.latest(owner, run_id, policy(owner))
        except (Forbidden, NotFound):
            raise HTTPException(404, "未找到任务") from None
        except (sqlite3.OperationalError, StorageUnavailable):
            raise HTTPException(503, "存储暂不可用") from None

    @router.post("")
    async def submit(
        turn: PlanTurn,
        owner: Owner,
        response: Response,
        key: Annotated[
            str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
        ],
    ) -> Plan:
        headers = {}
        try:
            with planner.tracing.span("travel.plan", "chain", root=True) as root:
                if root.is_recording():
                    headers["X-Trace-Id"] = f"{root.get_span_context().trace_id:032x}"
                    response.headers.update(headers)
                return await planner.run(owner, key, turn, policy(owner), root)
        except UnsupportedInput:
            raise HTTPException(
                422,
                "请核对出行信息并明确查询天气、核算预算、比较酒店、查询政策或安排行程，也可提交 updates",
                headers=headers,
            ) from None
        except NotFound:
            raise HTTPException(404, "未找到任务", headers=headers) from None
        except Forbidden:
            raise HTTPException(403, "缺少任务所需权限", headers=headers) from None
        except Conflict as exc:
            raise HTTPException(409, str(exc), headers=headers) from None
        except TimeoutError:
            raise HTTPException(504, "意图解析超时", headers=headers) from None
        except ModelUnavailable:
            raise HTTPException(502, "意图解析暂不可用", headers=headers) from None
        except (sqlite3.OperationalError, StorageUnavailable):
            raise HTTPException(
                503, "存储暂不可用，请用原请求键重试", headers=headers
            ) from None

    return router
