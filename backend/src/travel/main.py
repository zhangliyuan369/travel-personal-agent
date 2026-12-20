"""FastAPI entry point. The structured path runs without network services."""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .extraction import AgentScopeExtractor, Extractor, UnsupportedInput
from .plan_api import plan_router
from .planning import Plan, Planner
from .policy import PolicyService
from .preferences import Preferences, preference_router
from .runs import Conflict, Journal, NotFound, Receipt, RunStore, Turn
from .runtime import BudgetRuntime, ModelUnavailable
from .skill_api import skill_router
from .skills import DEFAULT_ACCESS, build_registry
from .telemetry import Telemetry
from .telemetry import from_env as tracing_from_env
from .weather import OpenMeteo


def create_app(
    path: Path,
    identities: dict[str, str],
    extractor: Extractor | None = None,
    telemetry: Telemetry | None = None,
    *,
    preferences: Preferences | None = None,
    policies: PolicyService | None = None,
    grants: dict[str, frozenset[str]] | None = None,
    weather_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    if not identities or any(
        not key.strip() or not user.strip() for key, user in identities.items()
    ):
        raise ValueError("请设置 TRAVEL_TOKEN 和有效的服务端用户标识")
    tracing = telemetry or Telemetry()
    store = RunStore(path, tracing)
    runtime = BudgetRuntime(store, extractor, tracing)

    weather_client = httpx.AsyncClient(timeout=5, transport=weather_transport)
    policies = policies or PolicyService()
    registry = build_registry(tracing, OpenMeteo(weather_client), policies)

    plan_store = Journal(path, "plan_turns", Plan)
    profiles = preferences or Preferences(path)
    planner = Planner(plan_store, registry, extractor, preferences=profiles, policies=policies)

    def permissions(owner: str) -> frozenset[str]:
        allowed = DEFAULT_ACCESS if grants is None else frozenset(grants.get(owner, ()))
        return allowed if policies.scope(owner) else allowed - {"policy_query"}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            store.initialize()
            plan_store.initialize()
            await asyncio.to_thread(profiles.initialize)
            yield
        finally:
            try:
                if extractor:
                    await extractor.close()
            finally:
                await asyncio.to_thread(profiles.close)
                await weather_client.aclose()
                await asyncio.to_thread(tracing.shutdown)

    app = FastAPI(title="差旅助手", version="0.14.0", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    def authenticate(
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        user = identities.get(auth.credentials) if auth else None
        if not user:
            raise HTTPException(401, "无效凭证", headers={"WWW-Authenticate": "Bearer"})
        return user

    app.include_router(skill_router(registry, authenticate, permissions, extractor))

    app.include_router(preference_router(profiles, authenticate, permissions))
    app.include_router(plan_router(planner, authenticate, permissions))

    @app.get("/healthz")
    def health():
        return {
            "status": "ok",
            "text_extraction": extractor is not None,
            "tracing": tracing.provider is not None,
        }

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: UUID, owner: Annotated[str, Depends(authenticate)]) -> Receipt:
        if "budget_estimate" not in permissions(owner):
            raise HTTPException(403, "无预算核算权限")
        try:
            return store.latest(owner, run_id)
        except NotFound:
            raise HTTPException(404, "未找到任务") from None

    @app.post("/api/v1/chat")
    async def chat(
        turn: Turn,
        response: Response,
        owner: Annotated[str, Depends(authenticate)],
        key: Annotated[
            str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
        ],
    ) -> Receipt:
        if "budget_estimate" not in permissions(owner):
            raise HTTPException(403, "无预算核算权限")
        headers = {}
        try:
            with tracing.span("travel.chat", "chain", root=True) as span:
                context = span.get_span_context()
                if context.is_valid and span.is_recording():
                    headers["X-Trace-Id"] = f"{context.trace_id:032x}"
                    response.headers.update(headers)
                return await runtime.run(owner, key, turn, span)
        except UnsupportedInput:
            raise HTTPException(
                422, "无法核对预算字段，请用阿拉伯数字注明报价或提交 budget", headers=headers
            ) from None
        except TimeoutError:
            raise HTTPException(504, "文本提取超时", headers=headers) from None
        except ModelUnavailable:
            raise HTTPException(
                502, "模型服务异常或输出不符合预算格式", headers=headers
            ) from None
        except Conflict as exc:
            raise HTTPException(409, str(exc), headers=headers) from None
        except NotFound:
            raise HTTPException(404, "未找到任务", headers=headers) from None
        except sqlite3.OperationalError:
            raise HTTPException(
                503, "存储暂不可用，请使用原请求标识重试", headers=headers
            ) from None

    return app


def from_env() -> FastAPI:
    token = os.environ.get("TRAVEL_TOKEN", "")
    if not token.strip():
        raise ValueError("请先设置 TRAVEL_TOKEN")
    extractor = None
    if model := os.environ.get("TRAVEL_MODEL"):
        extractor = AgentScopeExtractor(
            model, os.environ["TRAVEL_MODEL_KEY"], os.environ.get("TRAVEL_MODEL_URL")
        )
    path = Path(os.environ.get("TRAVEL_DB", "var/travel.sqlite3"))
    models = None
    if model_dir := os.getenv("TRAVEL_BGE_DIR"):
        from .bge import BGE

        models = BGE(Path(model_dir))
    return create_app(
        path,
        {token: "local"},
        extractor,
        tracing_from_env(),
        policies=PolicyService(models=models),
        preferences=Preferences(
            path, os.getenv("TRAVEL_POSTGRES_DSN"), os.getenv("TRAVEL_REDIS_URL")
        ),
    )
