"""One immutable receipt per submitted turn. No model calls inside transactions."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Generic, Literal, Self, TypeVar
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from .budget import Assessment, Budget, Change, Label, StrictModel, assess
from .telemetry import Telemetry


class RequestRef(StrictModel):
    session_id: Label
    run_id: UUID | None = None
    expected_version: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def check_revision(self) -> Self:
        if (self.run_id is None) != (self.expected_version is None):
            raise ValueError("修改时必须同时提供 run_id 和 expected_version")
        return self

    def fingerprint(self) -> str:
        # Preserve explicit nulls for the legacy budget patch protocol.
        payload = self.model_dump(mode="json", exclude_unset=True)
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class Turn(RequestRef):
    budget: Change | None = None
    message: str | None = Field(default=None, min_length=1, max_length=5000)

    @model_validator(mode="after")
    def validate_turn(self) -> Self:
        if (self.budget is None) == (self.message is None):
            raise ValueError("请在 budget 与 message 中选择一种输入方式")
        return self


class Snapshot(StrictModel):
    session_id: str
    run_id: UUID
    version: int


class Receipt(Snapshot, Assessment):
    budget: Budget


class Conflict(Exception):
    """The idempotency key or revision is stale."""


class NotFound(Exception):
    """Unknown or inaccessible resource."""


T = TypeVar("T", bound=Snapshot)


class Journal(Generic[T]):
    """Same optimistic version and replay rules, separate key scopes for chat and plans."""

    def __init__(self, path: Path, table: Literal["turns", "plan_turns"], schema: type[T]):
        if table not in {"turns", "plan_turns"}:
            raise ValueError("Invalid journal")
        self.table = table
        self.schema = schema
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.table} (
                    owner TEXT NOT NULL,
                    request_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    receipt TEXT NOT NULL,
                    PRIMARY KEY (owner, request_key),
                    UNIQUE (owner, run_id, version)
                )
            """)

            if self.table == "plan_turns":
                db.execute("""CREATE INDEX IF NOT EXISTS plan_session
                    ON plan_turns(owner, json_extract(receipt, '$.session_id'))""")

    def latest(self, owner: str, run_id: UUID) -> T:
        with closing(sqlite3.connect(self.path)) as db:
            return self._latest(db, owner, run_id)

    def _latest(self, db: sqlite3.Connection, owner: str, run_id: UUID) -> T:
        row = db.execute(
            f"SELECT receipt FROM {self.table} WHERE owner=? AND run_id=? ORDER BY version DESC LIMIT 1",
            (owner, str(run_id)),
        ).fetchone()
        if not row:
            raise NotFound()
        return self.schema.model_validate_json(row[0])

    def _check(
        self, db: sqlite3.Connection, owner: str, key: str, turn: RequestRef
    ) -> tuple[T | None, T | None]:
        row = db.execute(
            f"SELECT fingerprint, receipt FROM {self.table} WHERE owner=? AND request_key=?",
            (owner, key),
        ).fetchone()
        if row:
            if row[0] != turn.fingerprint():
                raise Conflict("该请求标识已用于其他内容")
            cached = self.schema.model_validate_json(row[1])
            return cached, None
        if turn.run_id is None:
            return None, None
        previous = self._latest(db, owner, turn.run_id)
        if previous.session_id != turn.session_id:
            raise NotFound()
        if previous.version != turn.expected_version:
            raise Conflict("版本已更新，请读取最新结果")
        return None, previous

    def read(self, owner: str, key: str, turn: RequestRef) -> tuple[T | None, T | None]:
        with closing(sqlite3.connect(self.path)) as db:
            return self._check(db, owner, key, turn)

    def _insert(
        self, db: sqlite3.Connection, owner: str, key: str, turn: RequestRef, receipt: T
    ) -> None:
        db.execute(
            f"INSERT INTO {self.table} (owner, request_key, fingerprint, run_id, version, receipt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                owner,
                key,
                turn.fingerprint(),
                str(receipt.run_id),
                receipt.version,
                receipt.model_dump_json(),
            ),
        )

    def commit(self, owner: str, key: str, turn: RequestRef, receipt: T) -> T:
        # Recheck after external I/O. A competing edit may have committed meanwhile.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cached, _ = self._check(db, owner, key, turn)
            if cached:
                return cached
            self._insert(db, owner, key, turn, receipt)
            return receipt


class RunStore(Journal[Receipt]):
    def __init__(self, path: Path, telemetry: Telemetry):
        super().__init__(path, "turns", Receipt)
        self.telemetry = telemetry

    def preflight(self, owner: str, key: str, turn: Turn) -> Receipt | None:
        with closing(sqlite3.connect(self.path)) as db:
            cached, _ = self._check(db, owner, key, turn)
            return cached

    def submit(self, owner: str, key: str, turn: Turn, change: Change) -> tuple[Receipt, bool]:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            cached, previous = self._check(db, owner, key, turn)
            if cached:
                return cached, True
            with self.telemetry.span("budget.assess", "tool"):
                budget = (previous.budget if previous else Budget()).updated(change)
                assessment = assess(budget)
            receipt = Receipt(
                session_id=turn.session_id,
                run_id=turn.run_id or uuid4(),
                version=(turn.expected_version or 0) + 1,
                budget=budget,
                **assessment.model_dump(),
            )
            self._insert(db, owner, key, turn, receipt)
            return receipt, False
