"""One opt-in hotel preference per authenticated owner, with optimistic writes."""

import re
import sqlite3
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Self
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import Field, ValidationError, model_validator

from .budget import StrictModel
from .runs import Conflict

HotelName = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f]+$")]
BRAND = r"[一-龥A-Za-z0-9· -]{1,30}"
SAVE = re.compile(rf"(?:请)?记住[，, ]*(?:我)?以后(?:出差)?(?:优先|首选)住({BRAND})[。！!]?")
TTL = 300


class Profile(StrictModel):
    version: int = Field(default=0, ge=0, strict=True)
    hotel: HotelName | None = None


class SavePreference(StrictModel):
    expected_version: int = Field(ge=0, strict=True)
    hotel: HotelName | None = None
    message: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if ("hotel" in self.model_fields_set) == ("message" in self.model_fields_set):
            raise ValueError("提供 hotel 或明确的保存指令，清除时显式提交 hotel 为 null")
        if "message" in self.model_fields_set:
            match = SAVE.fullmatch(self.message or "")
            if (
                not match
                or not match[1].strip()
                or re.search(
                    r"这次|不要|不住|改成|或者|还是|如果|每晚|不再|除非|改为|而非|别记|不保存",
                    match[1],
                )
            ):
                raise ValueError("请明确说明，例如“请记住，我以后出差优先住亚朵”")
        return self

    @property
    def value(self) -> str | None:
        return SAVE.fullmatch(self.message)[1].strip() if self.message else self.hotel


class MemoryUnavailable(Exception):
    pass


class PreferenceCache:
    """Only a random database generation token appears in the Redis key."""

    def __init__(self, url: str):
        from redis import Redis, RedisError
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        self.errors = (RedisError, OSError, UnicodeError, ValidationError)
        self.client = Redis.from_url(
            url, socket_connect_timeout=0.3, socket_timeout=0.3, retry=Retry(NoBackoff(), 0)
        )

    @staticmethod
    def key(generation: str) -> str:
        return f"travel:hotel:v1:{generation}"

    def get(self, generation: str) -> Profile | None:
        try:
            data = self.client.get(self.key(generation))
            if data:
                return Profile.model_validate_json(data)
        except self.errors:
            pass
        return None

    def put(self, generation: str, profile: Profile) -> None:
        try:
            self.client.set(self.key(generation), profile.model_dump_json(), ex=TTL)
        except self.errors:
            pass

    def discard(self, generation: str) -> None:
        try:
            self.client.delete(self.key(generation))
        except self.errors:
            pass


class Preferences:
    def __init__(self, path: Path, dsn: str | None = None, redis_url: str | None = None):
        self.path, self.dsn = path, dsn
        self.cache = PreferenceCache(redis_url) if redis_url else None

    @contextmanager
    def _transaction(self, *, write=False):
        if self.dsn:
            import psycopg

            try:
                with psycopg.connect(
                    self.dsn, connect_timeout=3, options="-c statement_timeout=3000"
                ) as db:
                    yield lambda sql, args=(): db.execute(sql.replace("?", "%s"), args)
            except psycopg.Error as exc:
                raise MemoryUnavailable() from exc
        else:
            try:
                db = sqlite3.connect(self.path)
                try:
                    with db:
                        if write:
                            db.execute("BEGIN IMMEDIATE")
                        yield db.execute
                finally:
                    db.close()
            except sqlite3.Error as exc:
                raise MemoryUnavailable() from exc

    def initialize(self) -> None:
        with self._transaction(write=True) as execute:
            execute("""
                CREATE TABLE IF NOT EXISTS travel_preferences (
                    owner TEXT PRIMARY KEY,
                    version BIGINT NOT NULL,
                    hotel TEXT,
                    generation TEXT NOT NULL,
                    last_key TEXT
                )
            """)

    def close(self) -> None:
        if self.cache:
            self.cache.client.close()

    def read(self, owner: str) -> Profile:
        with self._transaction() as execute:
            if self.cache:
                # Check a small authoritative pointer. Even if DELETE failed or
                # an old reader refills after commit, a new read uses a new key.
                head = execute(
                    "SELECT version, generation FROM travel_preferences WHERE owner=?", (owner,)
                ).fetchone()
                if not head:
                    return Profile()
                cached = self.cache.get(head[1])
                if cached and cached.version == head[0]:
                    return cached
            row = execute(
                "SELECT version, hotel, generation FROM travel_preferences WHERE owner=?",
                (owner,),
            ).fetchone()
        if not row:
            return Profile()
        result = Profile(version=row[0], hotel=row[1])
        if self.cache and result.hotel:
            self.cache.put(row[2], result)
        return result

    def save(self, owner: str, key: str, change: SavePreference) -> Profile:
        digest = sha256(key.encode()).hexdigest()
        with self._transaction(write=True) as execute:
            execute(
                """INSERT INTO travel_preferences (owner, version, generation)
                   VALUES (?, 0, ?) ON CONFLICT (owner) DO NOTHING""",
                (owner, uuid4().hex),
            )
            lock = " FOR UPDATE" if self.dsn else ""
            version, hotel, generation, last_key = execute(
                "SELECT version, hotel, generation, last_key FROM travel_preferences WHERE owner=?"
                + lock,
                (owner,),
            ).fetchone()
            if last_key == digest:
                if change.expected_version + 1 == version and hotel == change.value:
                    return Profile(version=version, hotel=hotel)
                raise Conflict("请求键与上次操作冲突")
            if version != change.expected_version:
                raise Conflict("偏好已更新，请读取最新版本")
            result = Profile(version=version + 1, hotel=change.value)
            execute(
                """UPDATE travel_preferences
                   SET version=?, hotel=?, generation=?, last_key=? WHERE owner=?""",
                (result.version, result.hotel, uuid4().hex, digest, owner),
            )
        if self.cache and version:
            self.cache.discard(generation)
        return result


def preference_router(store: Preferences, authenticate, policy) -> APIRouter:
    router = APIRouter(prefix="/api/v1/preferences", tags=["个人酒店偏好"])

    def permitted(owner: Annotated[str, Depends(authenticate)]) -> str:
        if not {"trip_compare", "budget_estimate"}.intersection(policy(owner)):
            raise HTTPException(403, "缺少酒店费用查询权限")
        return owner

    @router.get("")
    def read(owner: Annotated[str, Depends(permitted)]) -> Profile:
        try:
            return store.read(owner)
        except MemoryUnavailable:
            raise HTTPException(503, "偏好存储暂不可用") from None

    @router.put("")
    def save(
        body: SavePreference,
        owner: Annotated[str, Depends(permitted)],
        key: Annotated[
            str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")
        ],
    ) -> Profile:
        try:
            return store.save(owner, key, body)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except MemoryUnavailable:
            raise HTTPException(503, "请使用原请求键重试偏好更新") from None

    return router
