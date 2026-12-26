"""PostgreSQL repository for the durable execution protocol.

The planner does not import this repository yet. It is an isolated P4 increment whose
transaction boundaries and fencing checks are tested before production wiring.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from .execution import (
    Checkpoint,
    DurableRun,
    ExecutionConflict,
    ExecutionEvent,
    ExecutionStatus,
    LeaseExpired,
)
from .execution_payload import PayloadCipher


class DurableStore:
    def __init__(self, dsn: str, payload_key: str | None = None):
        if not dsn.strip():
            raise ValueError("Missing durable execution DSN")
        self.dsn = dsn
        self.payload_cipher = PayloadCipher(payload_key) if payload_key else None

    def _connect(self):
        import psycopg

        return psycopg.connect(self.dsn, connect_timeout=3, options="-c statement_timeout=5000")

    def initialize(self) -> None:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS travel_execution_runs (
                    run_id UUID PRIMARY KEY, owner TEXT NOT NULL, status TEXT NOT NULL,
                    fencing_token BIGINT NOT NULL DEFAULT 0, lease_owner TEXT,
                    lease_until TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS travel_execution_checkpoints (
                    run_id UUID NOT NULL REFERENCES travel_execution_runs(run_id) ON DELETE CASCADE,
                    node_id TEXT NOT NULL, attempt INTEGER NOT NULL, input_digest CHAR(64) NOT NULL,
                    result_ref TEXT NOT NULL, result_digest CHAR(64) NOT NULL,
                    implementation TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (run_id, node_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS travel_execution_events (
                    run_id UUID NOT NULL REFERENCES travel_execution_runs(run_id) ON DELETE CASCADE,
                    event_seq BIGINT NOT NULL, status TEXT NOT NULL, actor TEXT NOT NULL,
                    fencing_token BIGINT NOT NULL, detail TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (run_id, event_seq)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS travel_execution_requests (
                    run_id UUID PRIMARY KEY REFERENCES travel_execution_runs(run_id) ON DELETE CASCADE,
                    owner TEXT NOT NULL, request_key TEXT NOT NULL,
                    fingerprint CHAR(64) NOT NULL, payload TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    UNIQUE (owner, request_key)
                )
            """)
            db.commit()

    def save_request(self, run_id: UUID, owner: str, key: str, fingerprint: str, payload: str):
        if self.payload_cipher is None:
            raise ValueError("durable request encryption is not configured")
        now = datetime.now(UTC)
        encrypted = self.payload_cipher.encrypt(payload)
        try:
            with self._connect() as db:
                db.execute(
                    """INSERT INTO travel_execution_requests
                       (run_id,owner,request_key,fingerprint,payload,created_at)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (run_id, owner, key, fingerprint, encrypted, now),
                )
                db.commit()
        except Exception as exc:
            import psycopg

            if isinstance(exc, psycopg.errors.UniqueViolation):
                raise ExecutionConflict("该请求标识已用于其他内容或正在执行") from exc
            raise

    def find_request(self, owner: str, key: str, fingerprint: str):
        with self._connect() as db:
            row = db.execute(
                """SELECT run_id,fingerprint FROM travel_execution_requests
                   WHERE owner=%s AND request_key=%s""",
                (owner, key),
            ).fetchone()
        if not row:
            return None
        if row[1] != fingerprint:
            raise ExecutionConflict("该请求标识已用于其他内容")
        return row[0]

    def request_payload(self, run_id: UUID) -> tuple[str, str, str, str]:
        if self.payload_cipher is None:
            raise ValueError("durable request encryption is not configured")
        with self._connect() as db:
            row = db.execute(
                """SELECT owner,request_key,fingerprint,payload
                   FROM travel_execution_requests WHERE run_id=%s""",
                (run_id,),
            ).fetchone()
        if not row:
            raise KeyError(str(run_id))
        return row[0], row[1], row[2], self.payload_cipher.decrypt(row[3])

    def create(self, run: DurableRun) -> None:
        now = datetime.now(UTC)
        with self._connect() as db:
            db.execute(
                """INSERT INTO travel_execution_runs
                   (run_id,owner,status,fencing_token,created_at,updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (run.run_id, run.owner, run.status, run.fencing_token, now, now),
            )
            self._event(db, run.run_id, 1, run.status, "api", run.fencing_token, "created", now)
            db.commit()

    def get(self, run_id: UUID) -> DurableRun:
        with self._connect() as db:
            row = db.execute(
                """SELECT run_id,owner,status,fencing_token,lease_owner,lease_until
                   FROM travel_execution_runs WHERE run_id=%s""",
                (run_id,),
            ).fetchone()
        if not row:
            raise KeyError(str(run_id))
        return DurableRun(
            owner=row[1],
            run_id=row[0],
            status=row[2],
            fencing_token=row[3],
            lease_owner=row[4],
            lease_until=row[5],
        )

    def checkpoints(self, run_id: UUID) -> dict[str, Checkpoint]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT node_id,attempt,input_digest,result_ref,result_digest,
                          implementation,expires_at
                   FROM travel_execution_checkpoints WHERE run_id=%s
                   ORDER BY node_id""",
                (run_id,),
            ).fetchall()
        return {
            row[0]: Checkpoint(
                node_id=row[0],
                attempt=row[1],
                input_digest=row[2],
                result_ref=row[3],
                result_digest=row[4],
                implementation=row[5],
                expires_at=row[6],
            )
            for row in rows
        }

    @staticmethod
    def _event(db, run_id, seq, status, actor, token, detail, now):
        db.execute(
            """INSERT INTO travel_execution_events
               (run_id,event_seq,status,actor,fencing_token,detail,created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (run_id, seq, status, actor, token, detail, now),
        )

    @staticmethod
    def _next_seq(db, run_id):
        return db.execute(
            "SELECT COALESCE(MAX(event_seq),0)+1 FROM travel_execution_events WHERE run_id=%s",
            (run_id,),
        ).fetchone()[0]

    def claim(self, worker: str, lease_seconds: int = 30, run_id: UUID | None = None):
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        now = datetime.now(UTC)
        until = now + timedelta(seconds=lease_seconds)
        with self._connect() as db:
            predicate = "status IN ('READY','RETRY')"
            args: tuple[object, ...] = ()
            if run_id is not None:
                predicate += " AND run_id=%s"
                args = (run_id,)
            row = db.execute(
                f"""SELECT run_id,owner,status,fencing_token,lease_owner,lease_until
                   FROM travel_execution_runs WHERE {predicate}
                   ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""",
                args,
            ).fetchone()
            if not row:
                db.commit()
                return None
            token = row[3] + 1
            db.execute(
                """UPDATE travel_execution_runs SET status='RUNNING',fencing_token=%s,
                   lease_owner=%s,lease_until=%s,updated_at=%s WHERE run_id=%s""",
                (token, worker, until, now, row[0]),
            )
            self._event(
                db,
                row[0],
                self._next_seq(db, row[0]),
                "RUNNING",
                worker,
                token,
                "lease acquired",
                now,
            )
            db.commit()
        return self.get(row[0]), token

    def expire_leases(self) -> int:
        now = datetime.now(UTC)
        with self._connect() as db:
            rows = db.execute(
                """SELECT run_id,fencing_token FROM travel_execution_runs
                   WHERE status='RUNNING' AND lease_until<=%s FOR UPDATE SKIP LOCKED""",
                (now,),
            ).fetchall()
            for run_id, token in rows:
                token += 1
                db.execute(
                    """UPDATE travel_execution_runs SET status='RETRY',fencing_token=%s,
                       lease_owner=NULL,lease_until=NULL,updated_at=%s WHERE run_id=%s""",
                    (token, now, run_id),
                )
                self._event(
                    db,
                    run_id,
                    self._next_seq(db, run_id),
                    "RETRY",
                    "reaper",
                    token,
                    "lease expired",
                    now,
                )
            db.commit()
        return len(rows)

    @staticmethod
    def _lease(db, run_id, worker, token, now):
        row = db.execute(
            """SELECT status,lease_owner,fencing_token,lease_until
               FROM travel_execution_runs WHERE run_id=%s FOR UPDATE""",
            (run_id,),
        ).fetchone()
        if (
            not row
            or row[0] != "RUNNING"
            or row[1] != worker
            or row[2] != token
            or not row[3]
            or row[3] <= now
        ):
            raise LeaseExpired("worker lease is no longer valid")

    def renew(self, run_id: UUID, worker: str, token: int, lease_seconds: int = 30):
        now = datetime.now(UTC)
        with self._connect() as db:
            self._lease(db, run_id, worker, token, now)
            db.execute(
                "UPDATE travel_execution_runs SET lease_until=%s,updated_at=%s WHERE run_id=%s",
                (now + timedelta(seconds=lease_seconds), now, run_id),
            )
            db.commit()

    def checkpoint(self, run_id: UUID, worker: str, token: int, value: Checkpoint):
        now = datetime.now(UTC)
        if value.expires_at <= now:
            raise ExecutionConflict("checkpoint already expired")
        with self._connect() as db:
            self._lease(db, run_id, worker, token, now)
            current = db.execute(
                "SELECT attempt FROM travel_execution_checkpoints WHERE run_id=%s AND node_id=%s FOR UPDATE",
                (run_id, value.node_id),
            ).fetchone()
            if current and current[0] >= value.attempt:
                raise ExecutionConflict("checkpoint attempt is stale")
            db.execute(
                """INSERT INTO travel_execution_checkpoints
                   (run_id,node_id,attempt,input_digest,result_ref,result_digest,implementation,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (run_id,node_id) DO UPDATE SET attempt=EXCLUDED.attempt,
                   input_digest=EXCLUDED.input_digest,result_ref=EXCLUDED.result_ref,
                   result_digest=EXCLUDED.result_digest,implementation=EXCLUDED.implementation,
                   expires_at=EXCLUDED.expires_at""",
                (
                    run_id,
                    value.node_id,
                    value.attempt,
                    value.input_digest,
                    value.result_ref,
                    value.result_digest,
                    value.implementation,
                    value.expires_at,
                ),
            )
            db.commit()

    def finish(self, run_id: UUID, worker: str, token: int, status: ExecutionStatus):
        if status not in {"DONE", "WAITING", "RETRY", "REVIEW", "RECONCILE"}:
            raise ValueError("invalid worker finish status")
        now = datetime.now(UTC)
        with self._connect() as db:
            self._lease(db, run_id, worker, token, now)
            db.execute(
                """UPDATE travel_execution_runs SET status=%s,lease_owner=NULL,
                   lease_until=NULL,updated_at=%s WHERE run_id=%s""",
                (status, now, run_id),
            )
            self._event(
                db,
                run_id,
                self._next_seq(db, run_id),
                status,
                worker,
                token,
                f"worker finished {status}",
                now,
            )
            db.commit()

    def cancel(self, run_id: UUID, actor: str = "api", owner: str | None = None):
        now = datetime.now(UTC)
        with self._connect() as db:
            row = db.execute(
                "SELECT owner,status,fencing_token FROM travel_execution_runs WHERE run_id=%s FOR UPDATE",
                (run_id,),
            ).fetchone()
            if not row:
                raise KeyError(str(run_id))
            if owner is not None and row[0] != owner:
                raise KeyError(str(run_id))
            if row[1] in {"DONE", "REVIEW", "CANCELLED"}:
                raise ExecutionConflict(f"cannot cancel from {row[1]}")
            token = row[2] + 1
            db.execute(
                """UPDATE travel_execution_runs SET status='CANCELLED',fencing_token=%s,
                   lease_owner=NULL,lease_until=NULL,updated_at=%s WHERE run_id=%s""",
                (token, now, run_id),
            )
            self._event(
                db,
                run_id,
                self._next_seq(db, run_id),
                "CANCELLED",
                actor,
                token,
                "cancelled",
                now,
            )
            db.commit()

    def events(self, run_id: UUID, after: int = 0) -> list[ExecutionEvent]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT run_id,event_seq,status,actor,fencing_token,created_at,detail
                   FROM travel_execution_events WHERE run_id=%s AND event_seq>%s ORDER BY event_seq""",
                (run_id, after),
            ).fetchall()
        return [
            ExecutionEvent(
                run_id=row[0],
                seq=row[1],
                status=row[2],
                actor=row[3],
                fencing_token=row[4],
                at=row[5],
                detail=row[6],
            )
            for row in rows
        ]
