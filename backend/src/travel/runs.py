"""One immutable receipt per submitted turn. No model calls inside transactions."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Self
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from .budget import Assessment, Budget, Change, Label, StrictModel, assess
from .telemetry import Telemetry


class Turn(StrictModel):
    session_id: Label
    run_id: UUID | None = None
    expected_version: int | None = Field(default=None, strict=True, ge=1)
    budget: Change | None = None
    message: str | None = Field(default=None, min_length=1, max_length=5000)

    @model_validator(mode="after")
    def validate_turn(self) -> Self:
        if (self.run_id is None) != (self.expected_version is None):
            raise ValueError("修改时必须同时提供 run_id 和 expected_version")
        if (self.budget is None) == (self.message is None):
            raise ValueError("请在 budget 与 message 中选择一种输入方式")
        return self

    def fingerprint(self) -> str:
        # An omitted field retains its previous value. An explicit null clears it.
        payload = self.model_dump(mode="json", exclude_unset=True)
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class Receipt(Assessment):
    session_id: str
    run_id: UUID
    version: int
    budget: Budget


class Conflict(Exception):
    """The idempotency key or revision is stale."""


class NotFound(Exception):
    """Unknown or inaccessible resource."""


class RunStore:
    def __init__(self, path: Path, telemetry: Telemetry):
        self.telemetry = telemetry
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS turns (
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

    def latest(self, owner: str, run_id: UUID) -> Receipt:
        with closing(sqlite3.connect(self.path)) as db:
            return self._latest(db, owner, run_id)

    @staticmethod
    def _latest(db: sqlite3.Connection, owner: str, run_id: UUID) -> Receipt:
        row = db.execute(
            "SELECT receipt FROM turns WHERE owner=? AND run_id=? ORDER BY version DESC LIMIT 1",
            (owner, str(run_id)),
        ).fetchone()
        if not row:
            raise NotFound()
        return Receipt.model_validate_json(row[0])

    def _check(
        self, db: sqlite3.Connection, owner: str, key: str, turn: Turn
    ) -> tuple[Receipt | None, Budget]:
        row = db.execute(
            "SELECT fingerprint, receipt FROM turns WHERE owner=? AND request_key=?",
            (owner, key),
        ).fetchone()
        if row:
            if row[0] != turn.fingerprint():
                raise Conflict("该请求标识已用于其他内容")
            cached = Receipt.model_validate_json(row[1])
            return cached, cached.budget
        if turn.run_id is None:
            return None, Budget()
        previous = self._latest(db, owner, turn.run_id)
        if previous.session_id != turn.session_id:
            raise NotFound()
        if previous.version != turn.expected_version:
            raise Conflict("版本已更新，请读取最新结果")
        return None, previous.budget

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
                budget = previous.updated(change)
                assessment = assess(budget)
            receipt = Receipt(
                session_id=turn.session_id,
                run_id=turn.run_id or uuid4(),
                version=(turn.expected_version or 0) + 1,
                budget=budget,
                **assessment.model_dump(),
            )
            db.execute(
                "INSERT INTO turns (owner, request_key, fingerprint, run_id, version, receipt) "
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
            return receipt, False
