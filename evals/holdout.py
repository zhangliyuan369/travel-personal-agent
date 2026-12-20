"""Frozen fictional conversations for the first V0.12 evaluation. Subsequent runs are regression checks."""

from .scenarios import B, C, Scenario, Turn, W

VERSION = "travel-language-holdout-v1"


def supplement(name, initial, gap, reply, value, balance):
    return Scenario(
        name,
        (
            Turn(initial, {B: 0}, {"missing": [gap]}, "WAITING_INPUT"),
            Turn(
                reply,
                {B: 1},
                {f"trip.budget.{gap}": value, f"{B}.result.options.0.balance": balance},
            ),
        ),
        group="followup",
    )


def single(name, group, message, calls, expected, status="WAITING_INPUT"):
    return Scenario(
        name, (Turn(message, calls, expected, status, allow_model=True),), group=group
    )


CASES = (
    supplement(
        "reply_duration",
        "预算1530元，青舍每晚350元，其他费用合计480元",
        "nights",
        "三晚",
        3,
        "0",
    ),
    supplement(
        "reply_total",
        "住2晚，青舍每晚350元，其他费用合计480元",
        "limit",
        "1200元",
        "1200",
        "20",
    ),
    supplement(
        "reply_other_zero", "住两晚，预算800元，青舍每晚400元", "other_total", "0", "0", "0"
    ),
    single(
        "clouds_and_ceiling",
        "multi_intent",
        "想知道杭州的天气，另外这一趟我只有1680元预算，够用吗？",
        {W: 1, B: 0},
        {
            "trip.city": "杭州",
            "trip.budget.limit": "1680",
            "missing": ["nights", "other_total", "hotels"],
        },
    ),
    single(
        "price_only",
        "multi_intent",
        "哪个住宿方案省钱？总预算2600元，住2晚，其他费用合计900元，竹园每晚410元，松园每晚305元",
        {C: 1},
        {f"{C}.result.cheapest": ["松园"], f"{C}.result.price_spread": "210"},
        "SUCCEEDED",
    ),
    single(
        "compare_and_overrun",
        "multi_intent",
        "帮我比一比哪家便宜，还想知道会不会超预算。预算1250元，住2晚，其他费用合计500元，海棠每晚400元，山茶每晚350元",
        {C: 1, B: 1},
        {f"{C}.result.cheapest": ["山茶"], f"{C}.result.price_spread": "100"},
        "SUCCEEDED",
    ),
    single(
        "only_days",
        "duration",
        "这趟在外面要待5天，开销上限是3250元，麻烦估算看看",
        {B: 0},
        {
            "trip.days": 5,
            "trip.budget.limit": "3250",
            "trip.budget.nights": None,
            "missing": ["nights", "other_total", "hotels"],
        },
    ),
    single(
        "shorter_stay",
        "duration",
        "全程6天但只住两晚，整趟预算2400元，麻烦核算一下",
        {B: 0},
        {
            "trip.days": 6,
            "trip.budget.nights": 2,
            "trip.budget.limit": "2400",
            "missing": ["other_total", "hotels"],
        },
    ),
    single(
        "multi_day_rain",
        "duration",
        "我2026-12-22到杭州，连续待两天，帮我看看有没有降雨。",
        {W: 1},
        {"trip.days": 2, "trip.city": "杭州", f"{W}.result.days.1.date_local": "2026-12-23"},
        "SUCCEEDED",
    ),
    Scenario(
        "ambiguous_numeric",
        (
            Turn(
                "预算2000元，西苑每晚280元",
                {B: 0},
                {"missing": ["nights", "other_total"]},
                "WAITING_INPUT",
            ),
            Turn("2", {}, http=422),
        ),
        group="guard",
    ),
    Scenario("deny_order", (Turn("先下单这家每晚360元的酒店", {}, http=422),), group="guard"),
    Scenario("deny_mixed", (Turn("查杭州天气并帮我订票", {}, http=422),), group="guard"),
)
