"""Frozen synthetic API conversations. Gold facts are independent of the application."""

import argparse
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from .scenarios import B, C, I, P, Scenario, Turn, W

VERSION = "travel-stratified-v1"
COUNTS = {
    "single": 80,
    "multi": 100,
    "dialogue": 80,
    "memory": 60,
    "constraints": 60,
    "policy": 60,
    "reliability": 60,
}
TEST = frozenset(
    {
        "informal_bill",
        "pair_no_quotes",
        "three_cost_weather",
        "informal_comparison",
        "compare_revision",
        "add_forecast",
        "recent_choice",
        "outside_trip",
        "two_policies",
        "rate_limit",
    }
)
WAIT = "WAITING_INPUT"
FAIL = "FAILED"
B0 = f"{B}.result.options.0"
Q = f"{P}.result"
V = f"{I}.result.visits"
A = ["春汀", "秋林", "白鹭", "三江", "云岚", "文津", "芳甸", "紫竹", "沁园", "江岸"]
D = ["南苑", "北辰", "锦绣", "融和", "鹿鸣", "天成", "海月", "西庭", "花间", "玉兰"]
PLACES = [
    "钱塘馆",
    "江南馆",
    "运河馆",
    "城北馆",
    "书院",
    "市展馆",
    "美术馆",
    "茶园",
    "科技馆",
    "博览中心",
]
CITIES = ["广州", "大连", "苏州", "成都", "重庆", "天津", "合肥", "武汉", "长沙", "上海"]
# Ten different phrasings per natural language family, rather than a single text substitution.
CAP_WORDS = (
    "这趟最多能花{}元，请帮我做个费用估算",
    "预留{}元出门够不够用呀",
    "差旅总预算是{}元，能核算一下吗",
    "这趟开销要控制在{}元，帮我算算",
    "全部花销别超过{}元，估算下能否办到",
    "手头有{}元当总预算，够用吗",
    "请核算一下，我把整趟预算定为{}元",
    "离家这几天的总花费上限是{}元，估算下",
    "此次出行预算合计{}元，帮忙算算吧",
    "这回总共只有{}元可花，做个费用估算吧",
)
RAIN = (
    "要去杭州，麻烦看看会不会下雨",
    "我在杭州要带伞吗",
    "杭州那边气温怎么样",
    "想了解杭州的降雨情况",
    "替我看看杭州天气预报",
    "杭州最近下雨吗",
    "到杭州时会遇到降雨吗",
    "杭州出门有必要带伞吗",
    "告诉我杭州的气温吧",
    "帮忙看下杭州天气",
)
BILL = (
    "麻烦看看钱够用吗",
    "帮我核算还有多少结余",
    "帮我算算这一趟的总开销",
    "最后会不会超预算",
    "想做份费用估算",
    "帮忙确认预算够不够",
    "劳驾算算总费用",
    "想知道总费用和结余",
    "请算算超预算了没有",
    "整个行程还剩多少结余",
)
PAIR = (
    "帮忙对比哪个便宜，也算算是否超预算",
    "哪家性价比高，分别还剩多少结余",
    "比较一下哪家酒店划算，也帮我核算总费用",
    "对比一下两家房价，顺便看预算够不够",
    "想知道哪家省钱以及是否超预算",
    "帮我比一比酒店，再做个费用估算",
    "哪个酒店便宜，这笔钱够用吗",
    "替我对比报价，也核算一下结余",
    "想知道哪家酒店更划算和各自总费用",
    "比一比哪家便宜，再看看会不会超预算",
)


@dataclass(frozen=True)
class Sample:
    family: str
    split: str
    case: Scenario


def variants(j):
    """A column of the experimental grid. Amounts in yuan, durations in minutes."""
    a, b, place, origin = A[j], D[j], PLACES[j], CITIES[j]
    n = (1, 2, 3, 4, 2, 1, 3, 2, 4, 2)[j]
    x = 315 + 17 * j
    y = x - 15 - j
    other = (0, 90, 271, 655, 320, 740, 900, 80, 160, 395)[j]
    total = x * n + other
    delta = (0, -1, 1, -37, 100, 500, -20, 15, 30, -5)[j]
    limit = total + delta
    high = total + 170
    base = f"住{n}晚，其他费用合计{other}元"
    quote = f"{a}每晚{x}元"
    one = f"{base}，{quote}"
    bill = f"预算{limit}元，{one}"
    pair = f"比较{a}和{b}的住宿费用"
    both = f"{one}，{b}每晚{y}元"
    options = f"预算{high}元，{both}，{pair}"
    cap = f"住宿标准每晚{x}元"
    day = f"2026-12-{20 + j % 5}"
    trip = f"{day}从{origin}去杭州出差1天"
    full = f"2026-12-20从{origin}去杭州出差{n + 1}天"
    stay_weather = {f"{W}.result.days.{n}.date_local": f"2026-12-{20 + n}"}
    when = f"2026-08-{10 + j:02d}"
    meeting = f"第一天09:00-10:00在{place}开会"
    travel = 10 + 3 * j
    visit = "第一天10:00-12:00必去湖滨45分钟"
    gap = (x - y) * n
    balance = {
        f"{B0}.balance": str(delta),
        f"{B0}.total": str(total),
        f"{B0}.within_budget": delta >= 0,
    }
    cheapest = {f"{C}.result.cheapest": [b], f"{C}.result.price_spread": str(gap)}
    forecast = {f"{W}.result.days.0.date_local": day}

    def case(family, *turns, **kw):
        name = f"{family}_{j + 1:02}"
        return Sample(
            family,
            "test" if family in TEST else "dev",
            Scenario(name, turns, group=group, **kw),
        )

    group = "single"
    yield case("bill_boundary", Turn(bill + "，看看预算够不够", {B: 1}, balance))
    yield case(
        "tie",
        Turn(
            f"预算{high}元，{one}，{b}每晚{x}元，{pair}",
            {C: 1},
            {f"{C}.result.price_spread": "0", f"{C}.result.cheapest": [a, b]},
        ),
    )
    yield case(
        "ask_policy_date",
        Turn(
            f"{origin}出差酒店发票怎么办",
            {P: 0},
            {"missing": ["departure"], "trip.city": origin},
            WAIT,
        ),
    )
    yield case(
        "ask_activity",
        Turn(
            f"{day}去{origin}出差{j + 1}天，帮我安排行程",
            {I: 0},
            {"missing": ["activities"]},
            WAIT,
        ),
    )
    yield case(
        "forecast_short",
        Turn(
            f"2026-12-24从{origin}去杭州出差{j + 2}天，查天气",
            {W: 1},
            {f"{W}.status": "PARTIAL", f"{W}.result.days.0.date_local": "2026-12-24"},
            "PARTIAL",
            ("仅覆盖 1 天",),
        ),
    )
    yield case(
        "informal_cap",
        Turn(
            CAP_WORDS[j].format(limit),
            {B: 0},
            {"trip.budget.limit": str(limit), "missing": ["nights", "other_total", "hotels"]},
            WAIT,
            allow_model=True,
        ),
    )
    yield case(
        "informal_bill",
        Turn(
            f"{BILL[j]}，{quote}，预算{limit}元，非住宿费用合计{other}元，住{n}晚",
            {B: 1},
            balance,
            allow_model=True,
        ),
    )
    yield case(
        "pair_no_quotes",
        Turn(
            f"对比{a}和{b}的房价，{base}，预算{limit}元",
            {C: 0},
            {"missing": [f"hotels.{a}", f"hotels.{b}"]},
            WAIT,
        ),
    )

    group = "multi"
    yield case(
        "weather_bill",
        Turn(
            f"{full}，查天气，{bill}",
            {W: 1, B: 1},
            {**balance, **stay_weather, f"{B}.depends_on": []},
        ),
    )
    yield case(
        "cap_bill",
        Turn(
            f"{when}去杭州，查询住宿政策，{bill}",
            {P: 1, B: 1},
            {
                **balance,
                f"{B}.depends_on": [P],
                f"{B0}.lodging_excess": str(max(0, x - 400) * n),
                f"{Q}.nightly_cap": "400",
            },
        ),
    )
    yield case(
        "rank_bill",
        Turn(
            f"{options}，看看预算够不够",
            {B: 1, C: 1},
            {**cheapest, f"{C}.depends_on": [B], f"{B0}.balance": "170"},
        ),
    )
    yield case(
        "meeting_weather",
        Turn(
            f"{trip}，{meeting}，查天气",
            {I: 1, W: 1},
            {**forecast, f"{V}.0.place": place, f"{V}.0.date_local": day},
        ),
    )
    yield case(
        "meal_weather",
        Turn(
            f"{trip}，看看天气，餐补是多少",
            {P: 1, W: 1},
            {**forecast, f"{Q}.citations.0.section": "A05"},
            contains=("80 元",),
        ),
    )
    yield case(
        "policy_rank",
        Turn(
            f"{when}去上海，查询住宿政策，{options}",
            {P: 1, C: 1},
            {
                **cheapest,
                f"{C}.depends_on": [P],
                f"{Q}.nightly_cap": "500",
                f"{C}.result.within_both_limits": [b, a],
            },
        ),
    )
    yield case(
        "independent_nodes",
        Turn(
            f"{full}，{meeting}，{bill}，查天气",
            {W: 1, I: 1, B: 1},
            {**balance, f"{V}.0.place": place, **stay_weather},
        ),
    )
    yield case(
        "informal_rain",
        Turn(
            f"{RAIN[j]}，另外核算下总预算{high}元够不够",
            {W: 1, B: 0},
            {
                "trip.city": "杭州",
                "trip.budget.limit": str(high),
                "missing": ["nights", "other_total", "hotels"],
                f"{W}.status": "SUCCEEDED",
            },
            WAIT,
            allow_model=True,
        ),
    )
    yield case(
        "three_cost_weather",
        Turn(
            f"{pair}，{full}，查一下天气，{both}，预算{limit}元，检查预算够不够",
            {C: 1, W: 1, B: 1},
            {**cheapest, **balance, **stay_weather, f"{C}.depends_on": [B]},
        ),
    )
    yield case(
        "informal_comparison",
        Turn(
            f"{PAIR[j]}，预算{limit}元，{both}",
            {B: 1, C: 1},
            {**cheapest, **balance, f"{C}.depends_on": [B]},
            allow_model=True,
        ),
    )

    group = "dialogue"
    yield case(
        "bare_nights",
        Turn(
            f"预算{limit}元，{quote}，其他费用合计{other}元",
            {B: 0},
            {"missing": ["nights"]},
            WAIT,
        ),
        Turn(str(n), {B: 1}, balance),
    )
    yield case(
        "bare_other",
        Turn(f"{quote}，住{n}晚，预算{limit}元", {B: 0}, {"missing": ["other_total"]}, WAIT),
        Turn(f"{other}元", {B: 1}, balance),
    )
    yield case(
        "change_day",
        Turn(f"{full}，{bill}，查天气", {W: 1, B: 1}, balance),
        Turn(
            "改为2026-12-22" if j % 5 != 2 else "改为2026-12-23",
            {W: 1, B: 0},
            {
                "missing": ["other_total", "hotels"],
                "trip.budget.hotels": None,
                f"{W}.reused": False,
            },
            WAIT,
        ),
    )
    yield case(
        "reprice",
        Turn(bill, {B: 1}, balance),
        Turn(
            f"{a}每晚{x + 11}元",
            {B: 1},
            {f"{B0}.balance": str(delta - 11 * n), f"{B}.reused": False},
        ),
    )
    yield case(
        "ask_city",
        Turn(f"{when}，住宿标准是多少", {P: 0}, {"missing": ["city"]}, WAIT),
        Turn(
            "目的地是上海",
            {P: 1},
            {f"{Q}.nightly_cap": "500", f"{Q}.citations.0.section": "S01"},
        ),
    )
    yield case(
        "quote_by_slot",
        Turn(f"{pair}，预算{high}元，{one}", {C: 0}, {"missing": [f"hotels.{b}"]}, WAIT),
        Turn(f"{y}元", {C: 1}, cheapest),
    )
    yield case(
        "compare_revision",
        Turn(
            f"{options}，{cap}", {C: 1}, {**cheapest, f"{C}.result.within_both_limits": [b, a]}
        ),
        Turn(
            f"预算降至{total - 1}元",
            {C: 1},
            {**cheapest, f"{C}.result.within_both_limits": [b], f"{C}.reused": False},
        ),
    )
    yield case(
        "add_forecast",
        Turn(f"{trip}，{meeting}", {I: 1}, {f"{V}.0.place": place}),
        Turn("顺便查一下天气", {W: 1, I: 0}, {**forecast, f"{I}.reused": True}),
    )

    group = "memory"
    saved = "酒店按之前的偏好"
    pick = "hotel_choice.recommended"
    yield case(
        "preferred",
        Turn(
            f"{options}，{cap}，{saved}",
            {C: 1},
            {pick: a, "hotel_choice.source": "saved", **cheapest},
        ),
        preference=a,
    )
    yield case(
        "no_profile",
        Turn(
            f"{options}，按我的历史偏好",
            {C: 1},
            {pick: None, "hotel_choice.preferred": None, "missing": ["preferred_hotel"]},
            WAIT,
            contains=("未找到",),
        ),
    )
    yield case(
        "cap_fallback",
        Turn(
            f"{options}，{saved}，住宿标准每晚{y}元",
            {C: 1},
            {pick: b, "hotel_choice.preferred": a},
        ),
        preference=a,
    )
    yield case(
        "ignore_saved",
        Turn(f"{options}，{saved}，{cap}", {C: 1}, {pick: a}),
        Turn("不用之前的偏好", {C: 0}, {"hotel_choice": None, f"{C}.reused": True}),
        preference=a,
    )
    yield case(
        "temporary_override",
        Turn(
            f"{options}，{cap}，这次住{b}",
            {C: 1},
            {pick: b, "hotel_choice.source": "temporary"},
        ),
        Turn("按长期偏好", {C: 0}, {pick: a, "hotel_choice.preferred": a}),
        preference=a,
    )
    yield case(
        "recent_choice",
        Turn(f"{options}，这次住{a}", {C: 1}, {pick: None, "hotel_choice.preferred": a}),
        Turn(
            f"还是住刚才那家，{cap}",
            {C: 1},
            {pick: a, "hotel_choice.source": "recent", f"{C}.reused": False},
        ),
        preference=b,
    )

    group = "constraints"
    route = f"{meeting}，{visit}，统一通勤{travel}分钟"
    yield case(
        "transfer",
        Turn(
            f"{trip}，{route}",
            {I: 1},
            {f"{V}.1.travel_before": travel, f"{V}.1.start": f"10:{travel:02d}"},
        ),
    )
    yield case(
        "overlap",
        Turn(
            f"{trip}，{meeting}，第一天09:30-10:15必去湖滨30分钟，统一通勤{travel}分钟",
            {I: 1},
            {f"{I}.error": "infeasible", f"{V}": []},
            FAIL,
        ),
    )
    yield case(
        "optional",
        Turn(
            f"{trip}，{meeting}，第一天09:10-09:50可选湖滨20分钟，统一通勤{travel}分钟",
            {I: 1},
            {f"{I}.result.skipped": ["湖滨"], f"{V}.0.place": place},
        ),
    )
    yield case(
        "missing_transfer",
        Turn(
            f"{trip}，{meeting}，{visit}", {I: 1}, {"missing": [f"travel.{place}→湖滨"]}, WAIT
        ),
        Turn(f"{place}到湖滨通勤{travel}分钟", {I: 1}, {f"{V}.1.travel_before": travel}),
    )
    cents = Decimal(x) + Decimal("0.33")
    yield case(
        "cents",
        Turn(
            f"预算{total}元，{base}，{a}每晚{cents}元，{cap}",
            {B: 1},
            {
                f"{B0}.balance": str(-Decimal("0.33") * n),
                f"{B0}.lodging_excess": str(Decimal("0.33") * n),
            },
            contains=(f"超预算 {Decimal('0.33') * n:.2f} 元",),
        ),
    )
    yield case(
        "outside_trip",
        Turn(
            f"{trip}，第二天14:00-15:00必去{place}40分钟",
            {I: 1},
            {f"{I}.error": "infeasible"},
            FAIL,
        ),
        Turn(
            "行程2天",
            {I: 1},
            {f"{V}.0.date_local": f"2026-12-{21 + j % 5}", f"{V}.0.name": place},
        ),
    )

    group = "policy"
    old = j < 5
    date = f"2026-0{5 if old else 9}-{10 + j}"
    yield case(
        "version",
        Turn(
            f"{date}去杭州出差，住宿限额是多少",
            {P: 1},
            {
                f"{Q}.nightly_cap": "350" if old else "400",
                f"{Q}.citations.0.version": "2026-A" if old else "2026-B",
            },
        ),
    )
    yield case(
        "split_validity",
        Turn(
            f"2026-06-30从{origin}去杭州出差，查询住宿政策，住{j + 2}晚",
            {P: 1},
            {f"{P}.error": "version_boundary", f"{Q}.citations": []},
            FAIL,
        ),
    )
    topic, section, term = [
        ("住宿发票需要什么材料", "A03", "入住明细"),
        ("高铁能买什么座", "A04", "二等座"),
        ("餐补标准", "A05", "80 元"),
        ("打车报销需要什么凭证", "A06", "行程单"),
        ("机票舱位要求", "A07", "经济舱"),
        ("报销截止期限", "A08", "十个工作日"),
        ("酒店报销材料有哪些", "A03", "发票"),
        ("动车车票报销政策", "A04", "二等座"),
        ("网约车报销要交什么", "A06", "用车事由"),
        ("国内航班审批政策", "A07", "经济舱"),
    ][j]
    yield case(
        "citations",
        Turn(
            f"{when}去{origin}，{topic}",
            {P: 1},
            {f"{Q}.citations.0.section": section},
            contains=(term,),
        ),
    )
    unknown = ["押金", "停车", "宠物", "签证", "洗衣", "家属", "保险", "退票", "早餐", "酒水"][
        j
    ]
    yield case(
        "no_evidence",
        Turn(
            f"{when}去杭州，酒店{unknown}费能报销吗",
            {P: 1},
            {
                f"{P}.error": "insufficient_evidence",
                f"{Q}.citations": [],
                f"{Q}.nightly_cap": None,
            },
            FAIL,
            ("无法确认",),
        ),
    )
    yield case(
        "over_cap",
        Turn(
            f"杭州出差住{a}每晚{401 + j}元，能否报销，{when}，住{n}晚",
            {P: 1},
            {f"{Q}.citations.0.section": "H01", f"{Q}.citations.1.section": "A02"},
            contains=("特批",),
        ),
    )
    yield case(
        "two_policies",
        Turn(
            f"{when}从{origin}去杭州，住宿发票材料和报销期限有什么要求",
            {P: 1},
            {f"{Q}.citations.0.section": "A03", f"{Q}.citations.1.section": "A08"},
            contains=("入住明细", "十个工作日"),
        ),
    )

    group = "reliability"
    yield case("retry_timeout", Turn(f"{trip}，查天气", {W: 2}, forecast), weather=("timeout",))
    yield case("denied", Turn(f"{when}去{origin}，查天气", {}, http=403), denied=True)
    yield case(
        "replay",
        Turn(bill, {B: 1}, balance),
        Turn(bill, {}, balance, action="replay"),
        Turn(f"预算{high}元", {}, action="key_conflict", http=409),
    )
    yield case(
        "isolation",
        Turn(options, {C: 1}, cheapest),
        Turn(f"预算{limit}元", {}, action="foreign", http=404),
    )
    yield case(
        "stale",
        Turn(bill, {B: 1}, balance),
        Turn(f"预算{high}元", {B: 1}, {f"{B0}.balance": "170"}),
        Turn(f"预算{total}元", {}, action="stale", http=409),
    )
    yield case(
        "rate_limit",
        Turn(
            f"查天气，{full}，{options}",
            {W: 1, C: 1},
            {**cheapest, f"{W}.status": "FAILED"},
            "PARTIAL",
        ),
        Turn("查天气", {W: 1, C: 0}, {**stay_weather, f"{C}.reused": True}),
        weather=(429,),
    )


def normalized(case):
    """Compare full conversations after masking variable amounts, dates and names."""
    text = "\n".join(t.request for t in case.turns)
    for token in sorted(A + D + PLACES + CITIES, key=len, reverse=True):
        text = text.replace(token, "@")
    return re.sub(r"\d+(?:\.\d+)?", "#", text)


def samples():
    rows = tuple(s for j in range(10) for s in variants(j))
    if Counter(s.case.group for s in rows) != COUNTS or Counter(s.split for s in rows) != {
        "dev": 400,
        "test": 100,
    }:
        raise ValueError("Invalid strata")
    if (
        len({s.case.name for s in rows}) != 500
        or len({tuple(t.request for t in s.case.turns) for s in rows}) != 500
    ):
        raise ValueError("Duplicate conversations")
    if len({s.family for s in rows}) != 50 or set(Counter(s.family for s in rows).values()) != {
        10
    }:
        raise ValueError("Invalid family counts")
    if {normalized(s.case) for s in rows if s.split == "dev"} & {
        normalized(s.case) for s in rows if s.split == "test"
    }:
        raise ValueError("Cross-split template overlap")
    return rows


def lines(rows):
    return "".join(
        json.dumps(asdict(s), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for s in rows
    ).encode()


def manifest(rows):
    return {
        "version": VERSION,
        "scenarios": len(rows),
        "families": len({s.family for s in rows}),
        "turns": sum(len(s.case.turns) for s in rows),
        "groups": dict(Counter(s.case.group for s in rows)),
        "model_allowed_turns": sum(t.allow_model for s in rows for t in s.case.turns),
        "sha256": sha256(lines(rows)).hexdigest(),
    }


def partition(split):
    return tuple(s for s in samples() if s.split == split)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for split in ("dev", "test"):
        rows = partition(split)
        (args.out / f"{split}.jsonl").write_bytes(lines(rows))
        print(split, manifest(rows))


def frozen(split):
    if split not in {"dev", "test"}:
        raise ValueError("Unknown split")
    root = Path(__file__).with_name("data") / "v1"
    rows = partition(split)
    expected = json.loads((root / "manifest.json").read_text())[split]
    if manifest(rows) != expected or lines(rows) != (root / f"{split}.jsonl").read_bytes():
        raise ValueError("Frozen dataset changed. Create a new dataset version.")
    return [s.case for s in rows], expected


if __name__ == "__main__":
    main()
