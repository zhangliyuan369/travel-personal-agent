"""Budget turn orchestration shared by the HTTP adapter and offline tests."""

import asyncio
import sqlite3

from opentelemetry.trace import Span

from .budget import Change
from .extraction import Extractor, UnsupportedInput, parse_explicit
from .runs import Conflict, NotFound, Receipt, RunStore, StorageUnavailable, Turn
from .telemetry import Telemetry, metadata


class ModelUnavailable(Exception):
    pass


class BudgetRuntime:
    def __init__(
        self,
        store: RunStore,
        extractor: Extractor | None,
        telemetry: Telemetry,
        *,
        timeout: float = 25,
    ):
        self.store = store
        self.extractor = extractor
        self.telemetry = telemetry
        self.timeout = timeout
        self.locks = [asyncio.Lock() for _ in range(64)]

    async def run(self, owner: str, key: str, turn: Turn, root: Span) -> Receipt:
        try:
            if turn.budget is not None:
                metadata(root, route="structured")
                receipt = await self._commit(owner, key, turn, turn.budget, root)
            else:
                # Only unstructured requests risk duplicate model calls in one process.
                async with self.locks[hash((owner, key)) % len(self.locks)]:
                    receipt = await self._text(owner, key, turn, root)
        except (
            Conflict,
            NotFound,
            UnsupportedInput,
            TimeoutError,
            ModelUnavailable,
            sqlite3.OperationalError,
            StorageUnavailable,
            asyncio.CancelledError,
        ) as exc:
            metadata(root, outcome=type(exc).__name__)
            raise
        metadata(
            root,
            outcome=receipt.status,
            run_id=str(receipt.run_id),
            version=receipt.version,
            missing_count=len(receipt.missing),
            option_count=len(receipt.options),
        )
        return receipt

    async def _text(self, owner: str, key: str, turn: Turn, root: Span) -> Receipt:
        with self.telemetry.span("turn.preflight"):
            cached = await asyncio.to_thread(self.store.preflight, owner, key, turn)
        if cached:
            metadata(root, route="replay", replay=1)
            return cached
        assert turn.message is not None
        with self.telemetry.span("budget.route"):
            metadata(root, route="rules")
            change = parse_explicit(turn.message)
        if change is None:
            if self.extractor is None:
                metadata(root, route="unsupported")
                raise UnsupportedInput()
            metadata(root, route="agentscope")
            with self.telemetry.span("budget.extract", "agent"):
                try:
                    async with asyncio.timeout(self.timeout):
                        change = await self.extractor.extract(turn.message, self.telemetry)
                except (UnsupportedInput, TimeoutError):
                    raise
                except Exception as exc:
                    raise ModelUnavailable() from exc
        return await self._commit(owner, key, turn, change, root)

    async def _commit(
        self, owner: str, key: str, turn: Turn, change: Change, root: Span
    ) -> Receipt:
        with self.telemetry.span("turn.commit"):
            receipt, replay = await asyncio.to_thread(
                self.store.submit, owner, key, turn, change
            )
        metadata(root, replay=int(replay))
        return receipt
