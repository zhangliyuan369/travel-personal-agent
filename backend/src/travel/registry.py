"""Read-only, server-registered operations shared by HTTP and AgentScope."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from .budget import StrictModel
from .runtime_policy import (
    CircuitBreaker,
    ExecutionBudget,
    ExecutionLimitExceeded,
    RuntimeLimits,
)
from .telemetry import Telemetry, metadata


class SkillFailure(Exception):
    """Only static public error messages are returned to callers."""

    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    inputs: type[StrictModel]
    outputs: type[StrictModel]
    handler: Callable[..., Awaitable[StrictModel]]
    timeout: float = 2
    # Optional server-side input when both skills occur in the same plan.
    dependency: str | None = None
    needs_owner: bool = False


class Registry:
    def __init__(self, tracing: Telemetry):
        self.tracing = tracing
        self._skills: dict[str, Skill] = {}
        self._limits = RuntimeLimits.from_env()
        self._breakers: dict[str, CircuitBreaker] = {}

    def register(self, skill: Skill) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", skill.name) or skill.timeout <= 0:
            raise ValueError("Invalid skill definition")
        if skill.name in self._skills:
            raise ValueError("Duplicate skill")
        self._skills[skill.name] = skill

    def visible(self, allowed: frozenset[str]) -> list[Skill]:
        return [s for s in self._skills.values() if s.name in allowed]

    def lookup(self, name: str, allowed: frozenset[str]) -> Skill:
        if name not in allowed or name not in self._skills:
            raise SkillFailure(404, "unavailable", "技能不存在或未获授权")
        return self._skills[name]

    async def invoke(
        self,
        name: str,
        data: dict[str, Any],
        allowed: frozenset[str],
        *,
        upstream: dict | None = None,
        owner: str | None = None,
        budget: ExecutionBudget | None = None,
    ) -> StrictModel:
        skill = self.lookup(name, allowed)
        breaker = self._breakers.setdefault(name, CircuitBreaker(self._limits))
        with self.tracing.span(f"skill.{skill.name}", "tool") as span:
            try:
                breaker.before_call()
                if budget:
                    budget.before_tool(name)
                try:
                    args = skill.inputs.model_validate(data)
                except ValidationError as exc:
                    raise SkillFailure(422, "invalid_arguments", "请检查技能输入字段") from exc
                timeout = budget.timeout_for(skill.timeout) if budget else skill.timeout
                async with asyncio.timeout(timeout):
                    if skill.needs_owner:
                        if not owner:
                            raise SkillFailure(403, "forbidden", "缺少服务端身份")
                        result = await skill.handler(args, owner, self.tracing)
                    elif upstream is None:
                        result = await skill.handler(args)
                    else:
                        if not skill.dependency:
                            raise SkillFailure(
                                422, "unexpected_dependency", "技能不接受上游结果"
                            )
                        parent = self.lookup(skill.dependency, allowed)
                        result = await skill.handler(
                            args, parent.outputs.model_validate(upstream)
                        )
                validated = skill.outputs.model_validate(result.model_dump())
            except SkillFailure as exc:
                breaker.failure(exc.retryable)
                metadata(span, outcome=exc.code)
                raise
            except ExecutionLimitExceeded as exc:
                metadata(span, outcome=exc.code)
                raise SkillFailure(429 if exc.code != "provider_circuit_open" else 503, exc.code, exc.message, retryable=True) from exc
            except TimeoutError as exc:
                breaker.failure(True)
                metadata(span, outcome="timeout")
                raise SkillFailure(504, "timeout", "技能执行超时", retryable=True) from exc
            except Exception as exc:
                breaker.failure(False)
                metadata(span, outcome="failed")
                raise SkillFailure(502, "failed", "技能暂不可用或返回数据不完整") from exc
            else:
                breaker.success()
            metadata(span, outcome=getattr(validated, "status", "SUCCEEDED"))
            if budget:
                metadata(span, **budget.metadata())
            return validated
