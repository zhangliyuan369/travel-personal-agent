"""Async execution manager backed by the durable run state machine."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from .durable_store import DurableStore
from .execution import Checkpoint, DurableRun, ExecutionConflict
from .planning import Planner, PlanTurn
from .runs import StorageUnavailable
from .telemetry import Telemetry

logger = logging.getLogger(__name__)


class ExecutionManager:
    def __init__(
        self,
        planner: Planner,
        store: DurableStore | None,
        tracing: Telemetry,
        policy=None,
    ):
        self.planner = planner
        self.store = store
        self.tracing = tracing
        self.policy = policy
        self.tasks: dict[UUID, asyncio.Task] = {}
        self.poller: asyncio.Task | None = None
        self.stopping = False

    async def start(self) -> None:
        if self.store is not None and self.poller is None:
            self.stopping = False
            self.poller = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        assert self.store is not None
        while not self.stopping:
            try:
                await asyncio.to_thread(self.store.expire_leases)
                claimed = await asyncio.to_thread(
                    self.store.claim, self.planner.worker_id, 30
                )
                if claimed:
                    run, token = claimed
                    try:
                        owner, key, _, payload = await asyncio.to_thread(
                            self.store.request_payload, run.run_id
                        )
                    except Exception as exc:  # noqa: BLE001 - quarantine corrupt work
                        logger.error(
                            "durable request payload unavailable for %s: %s",
                            run.run_id,
                            type(exc).__name__,
                        )
                        await asyncio.to_thread(
                            self.store.finish,
                            run.run_id,
                            self.planner.worker_id,
                            token,
                            "REVIEW",
                        )
                        continue
                    turn = PlanTurn.model_validate_json(payload)
                    allowed = self.policy(owner) if self.policy else frozenset()
                    self._schedule(run, token, owner, key, turn, allowed)
                else:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the poller alive
                logger.warning("durable worker poll failed: %s", type(exc).__name__)
                await asyncio.sleep(1)

    def _schedule(self, durable, token, owner, key, turn, allowed) -> None:
        if durable.run_id in self.tasks and not self.tasks[durable.run_id].done():
            return
        task = asyncio.create_task(self._execute(durable, token, owner, key, turn, allowed))
        self.tasks[durable.run_id] = task
        task.add_done_callback(lambda done: self._forget_task(durable.run_id, done))

    def _forget_task(self, run_id: UUID, task: asyncio.Task) -> None:
        if self.tasks.get(run_id) is task:
            self.tasks.pop(run_id, None)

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
        fingerprint = turn.fingerprint()
        existing = await asyncio.to_thread(self.store.find_request, owner, key, fingerprint)
        if existing:
            durable = await asyncio.to_thread(self.store.get, existing)
            if durable.status == "RUNNING":
                return {"status": "RUNNING", "durable_run_id": str(existing)}
            if durable.status in {"DONE", "WAITING", "REVIEW", "CANCELLED"}:
                return {"status": durable.status, "durable_run_id": str(existing)}
            claimed = await asyncio.to_thread(
                self.store.claim, self.planner.worker_id, 30, existing
            )
            if claimed:
                run, token = claimed
                self._schedule(run, token, owner, key, turn, allowed)
                return {"status": "RUNNING", "durable_run_id": str(existing)}
        durable = DurableRun(owner=owner)
        try:
            await asyncio.to_thread(self.store.create, durable)
            await asyncio.to_thread(
                self.store.save_request,
                durable.run_id,
                owner,
                key,
                fingerprint,
                turn.model_dump_json(),
            )
            claimed = await asyncio.to_thread(
                self.store.claim, self.planner.worker_id, 30, durable.run_id
            )
            if claimed is None:
                raise RuntimeError("durable run was not claimable")
            _, token = claimed
        except ExecutionConflict:
            raise
        except Exception as exc:
            raise StorageUnavailable() from exc
        self._schedule(durable, token, owner, key, turn, allowed)
        return {"status": "RUNNING", "durable_run_id": str(durable.run_id)}

    async def _execute(self, durable, token, owner, key, turn, allowed):
        assert self.store is not None
        heartbeat = asyncio.create_task(
            self._heartbeat(durable.run_id, token), name=f"lease-{durable.run_id}"
        )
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
                if self.stopping:
                    await asyncio.to_thread(
                        self.store.finish,
                        durable.run_id,
                        self.planner.worker_id,
                        token,
                        "RETRY",
                    )
                else:
                    await asyncio.to_thread(self.store.cancel, durable.run_id, "manager", owner)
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
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _heartbeat(self, run_id: UUID, token: int) -> None:
        assert self.store is not None
        while True:
            await asyncio.sleep(10)
            try:
                await asyncio.to_thread(
                    self.store.renew, run_id, self.planner.worker_id, token, 30
                )
            except Exception as exc:  # noqa: BLE001 - execution reports the fence loss
                logger.warning("durable lease renewal failed: %s", type(exc).__name__)
                return

    async def cancel(self, run_id: UUID, owner: str) -> None:
        if self.store is None:
            raise StorageUnavailable()
        await asyncio.to_thread(self.store.cancel, run_id, owner, owner)
        task = self.tasks.get(run_id)
        if task and not task.done():
            task.cancel()

    async def shutdown(self) -> None:
        self.stopping = True
        if self.poller:
            self.poller.cancel()
            await asyncio.gather(self.poller, return_exceptions=True)
            self.poller = None
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
