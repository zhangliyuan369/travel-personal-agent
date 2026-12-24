"""Multi-intent plans. Versioned clarification and dependency-aware execution."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from time import perf_counter
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, ValidationError, model_validator

from .budget import REQUIRED, Option, StrictModel
from .dag import execute_dag
from .durable_store import DurableStore
from .execution import Checkpoint, DurableRun
from .extraction import Extractor, UnsupportedInput
from .intents import Intent, Patch, Trip, extract_patch, merge
from .itinerary_text import split_schedule
from .memory import HotelChoice, HotelRequest, recommend, resolve_choice, split_request
from .policy import PolicyService, topics
from .preferences import Preferences
from .registry import Registry, SkillFailure
from .runs import Journal, NotFound, RequestRef, Snapshot, StorageUnavailable
from .runtime_policy import ExecutionBudget
from .telemetry import metadata
from .travel_memory import TravelMemoryStore
from .trip_workspace import TripWorkspaceStore
from .weather import Forecast

WEATHER_BUDGET_S = 15.0
RETRY_DELAY_S = 0.15
SHANGHAI = timezone(timedelta(hours=8))
Status = Literal["WAITING_INPUT", "SUCCEEDED", "PARTIAL", "FAILED"]


class PlanTurn(RequestRef):
    trip_id: UUID | None = None
    hotel_request: HotelRequest | None = None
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
    depends_on: list[Intent] = Field(default_factory=list)
    attempts: int = 0
    start_ms: float = 0
    duration_ms: float = 0
    result: dict | None = None
    error: str | None = None
    summary: str = ""


class Plan(Snapshot):
    trip_id: UUID | None = None
    memory_context: dict[str, str] = Field(default_factory=dict)
    durable_run_id: UUID | None = None
    policy_scope: str | None = None
    hotel_choice: HotelChoice | None = None
    status: Status
    trip: Trip
    intents: list[Intent]
    tasks: list[Step]
    execution_ms: float = 0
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
        summary += f"（出行共 {days} 天，预报仅覆盖 {len(selected)} 天）"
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


def _cached_weather(
    previous: Plan | None, trip: Trip, now: datetime, *, requested: bool = True
) -> Step | None:
    if not previous:
        return None
    if any(
        getattr(previous.trip, key) != getattr(trip, key)
        for key in ("city", "region", "start_date", "days")
    ):
        return None
    for step in previous.tasks:
        if step.skill != "weather_query":
            continue
        if step.status == "FAILED" and not requested:
            # Editing just the budget must not spend another weather timeout.
            return Step(
                skill="weather_query",
                status="FAILED",
                error="previous_failure",
                summary="上次天气查询失败，本轮未重查。如需重试，请说“查天气”。",
            )
        if not step.result or step.status == "FAILED":
            continue
        fetched = datetime.fromisoformat(step.result["retrieved_utc"])
        if (
            timedelta() <= now - fetched < timedelta(minutes=30)
            and now.astimezone(SHANGHAI).date() == fetched.astimezone(SHANGHAI).date()
        ):
            return step.model_copy(update={"reused": True})
    return None


def _prepare(
    skill: Intent,
    trip: Trip,
    old: Plan | None,
    now: datetime,
    parent: Step | None,
    requested: bool,
) -> Step | None:
    """Return a zero-call outcome, or None when the skill must be invoked."""
    if skill == "weather_query":
        gaps = []
        if not trip.city:
            gaps.append("city")
        if trip.pending_week_start:
            gaps.append("departure")
        if gaps:
            return Step(skill=skill, status="WAITING_INPUT", missing=gaps)
        return _cached_weather(old, trip, now, requested=requested)

    if skill == "policy_query":
        missing = [
            key
            for key, value in (
                ("city", trip.city),
                ("departure", trip.start_date),
                ("policy_question", trip.policy_question),
            )
            if not value
        ]
        if missing:
            return Step(skill=skill, status="WAITING_INPUT", missing=missing)
        return None
    if skill == "itinerary_plan":
        missing = [
            name
            for name, value in (
                ("city", trip.city),
                ("departure", trip.start_date),
                ("days", trip.days),
                ("activities", trip.itinerary and trip.itinerary.activities),
            )
            if not value
        ]
        if missing:
            return Step(skill=skill, status="WAITING_INPUT", missing=missing)
        keys = ("city", "region", "start_date", "days", "itinerary")
        if old and all(getattr(old.trip, k) == getattr(trip, k) for k in keys):
            for task in old.tasks:
                if task.skill == skill and task.status == "SUCCEEDED":
                    return task.model_copy(update={"reused": True})
        return None

    missing = _cost_gaps(skill, trip)
    if missing:
        return Step(skill=skill, status="WAITING_INPUT", missing=missing)
    if parent and parent.status != "SUCCEEDED":
        if parent.missing:
            return Step(skill=skill, status="WAITING_INPUT", missing=parent.missing)
        return Step(
            skill=skill,
            status="FAILED",
            error="dependency_failed",
            summary="费用核算未完成，暂时无法比较酒店。",
        )

    # Only reuse a successful result for the same effective cost inputs.
    # A freshly executed prerequisite invalidates all of its dependents.
    if not old or (parent and not parent.reused) or old.trip.budget != trip.budget:
        return None
    for step in old.tasks:
        if step.skill == skill and step.status == "SUCCEEDED" and step.result:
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
            "days": "出行天数",
            "policy_question": "想查询的具体差旅政策",
            "activities": "活动、地点、第几天及时间窗",
            "departure": "具体出发日期",
            "region": "目的地所在省或州",
            "comparison_quotes": "至少两家酒店的每晚价格",
        }
        suffixes = {
            "hotels": "每晚价格",
            "place": "地点",
            "travel": "通勤分钟数",
            "window": "的行程日、时间窗和停留时长",
        }
        prompts = []
        for key in missing:
            prefix, _, name = key.partition(".")
            prompts.append(labels.get(key, name + suffixes.get(prefix, "") if name else key))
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
        *,
        preferences: Preferences,
        policies: PolicyService,
        durable_store: DurableStore | None = None,
        workspace_store: TripWorkspaceStore | None = None,
        memory_store: TravelMemoryStore | None = None,
        worker_id: str = "planner",
    ):
        self.store = store
        self.preferences = preferences
        self.policies = policies
        self.registry = registry
        self.tracing = registry.tracing
        self.extractor = extractor
        self.clock = clock
        self.durable_store = durable_store
        self.workspace_store = workspace_store
        self.memory_store = memory_store
        self.worker_id = worker_id
        self.locks = [asyncio.Lock() for _ in range(64)]

    def _authorize_history(self, plan: Plan, owner: str, allowed: frozenset[str]):
        authorize(plan.intents, allowed)
        if "policy_query" in plan.intents and (
            not plan.policy_scope or plan.policy_scope != self.policies.binding(owner)
        ):
            raise Forbidden()

    def latest(self, owner, run_id, allowed) -> Plan:
        plan = self.store.latest(owner, run_id)
        self._authorize_history(plan, owner, allowed)
        return plan

    async def run(
        self, owner: str, key: str, turn: PlanTurn, allowed: frozenset[str], root
    ) -> Plan:
        """Execute one turn with a fenced durable lease when enabled.

        The journal remains the user-visible source of truth. Durable execution
        records the lease, checkpoint reference, and terminal outcome so a worker
        crash can be reconciled without storing prompts or complete responses.
        """
        if self.durable_store is None:
            return await self._run(owner, key, turn, allowed, root)

        # An idempotent replay already has a durable reference in its receipt.
        # Avoid creating an orphan execution row for a request that does no work.
        cached, _ = await asyncio.to_thread(self.store.read, owner, key, turn)
        if cached:
            return await self._run(owner, key, turn, allowed, root)

        durable = DurableRun(owner=owner)
        try:
            await asyncio.to_thread(self.durable_store.create, durable)
            await asyncio.to_thread(
                self.durable_store.save_request,
                durable.run_id,
                owner,
                key,
                turn.fingerprint(),
                turn.model_dump_json(),
            )
            claimed = await asyncio.to_thread(
                self.durable_store.claim, self.worker_id, 30, durable.run_id
            )
            if claimed is None:
                raise RuntimeError("durable run was not claimable")
            _, token = claimed
        except Exception as exc:
            raise StorageUnavailable() from exc

        try:
            result = await self._run(
                owner, key, turn, allowed, root, durable_run_id=durable.run_id
            )
            checkpoint = Checkpoint.from_reference(
                "plan",
                1,
                turn.fingerprint(),
                f"receipt://plan/{result.run_id}/{result.version}",
                result.model_dump_json(),
                "travel.planner@0.15.0",
                datetime.now(UTC) + timedelta(hours=24),
            )
            await asyncio.to_thread(
                self.durable_store.checkpoint,
                durable.run_id,
                self.worker_id,
                token,
                checkpoint,
            )
            terminal = {
                "SUCCEEDED": "DONE",
                "WAITING_INPUT": "WAITING",
            }.get(result.status, "REVIEW")
            await asyncio.to_thread(
                self.durable_store.finish,
                durable.run_id,
                self.worker_id,
                token,
                terminal,
            )
            return result
        except Exception:
            try:
                await asyncio.to_thread(
                    self.durable_store.finish,
                    durable.run_id,
                    self.worker_id,
                    token,
                    "RETRY",
                )
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve the original failure
                metadata(root, durable_cleanup_error=type(cleanup_exc).__name__)
            raise

    async def _run(
        self,
        owner: str,
        key: str,
        turn: PlanTurn,
        allowed: frozenset[str],
        root,
        *,
        durable_run_id=None,
    ) -> Plan:
        async with self.locks[hash((owner, key)) % len(self.locks)]:
            cached, old = await asyncio.to_thread(self.store.read, owner, key, turn)
            if cached:
                self._authorize_history(cached, owner, allowed)
                metadata(
                    root,
                    route="replay",
                    outcome=cached.status,
                    run_id=str(cached.run_id),
                    version=cached.version,
                )
                return cached
            if old:
                self._authorize_history(old, owner, allowed)
            workspace_trip = None
            if turn.trip_id:
                if self.workspace_store is None:
                    raise NotFound()
                workspace_trip = await asyncio.to_thread(
                    self.workspace_store.get, owner, turn.trip_id
                )
            memory_context = (
                await asyncio.to_thread(
                    self.memory_store.snapshot, owner, turn.trip_id
                )
                if self.memory_store
                else {}
            )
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
                    request = turn.hotel_request
                    edit = None
                    if turn.updates is not None:
                        patch, route = turn.updates, "structured"
                    else:
                        message, request = split_request(turn.message, request)
                        message, edit = split_schedule(message)
                        patch, route = await extract_patch(
                            message,
                            regions,
                            old.missing if old else [],
                            self.extractor,
                            self.tracing,
                            active=tuple(old.intents) if old else (),
                        )
                    if patch.budget is not None and not patch.budget.model_dump(
                        exclude_none=True
                    ):
                        patch = patch.model_copy(update={"budget": None})
                    if (
                        not request
                        and edit is None
                        and not patch.intents
                        and not patch.model_dump(
                            exclude_none=True, exclude={"intents"}, exclude_defaults=True
                        )
                    ):
                        raise UnsupportedInput()
                    trip = merge(
                        old.trip if old else (workspace_trip.trip if workspace_trip else Trip()),
                        patch,
                        now.astimezone(SHANGHAI).date(),
                    )
                    if edit is not None:
                        trip.itinerary = edit.apply(trip.itinerary)
                except (ValidationError, ValueError) as exc:
                    raise UnsupportedInput() from exc
                intents = list(dict.fromkeys((old.intents if old else []) + patch.intents))
                if (
                    edit is not None or patch.itinerary is not None
                ) and "itinerary_plan" not in intents:
                    intents.append("itinerary_plan")
                if patch.policy_question and "policy_query" not in intents:
                    intents.append("policy_query")
                requires_cost = patch.budget and (
                    "policy_query" not in intents
                    or patch.budget.limit is not None
                    or patch.budget.other_total is not None
                )
                if (requires_cost or (request and request.mode != "off")) and not {
                    "budget_estimate",
                    "trip_compare",
                }.intersection(intents):
                    intents.append("budget_estimate")
                if not intents:
                    raise UnsupportedInput()
                authorize(intents, allowed)
                metadata(root, route=route, intent_count=len(intents))

            binding = self.policies.binding(owner) if "policy_query" in intents else None
            choice = None
            if request or (old and old.hotel_choice):
                with self.tracing.span("plan.memory") as span:
                    choice = await asyncio.to_thread(
                        resolve_choice,
                        request,
                        old.hotel_choice if old else None,
                        self.preferences,
                        self.store,
                        owner,
                        turn.session_id,
                        allowed,
                    )
                    metadata(
                        span,
                        source=choice.source if choice else "off",
                        found=int(bool(choice and choice.preferred)),
                        unavailable=int(bool(choice and choice.unavailable)),
                    )

            # Only requested and authorized nodes may enter the graph. A
            # standalone comparison can still calculate its own costs.
            lodging_policy = "policy_query" in intents and "lodging" in topics(
                trip.policy_question or ""
            )
            graph = {}
            for name in intents:
                dependency = self.registry.lookup(name, allowed).dependency
                if dependency in intents:
                    graph[name] = (dependency,)
                elif lodging_policy and name in {"budget_estimate", "trip_compare"}:
                    graph[name] = ("policy_query",)
                else:
                    graph[name] = ()

            started = perf_counter()
            run_budget = ExecutionBudget()

            async def run_node(skill: Intent, inputs: list[Step]) -> Step:
                parent = inputs[0] if inputs else None
                current = trip
                previous = old
                if skill in {"budget_estimate", "trip_compare"}:
                    # Never cache a derived cap as a user instruction. A policy lookup
                    # is re-evaluated on each new turn, even when the price is unchanged.
                    if lodging_policy or (
                        old and old.trip.policy_question != trip.policy_question
                    ):
                        previous = None
                    if parent and parent.skill == "policy_query":
                        raw = (parent.result or {}).get("nightly_cap")
                        cap = (
                            Decimal(raw)
                            if raw is not None and parent.status == "SUCCEEDED"
                            else None
                        )
                        if cap is not None and trip.budget.nightly_cap is not None:
                            cap = min(trip.budget.nightly_cap, cap)
                        budget = trip.budget.model_copy(update={"nightly_cap": cap})
                        current = trip.model_copy(update={"budget": budget})
                return await self._execute(
                    skill,
                    current,
                    previous,
                    now,
                    allowed,
                    parent,
                    started,
                    skill in patch.intents,
                    owner,
                    run_budget,
                )

            tasks = await execute_dag(graph, run_node)
            execution_ms = round(1000 * (perf_counter() - started), 3)
            status, missing, answer = _summarize(tasks)
            if lodging_policy and trip.budget.nightly_cap is not None:
                evidence = next(t for t in tasks if t.skill == "policy_query")
                limit = (evidence.result or {}).get("nightly_cap")
                if limit is not None and Decimal(limit) != trip.budget.nightly_cap:
                    answer += (
                        "\n用户标准与政策上限不同，费用核算按更低的每晚 "
                        + str(min(Decimal(limit), trip.budget.nightly_cap))
                        + " 元执行。"
                    )
            if choice:
                cost = next(
                    (
                        task
                        for task in tasks
                        if task.skill in {"budget_estimate", "trip_compare"}
                        and task.status == "SUCCEEDED"
                        and task.result
                    ),
                    None,
                )
                options = (
                    [Option.model_validate(o) for o in cost.result["options"]] if cost else []
                )
                answer += "\n" + recommend(choice, options)
                if choice.unavailable and status == "SUCCEEDED":
                    status = "PARTIAL"
                elif not choice.unavailable and not choice.preferred:
                    missing.append("preferred_hotel")
                    status = "WAITING_INPUT"
            plan = Plan(
                trip_id=turn.trip_id,
                memory_context=memory_context,
                durable_run_id=durable_run_id,
                hotel_choice=choice,
                policy_scope=binding,
                run_id=turn.run_id or uuid4(),
                session_id=turn.session_id,
                version=(turn.expected_version or 0) + 1,
                trip=trip,
                intents=intents,
                tasks=tasks,
                execution_ms=execution_ms,
                status=status,
                missing=missing,
                answer=answer,
            )
            self._authorize_history(plan, owner, allowed)
            with self.tracing.span("plan.commit"):
                receipt = await asyncio.to_thread(self.store.commit, owner, key, turn, plan)
            if self.workspace_store and receipt.trip_id:
                try:
                    await asyncio.to_thread(
                        self.workspace_store.attach_plan,
                        owner,
                        receipt.trip_id,
                        receipt,
                    )
                except Exception as exc:  # noqa: BLE001 - journal remains source of truth
                    metadata(root, workspace_sync_error=type(exc).__name__)
            self._authorize_history(receipt, owner, allowed)
            metadata(
                root,
                outcome=receipt.status,
                run_id=str(receipt.run_id),
                version=receipt.version,
                missing_count=len(receipt.missing),
                execution_ms=str(receipt.execution_ms),
                retry_count=sum(max(0, task.attempts - 1) for task in receipt.tasks),
                reused_count=sum(task.reused for task in receipt.tasks),
            )
            return receipt

    async def _execute(
        self,
        skill: Intent,
        trip: Trip,
        old: Plan | None,
        now: datetime,
        allowed: frozenset[str],
        parent: Step | None,
        started: float,
        requested: bool,
        owner: str,
        budget: ExecutionBudget,
    ) -> Step:
        with self.tracing.span("plan.task") as span:
            begin = perf_counter()
            # A policy miss still permits arithmetic, but never a compliance claim.
            upstream = parent if parent and parent.skill != "policy_query" else None
            step = _prepare(skill, trip, old, now, upstream, requested)
            if step is not None:
                step.attempts = 0
            elif skill == "weather_query":
                step = await self._query_weather(trip, allowed, budget)
            else:
                try:
                    data = trip.budget.model_dump()
                    if skill == "policy_query":
                        data = {
                            "city": trip.city,
                            "as_of": trip.start_date,
                            "question": trip.policy_question,
                            "hotels": trip.budget.hotels or [],
                            "nights": trip.budget.nights,
                        }
                    if skill == "itinerary_plan":
                        data = dict(
                            trip.itinerary.model_dump(),
                            start_date=trip.start_date,
                            days=trip.days,
                        )
                    result = await self.registry.invoke(
                        skill,
                        data,
                        allowed,
                        upstream=upstream.result if upstream else None,
                        owner=owner,
                        budget=budget,
                    )
                    step = Step(
                        skill=skill,
                        status=result.status,
                        error=getattr(result, "error", None),
                        attempts=1,
                        missing=result.missing,
                        summary=result.answer,
                        result=result.model_dump(mode="json"),
                    )
                except SkillFailure as exc:
                    step = Step(
                        skill=skill,
                        status="FAILED",
                        error=exc.code,
                        summary=str(exc),
                        attempts=1,
                    )

            step.depends_on = [parent.skill] if parent else []
            step.start_ms = round(1000 * (begin - started), 3)
            step.duration_ms = round(1000 * (perf_counter() - begin), 3)
            metadata(
                span,
                skill=skill,
                outcome=step.status,
                reused=int(step.reused),
                missing_count=len(step.missing),
                attempts=step.attempts,
                depends_on=",".join(step.depends_on),
                duration_ms=str(step.duration_ms),
                start_ms=str(step.start_ms),
            )
            return step

    async def _query_weather(
        self, trip: Trip, allowed: frozenset[str], budget: ExecutionBudget
    ) -> Step:
        data = {"city": trip.city, "region": trip.region}
        attempts = 0
        try:
            # This outer deadline includes backoff and both attempts. The
            # registry enforces the timeout for each individual invocation.
            async with asyncio.timeout(WEATHER_BUDGET_S):
                while True:
                    attempts += 1
                    try:
                        result = await self.registry.invoke(
                            "weather_query", data, allowed, budget=budget
                        )
                        step = _weather(result, trip)
                        step.attempts = attempts
                        return step
                    except SkillFailure as exc:
                        if not exc.retryable or attempts >= 2:
                            return Step(
                                skill="weather_query",
                                status="FAILED",
                                attempts=attempts,
                                error=exc.code,
                                summary=str(exc),
                            )
                        await asyncio.sleep(RETRY_DELAY_S)
        except TimeoutError:
            return Step(
                skill="weather_query",
                status="FAILED",
                attempts=attempts,
                error="timeout",
                summary="天气查询超时。",
            )
