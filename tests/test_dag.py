import asyncio
from graphlib import CycleError

import pytest
from travel.dag import execute_dag


def test_invalid_graph_does_not_start_any_node():
    async def run(name, inputs):
        pytest.fail("graph validation must happen before dispatch")

    with pytest.raises(CycleError):
        asyncio.run(execute_dag({"a": ("b",), "b": ("a",), "c": ()}, run))
    with pytest.raises(ValueError, match="Unknown prerequisite"):
        asyncio.run(execute_dag({"a": (), "b": ("unknown",)}, run))


def test_fan_in_uses_dependency_order_and_output_uses_request_order():
    async def run(name, inputs):
        return "".join(inputs) or name

    graph = {"summary": ("b", "a"), "a": (), "b": ()}
    assert asyncio.run(execute_dag(graph, run)) == ["ba", "a", "b"]


def test_cancelling_plan_joins_inflight_calls_without_starting_children():
    async def scenario():
        started = asyncio.Event()
        closed = []

        async def run(name, inputs):
            assert name != "child"
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.append(name)

        task = asyncio.create_task(execute_dag({"a": (), "b": (), "child": ("a",)}, run))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sorted(closed) == ["a", "b"]

    asyncio.run(scenario())
