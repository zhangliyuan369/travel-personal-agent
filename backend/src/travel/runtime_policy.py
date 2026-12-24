"""Per-run budgets and provider circuit breakers for the Agent runtime."""

import os
from dataclasses import dataclass, field
from time import monotonic


class ExecutionLimitExceeded(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RuntimeLimits:
    max_tool_calls: int = 12
    max_seconds: float = 45.0
    breaker_failures: int = 5
    breaker_cooldown: float = 15.0

    @classmethod
    def from_env(cls) -> "RuntimeLimits":
        return cls(
            max_tool_calls=int(os.getenv("TRAVEL_RUN_MAX_TOOL_CALLS", "12")),
            max_seconds=float(os.getenv("TRAVEL_RUN_MAX_SECONDS", "45")),
            breaker_failures=int(os.getenv("TRAVEL_PROVIDER_FAILURES", "5")),
            breaker_cooldown=float(os.getenv("TRAVEL_PROVIDER_COOLDOWN", "15")),
        )

    def __post_init__(self):
        if self.max_tool_calls < 1 or self.max_seconds <= 0:
            raise ValueError("runtime budget must be positive")
        if self.breaker_failures < 1 or self.breaker_cooldown <= 0:
            raise ValueError("circuit breaker settings must be positive")


@dataclass
class ExecutionBudget:
    limits: RuntimeLimits = field(default_factory=RuntimeLimits.from_env)
    started: float = field(default_factory=monotonic)
    tool_calls: int = 0

    def before_tool(self, name: str) -> None:
        elapsed = monotonic() - self.started
        if elapsed >= self.limits.max_seconds:
            raise ExecutionLimitExceeded("run_timeout", "任务超过运行时间预算")
        if self.tool_calls >= self.limits.max_tool_calls:
            raise ExecutionLimitExceeded("tool_budget_exceeded", "任务超过工具调用预算")
        self.tool_calls += 1

    def timeout_for(self, requested: float) -> float:
        remaining = self.limits.max_seconds - (monotonic() - self.started)
        if remaining <= 0:
            raise ExecutionLimitExceeded("run_timeout", "任务超过运行时间预算")
        return min(requested, remaining)

    def metadata(self) -> dict[str, str | int]:
        return {
            "tool_calls": self.tool_calls,
            "max_tool_calls": self.limits.max_tool_calls,
            "max_seconds": self.limits.max_seconds,
        }


@dataclass
class CircuitBreaker:
    limits: RuntimeLimits
    failures: int = 0
    opened_at: float | None = None

    def before_call(self) -> None:
        if self.opened_at is None:
            return
        if monotonic() - self.opened_at >= self.limits.breaker_cooldown:
            self.failures = 0
            self.opened_at = None
            return
        raise ExecutionLimitExceeded("provider_circuit_open", "上游服务暂不可用，请稍后重试")

    def success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def failure(self, retryable: bool) -> None:
        if not retryable:
            return
        self.failures += 1
        if self.failures >= self.limits.breaker_failures:
            self.opened_at = monotonic()
