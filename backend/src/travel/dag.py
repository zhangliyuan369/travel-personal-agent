"""Run a small, server-defined DAG. No ready-wave barrier or detached tasks."""

import asyncio
from collections.abc import Awaitable, Callable
from graphlib import TopologicalSorter
from typing import TypeVar

K = TypeVar("K")
T = TypeVar("T")


async def execute_dag(
    graph: dict[K, tuple[K, ...]],
    run: Callable[[K, list[T]], Awaitable[T]],
) -> list[T]:
    # Validate the entire plan before invoking any tools. TopologicalSorter
    # would otherwise implicitly create nodes for missing prerequisites.
    if any(parent not in graph for parents in graph.values() for parent in parents):
        raise ValueError("Unknown prerequisite")
    order = list(TopologicalSorter(graph).static_order())
    pending: dict[K, asyncio.Task[T]] = {}

    async def execute(node: K) -> T:
        inputs = [await pending[parent] for parent in graph[node]]
        return await run(node, inputs)

    async with asyncio.TaskGroup() as group:
        for node in order:
            pending[node] = group.create_task(execute(node))
    return [pending[node].result() for node in graph]
