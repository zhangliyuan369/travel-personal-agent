"""Travel skill definitions and server-side defaults."""

import asyncio

from .budget import Assessment, Budget, Comparison, Ranking, assess, compare, rank
from .itinerary import ItineraryInput, ItineraryResult, solve
from .policy import PolicyQuery, PolicyResult, PolicyService
from .registry import Registry, Skill
from .telemetry import Telemetry
from .weather import Forecast, OpenMeteo, WeatherQuery


async def _estimate(args: Budget) -> Assessment:
    return assess(args)


async def _compare(args: Comparison, estimate: Assessment | None = None) -> Ranking:
    return rank(estimate) if estimate is not None else compare(args)


async def _schedule(args: ItineraryInput) -> ItineraryResult:
    return await asyncio.to_thread(solve, args)


DEFAULT_ACCESS = frozenset(
    {"budget_estimate", "trip_compare", "weather_query", "itinerary_plan", "policy_query"}
)


def build_registry(tracing: Telemetry, weather: OpenMeteo, policies: PolicyService) -> Registry:
    registry = Registry(tracing)
    registry.register(
        Skill(
            "budget_estimate",
            "按全程非住宿合计、酒店单晚价和晚数估算总费用。",
            Budget,
            Assessment,
            _estimate,
        )
    )
    registry.register(
        Skill(
            "trip_compare",
            "对同一行程的至少两个酒店方案比较总价、预算和住宿标准。",
            Comparison,
            Ranking,
            _compare,
            dependency="budget_estimate",
        )
    )
    registry.register(
        Skill(
            "weather_query",
            "按城市查询当地今天起五天的天气，可用省州消歧。",
            WeatherQuery,
            Forecast,
            weather,
            timeout=12,
        )
    )
    registry.register(
        Skill(
            "itinerary_plan",
            "按固定会议、活动时间窗与明确的通勤时长安排日程。",
            ItineraryInput,
            ItineraryResult,
            _schedule,
            timeout=3,
        )
    )
    registry.register(
        Skill(
            "policy_query",
            "按出行城市、日期和员工身份查询差旅政策并引用适用条款。",
            PolicyQuery,
            PolicyResult,
            policies.invoke,
            timeout=15,
            needs_owner=True,
        )
    )
    return registry
