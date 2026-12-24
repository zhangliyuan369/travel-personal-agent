"""Explicit, revocable travel memories with provenance and expiry."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, model_validator

from .budget import Label, StrictModel
from .runs import Conflict, NotFound, StorageUnavailable

MemoryKind = Literal[
    "hotel",
    "transport",
    "seat",
    "room",
    "meal",
    "budget",
    "schedule",
    "other",
]
MemoryScope = Literal["global", "trip"]
MemorySource = Literal["explicit", "imported"]


class MemoryCreate(StrictModel):
    kind: MemoryKind
    key: Label = Field(max_length=80)
    value: Label = Field(max_length=500)
    scope: MemoryScope = "global"
    trip_id: UUID | None = None
    source: MemorySource = "explicit"
    consent: bool = False
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def check_scope(self):
        if self.scope == "trip" and self.trip_id is None:
            raise ValueError("trip 作用域记忆必须提供 trip_id")
        if self.scope == "global" and self.trip_id is not None:
            raise ValueError("global 作用域记忆不能提供 trip_id")
        if not self.consent:
            raise ValueError("写入长期记忆必须显式 consent=true")
        if self.expires_at and self.expires_at <= datetime.now(UTC):
            raise ValueError("expires_at 必须晚于当前时间")
        return self


class MemoryRecord(StrictModel):
    memory_id: UUID
    kind: MemoryKind
    key: Label
    value: Label
    scope: MemoryScope
    trip_id: UUID | None = None
    source: MemorySource
    version: int = Field(ge=1, strict=True)
    status: Literal["ACTIVE", "REVOKED", "EXPIRED"]
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None


class MemoryRevoke(StrictModel):
    expected_version: int = Field(ge=1, strict=True)
    reason: Label = Field(default="user_revoked", max_length=120)


class TravelMemoryStore:
    def __init__(self, path, dsn: str | None = None):
        self.path, self.dsn = path, dsn

    @contextmanager
    def _transaction(self, *, write=False):
        if self.dsn:
            import psycopg

            try:
                with psycopg.connect(
                    self.dsn, connect_timeout=3, options="-c statement_timeout=5000"
                ) as db:
                    yield lambda sql, args=(): db.execute(sql.replace("?", "%s"), args)
            except psycopg.Error as exc:
                raise StorageUnavailable() from exc
            return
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
            raise StorageUnavailable() from exc

    def initialize(self) -> None:
        with self._transaction(write=True) as execute:
            execute(
                """
                CREATE TABLE IF NOT EXISTS travel_memories (
                    memory_id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
                    memory_key TEXT NOT NULL, value TEXT NOT NULL, scope TEXT NOT NULL,
                    trip_id TEXT, source TEXT NOT NULL, version BIGINT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    expires_at TEXT
                )
                """
            )
            execute(
                """
                CREATE TABLE IF NOT EXISTS travel_memory_events (
                    memory_id TEXT NOT NULL, owner TEXT NOT NULL, event_seq BIGINT NOT NULL,
                    event_type TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(memory_id, event_seq)
                )
                """
            )

    @staticmethod
    def _decode(row) -> MemoryRecord:
        expires = datetime.fromisoformat(row[12]) if row[12] else None
        status = row[9]
        if status == "ACTIVE" and expires and expires <= datetime.now(UTC):
            status = "EXPIRED"
        return MemoryRecord(
            memory_id=UUID(row[0]),
            kind=row[2],
            key=row[3],
            value=row[4],
            scope=row[5],
            trip_id=UUID(row[6]) if row[6] else None,
            source=row[7],
            version=row[8],
            status=status,
            created_at=datetime.fromisoformat(row[10]),
            updated_at=datetime.fromisoformat(row[11]),
            expires_at=expires,
        )

    def _row(self, execute, owner: str, memory_id: UUID, *, lock=False):
        suffix = " FOR UPDATE" if lock and self.dsn else ""
        row = execute(
            """SELECT memory_id,owner,kind,memory_key,value,scope,trip_id,source,
                      version,status,created_at,updated_at,expires_at
               FROM travel_memories WHERE owner=? AND memory_id=?""" + suffix,
            (owner, str(memory_id)),
        ).fetchone()
        if not row:
            raise NotFound()
        return row

    def create(self, owner: str, body: MemoryCreate) -> MemoryRecord:
        memory_id = uuid4()
        now = datetime.now(UTC)
        expires = body.expires_at.isoformat() if body.expires_at else None
        with self._transaction(write=True) as execute:
            execute(
                """INSERT INTO travel_memories
                   (memory_id,owner,kind,memory_key,value,scope,trip_id,source,version,
                    status,created_at,updated_at,expires_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(memory_id),
                    owner,
                    body.kind,
                    body.key,
                    body.value,
                    body.scope,
                    str(body.trip_id) if body.trip_id else None,
                    body.source,
                    1,
                    "ACTIVE",
                    now.isoformat(),
                    now.isoformat(),
                    expires,
                ),
            )
            self._event(execute, memory_id, owner, "created", {"kind": body.kind}, now)
        return MemoryRecord(
            memory_id=memory_id,
            kind=body.kind,
            key=body.key,
            value=body.value,
            scope=body.scope,
            trip_id=body.trip_id,
            source=body.source,
            version=1,
            status="ACTIVE",
            created_at=now,
            updated_at=now,
            expires_at=body.expires_at,
        )

    def get(self, owner: str, memory_id: UUID) -> MemoryRecord:
        with self._transaction() as execute:
            return self._decode(self._row(execute, owner, memory_id))

    def list(
        self, owner: str, trip_id: UUID | None = None, include_inactive: bool = False
    ) -> list[MemoryRecord]:
        with self._transaction() as execute:
            clauses = ["owner=?"]
            args: list[object] = [owner]
            if trip_id:
                clauses.append("(scope='global' OR trip_id=?)")
                args.append(str(trip_id))
            if not include_inactive:
                clauses.append("status='ACTIVE' AND (expires_at IS NULL OR expires_at>?)")
                args.append(datetime.now(UTC).isoformat())
            rows = execute(
                """SELECT memory_id,owner,kind,memory_key,value,scope,trip_id,source,
                          version,status,created_at,updated_at,expires_at
                   FROM travel_memories WHERE """
                + " AND ".join(clauses)
                + " ORDER BY updated_at DESC",
                tuple(args),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def revoke(self, owner: str, memory_id: UUID, body: MemoryRevoke) -> MemoryRecord:
        now = datetime.now(UTC)
        with self._transaction(write=True) as execute:
            current = self._decode(self._row(execute, owner, memory_id, lock=True))
            if current.version != body.expected_version:
                raise Conflict("记忆已更新，请读取最新版本")
            if current.status != "ACTIVE":
                return current
            version = current.version + 1
            execute(
                """UPDATE travel_memories SET status='REVOKED',version=?,updated_at=?
                   WHERE owner=? AND memory_id=?""",
                (version, now.isoformat(), owner, str(memory_id)),
            )
            self._event(execute, memory_id, owner, "revoked", {"reason": body.reason}, now)
        return self.get(owner, memory_id)

    def snapshot(self, owner: str, trip_id: UUID | None = None) -> dict[str, str]:
        result = {}
        for memory in self.list(owner, trip_id):
            if memory.status == "ACTIVE":
                result.setdefault(f"{memory.kind}.{memory.key}", memory.value)
        return result

    @staticmethod
    def _event(execute, memory_id, owner, event_type, detail, now):
        seq = execute(
            "SELECT COALESCE(MAX(event_seq),0)+1 FROM travel_memory_events WHERE memory_id=?",
            (str(memory_id),),
        ).fetchone()[0]
        execute(
            """INSERT INTO travel_memory_events
               (memory_id,owner,event_seq,event_type,detail,created_at)
               VALUES (?,?,?,?,?,?)""",
            (str(memory_id), owner, seq, event_type, json.dumps(detail), now.isoformat()),
        )


def memory_router(store: TravelMemoryStore, authenticate, policy) -> APIRouter:
    router = APIRouter(prefix="/api/v1/memories", tags=["差旅长期记忆"])

    def permitted(owner: Annotated[str, Depends(authenticate)]) -> str:
        if not {"budget_estimate", "trip_compare", "itinerary_plan"}.intersection(
            policy(owner)
        ):
            raise HTTPException(403, "缺少差旅记忆权限")
        return owner

    @router.post("", status_code=201)
    def create(body: MemoryCreate, owner: str = Depends(permitted)) -> MemoryRecord:
        try:
            return store.create(owner, body)
        except StorageUnavailable:
            raise HTTPException(503, "记忆存储暂不可用") from None

    @router.get("")
    def listing(
        owner: str = Depends(permitted),
        trip_id: UUID | None = None,
        include_inactive: bool = False,
    ) -> list[MemoryRecord]:
        try:
            return store.list(owner, trip_id, include_inactive)
        except StorageUnavailable:
            raise HTTPException(503, "记忆存储暂不可用") from None

    @router.post("/{memory_id}/revoke")
    def revoke(
        memory_id: UUID, body: MemoryRevoke, owner: str = Depends(permitted)
    ) -> MemoryRecord:
        try:
            return store.revoke(owner, memory_id, body)
        except NotFound:
            raise HTTPException(404, "未找到记忆") from None
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except StorageUnavailable:
            raise HTTPException(503, "记忆存储暂不可用") from None

    return router
