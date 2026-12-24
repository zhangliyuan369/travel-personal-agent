import asyncio

import pytest
from travel.budget import Assessment, Budget
from travel.registry import Registry, Skill, SkillFailure
from travel.runtime_policy import ExecutionBudget, ExecutionLimitExceeded, RuntimeLimits
from travel.telemetry import Telemetry


def test_execution_budget_limits_tool_calls_and_timeout():
    budget = ExecutionBudget(RuntimeLimits(max_tool_calls=2, max_seconds=10))
    budget.before_tool("first")
    budget.before_tool("second")
    with pytest.raises(ExecutionLimitExceeded, match="工具调用预算"):
        budget.before_tool("third")

    expired = ExecutionBudget(RuntimeLimits(max_tool_calls=2, max_seconds=0.001))
    expired.started -= 1
    with pytest.raises(ExecutionLimitExceeded, match="运行时间预算"):
        expired.timeout_for(1)


def test_registry_opens_provider_breaker_after_retryable_failures():
    async def unavailable(args):
        raise TimeoutError()

    registry = Registry(Telemetry())
    registry._limits = RuntimeLimits(breaker_failures=2, breaker_cooldown=30)
    registry.register(Skill("slow", "test", Budget, Assessment, unavailable, 0.01))
    for _ in range(2):
        with pytest.raises(SkillFailure, match="超时"):
            asyncio.run(registry.invoke("slow", {}, frozenset({"slow"})))
    with pytest.raises(SkillFailure) as error:
        asyncio.run(registry.invoke("slow", {}, frozenset({"slow"})))
    assert error.value.code == "provider_circuit_open"
