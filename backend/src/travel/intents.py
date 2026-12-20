"""Extract only explicit changes. Calendar math and task selection stay in Python."""

import asyncio
import re
from datetime import date, timedelta
from typing import Literal

from pydantic import Field, ValidationError, field_validator

from .budget import Budget, Hotel, Label, StrictModel
from .extraction import (
    AgentScopeExtractor,
    UnsupportedInput,
    check_budget_source,
    parse_explicit,
)
from .itinerary import Schedule
from .runtime import ModelUnavailable
from .telemetry import Telemetry
from .weather import WeatherQuery

Intent = Literal[
    "weather_query", "budget_estimate", "trip_compare", "itinerary_plan", "policy_query"
]
DATE = r"(?:今天|明天|后天|下周[一二三四五六日天]?|[0-9]{4}-[0-9]{2}-[0-9]{2})"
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
    fields = {}
    costs = {}
    intents = []
    quotes = []

    def put(target, key, value):
        if key in target and target[key] != value:
            raise UnsupportedInput()
        target[key] = value

    for part in re.split(r"[,，。;；、？?]", message):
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
        elif match := re.fullmatch(rf"(?:住|住宿)({COUNT})晚", clause):
            put(costs, "nights", _number(match[1]))
        elif re.fullmatch(
            r"(?:请|帮我|帮忙|顺便|再)?(?:查询|看看|查一下|查查|查)?(?:当地|那边|最近)?"
            r"(?:天气(?:预报|怎么样|如何)?|(?:会不会|会|是否会)?下雨吗?|需要带伞吗?|气温如何)",
            clause,
        ):
            intents.append("weather_query")
        elif match := re.fullmatch(rf"({DATE})(?:查询|查一下|查查|查)天气", clause):
            intents.append("weather_query")
            put(fields, "departure", match[1])
        elif match := re.fullmatch(
            rf"(?:帮我|请)?(?:查询|查一下|查查|查)?({CITY}?)?({DATE})(?:的)?天气(?:预报|怎么样|如何)?",
            clause,
        ):
            intents.append("weather_query")
            if match[1]:
                put(fields, "city", match[1])
            put(fields, "departure", match[2])
        elif match := re.fullmatch(
            rf"(?:帮我|请)?(?:查询|查一下|查查|查)?({DATE})?({CITY}?)(?:的)?天气(?:预报|怎么样|如何)?",
            clause,
        ):
            intents.append("weather_query")
            if match[1]:
                put(fields, "departure", match[1])
            put(fields, "city", match[2])
        elif match := re.fullmatch(
            r"(?:帮我)?(?:比较|对比)(?:一下)?(.{1,30}?)(?:和|与)(.{1,30}?)(?:的)?(?:住宿费用|住宿费|房价|价格|酒店)?",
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
            r"(?:再|也|帮我)?(?:看看|计算|算一下|算算|检查)?(?:预算够不够|预算是否足够|是否超预算|总费用|预算|费用估算)",
            clause,
        ):
            intents.append("budget_estimate")
        else:
            # Reuse the V0.2 grammar for money, never infer nights from days.
            hotel = re.fullmatch(r"(.{1,30}?)每晚([0-9]+(?:\.[0-9]{1,2})?)元?", clause)
            if hotel and not clause.startswith(("酒店", "住宿标准")):
                clause = "酒店" + clause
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
city 是目的城市，origin 是出发城市，region 是省州，departure 是出发日期原文，
days 是出行天数。hotel_names 仅用于比价。budget.limit 是总预算，nights 是明确的住宿晚数，
other_total 是所有非住宿费用合计，hotels 是含 name 与 nightly 的酒店报价列表，
nightly_cap 是每晚住宿标准。不得根据天数推算晚数，不能将单项费用作为合计。
示例：“苏州明天气温如何”提取 {"intents":["weather_query"],"city":"苏州","departure":"明天"}。
“整趟最多花800元”提取 {"intents":["budget_estimate"],"budget":{"limit":800}}。"""


def _restore_quotes(patch: Patch, message: str) -> None:
    """Keep unambiguous, standalone quote clauses even when the model omits one."""
    if not {"budget_estimate", "trip_compare"}.intersection(patch.intents) and not patch.budget:
        return
    budget = patch.budget or Budget()
    quotes = {h.name: h for h in budget.hotels or []}
    for part in re.split(r"[,，。;；、？?]", message):
        match = re.fullmatch(
            r"(?:酒店)?([一-龥A-Za-z0-9·]{1,20})每晚([0-9]{1,10}(?:\.[0-9]{1,2})?)元?",
            part.strip(),
        )
        if not match or re.search(
            r"标准|上限|预算|住宿|房费|房价|限额|补贴|不超过|最多|我|住|酒店$", match[1]
        ):
            continue
        quote = Hotel(name=match[1], nightly=match[2])
        if quote.name in quotes and quotes[quote.name] != quote:
            raise UnsupportedInput()
        quotes[quote.name] = quote
    if quotes:
        patch.budget = Budget.model_validate(
            {**budget.model_dump(), "hotels": list(quotes.values())}
        )


async def extract_patch(
    message: str, regions: set[str], missing: list[str], extractor, tracing: Telemetry
) -> tuple[Patch, str]:
    if re.search(r"不要|不查|取消|不用|别查|订票|下单|付款|预订|支付", message):
        raise UnsupportedInput()
    patch = _rules(message, regions, missing)
    if patch is not None:
        return patch, "rules"
    if not isinstance(extractor, AgentScopeExtractor):
        raise UnsupportedInput()
    try:
        async with asyncio.timeout(25):
            raw = await extractor.structured(message, tracing, PROMPT, ModelPatch, "plan")
        patch = Patch.model_validate(raw)
    except (TimeoutError, ValidationError):
        raise
    except Exception as exc:
        raise ModelUnavailable() from exc
    if patch.policy_question is not None or "policy_query" in patch.intents:
        raise UnsupportedInput()
    if patch.itinerary is not None or "itinerary_plan" in patch.intents:
        raise UnsupportedInput()
    for word in (
        patch.origin,
        patch.city,
        patch.region,
        patch.departure,
        *(patch.hotel_names or []),
    ):
        if word and word not in message:
            raise UnsupportedInput()
    if patch.budget:
        check_budget_source(patch.budget, message)
    _restore_quotes(patch, message)
    if "trip_compare" in patch.intents and not re.search(
        r"比较|对比|哪家|哪个|便宜|划算|性价比", message
    ):
        raise UnsupportedInput()
    if patch.days and not any(
        _number(n) == patch.days for n in re.findall(rf"(?<!\d)({COUNT})\s*天", message)
    ):
        raise UnsupportedInput()
    if "weather_query" in patch.intents and not re.search(
        r"天气|预报|气温|下雨|降雨|带伞", message
    ):
        raise UnsupportedInput()
    return patch, "agentscope"
