"""Travel skill definitions and server-side defaults."""

from .budget import Assessment, Budget, Comparison, Ranking, assess, compare, rank
from .registry import Registry, Skill
from .telemetry import Telemetry
from .weather import Forecast, OpenMeteo, WeatherQuery


async def _estimate(args: Budget) -> Assessment:
    return assess(args)


async def _compare(args: Comparison, estimate: Assessment | None = None) -> Ranking:
    return rank(estimate) if estimate is not None else compare(args)


DEFAULT_ACCESS = frozenset({"budget_estimate", "trip_compare", "weather_query"})


def build_registry(tracing: Telemetry, weather: OpenMeteo) -> Registry:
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
    return registry
