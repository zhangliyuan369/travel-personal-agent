"""FastAPI entry point. The structured path runs without network services."""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from .extraction import AgentScopeExtractor, Extractor, UnsupportedInput, parse_explicit
from .runs import Conflict, NotFound, Receipt, RunStore, Turn


def create_app(
    path: Path,
    identities: dict[str, str],
    extractor: Extractor | None = None,
) -> FastAPI:
    if not identities or any(
        not key.strip() or not user.strip() for key, user in identities.items()
    ):
        raise ValueError("请设置 TRAVEL_TOKEN 和有效的服务端用户标识")
    store = RunStore(path)
    locks = [asyncio.Lock() for _ in range(64)]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.initialize()
        try:
            yield
        finally:
            if extractor:
                await extractor.close()

    app = FastAPI(title="差旅预算助手", version="0.2.0", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    def authenticate(
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        user = identities.get(auth.credentials) if auth else None
        if not user:
            raise HTTPException(401, "无效凭证", headers={"WWW-Authenticate": "Bearer"})
        return user

    @app.get("/healthz")
    def health():
        return {"status": "ok", "text_extraction": extractor is not None}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: UUID, owner: Annotated[str, Depends(authenticate)]) -> Receipt:
        try:
            return store.latest(owner, run_id)
        except NotFound:
            raise HTTPException(404, "未找到任务") from None

    @app.post("/api/v1/chat")
    async def chat(
        turn: Turn,
        owner: Annotated[str, Depends(authenticate)],
        key: Annotated[
            str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
        ],
    ) -> Receipt:
        try:
            if turn.budget is not None:
                return await run_in_threadpool(store.submit, owner, key, turn, turn.budget)
            # Coalesce same-key model calls in one worker without holding a DB transaction.
            async with locks[hash((owner, key)) % len(locks)]:
                cached = await run_in_threadpool(store.preflight, owner, key, turn)
                if cached:
                    return cached
                assert turn.message is not None
                try:
                    change = parse_explicit(turn.message)
                    if change is None:
                        if extractor is None:
                            raise UnsupportedInput()
                        async with asyncio.timeout(25):
                            change = await extractor.extract(turn.message)
                except UnsupportedInput:
                    raise HTTPException(
                        422, "无法核对预算字段，请用阿拉伯数字注明报价或提交 budget"
                    ) from None
                except TimeoutError:
                    raise HTTPException(504, "文本提取超时") from None
                except Exception:  # noqa: BLE001 - never expose provider errors or credentials
                    raise HTTPException(502, "模型服务异常或输出不符合预算格式") from None
                return await run_in_threadpool(store.submit, owner, key, turn, change)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except NotFound:
            raise HTTPException(404, "未找到任务") from None
        except sqlite3.OperationalError:
            raise HTTPException(503, "存储暂不可用，请使用原请求标识重试") from None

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
    return create_app(
        Path(os.environ.get("TRAVEL_DB", "var/travel.sqlite3")),
        {token: "local"},
        extractor,
    )
