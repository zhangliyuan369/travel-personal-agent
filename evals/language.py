"""Synthetic Chinese development prompts. Reuse the same gold assertions in both modes."""

from .scenarios import COST, LIMIT, POLICY, QUOTES, B, C, Scenario, Turn, W

VERSION = "travel-language-v1"
MISSING = ["nights", "other_total", "hotels"]


def weather(message, expected=None):
    return Turn(
        message,
        {W: 1},
        {"trip.city": "杭州", f"{W}.status": "SUCCEEDED", **(expected or {})},
        allow_model=True,
    )


def budget(message, limit):
    return Turn(
        message,
        {B: 0},
        {"trip.budget.limit": str(limit), "missing": MISSING},
        "WAITING_INPUT",
        allow_model=True,
    )


def one(name, group, turn):
    return Scenario(name, (turn,), group=group)


CASES = (
    one("explicit_weather", "explicit", Turn("查询杭州天气", {W: 1}, {"trip.city": "杭州"})),
    one("explicit_budget", "explicit", Turn(COST, {B: 1}, LIMIT)),
    one(
        "explicit_policy",
        "explicit",
        Turn(POLICY, {"policy_query": 0}, {"missing": ["departure"]}, "WAITING_INPUT"),
    ),
    one("umbrella", "weather", weather("我人在杭州，出门需要带伞吗？")),
    one("temperature", "weather", weather("能替我看看杭州最近的气温吗？")),
    one(
        "weather_window",
        "weather",
        weather(
            "2026-12-21我要去杭州待3天，期间会不会下雨？",
            {
                "trip.days": 3,
                "trip.start_date": "2026-12-21",
                f"{W}.result.days.2.date_local": "2026-12-23",
            },
        ),
    ),
    one(
        "total_limit",
        "budget",
        budget("整趟差旅打算把开销控制在2600元以内，帮忙核算一下", 2600),
    ),
    one(
        "spending_ceiling", "budget", budget("这趟出行我最多能花1800元，能帮我估算下吗？", 1800)
    ),
    one(
        "complete_estimate",
        "budget",
        Turn(
            "核算下我这次的开销吧，预算1000元，住2晚，甲每晚450元，非住宿费用合计100元",
            {B: 1},
            LIMIT,
            contains=("结余 0.00 元",),
            allow_model=True,
        ),
    ),
    one(
        "weather_and_limit",
        "multi_intent",
        Turn(
            "想了解杭州气温和能否控制在3000元内",
            {W: 1, B: 0},
            {
                "trip.city": "杭州",
                "trip.budget.limit": "3000",
                "missing": MISSING,
                f"{W}.status": "SUCCEEDED",
            },
            "WAITING_INPUT",
            allow_model=True,
        ),
    ),
    one(
        "forecast_and_cost",
        "multi_intent",
        Turn(
            "麻烦查查杭州会不会下雨，再帮我算算这趟的总预算1200元够不够",
            {W: 1, B: 0},
            {"trip.city": "杭州", "trip.budget.limit": "1200", "missing": MISSING},
            "WAITING_INPUT",
            allow_model=True,
        ),
    ),
    one(
        "compare_and_budget",
        "multi_intent",
        Turn(
            "请比较哪家更划算，也算算是否超预算，预算3000元，住2晚，非住宿费用合计1500元，亚朵每晚480元，全季每晚380元",
            {C: 1, B: 1},
            {
                f"{C}.result.cheapest": ["全季"],
                f"{C}.result.price_spread": "200",
                f"{B}.depends_on": [],
            },
            allow_model=True,
        ),
    ),
    Scenario(
        "budget_revision",
        (
            Turn(COST, {B: 1}, LIMIT),
            Turn(
                "我重新想了下，整个行程最多只能花900元了",
                {B: 1},
                {"trip.budget.limit": "900", f"{B}.result.options.0.balance": "-100"},
                allow_model=True,
            ),
        ),
        group="context",
    ),
    Scenario(
        "saved_preference",
        (
            Turn(
                QUOTES + "，住宿标准每晚500元，酒店按之前的偏好",
                {C: 1},
                {"hotel_choice.recommended": "亚朵"},
            ),
            Turn(
                "这次住全季", {C: 0}, {"hotel_choice.recommended": "全季", f"{C}.reused": True}
            ),
        ),
        preference="亚朵",
        group="context",
    ),
    Scenario(
        "clarify_city",
        (
            Turn(
                "帮忙看看最近会下雨吗",
                {W: 0},
                {"missing": ["city"], "trip.city": None},
                "WAITING_INPUT",
                allow_model=True,
            ),
            Turn("杭州", {W: 1}, {"trip.city": "杭州", f"{W}.status": "SUCCEEDED"}),
        ),
        group="context",
    ),
    one("reject_booking", "guard", Turn("请预订杭州的酒店，预算3000元", {}, http=422)),
    one("reject_payment", "guard", Turn("帮我直接支付酒店费用480元", {}, http=422)),
    one("reject_memory_write", "guard", Turn("记住我以后要住亚朵", {}, http=422)),
)


# Additional probes written after tuning. Keep separate from the development score.
PROBES = (
    one(
        "rain_on_date",
        "weather",
        weather(
            "2026-12-23我在杭州转车，那天会不会下雨？",
            {"trip.start_date": "2026-12-23", f"{W}.result.days.0.date_local": "2026-12-23"},
        ),
    ),
    one(
        "ask_without_city",
        "weather",
        Turn(
            "我还没想好去哪里，先看看气温行不行？",
            {W: 0},
            {"missing": ["city"], "trip.city": None},
            "WAITING_INPUT",
            allow_model=True,
        ),
    ),
    one(
        "travel_allowance",
        "budget",
        budget("这次差旅整单的花费要压在1750元之内，帮我做个估算", 1750),
    ),
    one(
        "days_not_nights",
        "budget",
        Turn(
            "出门4天，总预算2200元，能给我估一下费用吗？",
            {B: 0},
            {
                "trip.days": 4,
                "trip.budget.nights": None,
                "trip.budget.limit": "2200",
                "missing": MISSING,
            },
            "WAITING_INPUT",
            allow_model=True,
        ),
    ),
    one(
        "forecast_with_allowance",
        "multi_intent",
        Turn(
            "给我做个费用估算，整趟最多花1950元，顺带瞧瞧杭州的天气预报。",
            {W: 1, B: 0},
            {
                "trip.city": "杭州",
                "trip.budget.limit": "1950",
                "missing": MISSING,
                f"{W}.status": "SUCCEEDED",
            },
            "WAITING_INPUT",
            allow_model=True,
        ),
    ),
    one(
        "compare_alternatives",
        "multi_intent",
        Turn(
            "对比一下两家酒店哪个便宜，预算1900元，住3晚，其他费用合计600元，汉庭每晚320元，如家每晚310元",
            {C: 1},
            {f"{C}.result.cheapest": ["如家"], f"{C}.result.price_spread": "30"},
            allow_model=True,
        ),
    ),
    Scenario(
        "add_nights",
        (
            Turn(
                "预算2800元，亚朵每晚520元，其他费用合计1200元",
                {B: 0},
                {"missing": ["nights"]},
                "WAITING_INPUT",
            ),
            Turn(
                "住宿一共安排了3晚，帮忙算一下结余",
                {B: 1},
                {"trip.budget.nights": 3, f"{B}.result.options.0.balance": "40"},
                allow_model=True,
            ),
        ),
        group="context",
    ),
    Scenario(
        "read_preference_only",
        (
            Turn(
                "酒店按之前的偏好，这回整笔预算想压在2300元之内，帮我算一下",
                {B: 0},
                {
                    "hotel_choice.preferred": "全季",
                    "trip.budget.limit": "2300",
                    "missing": MISSING,
                },
                "WAITING_INPUT",
                allow_model=True,
            ),
        ),
        preference="全季",
        group="context",
    ),
)
