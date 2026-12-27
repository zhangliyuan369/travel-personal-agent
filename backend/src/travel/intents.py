"""Extract only explicit changes. Calendar math and task selection stay in Python."""

import asyncio
import re
from datetime import date, timedelta
from typing import Literal

from pydantic import Field, ValidationError, field_validator

from .budget import Budget, Hotel, Label, StrictModel
from .extraction import (
    AgentScopeExtractor,
    InvalidModelOutput,
    UnsupportedInput,
    UnsupportedNights,
    check_budget_source,
    parse_explicit,
)
from .itinerary import Schedule
from .runtime import ModelUnavailable
from .telemetry import Telemetry, metadata
from .weather import WeatherQuery

Intent = Literal[
    "weather_query", "budget_estimate", "trip_compare", "itinerary_plan", "policy_query"
]
DATE = r"(?:今天|明天|后天|下周[一二三四五六日天]?|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{1,2}月[0-9]{1,2}日)"
CITY = r"[一-龥]{2,12}"
COUNT = r"(?:[1-9][0-9]{0,2}|[一二两三四五六七八九十])"
CHINESE = dict(zip("一二三四五六七八九十", range(1, 11), strict=True), 两=2)


class Slots(StrictModel):
    policy_question: str | None = Field(default=None, min_length=1, max_length=300)
    itinerary: Schedule | None = None
    origin: Label | None = None
    city: Label | None = None
    region: Label | None = None
    days: int | None = Field(default=None, strict=True, ge=1, le=365)
    hotel_names: list[Label] | None = Field(default=None, min_length=1, max_length=20)
    budget: Budget | None = None

    @field_validator("hotel_names")
    @classmethod
    def distinct(cls, names):
        if names and len(set(names)) != len(names):
            raise ValueError("酒店名称重复")
        return names


class Patch(Slots):
    intents: list[Intent] = Field(default_factory=list, max_length=5)
    departure: str | None = Field(default=None, pattern=f"^{DATE}$")


class Trip(Slots):
    pending_week_start: date | None = None
    start_date: date | None = None
    budget: Budget = Field(default_factory=Budget)


def resolve_date(text: str, today: date) -> date:
    if text == "下周":
        raise ValueError("出发日尚未确定")
    if text.startswith("下周"):
        index = "一二三四五六日".index(text[-1].replace("天", "日"))
        return today + timedelta(days=7 - today.weekday() + index)
    if text in ("今天", "明天", "后天"):
        return today + timedelta(days=("今天", "明天", "后天").index(text))
    chinese = re.fullmatch(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", text)
    if chinese:
        explicit_year, month, day = chinese.groups()
        year = int(explicit_year) if explicit_year else today.year
        candidate = date(year, int(month), int(day))
        if explicit_year is None and candidate < today:
            candidate = date(year + 1, int(month), int(day))
        return candidate
    return date.fromisoformat(text)


def merge(previous: Trip, patch: Patch, today: date) -> Trip:
    fields = patch.model_dump(exclude_none=True, exclude={"budget", "intents", "departure"})
    if patch.departure == "下周":
        # Store the start of the requested week without assuming Monday is travel day.
        fields["pending_week_start"] = resolve_date("下周一", today)
        fields["start_date"] = None
    elif patch.departure:
        fields["start_date"] = resolve_date(patch.departure, today)
        fields["pending_week_start"] = None
    before = previous.model_dump()
    budget = before["budget"]
    # A corrected place or date can invalidate previously quoted prices.
    changed = {k for k, v in fields.items() if before[k] is not None and before[k] != v}
    if "pending_week_start" in changed and fields["start_date"] is not None:
        # Refining the original week can retain quotes. Moving to another
        # week invalidates them just like changing a confirmed date.
        if not 0 <= (fields["start_date"] - previous.pending_week_start).days < 7:
            changed.add("start_date")
    elif "pending_week_start" in changed:
        changed.add("start_date")
    if changed & {"city", "region", "start_date"}:
        # Never shift a confirmed meeting to a different city/date implicitly.
        before["itinerary"] = None
    if "city" in changed:
        before["region"] = None
    if changed & {"city", "region", "origin", "start_date", "days"}:
        budget["other_total"] = None
    if changed & {"city", "region", "start_date", "days"}:
        budget["hotels"] = None
    if changed & {"city", "region"}:
        budget["nightly_cap"] = None
    if "days" in changed:
        budget["nights"] = None
    if "hotel_names" in fields:
        budget["hotels"] = [
            h for h in budget["hotels"] or [] if h["name"] in fields["hotel_names"]
        ] or None
    before.update(fields)
    if patch.budget:
        incoming = patch.budget.model_dump(exclude_none=True)
        if "hotels" in incoming:
            if before["hotel_names"] and any(
                h["name"] not in before["hotel_names"] for h in incoming["hotels"]
            ):
                raise UnsupportedInput()
            quotes = {h["name"]: h for h in budget["hotels"] or []}
            quotes.update({h["name"]: h for h in incoming.pop("hotels")})
            budget["hotels"] = list(quotes.values())
        budget.update(incoming)
    trip = Trip.model_validate(before)
    if trip.city:
        WeatherQuery(city=trip.city, region=trip.region)
    return trip


def _number(raw: str) -> int:
    return CHINESE[raw] if raw in CHINESE else int(raw)


def _rules(message: str, regions: set[str], missing: list[str]) -> Patch | None:
    # Interpret short replies only when their unit and the pending slot agree.
    reply = message.strip().rstrip("。").strip()
    if missing == ["nights"] and (match := re.fullmatch(rf"(?:一共)?({COUNT})晚?", reply)):
        return Patch(budget=Budget(nights=_number(match[1])))
    if match := re.fullmatch(r"([0-9]{1,10}(?:\.[0-9]{1,2})?)元?", reply):
        if missing in (["limit"], ["other_total"]):
            return Patch(budget=Budget(**{missing[0]: match[1]}))
        if len(missing) != 1 or not missing[0].startswith("hotels."):
            raise UnsupportedInput()
    fields = {}
    costs = {}
    intents = []
    quotes = []

    def put(target, key, value):
        if key in target and target[key] != value:
            raise UnsupportedInput()
        target[key] = value

    raw_parts = re.split(
        r"[,，。;；、？?]|(?:并且|并)(?=(?:帮我|请)?(?:查|查询|核算|估算|计算|安排|比较|看看))",
        message,
    )
    # Conversational follow-ups often omit labels and send a hotel name and
    # price as adjacent comma-separated fragments, for example
    # ``住宿两晚上，1000，四季酒店，300元``.  Only join this pair when the
    # planner explicitly asks for hotel quotes.  This keeps bare numbers from
    # being guessed as hotel prices in unrelated requests.
    parts = []
    hotel_slot = "hotels" in missing or any(key.startswith("hotels.") for key in missing)
    index = 0
    while index < len(raw_parts):
        clause = raw_parts[index].strip()
        next_clause = raw_parts[index + 1].strip() if index + 1 < len(raw_parts) else ""
        hotel_name = re.fullmatch(
            r"[一-龥A-Za-z0-9·]{2,30}(?:酒店|宾馆)", clause
        )
        price = re.fullmatch(r"([0-9]{1,10}(?:\.[0-9]{1,2})?)元?", next_clause)
        if hotel_slot and hotel_name and price:
            parts.append(f"酒店{clause}每晚{price[1]}元")
            index += 2
            continue
        parts.append(clause)
        index += 1

    for part in parts:
        clause = part.strip()
        if not clause or clause == "其他不变":
            continue
        if match := re.fullmatch(
            rf"(?:去|到)?({CITY}?)出差住(.{{1,30}}?)每晚([0-9]+(?:\.[0-9]{{1,2}})?)元?"
            r"((?:能否|能|可以|是否可以)报销吗?)?",
            clause,
        ):
            put(fields, "city", match[1])
            quotes.append({"name": match[2], "nightly": match[3]})
            if match[4]:
                put(fields, "policy_question", "酒店住宿能报销吗")
                intents.append("policy_query")
        elif (
            clause in ("如果超标", "有没有其他合适的酒店", "有没有其他合适的酒店呢")
            and "policy_query" in intents
        ):
            continue
        elif re.fullmatch(
            r"(?:按照|按)?(?:公司)?(?:差旅政策)?(?:能否|能|可以|可不可以|是否可以)报销吗?",
            clause,
        ):
            put(fields, "policy_question", "酒店住宿能报销吗" if quotes else clause)
            intents.append("policy_query")
        elif re.search(
            r"政策|报销|住宿限额|住宿标准是多少|餐补|伙食补助|高铁.*座|机票.*舱|发票|特批|打车.*凭证",
            clause,
        ):
            if match := re.fullmatch(rf"(?:去|到)?({CITY}?)出差(.+)", clause):
                put(fields, "city", match[1])
                clause = match[2]
            put(fields, "policy_question", clause)
            intents.append("policy_query")
        elif clause.removesuffix("省") in regions:
            put(fields, "region", clause.removesuffix("省"))
        elif match := re.fullmatch(
            rf"({DATE})?(?:从({CITY})(?:出发)?)?(?:去|到|改去|改成去)({CITY}?)(?:出差|旅游)?(?:({COUNT})天)?",
            clause,
        ):
            for key, value in zip(
                ("departure", "origin", "city"), match.groups()[:3], strict=True
            ):
                if value:
                    put(fields, key, value.removesuffix("出发"))
            if match[4]:
                put(fields, "days", _number(match[4]))
        elif match := re.fullmatch(rf"(?:出发日期|改成|改为)?({DATE})(?:出发)?", clause):
            put(fields, "departure", match[1])
        elif match := re.fullmatch(
            rf"(?:目的地|城市|省份|地区)(?:是|为|改为)?({CITY})", clause
        ):
            put(fields, "region" if clause.startswith(("省份", "地区")) else "city", match[1])
        elif match := re.fullmatch(rf"(?:出差|行程)?({COUNT})天", clause):
            put(fields, "days", _number(match[1]))
        elif match := re.fullmatch(rf"(?:住|住宿)({COUNT})(?:晚|晚上|夜)", clause):
            put(costs, "nights", _number(match[1]))
        elif match := re.fullmatch(r"([0-9]{1,10}(?:\.[0-9]{1,2})?)元?", clause):
            # A standalone amount is accepted only when the current plan has
            # exactly one compatible missing monetary slot.  In the common
            # follow-up above, 1000 therefore fills other_total, while a lone
            # amount after a budget clarification fills limit.
            candidates = [
                key for key in ("limit", "other_total") if key in missing and key not in costs
            ]
            if len(candidates) == 1:
                put(costs, candidates[0], match[1])
            else:
                return None
        elif re.fullmatch(
            r"(?:请|帮我|帮忙|顺便|再)?(?:查询|看看|查一下|查查|查|给我(?:一份)?)?"
            r"(?:当地|那边|最近|目的地|出差地|出差城市|目的城市)?(?:的)?"
            r"(?:天气(?:预报|怎么样|如何)?|(?:会不会|会|是否会)?下雨吗?|需要带伞吗?|气温如何)",
            clause,
        ):
            intents.append("weather_query")
        elif match := re.fullmatch(rf"({DATE})(?:查询|查一下|查查|查)天气", clause):
            intents.append("weather_query")
            put(fields, "departure", match[1])
        elif match := re.fullmatch(
            rf"(?:帮我|请)?(?:查询|查一下|查查|查|给我(?:一份)?)?({CITY}?)?({DATE})(?:的)?天气(?:预报|怎么样|如何)?",
            clause,
        ):
            intents.append("weather_query")
            if match[1]:
                put(fields, "city", match[1])
            put(fields, "departure", match[2])
        elif match := re.fullmatch(
            rf"(?:帮我|请)?(?:查询|查一下|查查|查|给我(?:一份)?)?({DATE})?({CITY}?)(?:的)?天气(?:预报|怎么样|如何)?",
            clause,
        ):
            intents.append("weather_query")
            if match[1]:
                put(fields, "departure", match[1])
            put(fields, "city", match[2])
        elif match := re.fullmatch(
            r"(?:帮我)?(?:比较|对比)(?:一下)?(.{1,30}?)(?:和|与)(.{1,30}?)(?:的)?(?:住宿费用|住宿费|房价|价格|(?:这?两家)?酒店)?",
            clause,
        ):
            intents.append("trip_compare")
            put(fields, "hotel_names", [match[1], match[2]])
        elif re.fullmatch(
            r"(?:请|帮我|再)?(?:比较|对比)?(?:一下)?哪家(?:酒店)?(?:更|最)?(?:划算|便宜)",
            clause,
        ):
            intents.append("trip_compare")
        elif re.fullmatch(
            r"(?:再|也|帮我)?(?:核算|看看|计算|算一下|算算|检查)?"
            r"(?:预算够不够|预算是否足够|是否超预算|总费用|预算|费用估算|住宿费用|住宿费)",
            clause,
        ):
            intents.append("budget_estimate")
        else:
            # Reuse the V0.2 grammar for money, never infer nights from days.
            hotel = re.fullmatch(
                r"(?:住|住宿)?(.{1,30}?)每晚([0-9]+(?:\.[0-9]{1,2})?)元?", clause
            )
            if hotel and not clause.startswith(("酒店", "住宿标准")):
                clause = f"酒店{hotel[1]}每晚{hotel[2]}元"
            change = parse_explicit(clause)
            if change is None:
                if "city" in missing and re.fullmatch(r"[一-龥]{2,5}", clause):
                    put(fields, "city", clause)
                    continue
                if len(missing) == 1 and missing[0].startswith("hotels."):
                    price = re.fullmatch(r"(?:每晚)?([0-9]{1,10}(?:\.[0-9]{1,2})?)元?", clause)
                    if price:
                        quotes.append(
                            {"name": missing[0].removeprefix("hotels."), "nightly": price[1]}
                        )
                        continue
                return None
            for key, value in change.model_dump(exclude_none=True).items():
                if key == "hotels":
                    quotes.extend(value)
                else:
                    put(costs, key, value)
    if quotes:
        costs["hotels"] = quotes
    if costs:
        fields["budget"] = costs
    return Patch(intents=list(dict.fromkeys(intents)), **fields)


class ModelPatch(StrictModel):
    """Expose only the three read-only intents supported by model extraction."""

    intents: list[Literal["weather_query", "budget_estimate", "trip_compare"]]
    city: str | None = None
    origin: str | None = None
    region: str | None = None
    departure: str | None = None
    days: int | None = Field(default=None, strict=True)
    hotel_names: list[str] | None = None
    budget: Budget | None = None


PROMPT = """调用 GenerateStructuredOutput 提取本轮差旅需求，不执行任务。
intents 可以包含多个意图。天气、气温、降雨选择 weather_query；预算、总费用选择
budget_estimate；多家酒店比价选择 trip_compare。无法识别则 intents 为空数组。
只抄写原文明确给出的字段，未提及就省略，不填默认值、不补零。
询问室外冷热、雨具需求和降水属于天气。目的地、当地、那边不填为城市名。询问价差或挑低价属于比价。
一家酒店的结余、总价或是否超支只选 budget_estimate，不要仅因出现酒店就选择比价。
city 是目的城市，origin 是出发城市，region 是省州，departure 是出发日期原文，
days 是出行天数。hotel_names 仅用于比价。budget.limit 是总预算，nights 是明确的住宿晚数，
other_total 是所有非住宿费用合计，hotels 是含 name 与 nightly 的酒店报价列表，
nightly_cap 是每晚住宿标准。不得根据天数推算晚数，不能将单项费用作为合计。
仅问哪家便宜时，即使提供总预算，也只选 trip_compare。明确另问总开销、结余或是否超预算才同时选 budget_estimate。
出差5天不等于住4晚。未给晚数就省略 nights。补充信息时仅提取本轮变化，不复述旧值。
示例：“苏州明天气温如何”提取 {"intents":["weather_query"],"city":"苏州","departure":"明天"}。
“整趟最多花800元”提取 {"intents":["budget_estimate"],"budget":{"limit":800}}。"""


def _standalone_quote(part: str) -> Hotel | None:
    match = re.fullmatch(
        r"(?:酒店)?([一-龥A-Za-z0-9·]{1,20})每晚([0-9]{1,10}(?:\.[0-9]{1,2})?)元?",
        part.strip(),
    )
    if not match or re.search(
        r"标准|上限|预算|住宿|房费|房价|限额|补贴|不超过|最多|我|住|酒店$", match[1]
    ):
        return None
    return Hotel(name=match[1], nightly=match[2])


def _restore_quotes(patch: Patch, message: str) -> None:
    """Keep unambiguous, standalone quote clauses even when the model omits one."""
    if not {"budget_estimate", "trip_compare"}.intersection(patch.intents) and not patch.budget:
        return
    budget = patch.budget or Budget()
    quotes = {h.name: h for h in budget.hotels or []}
    for part in re.split(r"[,，。;；、？?]", message):
        quote = _standalone_quote(part)
        if not quote:
            continue
        if quote.name in quotes and quotes[quote.name] != quote:
            raise UnsupportedInput()
        quotes[quote.name] = quote
    if quotes:
        patch.budget = Budget.model_validate(
            {**budget.model_dump(), "hotels": list(quotes.values())}
        )


def _single_bill(message: str) -> Budget | None:
    """Independent evidence for one itemized quote. Never overwrite a model value."""
    facts = []
    try:
        for part in re.split(r"[,，。;；、？?]", message):
            part = part.strip()
            if not re.search(r"\d", part):
                continue
            if "每晚" in part:
                quote = _standalone_quote(part)
                if not quote:
                    return None
                part = f"酒店{quote.name}每晚{quote.nightly:f}元"
            facts.append(part)
        if not facts:
            return None
        bill = parse_explicit("，".join(facts))
        if (
            not bill
            or bill.limit is None
            or bill.other_total is None
            or len(bill.hotels or []) != 1
        ):
            return None
        check_budget_source(bill, message)
        return Budget.model_validate(bill.model_dump(exclude_none=True))
    except (UnsupportedInput, ValidationError):
        return None


def _restore_pair(patch: Patch, message: str) -> None:
    """Recover a named pair only when a single supplied quote anchors the question."""
    if "trip_compare" not in patch.intents or not patch.budget:
        return
    quotes = patch.budget.hotels
    if not quotes or len(quotes) != 1 or len(patch.hotel_names or []) >= 2:
        return
    quoted = quotes[0].name
    pairs = []
    for clause in re.split(r"[,，。;；、？?]", message):
        match = re.fullmatch(
            r"(?:想知道|请问|帮我看看)?([一-龥A-Za-z0-9·]{1,20}?)(?:和|与)"
            r"([一-龥A-Za-z0-9·]{1,20}?)(?:谁|哪家)(?:更|最)?(?:便宜|划算|省钱|性价比高)",
            clause.strip(),
        )
        if match:
            pairs.append(match.groups())
    if len(pairs) != 1 or quoted not in pairs[0] or len(set(pairs[0])) != 2:
        return
    if any(
        re.search(r"和|与|其他|另一家|别家|哪家|那家|这家|它们|其余", name)
        for name in pairs[0]
        if name != quoted
    ):
        return
    if set(patch.hotel_names or []).issubset(pairs[0]):
        patch.hotel_names = list(pairs[0])


MODEL_INTENTS = {"weather_query", "budget_estimate", "trip_compare"}
CONTEXT_FIELDS = {
    "city",
    "region",
    "departure",
    "days",
    "limit",
    "nights",
    "other_total",
    "hotels",
    "comparison_quotes",
}
WEATHER = re.compile(r"天气|预报|气温|下雨|降雨|带伞")
COMPARE = re.compile(
    r"对比|比一比|哪家|哪个.{0,10}(?:划算|便宜|省钱)|比较.{0,15}(?:酒店|房价|和|与)|性价比"
)
COST = re.compile(
    r"核算|估算|估一下|总费用|总开销|结余|超预算|够不够|够用|控制在|算算|费用估计"
)
# Secondary evidence may support a proposed label but must not force a tool call.
# For ambiguous phrases, require a location or independent hotel evidence.
RAIN = re.compile(r"(?:落|飘|阵)雨|降水|气象|(?:要|用|带|备)(?:带)?(?:雨具|伞)|出门.{0,5}防雨")
TEMPERATURE = re.compile(r"冷不冷|热不热|冷热情况|多少度|天儿(?:如何|怎么样)")
PRICE = re.compile(
    r"比价|比比|价差|差价|排个价|(?:房价|房费|报价).{0,5}(?:比较|差多少|低)"
    r"|(?:哪|谁|挑|两家|两种|各家).{0,12}(?:省|便宜|划算|低价|价低|更低)|比较(?:一下|下)?两家"
)
TOTAL = re.compile(
    r"总(?:花销|支出)|(?:每家|各自|分别)总计|(?:各自|分别|每家).{0,6}(?:余额|合计)|预算(?:能否|能不能)覆盖"
)
GENERIC_CITY = re.compile(r"(?:目的地|目的城市|当地|那边|出差地|出差城市)")


def _intent_evidence(message: str, patch: Patch) -> tuple[bool, bool, bool]:
    weather = bool(WEATHER.search(message) or RAIN.search(message))
    if patch.city and not re.search(r"空调|水温|体温|室温|酒精|房间", message):
        weather |= bool(TEMPERATURE.search(message))
    quotes = patch.budget.hotels if patch.budget else None
    alternatives = len(quotes or []) >= 2 or len(patch.hotel_names or []) >= 2
    lodging = alternatives or bool(re.search(r"酒店|房费|房价|住宿|每晚", message))
    comparison = bool(COMPARE.search(message) or (lodging and PRICE.search(message)))
    total = bool(COST.search(message) or TOTAL.search(message))
    return weather, comparison, total


HINTS = {
    "schema": "严格按工具字段名、类型和取值范围返回完整对象。",
    "unsupported_nights": "晚数缺乏明确依据。只提到天数时保留 days 并省略 nights。",
    "missing_weather": "不要遗漏天气查询。",
    "missing_compare": "不要遗漏酒店比价。",
    "missing_budget": "不要遗漏费用核算。",
    "missing_limit": "不要遗漏原文给出的总预算金额。",
    "missing_days": "不要遗漏明确的出行天数。",
    "empty": "没有提取到需求。检查本轮是否补充了待填字段。",
}


def _prompt(active, missing):
    tasks = sorted(MODEL_INTENTS.intersection(active))
    gaps = sorted(CONTEXT_FIELDS.intersection(k.split(".", 1)[0] for k in missing))
    if not tasks and not gaps:
        return PROMPT
    return PROMPT + f"\n已有任务：{','.join(tasks)}。待填字段：{','.join(gaps)}。仅用于消歧。"


class Rejected(UnsupportedInput):
    def __init__(self, reason: str, field: str):
        self.reason = reason
        self.field = field


def _restore_duration(patch: Patch, message: str) -> None:
    """Recover explicit trip lengths only. Never derive one unit from the other."""
    counts = re.findall(
        rf"(?<![\d.+一二三四五六七八九十两百千周期第-])({COUNT})\s*([天晚](?:上)?)", message
    )
    days = {_number(n) for n, unit in counts if unit == "天"}
    nights = {_number(n) for n, unit in counts if unit.startswith("晚")}
    if patch.days and patch.days not in days:
        raise Rejected("ungrounded", "days")
    if days and patch.days is None:
        if len(days) != 1 or not re.search(
            rf"(?:出差|出行|旅行|出门|全程|行程|待|停留|共计|一共|共)\s*({COUNT})\s*天", message
        ):
            raise Rejected("missing_days", "days")
        length = next(iter(days))
        if length > 365:
            raise Rejected("ungrounded", "days")
        patch.days = length
    if len(nights) == 1 and re.search(rf"(?:住|住宿|入住)\s*({COUNT})\s*(?:晚|晚上)", message):
        budget = patch.budget or Budget()
        if budget.nights is None:
            patch.budget = Budget.model_validate(
                {**budget.model_dump(), "nights": next(iter(nights))}
            )


def _validate_output(raw: dict, message: str, active: tuple[Intent, ...]) -> Patch:
    parsed = ModelPatch.model_validate(raw)
    patch = Patch.model_validate(parsed.model_dump(exclude_none=True))
    for field in ("origin", "city", "region", "departure"):
        word = getattr(patch, field)
        if word and word not in message:
            raise Rejected("ungrounded", field)
    if any(name not in message for name in patch.hotel_names or []):
        raise Rejected("ungrounded", "hotel_names")
    try:
        if patch.budget:
            check_budget_source(patch.budget, message)
        _restore_quotes(patch, message)
    except UnsupportedNights as exc:
        raise Rejected("unsupported_nights", "nights") from exc
    except UnsupportedInput as exc:
        raise Rejected("ungrounded", "budget") from exc

    _restore_duration(patch, message)
    _restore_pair(patch, message)
    if patch.city and GENERIC_CITY.fullmatch(patch.city):
        patch.city = None
    weather, compare, cost = _intent_evidence(message, patch)
    if "weather_query" in patch.intents and not weather:
        raise Rejected("ungrounded", "intents.weather_query")
    if "trip_compare" in patch.intents and not compare:
        raise Rejected("ungrounded", "intents.trip_compare")
    if WEATHER.search(message) and "weather_query" not in patch.intents:
        raise Rejected("missing_weather", "intents")
    if COMPARE.search(message) and "trip_compare" not in patch.intents:
        raise Rejected("missing_compare", "intents")
    if (
        COST.search(message)
        and "budget_estimate" not in patch.intents
        and "budget_estimate" not in active
    ):
        raise Rejected("missing_budget", "intents")
    if ("trip_compare" in patch.intents or "trip_compare" in active) and not cost:
        # A spending cap constrains a comparison, it does not request another task.
        patch.intents = [i for i in patch.intents if i != "budget_estimate"]
    if re.search(r"(?:总?预算(?:为|是|改为)?|控制在|最多花)\s*\d+", message) and (
        not patch.budget or patch.budget.limit is None
    ):
        raise Rejected("missing_limit", "limit")
    if not patch.intents and not patch.model_dump(
        exclude={"intents"}, exclude_none=True, exclude_defaults=True
    ):
        raise Rejected("empty", "intents")
    return patch


async def extract_patch(
    message: str,
    regions: set[str],
    missing: list[str],
    extractor,
    tracing: Telemetry,
    *,
    active: tuple[Intent, ...] = (),
) -> tuple[Patch, str]:
    if re.search(r"不要|不查|取消|不用|别查|订票|下单|付款|预订|支付", message):
        raise UnsupportedInput()
    patch = _rules(message, regions, missing)
    if patch is not None:
        return patch, "rules"
    if not isinstance(extractor, AgentScopeExtractor):
        raise UnsupportedInput()
    prompt = _prompt(active, missing)
    repair_bill = None
    async with asyncio.timeout(25):
        for attempt in (1, 2):
            try:
                raw = await extractor.structured(message, tracing, prompt, ModelPatch, "plan")
            except InvalidModelOutput:
                raw = None
            except TimeoutError:
                raise
            except Exception as exc:
                raise ModelUnavailable() from exc
            with tracing.span("plan.validation") as span:
                metadata(span, attempt=attempt)
                try:
                    patch = _validate_output(raw, message, active)
                    if repair_bill is not None and patch.budget != repair_bill:
                        raise Rejected("ungrounded", "budget")
                except ValidationError as exc:
                    loc = exc.errors(include_input=False)[0]["loc"]
                    field = next(
                        (
                            k
                            for k in reversed(loc)
                            if k in ModelPatch.model_fields or k in Budget.model_fields
                        ),
                        "output",
                    )
                    rejection = Rejected("schema", field)
                except Rejected as exc:
                    rejection = exc
                else:
                    metadata(span, result="accepted")
                    return patch, "agentscope"
                hint = HINTS.get(rejection.reason)
                if (
                    attempt == 1
                    and rejection.reason == "ungrounded"
                    and rejection.field in {"budget", "intents.trip_compare"}
                    and not active
                    and not missing
                ):
                    repair_bill = _single_bill(message)
                    if repair_bill is not None:
                        hint = (
                            "逐项核对原文总预算、非住宿合计、酒店名、每晚报价和晚数。"
                            "未给晚数时省略。单个报价不能作为比价请求的依据。保留其他明确需求。"
                        )
                repair = attempt == 1 and hint is not None
                metadata(
                    span,
                    result="repair" if repair else "rejected",
                    reason=rejection.reason,
                    field=rejection.field,
                )
                if not repair:
                    raise rejection
                prompt += f"\n上次校验失败（{rejection.reason}, {rejection.field}）。{hint}重新提取完整结果。"
    raise UnsupportedInput()
