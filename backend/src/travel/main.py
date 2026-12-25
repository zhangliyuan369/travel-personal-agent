"""FastAPI entry point. The structured path runs without network services."""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from copy import copy
from pathlib import Path
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .accounts import Directory
from .amap_weather import AmapWeather
from .durable_store import DurableStore
from .execution_api import execution_router
from .execution_manager import ExecutionManager
from .external import External
from .extraction import AgentScopeExtractor, Extractor, UnsupportedInput
from .maps import Amap, MapTransport
from .plan_api import plan_router
from .planning import Plan, Planner
from .policy import PolicyService
from .preferences import Preferences, preference_router
from .public_search import Tavily
from .qweather import QWeather
from .runs import Conflict, Journal, NotFound, Receipt, RunStore, StorageUnavailable, Turn
from .runtime import BudgetRuntime, ModelUnavailable
from .siliconflow import SiliconFlow
from .skill_api import skill_router
from .skills import DEFAULT_ACCESS, build_registry
from .telemetry import Telemetry
from .telemetry import from_env as tracing_from_env
from .travel_memory import TravelMemoryStore, memory_router
from .trip_workspace import TripWorkspaceStore, trip_router
from .weather import OpenMeteo


def create_app(
    path: Path,
    identities: dict[str, str] | Directory,
    extractor: Extractor | None = None,
    telemetry: Telemetry | None = None,
    *,
    preferences: Preferences | None = None,
    journal_dsn: str | None = None,
    policies: PolicyService | None = None,
    grants: dict[str, frozenset[str]] | None = None,
    external: External | None = None,
    weather_transport: httpx.AsyncBaseTransport | None = None,
    durable_dsn: str | None = None,
) -> FastAPI:
    if isinstance(identities, Directory):
        grants = identities.grants
        if policies is None:
            policies = PolicyService(scopes=identities.scopes)
        elif policies.scopes != identities.scopes:
            raise ValueError("Account and policy scopes must match")
        lookup = identities.lookup
    elif not identities or any(
        not key.strip() or not user.strip() for key, user in identities.items()
    ):
        raise ValueError("请设置 TRAVEL_TOKEN 和有效的服务端用户标识")
    else:
        lookup = identities.get
    tracing = telemetry or Telemetry()
    store = RunStore(path, tracing, dsn=journal_dsn)
    runtime = BudgetRuntime(store, extractor, tracing)

    keys = external or External()
    transport = MapTransport(keys.amap, weather_transport) if keys.amap else weather_transport
    tool_client = httpx.AsyncClient(timeout=5, transport=transport, trust_env=False)
    if keys.weather_provider == "amap":
        weather = AmapWeather(tool_client)
    elif keys.qweather:
        weather = QWeather(tool_client, keys.host, keys.qweather)
    else:
        weather = OpenMeteo(tool_client)
    policies = policies or PolicyService()
    cloud = None
    if keys.siliconflow:
        if policies.models is not None:
            raise ValueError("Choose a single RAG backend")
        cloud = SiliconFlow(keys.siliconflow, tracing, profile=keys.profile)
        policies = copy(policies)
        policies.models = cloud
    registry = build_registry(
        tracing,
        weather,
        policies,
        maps=Amap(tool_client) if keys.amap else None,
        web=Tavily(tool_client, keys.tavily) if keys.tavily else None,
    )

    plan_store = Journal(path, "plan_turns", Plan, dsn=journal_dsn)
    profiles = preferences or Preferences(path, journal_dsn)
    workspace_store = TripWorkspaceStore(path, journal_dsn)
    memory_store = TravelMemoryStore(path, journal_dsn)
    durable_mode = os.getenv("TRAVEL_DURABLE_EXECUTION", "off").lower()
    if durable_mode not in {"off", "active"}:
        raise ValueError("Invalid TRAVEL_DURABLE_EXECUTION")
    durable = None
    if durable_mode == "active":
        durable_dsn = durable_dsn or journal_dsn
        if not durable_dsn:
            raise ValueError("TRAVEL_DURABLE_EXECUTION=active requires PostgreSQL DSN")
        execution_key = os.getenv("TRAVEL_EXECUTION_KEY")
        if not execution_key:
            raise ValueError("TRAVEL_DURABLE_EXECUTION=active requires TRAVEL_EXECUTION_KEY")
        durable = DurableStore(durable_dsn, execution_key)
    planner = Planner(
        plan_store,
        registry,
        extractor,
        preferences=profiles,
        policies=policies,
        durable_store=durable,
        workspace_store=workspace_store,
        memory_store=memory_store,
        worker_id=os.getenv("TRAVEL_WORKER_ID", f"planner-{os.getpid()}"),
    )
    def permissions(owner: str) -> frozenset[str]:
        allowed = DEFAULT_ACCESS if grants is None else frozenset(grants.get(owner, ()))
        return allowed if policies.scope(owner) else allowed - {"policy_query"}

    execution_manager = ExecutionManager(planner, durable, tracing, permissions)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await asyncio.to_thread(store.initialize)
            await asyncio.to_thread(plan_store.initialize)
            await asyncio.to_thread(profiles.initialize)
            await asyncio.to_thread(workspace_store.initialize)
            await asyncio.to_thread(memory_store.initialize)
            if durable:
                await asyncio.to_thread(durable.initialize)
            if journal_dsn and path.is_file():
                from .migrate import verify_source

                await asyncio.to_thread(verify_source, path, journal_dsn)
            await execution_manager.start()
            yield
        finally:
            await execution_manager.shutdown()
            try:
                if extractor:
                    await extractor.close()
            finally:
                await asyncio.to_thread(profiles.close)
                if cloud:
                    await asyncio.to_thread(cloud.close)
                await tool_client.aclose()
                await asyncio.to_thread(tracing.shutdown)

    app = FastAPI(title="差旅助手", version="0.18.0", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    def authenticate(
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        user = lookup(auth.credentials) if auth else None
        if not user:
            raise HTTPException(401, "无效凭证", headers={"WWW-Authenticate": "Bearer"})
        return user

    app.include_router(skill_router(registry, authenticate, permissions, extractor))

    app.include_router(preference_router(profiles, authenticate, permissions))
    app.include_router(plan_router(planner, authenticate, permissions))
    app.include_router(trip_router(workspace_store, authenticate, permissions))
    app.include_router(memory_router(memory_store, authenticate, permissions))
    app.include_router(execution_router(durable, authenticate, execution_manager, permissions))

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
        except (sqlite3.OperationalError, StorageUnavailable):
            raise HTTPException(503, "存储暂不可用") from None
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
        except (sqlite3.OperationalError, StorageUnavailable):
            raise HTTPException(
                503, "存储暂不可用，请使用原请求标识重试", headers=headers
            ) from None

    return app


def from_env() -> FastAPI:
    token = os.environ.get("TRAVEL_TOKEN", "")
    directory = None
    mode = os.getenv("TRAVEL_AUTH_MODE", "legacy")
    accounts = os.getenv("TRAVEL_ACCOUNTS", "")
    if mode == "accounts":
        directory = Directory.load(accounts)
        if token and directory.lookup(token):
            raise ValueError("Do not reuse the legacy token")
    elif mode != "legacy" or accounts:
        raise ValueError("Check TRAVEL_AUTH_MODE and TRAVEL_ACCOUNTS")
    elif not token.strip():
        raise ValueError("请先设置 TRAVEL_TOKEN 或启用多用户配置")
    backend = os.getenv("TRAVEL_JOURNAL_BACKEND", "sqlite")
    dsn = os.getenv("TRAVEL_POSTGRES_DSN")
    if backend not in {"sqlite", "postgres"} or (backend == "postgres" and not dsn):
        raise ValueError("Invalid journal backend or missing TRAVEL_POSTGRES_DSN")
    extractor = None
    if model := os.environ.get("TRAVEL_MODEL"):
        extractor = AgentScopeExtractor(
            model, os.environ["TRAVEL_MODEL_KEY"], os.environ.get("TRAVEL_MODEL_URL")
        )
    path = Path(os.environ.get("TRAVEL_DB", "var/travel.sqlite3"))
    external = External.from_env()
    return create_app(
        path,
        directory or {token: "local"},
        extractor,
        tracing_from_env(),
        external=external,
        journal_dsn=dsn if backend == "postgres" else None,
        policies=PolicyService(scopes=directory.scopes if directory else None),
        preferences=Preferences(
            path, os.getenv("TRAVEL_POSTGRES_DSN"), os.getenv("TRAVEL_REDIS_URL")
        ),
        durable_dsn=dsn,
    )
