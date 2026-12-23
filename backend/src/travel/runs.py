"""One immutable receipt per submitted turn. No model calls inside transactions."""

import json
import sqlite3
from contextlib import closing, contextmanager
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


class StorageUnavailable(Exception):
    """Database unavailable. Do not expose connection errors to clients."""


class NotFound(Exception):
    """Unknown or inaccessible resource."""


T = TypeVar("T", bound=Snapshot)


class Journal(Generic[T]):
    """Same optimistic version and replay rules, separate key scopes for chat and plans."""

    def __init__(
        self,
        path: Path,
        table: Literal["turns", "plan_turns"],
        schema: type[T],
        *,
        dsn: str | None = None,
    ):
        if table not in {"turns", "plan_turns"}:
            raise ValueError("Invalid journal")
        self.dsn = dsn
        self.table = "travel_" + table if dsn else table
        self.schema = schema
        self.path = path

    @contextmanager
    def _transaction(self, writer: str | None = None):
        if self.dsn:
            import psycopg

            try:
                with psycopg.connect(
                    self.dsn, connect_timeout=3, options="-c statement_timeout=5000"
                ) as db:
                    if writer is not None:
                        # Serialize only short commits for this owner and endpoint.
                        db.execute(
                            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                            (self.table + ":" + writer,),
                        )
                    yield lambda sql, args=(): db.execute(sql.replace("?", "%s"), args)
            except psycopg.errors.UniqueViolation:
                raise Conflict("版本或请求标识已存在") from None
            except psycopg.Error:
                raise StorageUnavailable() from None
        else:
            with closing(sqlite3.connect(self.path)) as db, db:
                if writer is not None:
                    db.execute("BEGIN IMMEDIATE")
                yield db.execute

    def initialize(self) -> None:
        if not self.dsn:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction("") as execute:
            order = "seq BIGSERIAL, session_id TEXT NOT NULL," if self.dsn else ""
            execute(f"""
                CREATE TABLE IF NOT EXISTS {self.table} (
                    {order}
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
                execute("""CREATE INDEX IF NOT EXISTS plan_session
                    ON plan_turns(owner, json_extract(receipt, '$.session_id'))""")
            elif self.table == "travel_plan_turns":
                execute("""CREATE INDEX IF NOT EXISTS travel_plan_session
                    ON travel_plan_turns(owner, session_id, seq DESC)""")

    def recent(self, owner: str, session_id: str) -> list[T]:
        session = "session_id" if self.dsn else "json_extract(receipt, '$.session_id')"
        order = "seq" if self.dsn else "rowid"
        with self._transaction() as execute:
            rows = execute(
                f"SELECT receipt FROM {self.table} WHERE owner=? AND {session}=? "
                f"ORDER BY {order} DESC LIMIT 10",
                (owner, session_id),
            ).fetchall()
        return [self.schema.model_validate_json(row[0]) for row in rows]

    def latest(self, owner: str, run_id: UUID) -> T:
        with self._transaction() as execute:
            return self._latest(execute, owner, run_id)

    def _latest(self, execute, owner: str, run_id: UUID) -> T:
        row = execute(
            f"SELECT receipt FROM {self.table} WHERE owner=? AND run_id=? ORDER BY version DESC LIMIT 1",
            (owner, str(run_id)),
        ).fetchone()
        if not row:
            raise NotFound()
        return self.schema.model_validate_json(row[0])

    def _check(
        self, execute, owner: str, key: str, turn: RequestRef
    ) -> tuple[T | None, T | None]:
        row = execute(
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
        previous = self._latest(execute, owner, turn.run_id)
        if previous.session_id != turn.session_id:
            raise NotFound()
        if previous.version != turn.expected_version:
            raise Conflict("版本已更新，请读取最新结果")
        return None, previous

    def read(self, owner: str, key: str, turn: RequestRef) -> tuple[T | None, T | None]:
        with self._transaction() as execute:
            return self._check(execute, owner, key, turn)

    def _insert(self, execute, owner: str, key: str, turn: RequestRef, receipt: T) -> None:
        row = (
            owner,
            key,
            turn.fingerprint(),
            str(receipt.run_id),
            receipt.version,
            receipt.model_dump_json(),
        )
        fields = "owner, request_key, fingerprint, run_id, version, receipt"
        if self.dsn:
            fields += ", session_id"
            row = (*row, receipt.session_id)
        values = ",".join("?" for _ in row)
        execute(f"INSERT INTO {self.table} ({fields}) VALUES ({values})", row)

    def commit(self, owner: str, key: str, turn: RequestRef, receipt: T) -> T:
        # Recheck after external I/O. A competing edit may have committed meanwhile.
        with self._transaction(owner) as execute:
            cached, _ = self._check(execute, owner, key, turn)
            if cached:
                return cached
            self._insert(execute, owner, key, turn, receipt)
            return receipt


class RunStore(Journal[Receipt]):
    def __init__(self, path: Path, telemetry: Telemetry, *, dsn: str | None = None):
        super().__init__(path, "turns", Receipt, dsn=dsn)
        self.telemetry = telemetry

    def preflight(self, owner: str, key: str, turn: Turn) -> Receipt | None:
        with self._transaction() as execute:
            cached, _ = self._check(execute, owner, key, turn)
            return cached

    def submit(self, owner: str, key: str, turn: Turn, change: Change) -> tuple[Receipt, bool]:
        with self._transaction(owner) as execute:
            cached, previous = self._check(execute, owner, key, turn)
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
            self._insert(execute, owner, key, turn, receipt)
            return receipt, False
