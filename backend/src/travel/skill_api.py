"""Stateless skill endpoints. No database or chat history access."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field

from .budget import StrictModel
from .extraction import AgentScopeExtractor
from .registry import Registry, SkillFailure
from .runtime_policy import ExecutionBudget
from .telemetry import metadata


class Question(StrictModel):
    message: str = Field(min_length=1, max_length=5000)


def skill_router(registry: Registry, authenticate, policy, extractor) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["只读技能"])
    Owner = Annotated[str, Depends(authenticate)]

    @router.get("/skills")
    async def catalog(owner: Owner):
        return [
            {
                "name": s.name,
                "description": s.description,
                "timeout_s": s.timeout,
                "input": s.inputs.model_json_schema(),
                "output": s.outputs.model_json_schema(mode="serialization"),
            }
            for s in registry.visible(policy(owner))
        ]

    async def execute(response, name, operation):
        budget = ExecutionBudget()
        with registry.tracing.span("travel.skills", "chain", root=True) as root:
            headers = {}
            if root.is_recording():
                headers["X-Trace-Id"] = f"{root.get_span_context().trace_id:032x}"
                response.headers.update(headers)
            metadata(root, route=name)
            try:
                value = await operation(budget)
            except SkillFailure as exc:
                metadata(root, outcome=exc.code)
                raise HTTPException(
                    exc.status, {"code": exc.code, "message": str(exc)}, headers=headers
                ) from None
            metadata(root, outcome=value["result"]["status"])
            return value

    @router.post("/skills/{name}")
    async def call(name: str, arguments: dict, owner: Owner, response: Response):
        async def invoke(budget):
            result = await registry.invoke(
                name, arguments, policy(owner), owner=owner, budget=budget
            )
            return {"skill": name, "result": result.model_dump(mode="json")}

        return await execute(response, "direct", invoke)

    @router.post("/ask")
    async def ask(question: Question, owner: Owner, response: Response):
        if not isinstance(extractor, AgentScopeExtractor):
            raise HTTPException(503, "未配置模型，请通过 /api/v1/skills 直接调用")
        from .toolkit import ask_one

        return await execute(
            response,
            "model",
            lambda budget: ask_one(
                extractor.model,
                registry,
                policy(owner),
                question.message,
                budget,
            ),
        )

    return router
