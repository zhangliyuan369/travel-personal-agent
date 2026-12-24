"""Async execution manager backed by the durable run state machine."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from .durable_store import DurableStore
from .execution import Checkpoint, DurableRun
from .planning import Planner, PlanTurn
from .runs import StorageUnavailable
from .telemetry import Telemetry

logger = logging.getLogger(__name__)


class ExecutionManager:
    def __init__(self, planner: Planner, store: DurableStore | None, tracing: Telemetry):
        self.planner = planner
        self.store = store
        self.tracing = tracing
        self.tasks: dict[UUID, asyncio.Task] = {}

    async def submit(self, owner: str, key: str, turn: PlanTurn, allowed) -> dict:
        if self.store is None:
            raise StorageUnavailable()
        cached, _ = await asyncio.to_thread(self.planner.store.read, owner, key, turn)
        if cached:
            return {
                "status": "DONE",
                "durable_run_id": str(cached.durable_run_id or ""),
                "run_id": str(cached.run_id),
                "version": cached.version,
            }
        durable = DurableRun(owner=owner)
        try:
            await asyncio.to_thread(self.store.create, durable)
            claimed = await asyncio.to_thread(
                self.store.claim, self.planner.worker_id, 30, durable.run_id
            )
            if claimed is None:
                raise RuntimeError("durable run was not claimable")
            _, token = claimed
        except Exception as exc:
            raise StorageUnavailable() from exc
        task = asyncio.create_task(self._execute(durable, token, owner, key, turn, allowed))
        self.tasks[durable.run_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(durable.run_id, None))
        return {"status": "RUNNING", "durable_run_id": str(durable.run_id)}

    async def _execute(self, durable, token, owner, key, turn, allowed):
        assert self.store is not None
        try:
            with self.tracing.span("travel.execution", "chain", root=True) as root:
                result = await self.planner._run(
                    owner,
                    key,
                    turn,
                    allowed,
                    root,
                    durable_run_id=durable.run_id,
                )
            checkpoint = Checkpoint.from_reference(
                "plan",
                1,
                turn.fingerprint(),
                f"receipt://plan/{result.run_id}/{result.version}",
                result.model_dump_json(),
                "travel.planner@0.16.0",
                datetime.now(UTC) + timedelta(hours=24),
            )
            await asyncio.to_thread(
                self.store.checkpoint,
                durable.run_id,
                self.planner.worker_id,
                token,
                checkpoint,
            )
            terminal = {"SUCCEEDED": "DONE", "WAITING_INPUT": "WAITING"}.get(
                result.status, "REVIEW"
            )
            await asyncio.to_thread(
                self.store.finish,
                durable.run_id,
                self.planner.worker_id,
                token,
                terminal,
            )
        except asyncio.CancelledError:
            try:
                await asyncio.to_thread(
                    self.store.cancel, durable.run_id, "manager", owner
                )
            except Exception as exc:  # noqa: BLE001 - preserve cancellation
                logger.warning("durable cancel cleanup failed: %s", type(exc).__name__)
            raise
        except Exception:
            try:
                await asyncio.to_thread(
                    self.store.finish,
                    durable.run_id,
                    self.planner.worker_id,
                    token,
                    "RETRY",
                )
            except Exception as exc:  # noqa: BLE001 - preserve execution failure
                logger.warning("durable retry marker failed: %s", type(exc).__name__)
            raise

    async def cancel(self, run_id: UUID, owner: str) -> None:
        if self.store is None:
            raise StorageUnavailable()
        await asyncio.to_thread(self.store.cancel, run_id, owner, owner)
        task = self.tasks.get(run_id)
        if task and not task.done():
            task.cancel()

    async def shutdown(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
