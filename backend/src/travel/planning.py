"""Multi-intent plans. Independent read-only steps, with versioned clarification."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal, Self
from uuid import uuid4

from pydantic import Field, ValidationError, model_validator

from .budget import REQUIRED, StrictModel
from .extraction import Extractor, UnsupportedInput
from .intents import Intent, Patch, Trip, extract_patch, merge
from .registry import Registry, SkillFailure
from .runs import Journal, RequestRef, Snapshot
from .telemetry import metadata
from .weather import Forecast

SHANGHAI = timezone(timedelta(hours=8))
Status = Literal["WAITING_INPUT", "SUCCEEDED", "PARTIAL", "FAILED"]


class PlanTurn(RequestRef):
    message: str | None = Field(default=None, min_length=1, max_length=5000)
    updates: Patch | None = None

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if (self.message is None) == (self.updates is None):
            raise ValueError("提交 message 或 updates 其中一项")
        return self


class Step(StrictModel):
    skill: Intent
    status: Status
    missing: list[str] = Field(default_factory=list)
    reused: bool = False
    result: dict | None = None
    error: str | None = None
    summary: str = ""


class Plan(Snapshot):
    status: Status
    trip: Trip
    intents: list[Intent]
    tasks: list[Step]
    missing: list[str]
    answer: str


class Forbidden(Exception):
    pass


def authorize(intents: list[Intent], allowed: frozenset[str]) -> None:
    if not set(intents).issubset(allowed):
        raise Forbidden()


def _cost_gaps(skill: Intent, trip: Trip) -> list[str]:
    missing = [key for key in REQUIRED if getattr(trip.budget, key) is None and key != "hotels"]
    quotes = trip.budget.hotels or []
    if skill == "trip_compare":
        names = [hotel.name for hotel in quotes]
        missing.extend(f"hotels.{i}" for i in trip.hotel_names or [] if i not in names)
        if len(quotes) < 2 and not any(k.startswith("hotels.") for k in missing):
            missing.append("comparison_quotes")
    elif not quotes:
        if trip.hotel_names:
            missing.extend(f"hotels.{i}" for i in trip.hotel_names)
        else:
            missing.append("hotels")
    return missing


def _weather(forecast: Forecast, trip: Trip) -> Step:
    if forecast.status == "WAITING_INPUT":
        return Step(
            skill="weather_query",
            status="WAITING_INPUT",
            missing=["region" if forecast.candidates else "city"],
            result=forecast.model_dump(mode="json"),
            summary=("候选地点为" + "、".join(forecast.candidates) + "。")
            if forecast.candidates
            else "未找到该城市。",
        )
    if not trip.start_date:
        return Step(
            skill="weather_query",
            status="SUCCEEDED",
            result=forecast.model_dump(mode="json"),
            summary=forecast.answer,
        )

    # Dates follow the service's local daily labels. Never substitute today's
    # conditions for a future date, or present an uncovered range as complete.
    days = trip.days or 1
    selected = [d for d in forecast.days if 0 <= (d.date_local - trip.start_date).days < days]
    summary = "，".join(
        f"{d.date_local} {d.condition} {d.low_c:g}～{d.high_c:g}℃" for d in selected
    )
    complete = len(selected) == days
    if not complete:
        summary += f"（出行共 {days} 天，五日预报仅覆盖 {len(selected)} 天）"
    payload = forecast.model_dump(
        mode="json", include={"location", "timezone", "retrieved_utc", "source"}
    )
    payload["days"] = [d.model_dump(mode="json") for d in selected]
    return Step(
        skill="weather_query",
        status="SUCCEEDED" if complete else "PARTIAL",
        result=payload,
        summary=f"{forecast.location} {summary}。",
    )


def _cached_weather(previous: Plan | None, trip: Trip, now: datetime) -> Step | None:
    if not previous:
        return None
    if any(
        getattr(previous.trip, key) != getattr(trip, key)
        for key in ("city", "region", "start_date", "days")
    ):
        return None
    for step in previous.tasks:
        if step.skill != "weather_query" or not step.result:
            continue
        fetched = datetime.fromisoformat(step.result["retrieved_utc"])
        if (
            timedelta() <= now - fetched < timedelta(minutes=30)
            and now.astimezone(SHANGHAI).date() == fetched.astimezone(SHANGHAI).date()
        ):
            return step.model_copy(update={"reused": True})
    return None


def _summarize(tasks: list[Step]) -> tuple[Status, list[str], str]:
    missing = list(dict.fromkeys(key for step in tasks for key in step.missing))
    lines = []
    for step in tasks:
        if step.summary and step.summary not in lines:
            lines.append(step.summary)
        if step.skill == "trip_compare" and step.result and step.result.get("cheapest"):
            names = "、".join(step.result["cheapest"])
            spread = step.result["price_spread"]
            lines.append(f"总价最低的方案为{names}，最高与最低总价相差 {spread} 元。")
    if missing:
        labels = {
            **REQUIRED,
            "city": "目的城市",
            "region": "目的地所在省或州",
            "comparison_quotes": "至少两家酒店的每晚价格",
        }
        prompts = [labels.get(k, k.removeprefix("hotels.") + "每晚价格") for k in missing]
        lines.append("请补充" + "、".join(prompts) + "。")
        status = "WAITING_INPUT"
    elif all(t.status == "SUCCEEDED" for t in tasks):
        status = "SUCCEEDED"
    elif all(t.status == "FAILED" for t in tasks):
        status = "FAILED"
    else:
        status = "PARTIAL"
    return status, missing, "\n".join(lines)


class Planner:
    def __init__(
        self,
        store: Journal[Plan],
        registry: Registry,
        extractor: Extractor | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.store = store
        self.registry = registry
        self.tracing = registry.tracing
        self.extractor = extractor
        self.clock = clock
        self.locks = [asyncio.Lock() for _ in range(64)]

    def latest(self, owner, run_id, allowed) -> Plan:
        plan = self.store.latest(owner, run_id)
        authorize(plan.intents, allowed)
        return plan

    async def run(
        self, owner: str, key: str, turn: PlanTurn, allowed: frozenset[str], root
    ) -> Plan:
        async with self.locks[hash((owner, key)) % len(self.locks)]:
            cached, old = await asyncio.to_thread(self.store.read, owner, key, turn)
            if cached:
                authorize(cached.intents, allowed)
                metadata(
                    root,
                    route="replay",
                    outcome=cached.status,
                    run_id=str(cached.run_id),
                    version=cached.version,
                )
                return cached
            if old:
                authorize(old.intents, allowed)
            now = self.clock()
            regions = set()
            for task in old.tasks if old else []:
                if task.skill == "weather_query" and task.result:
                    for label in task.result.get("candidates", []):
                        parts = label.split(" / ")
                        if len(parts) == 3:
                            regions.add(parts[1])
            with self.tracing.span("plan.extract"):
                try:
                    if turn.updates is not None:
                        patch, route = turn.updates, "structured"
                    else:
                        patch, route = await extract_patch(
                            turn.message,
                            regions,
                            old.missing if old else [],
                            self.extractor,
                            self.tracing,
                        )
                    if patch.budget is not None and not patch.budget.model_dump(
                        exclude_none=True
                    ):
                        patch = patch.model_copy(update={"budget": None})
                    if not patch.intents and not patch.model_dump(
                        exclude_none=True, exclude={"intents"}, exclude_defaults=True
                    ):
                        raise UnsupportedInput()
                    trip = merge(
                        old.trip if old else Trip(), patch, now.astimezone(SHANGHAI).date()
                    )
                except (ValidationError, ValueError) as exc:
                    raise UnsupportedInput() from exc
                intents = list(dict.fromkeys((old.intents if old else []) + patch.intents))
                if patch.budget and not {"budget_estimate", "trip_compare"}.intersection(
                    intents
                ):
                    intents.append("budget_estimate")
                if not intents:
                    raise UnsupportedInput()
                authorize(intents, allowed)
                metadata(root, route=route, intent_count=len(intents))

            tasks = []
            for skill in intents:
                with self.tracing.span("plan.task") as task_span:
                    try:
                        step = await self._execute(skill, trip, old, now, allowed)
                    except SkillFailure as exc:
                        step = Step(
                            skill=skill, status="FAILED", error=exc.code, summary=str(exc)
                        )
                    metadata(
                        task_span,
                        skill=skill,
                        outcome=step.status,
                        reused=int(step.reused),
                        missing_count=len(step.missing),
                    )
                    tasks.append(step)
            status, missing, answer = _summarize(tasks)
            plan = Plan(
                run_id=turn.run_id or uuid4(),
                session_id=turn.session_id,
                version=(turn.expected_version or 0) + 1,
                trip=trip,
                intents=intents,
                tasks=tasks,
                status=status,
                missing=missing,
                answer=answer,
            )
            with self.tracing.span("plan.commit"):
                receipt = await asyncio.to_thread(self.store.commit, owner, key, turn, plan)
            metadata(
                root,
                outcome=receipt.status,
                run_id=str(receipt.run_id),
                version=receipt.version,
                missing_count=len(receipt.missing),
            )
            return receipt

    async def _execute(
        self,
        skill: Intent,
        trip: Trip,
        old: Plan | None,
        now: datetime,
        allowed: frozenset[str],
    ) -> Step:
        if skill == "weather_query":
            if not trip.city:
                return Step(skill=skill, status="WAITING_INPUT", missing=["city"])
            cached = _cached_weather(old, trip, now)
            if cached:
                return cached
            forecast = await self.registry.invoke(
                skill, {"city": trip.city, "region": trip.region}, allowed
            )
            return _weather(forecast, trip)

        missing = _cost_gaps(skill, trip)
        if missing:
            return Step(skill=skill, status="WAITING_INPUT", missing=missing)
        result = await self.registry.invoke(skill, trip.budget.model_dump(), allowed)
        return Step(
            skill=skill,
            status=result.status,
            summary=result.answer,
            result=result.model_dump(mode="json"),
        )
