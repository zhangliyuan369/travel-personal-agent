import asyncio
from unittest.mock import AsyncMock

import pytest
from travel.budget import Change
from travel.extraction import Extractor
from travel.runs import RunStore, Turn
from travel.runtime import BudgetRuntime
from travel.telemetry import Telemetry


def test_timeout_cancels_extraction_and_releases_key(tmp_path):
    tracing = Telemetry()
    store = RunStore(tmp_path / "db", tracing)
    store.initialize()
    turn = Turn(session_id="s1", message="按上限3000元核算一下")
    extractor = AsyncMock(spec=Extractor)
    runtime = BudgetRuntime(store, extractor, tracing, timeout=0.05)

    async def scenario():
        cancelled = asyncio.Event()

        async def block(message, telemetry):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        extractor.extract.side_effect = block
        with pytest.raises(TimeoutError), tracing.span("test") as root:
            await runtime.run("me", "r", turn, root)
        assert cancelled.is_set()
        assert store.preflight("me", "r", turn) is None
        extractor.extract.side_effect = None
        extractor.extract.return_value = Change(limit=3000)
        with tracing.span("retry") as root:
            result = await runtime.run("me", "r", turn, root)
        assert result.version == 1 and result.budget.limit == 3000

    asyncio.run(scenario())


def test_concurrent_duplicates_reuse_one_model_call(tmp_path):
    tracing = Telemetry()
    store = RunStore(tmp_path / "db", tracing)
    store.initialize()
    turn = Turn(session_id="s1", message="帮我安排2晚")
    extractor = AsyncMock(spec=Extractor)
    extractor.extract.return_value = Change(nights=2)
    runtime = BudgetRuntime(store, extractor, tracing)

    async def once():
        with tracing.span("test") as root:
            return await runtime.run("me", "r", turn, root)

    async def scenario():
        receipts = await asyncio.gather(*(once() for _ in range(10)))
        assert all(r == receipts[0] for r in receipts)
        assert extractor.extract.await_count == 1

    asyncio.run(scenario())
