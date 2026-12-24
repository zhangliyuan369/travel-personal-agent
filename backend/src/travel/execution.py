"""Pure durable-execution protocol primitives.

This module has no database or network dependency. It defines the invariants that a
PostgreSQL worker will enforce before the planner is moved off the synchronous path.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from .budget import StrictModel

ExecutionStatus = Literal[
    "READY",
    "RUNNING",
    "WAITING",
    "RETRY",
    "RECONCILE",
    "DONE",
    "REVIEW",
    "CANCELLED",
]

_ACTIVE = frozenset({"READY", "RETRY", "RUNNING", "WAITING", "RECONCILE"})
_ALLOWED = {
    "READY": frozenset({"RUNNING", "CANCELLED"}),
    "RUNNING": frozenset({"WAITING", "RETRY", "RECONCILE", "DONE", "REVIEW", "CANCELLED"}),
    "WAITING": frozenset({"READY", "CANCELLED"}),
    "RETRY": frozenset({"RUNNING", "CANCELLED"}),
    "RECONCILE": frozenset({"DONE", "REVIEW", "CANCELLED"}),
    "DONE": frozenset(),
    "REVIEW": frozenset(),
    "CANCELLED": frozenset(),
}


class ExecutionConflict(Exception):
    """The worker is stale or the requested transition violates the protocol."""


class LeaseExpired(ExecutionConflict):
    """The worker no longer owns a valid execution lease."""


class Checkpoint(StrictModel):
    """A safe reference to a completed node result, without raw prompt content."""

    node_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    attempt: int = Field(ge=1, strict=True)
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_ref: str = Field(min_length=1, max_length=512)
    result_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    implementation: str = Field(min_length=1, max_length=128)
    expires_at: datetime

    @model_validator(mode="after")
    def utc_expiry(self) -> Self:
        if self.expires_at.tzinfo is None:
            raise ValueError("checkpoint expiry must include timezone")
        return self

    @classmethod
    def from_reference(
        cls,
        node_id: str,
        attempt: int,
        input_value: str,
        result_ref: str,
        result_value: str,
        implementation: str,
        expires_at: datetime,
    ) -> Self:
        digest = lambda value: sha256(value.encode()).hexdigest()
        return cls(
            node_id=node_id,
            attempt=attempt,
            input_digest=digest(input_value),
            result_ref=result_ref,
            result_digest=digest(result_value),
            implementation=implementation,
            expires_at=expires_at,
        )


class ExecutionEvent(StrictModel):
    run_id: UUID
    seq: int = Field(ge=1, strict=True)
    status: ExecutionStatus
    actor: str = Field(min_length=1, max_length=128)
    fencing_token: int = Field(ge=0, strict=True)
    at: datetime
    detail: str = Field(min_length=1, max_length=256)


class DurableRun(StrictModel):
    """State machine shared by API and Worker implementations."""

    owner: str = Field(min_length=1, max_length=128)
    run_id: UUID = Field(default_factory=uuid4)
    status: ExecutionStatus = "READY"
    fencing_token: int = Field(default=0, ge=0, strict=True)
    lease_owner: str | None = None
    lease_until: datetime | None = None
    event_seq: int = Field(default=0, ge=0, strict=True)
    checkpoints: dict[str, Checkpoint] = Field(default_factory=dict)
    events: list[ExecutionEvent] = Field(default_factory=list)

    @staticmethod
    def now() -> datetime:
        return datetime.now(UTC)

    def _event(self, actor: str, detail: str, at: datetime) -> None:
        self.event_seq += 1
        self.events.append(
            ExecutionEvent(
                run_id=self.run_id,
                seq=self.event_seq,
                status=self.status,
                actor=actor,
                fencing_token=self.fencing_token,
                at=at,
                detail=detail,
            )
        )

    def _assert_lease(self, actor: str, token: int, at: datetime) -> None:
        if (
            self.status != "RUNNING"
            or self.lease_owner != actor
            or self.fencing_token != token
            or self.lease_until is None
            or self.lease_until <= at
        ):
            raise LeaseExpired("worker lease is no longer valid")

    def acquire(
        self, actor: str, *, lease_seconds: int = 30, at: datetime | None = None
    ) -> int:
        at = at or self.now()
        if self.status not in {"READY", "RETRY"}:
            raise ExecutionConflict(f"cannot acquire from {self.status}")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        self.fencing_token += 1
        self.lease_owner = actor
        self.lease_until = at + timedelta(seconds=lease_seconds)
        self.status = "RUNNING"
        self._event(actor, "lease acquired", at)
        return self.fencing_token

    def renew(
        self, actor: str, token: int, *, lease_seconds: int = 30, at: datetime | None = None
    ) -> None:
        at = at or self.now()
        self._assert_lease(actor, token, at)
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        self.lease_until = at + timedelta(seconds=lease_seconds)
        self._event(actor, "lease renewed", at)

    def transition(
        self,
        actor: str,
        target: ExecutionStatus,
        *,
        token: int | None = None,
        at: datetime | None = None,
    ) -> None:
        at = at or self.now()
        if target not in _ALLOWED[self.status]:
            raise ExecutionConflict(f"invalid transition {self.status}->{target}")
        if self.status == "RUNNING":
            if token is None:
                raise ExecutionConflict("running transition requires fencing token")
            self._assert_lease(actor, token, at)
        elif self.status == "WAITING" and target == "READY" or self.status == "RECONCILE" and target in {"DONE", "REVIEW"}:
            pass
        elif target != "CANCELLED" and self.status in _ACTIVE:
            raise ExecutionConflict("active transition requires a lease")
        self.status = target
        if target != "RUNNING":
            self.lease_owner = None
            self.lease_until = None
        self._event(actor, f"state {target}", at)

    def checkpoint(
        self, actor: str, token: int, value: Checkpoint, *, at: datetime | None = None
    ) -> None:
        at = at or self.now()
        self._assert_lease(actor, token, at)
        if value.expires_at <= at:
            raise ExecutionConflict("checkpoint already expired")
        previous = self.checkpoints.get(value.node_id)
        if previous and previous.attempt >= value.attempt:
            raise ExecutionConflict("checkpoint attempt is stale")
        self.checkpoints[value.node_id] = value
        self._event(actor, f"checkpoint {value.node_id}", at)

    def cancel(self, actor: str, *, at: datetime | None = None) -> None:
        at = at or self.now()
        if self.status in {"DONE", "REVIEW", "CANCELLED"}:
            raise ExecutionConflict(f"cannot cancel from {self.status}")
        self.fencing_token += 1
        self.status = "CANCELLED"
        self.lease_owner = None
        self.lease_until = None
        self._event(actor, "cancelled", at)
