"""Owner-scoped trip workspaces and an append-only lifecycle journal."""

import builtins
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from .budget import Label, StrictModel
from .intents import Trip
from .runs import Conflict, NotFound, StorageUnavailable

TripStatus = Literal["PLANNING", "CONFIRMED", "IN_PROGRESS", "COMPLETED", "CANCELLED"]


class TripWorkspace(StrictModel):
    trip_id: UUID
    title: Label
    session_id: Label
    status: TripStatus
    version: int = Field(ge=1, strict=True)
    trip: Trip
    created_at: datetime
    updated_at: datetime


class TripWorkspaceCreate(StrictModel):
    title: Label = Field(max_length=120)
    session_id: Label
    trip: Trip = Field(default_factory=Trip)


class TripWorkspacePatch(StrictModel):
    expected_version: int = Field(ge=1, strict=True)
    status: TripStatus | None = None
    title: Label | None = Field(default=None, max_length=120)


class TripEvent(StrictModel):
    seq: int = Field(ge=1, strict=True)
    event_type: Literal["created", "plan_committed", "status_changed"]
    detail: dict
    created_at: datetime


_TRANSITIONS: dict[TripStatus, frozenset[TripStatus]] = {
    "PLANNING": frozenset({"CONFIRMED", "CANCELLED"}),
    "CONFIRMED": frozenset({"IN_PROGRESS", "CANCELLED"}),
    "IN_PROGRESS": frozenset({"COMPLETED", "CANCELLED"}),
    "COMPLETED": frozenset(),
    "CANCELLED": frozenset(),
}


class TripWorkspaceStore:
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
                    if write:
                        db.execute("BEGIN")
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
                CREATE TABLE IF NOT EXISTS travel_trip_workspaces (
                    trip_id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL,
                    session_id TEXT NOT NULL, status TEXT NOT NULL, version BIGINT NOT NULL,
                    trip TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(owner, trip_id)
                )
                """
            )
            execute(
                """
                CREATE TABLE IF NOT EXISTS travel_trip_events (
                    trip_id TEXT NOT NULL, owner TEXT NOT NULL, event_seq BIGINT NOT NULL,
                    event_type TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY(trip_id, event_seq)
                )
                """
            )

    @staticmethod
    def _decode(row) -> TripWorkspace:
        return TripWorkspace(
            trip_id=UUID(row[0]),
            title=row[1],
            session_id=row[2],
            status=row[3],
            version=row[4],
            trip=Trip.model_validate_json(row[5]),
            created_at=datetime.fromisoformat(row[6]),
            updated_at=datetime.fromisoformat(row[7]),
        )

    def _row(self, execute, owner: str, trip_id: UUID, *, lock: bool = False):
        suffix = " FOR UPDATE" if lock and self.dsn else ""
        row = execute(
            """SELECT trip_id,title,session_id,status,version,trip,created_at,updated_at
               FROM travel_trip_workspaces WHERE owner=? AND trip_id=?""" + suffix,
            (owner, str(trip_id)),
        ).fetchone()
        if not row:
            raise NotFound()
        return row

    def create(self, owner: str, body: TripWorkspaceCreate) -> TripWorkspace:
        trip_id = uuid4()
        now = datetime.now(UTC)
        encoded = body.trip.model_dump_json()
        with self._transaction(write=True) as execute:
            execute(
                """INSERT INTO travel_trip_workspaces
                   (trip_id,owner,title,session_id,status,version,trip,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    str(trip_id),
                    owner,
                    body.title,
                    body.session_id,
                    "PLANNING",
                    1,
                    encoded,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            self._event(execute, trip_id, owner, "created", {"title": body.title}, now)
        return TripWorkspace(
            trip_id=trip_id,
            title=body.title,
            session_id=body.session_id,
            status="PLANNING",
            version=1,
            trip=body.trip,
            created_at=now,
            updated_at=now,
        )

    def get(self, owner: str, trip_id: UUID) -> TripWorkspace:
        with self._transaction() as execute:
            return self._decode(self._row(execute, owner, trip_id))

    def list(self, owner: str, status: TripStatus | None = None) -> list[TripWorkspace]:
        with self._transaction() as execute:
            if status:
                rows = execute(
                    """SELECT trip_id,title,session_id,status,version,trip,created_at,updated_at
                       FROM travel_trip_workspaces WHERE owner=? AND status=?
                       ORDER BY updated_at DESC""",
                    (owner, status),
                ).fetchall()
            else:
                rows = execute(
                    """SELECT trip_id,title,session_id,status,version,trip,created_at,updated_at
                       FROM travel_trip_workspaces WHERE owner=? ORDER BY updated_at DESC""",
                    (owner,),
                ).fetchall()
        return [self._decode(row) for row in rows]

    def transition(self, owner: str, trip_id: UUID, body: TripWorkspacePatch) -> TripWorkspace:
        now = datetime.now(UTC)
        with self._transaction(write=True) as execute:
            current = self._decode(self._row(execute, owner, trip_id, lock=True))
            if current.version != body.expected_version:
                raise Conflict("行程工作区已更新，请读取最新版本")
            if (
                body.status
                and body.status != current.status
                and body.status not in _TRANSITIONS[current.status]
            ):
                raise Conflict(f"不允许从 {current.status} 变更为 {body.status}")
            title = body.title or current.title
            status = body.status or current.status
            version = current.version + 1
            execute(
                """UPDATE travel_trip_workspaces SET title=?,status=?,version=?,updated_at=?
                   WHERE owner=? AND trip_id=?""",
                (title, status, version, now.isoformat(), owner, str(trip_id)),
            )
            if body.status and body.status != current.status:
                self._event(
                    execute,
                    trip_id,
                    owner,
                    "status_changed",
                    {"from": current.status, "to": body.status},
                    now,
                )
        return self.get(owner, trip_id)

    def attach_plan(self, owner: str, trip_id: UUID, plan) -> None:
        now = datetime.now(UTC)
        with self._transaction(write=True) as execute:
            current = self._decode(self._row(execute, owner, trip_id, lock=True))
            version = current.version + 1
            execute(
                """UPDATE travel_trip_workspaces SET trip=?,version=?,updated_at=?
                   WHERE owner=? AND trip_id=?""",
                (
                    plan.trip.model_dump_json(),
                    version,
                    now.isoformat(),
                    owner,
                    str(trip_id),
                ),
            )
            self._event(
                execute,
                trip_id,
                owner,
                "plan_committed",
                {"run_id": str(plan.run_id), "version": plan.version, "status": plan.status},
                now,
            )

    def events(self, owner: str, trip_id: UUID) -> builtins.list[TripEvent]:
        with self._transaction() as execute:
            self._row(execute, owner, trip_id)
            rows = execute(
                """SELECT event_seq,event_type,detail,created_at FROM travel_trip_events
                   WHERE owner=? AND trip_id=? ORDER BY event_seq""",
                (owner, str(trip_id)),
            ).fetchall()
        return [
            TripEvent(
                seq=row[0],
                event_type=row[1],
                detail=json.loads(row[2]),
                created_at=datetime.fromisoformat(row[3]),
            )
            for row in rows
        ]

    @staticmethod
    def _event(execute, trip_id, owner, event_type, detail, now):
        seq = execute(
            "SELECT COALESCE(MAX(event_seq),0)+1 FROM travel_trip_events WHERE trip_id=?",
            (str(trip_id),),
        ).fetchone()[0]
        execute(
            """INSERT INTO travel_trip_events
               (trip_id,owner,event_seq,event_type,detail,created_at)
               VALUES (?,?,?,?,?,?)""",
            (str(trip_id), owner, seq, event_type, json.dumps(detail), now.isoformat()),
        )


def trip_router(store: TripWorkspaceStore, authenticate, policy) -> APIRouter:
    router = APIRouter(prefix="/api/v1/trips", tags=["个人差旅工作区"])

    def permitted(owner: Annotated[str, Depends(authenticate)]) -> str:
        if not {"budget_estimate", "weather_query", "itinerary_plan"}.intersection(
            policy(owner)
        ):
            raise HTTPException(403, "缺少差旅工作区权限")
        return owner

    @router.post("", status_code=201)
    def create(body: TripWorkspaceCreate, owner: str = Depends(permitted)) -> TripWorkspace:
        try:
            return store.create(owner, body)
        except StorageUnavailable:
            raise HTTPException(503, "行程工作区暂不可用") from None

    @router.get("")
    def listing(
        owner: str = Depends(permitted), status: TripStatus | None = None
    ) -> list[TripWorkspace]:
        try:
            return store.list(owner, status)
        except StorageUnavailable:
            raise HTTPException(503, "行程工作区暂不可用") from None

    @router.get("/{trip_id}")
    def get(trip_id: UUID, owner: str = Depends(permitted)) -> TripWorkspace:
        try:
            return store.get(owner, trip_id)
        except NotFound:
            raise HTTPException(404, "未找到行程工作区") from None
        except StorageUnavailable:
            raise HTTPException(503, "行程工作区暂不可用") from None

    @router.patch("/{trip_id}")
    def patch(
        trip_id: UUID, body: TripWorkspacePatch, owner: str = Depends(permitted)
    ) -> TripWorkspace:
        try:
            return store.transition(owner, trip_id, body)
        except NotFound:
            raise HTTPException(404, "未找到行程工作区") from None
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except StorageUnavailable:
            raise HTTPException(503, "行程工作区暂不可用") from None

    @router.get("/{trip_id}/events")
    def events(trip_id: UUID, owner: str = Depends(permitted)) -> list[TripEvent]:
        try:
            return store.events(owner, trip_id)
        except NotFound:
            raise HTTPException(404, "未找到行程工作区") from None
        except StorageUnavailable:
            raise HTTPException(503, "行程工作区暂不可用") from None

    return router
