"""Fixed, fictional API conversations. Expected values are independent of application code."""

from dataclasses import dataclass, field
from typing import Literal

B = "budget_estimate"
C = "trip_compare"
P = "policy_query"
W = "weather_query"
I = "itinerary_plan"


@dataclass(frozen=True)
class Turn:
    request: str | dict
    # Every planned skill, including zero-call slots and retries.
    calls: dict[str, int]
    expected: dict = field(default_factory=dict)
    status: str = "SUCCEEDED"
    contains: tuple[str, ...] = ()
    action: Literal["new", "replay", "stale", "foreign", "key_conflict"] = "new"
    http: int = 200
    allow_model: bool = False


@dataclass(frozen=True)
class Scenario:
    name: str
    turns: tuple[Turn, ...]
    preference: str | None = None
    weather: tuple[int | Literal["timeout"], ...] = ()
    denied: bool = False
    group: str = "regression"


TRIP = "2026-12-21从北京去杭州出差三天"
QUOTES = "预算3000元，住2晚，非住宿费用合计1500元，比较亚朵和全季的住宿费用，亚朵每晚480元，全季每晚380元"
POLICY = "杭州出差住亚朵每晚480元，按照公司差旅政策能报销吗？"
COST = "预算1000元，住两晚，非住宿费用合计100元，甲每晚450元，看看预算够不够"
LIMIT = {f"{B}.result.options.0.balance": "0", f"{B}.result.options.0.within_budget": True}
GOOD = {f"{C}.result.within_both_limits": ["全季"], f"{C}.result.price_spread": "200"}
CAP = {f"{P}.result.nightly_cap": "400", f"{P}.result.citations.0.version": "2026-B"}
MEETING = "第二天14:00-16:00在会展中心开会，第二天16:00-18:00必去西湖60分钟，统一通勤30分钟"

CASES = (
    Scenario(
        "budget_boundary",
        (
            Turn(COST, {B: 1}, LIMIT, contains=("结余 0.00 元",)),
            Turn(
                "预算999元",
                {B: 1},
                {f"{B}.result.options.0.balance": "-1"},
                contains=("超预算 1.00 元",),
            ),
        ),
    ),
    Scenario(
        "missing_quote",
        (
            Turn(
                "比较亚朵和全季的住宿费用，预算3000元，住两晚，非住宿费用合计1500元，亚朵每晚480元",
                {C: 0},
                {"missing": ["hotels.全季"]},
                "WAITING_INPUT",
            ),
            Turn("全季每晚380元，住宿标准每晚400元", {C: 1}, GOOD),
        ),
    ),
    Scenario(
        "policy_followup",
        (
            Turn(POLICY, {P: 0}, {"missing": ["departure"]}, "WAITING_INPUT"),
            Turn(
                "2026-12-21，住两晚",
                {P: 1},
                {**CAP, f"{P}.result.citations.1.section": "A02"},
                contains=("160.00 元", "特批"),
            ),
            Turn(
                QUOTES + "，看看预算够不够，这次住亚朵",
                {P: 1, B: 1, C: 1},
                {
                    **CAP,
                    **GOOD,
                    "hotel_choice.recommended": "全季",
                    "trip.budget.nightly_cap": None,
                    f"{B}.depends_on": [P],
                    f"{C}.depends_on": [B],
                },
            ),
            Turn(
                "改去青岛，亚朵每晚480元，全季每晚380元，非住宿费用合计1500元",
                {P: 1, B: 1, C: 1},
                {
                    f"{P}.error": "insufficient_evidence",
                    f"{P}.result.citations": [],
                    f"{C}.result.within_both_limits": None,
                    "hotel_choice.recommended": None,
                },
                "PARTIAL",
                ("2460.00", "暂不推荐"),
            ),
        ),
    ),
    Scenario(
        "policy_date_boundary",
        (
            Turn(
                {
                    "city": "杭州",
                    "departure": "2026-06-30",
                    "policy_question": "住宿标准是多少",
                },
                {P: 1},
                {f"{P}.result.nightly_cap": "350", f"{P}.result.citations.0.version": "2026-A"},
            ),
            Turn(
                "住两晚",
                {P: 1},
                {f"{P}.error": "version_boundary", f"{P}.result.citations": []},
                "FAILED",
            ),
            Turn("改为2026-07-01", {P: 1}, CAP),
        ),
    ),
    Scenario(
        "unsupported_policy",
        (
            Turn(
                "杭州出差酒店押金可以报销吗，2026-12-21",
                {P: 1},
                {
                    f"{P}.error": "insufficient_evidence",
                    f"{P}.result.citations": [],
                    f"{P}.result.nightly_cap": None,
                },
                "FAILED",
                ("无法确认",),
            ),
        ),
    ),
    Scenario(
        "preference_override",
        (
            Turn(
                QUOTES + "，酒店按之前的偏好，住宿标准每晚500元",
                {C: 1},
                {"hotel_choice.recommended": "亚朵"},
            ),
            Turn(
                "这次住全季", {C: 0}, {"hotel_choice.recommended": "全季", f"{C}.reused": True}
            ),
        ),
        preference="亚朵",
    ),
    Scenario(
        "preference_under_cap",
        (
            Turn(
                QUOTES + "，酒店按之前的偏好，住宿标准每晚400元",
                {C: 1},
                {**GOOD, "hotel_choice.preferred": "亚朵", "hotel_choice.recommended": "全季"},
            ),
        ),
        preference="亚朵",
    ),
    Scenario(
        "schedule_repair",
        (
            Turn(
                TRIP + "，第二天下午两点到四点开会，有空去趟西湖",
                {I: 1},
                {"missing": ["place.会议", "window.西湖"]},
                "WAITING_INPUT",
            ),
            Turn(
                "会议地点是会展中心，第二天16:00-17:20必去西湖60分钟",
                {I: 1},
                {"missing": ["travel.会展中心→西湖"]},
                "WAITING_INPUT",
            ),
            Turn(
                "会展中心到西湖通勤30分钟",
                {I: 1},
                {f"{I}.error": "infeasible"},
                "FAILED",
                ("还差 10 分钟",),
            ),
            Turn(
                "第二天16:00-18:00必去西湖60分钟",
                {I: 1},
                {
                    f"{I}.result.visits.0.start": "14:00",
                    f"{I}.result.visits.0.end": "16:00",
                    f"{I}.result.visits.1.start": "16:30",
                    f"{I}.result.visits.1.end": "17:30",
                    f"{I}.result.visits.1.travel_before": 30,
                },
            ),
        ),
    ),
    Scenario(
        "all_skills",
        (
            Turn(
                f"{TRIP}，查天气，{QUOTES}，看看预算够不够，查询住宿政策，{MEETING}",
                {P: 1, B: 1, C: 1, W: 1, I: 1},
                {
                    **GOOD,
                    **CAP,
                    f"{W}.result.days.0.date_local": "2026-12-21",
                    f"{I}.result.visits.1.start": "16:30",
                    f"{B}.result.options.0.lodging_excess": "160",
                },
            ),
            Turn(
                "预算2300元",
                {P: 1, B: 1, C: 1, W: 0, I: 0},
                {
                    **GOOD,
                    f"{I}.reused": True,
                    f"{W}.reused": True,
                    f"{B}.result.options.0.balance": "-160",
                },
            ),
        ),
    ),
    Scenario(
        "weather_retry",
        (
            Turn(
                TRIP + "，查天气，" + COST,
                {W: 2, B: 1},
                {**LIMIT, f"{W}.result.days.2.date_local": "2026-12-23"},
            ),
        ),
        weather=("timeout",),
    ),
    Scenario(
        "weather_exhausted",
        (
            Turn(
                TRIP + "，查天气，" + COST,
                {W: 2, B: 1},
                {**LIMIT, f"{W}.error": "weather_unavailable"},
                "PARTIAL",
            ),
            Turn(
                "预算1200元",
                {W: 0, B: 1},
                {f"{W}.error": "previous_failure", f"{B}.result.options.0.balance": "200"},
                "PARTIAL",
            ),
        ),
        weather=(503, 503),
    ),
    Scenario(
        "rate_limited",
        (
            Turn(
                TRIP + "，查天气，" + COST,
                {W: 1, B: 1},
                {**LIMIT, f"{W}.status": "FAILED"},
                "PARTIAL",
            ),
        ),
        weather=(429,),
    ),
    Scenario(
        "request_replay",
        (
            Turn(COST, {B: 1}, LIMIT),
            Turn(COST, {}, LIMIT, action="replay"),
            Turn("预算3000元", {}, action="key_conflict", http=409),
        ),
    ),
    Scenario(
        "stale_revision",
        (
            Turn(COST, {B: 1}, LIMIT),
            Turn("预算900元", {B: 1}, {f"{B}.result.options.0.balance": "-100"}),
            Turn("预算500元", {}, action="stale", http=409),
        ),
    ),
    Scenario(
        "owner_isolation",
        (
            Turn(COST, {B: 1}, LIMIT),
            Turn("预算500元", {}, action="foreign", http=404),
        ),
    ),
    Scenario("unauthorized_skill", (Turn(POLICY, {}, http=403),), denied=True),
)
