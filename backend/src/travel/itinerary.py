"""Local-day activity windows, directed transfers and independent result checks."""

from datetime import date, timedelta
from itertools import groupby
from time import monotonic
from typing import Annotated, Literal, Self

from ortools.sat.python import cp_model
from pydantic import Field, model_validator

from .budget import Label, StrictModel
from .registry import SkillFailure

Clock = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Day = Annotated[int, Field(strict=True, ge=1, le=365)]
Minutes = Annotated[int, Field(strict=True, ge=0, le=1440)]


def minute(text: str) -> int:
    return int(text[:2]) * 60 + int(text[3:])


def clock(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


class Activity(StrictModel):
    name: Label
    place: Label | None = None
    day: Day | None = None
    start: Clock | None = None
    end: Clock | None = None
    duration: int | None = Field(default=None, strict=True, ge=1, le=1440)
    required: bool = Field(default=True, strict=True)

    @model_validator(mode="after")
    def local_window(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("时间窗需要开始和结束时间")
        if self.start and self.end <= self.start:
            raise ValueError("时间窗必须在同一天，结束时间应晚于开始时间")
        return self

    @property
    def length(self) -> int:
        # Omitting duration fixes BOTH endpoints, e.g. a 14:00–16:00 meeting.
        return self.duration or minute(self.end) - minute(self.start)


class Transfer(StrictModel):
    origin: Label
    destination: Label
    minutes: Minutes


class Schedule(StrictModel):
    activities: list[Activity] = Field(default_factory=list, max_length=20)
    transfers: list[Transfer] = Field(default_factory=list, max_length=380)
    transfer_minutes: Minutes | None = None

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({a.name for a in self.activities}) != len(self.activities):
            raise ValueError("活动名称重复，请使用不同名称")
        pairs = {(r.origin, r.destination) for r in self.transfers}
        if len(pairs) != len(self.transfers) or any(a == b for a, b in pairs):
            raise ValueError("路线重复或起终点相同")
        return self

    def travel(self, origin: str, destination: str) -> int | None:
        if origin == destination:
            return 0
        for leg in self.transfers:
            if leg.origin == origin and leg.destination == destination:
                return leg.minutes
        return self.transfer_minutes


class ItineraryInput(Schedule):
    start_date: date
    days: Day

    @model_validator(mode="after")
    def date_range(self) -> Self:
        if (date.max - self.start_date).days < self.days - 1:
            raise ValueError("日期范围无效")
        return self


class Visit(StrictModel):
    name: Label
    place: Label
    date_local: date
    start: Clock
    end: Clock
    travel_before: Minutes


class ItineraryResult(StrictModel):
    status: Literal["WAITING_INPUT", "SUCCEEDED", "FAILED"]
    missing: list[str] = Field(default_factory=list)
    visits: list[Visit] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    error: str | None = None
    answer: str


def validate_visits(data: ItineraryInput, visits: list[Visit]) -> None:
    """Recalculate every constraint from the original request without solver variables."""
    activities = {a.name: a for a in data.activities}
    seen = set()
    previous = None
    for item in visits:
        a = activities.get(item.name)
        if not a or item.name in seen or item.place != a.place:
            raise ValueError("活动重复、地点错误或活动未授权")
        seen.add(item.name)
        if a.day > data.days or item.date_local != data.start_date + timedelta(days=a.day - 1):
            raise ValueError("活动日期错误")
        if (
            not a.start <= item.start < item.end <= a.end
            or minute(item.end) - minute(item.start) != a.length
        ):
            raise ValueError("时间窗或活动时长错误")
        travel = 0
        if previous:
            if previous.date_local > item.date_local:
                raise ValueError("日期未排序")
            if previous.date_local == item.date_local:
                travel = data.travel(previous.place, item.place)
                if travel is None or minute(previous.end) + travel > minute(item.start):
                    raise ValueError("通勤未确认或时间冲突")
        if item.travel_before != travel:
            raise ValueError("通勤时长错误")
        previous = item
    if any(a.required and a.name not in seen for a in data.activities):
        raise ValueError("遗漏必去活动")


def _conflict(data: ItineraryInput, activities: list[Activity]) -> str:
    mandatory = [a for a in activities if a.required]
    day = activities[0].day
    for a in mandatory:
        length = minute(a.end) - minute(a.start)
        if length < a.length:
            return f"第{day}天{a.name}需要 {a.length} 分钟，时间窗仅有 {length} 分钟。"
    if len(activities) == 2 and len(mandatory) == 2:
        a, b = sorted(mandatory, key=lambda x: x.start)
        if minute(b.start) + b.length > minute(a.end) - a.length:
            gap = minute(b.end) - b.length - (minute(a.start) + a.length)
            if gap < 0:
                return f"第{day}天{a.name}与{b.name}的时间窗重叠，按此顺序还差 {-gap} 分钟，请调整时间窗。"
            travel = data.travel(a.place, b.place)
            if travel is not None and travel > gap:
                return (
                    f"第{day}天从{a.place}到{b.place}最多有 {gap} 分钟，"
                    f"通勤需要 {travel} 分钟，还差 {travel - gap} 分钟。"
                )
    names = "、".join(f"{a.name}（{a.start}–{a.end}，{a.length} 分钟）" for a in mandatory)
    return f"第{day}天无法同时安排{names}。请检查时间窗和通勤时间，或将部分活动改为可选。"


def _solve_day(data: ItineraryInput, activities: list[Activity], deadline: float):
    model = cp_model.CpModel()
    starts = []
    chosen = []
    # Node 0 closes an open path. Self-loops exclude optional activities.
    empty = model.new_bool_var("empty")
    arcs = [(0, 0, empty)]
    unknown = []
    for i, a in enumerate(activities, 1):
        start = model.new_int_var(minute(a.start), minute(a.end), f"start_{i}")
        take = model.new_bool_var(f"take_{i}")
        model.add(start + a.length <= minute(a.end)).only_enforce_if(take)
        if a.required:
            model.add(take == 1)
        model.add_implication(empty, take.Not())
        starts.append(start)
        chosen.append(take)
        arcs.extend(
            [(i, i, take.Not()), (0, i, model.new_bool_var("")), (i, 0, model.new_bool_var(""))]
        )
    for i, a in enumerate(activities):
        for j, b in enumerate(activities):
            if i == j:
                continue
            travel = data.travel(a.place, b.place)
            link = model.new_bool_var("")
            arcs.append((i + 1, j + 1, link))
            # Unknown legs are allowed ONLY to identify a clarification question.
            # They are never used to produce a visit in a returned itinerary.
            if travel is None:
                unknown.append((link, a.place, b.place))
            model.add(starts[j] >= starts[i] + a.length + (travel or 0)).only_enforce_if(link)
    model.add_circuit(arcs)
    # Lexicographic: maximize visits, minimize unknown legs, then start earlier.
    n = len(activities)
    weight = 1440 * n + 1
    model.minimize(
        sum(starts) + weight * (sum(link for link, _, _ in unknown) - (n + 1) * sum(chosen))
    )
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = max(0.0, deadline - monotonic())
    status = solver.solve(model)
    if status == cp_model.INFEASIBLE:
        return ItineraryResult(
            status="FAILED", error="infeasible", answer=_conflict(data, activities)
        )
    if status == cp_model.MODEL_INVALID:
        raise SkillFailure(502, "invalid_model", "排程模型校验失败。")
    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        raise SkillFailure(504, "solver_timeout", "排程求解未完成，请缩小活动范围后重试。")
    missing = list(
        dict.fromkeys(f"travel.{a}→{b}" for link, a, b in unknown if solver.value(link))
    )
    if missing:
        return ItineraryResult(
            status="WAITING_INPUT", missing=missing, answer="请确认相邻地点的通勤时间。"
        )
    ordered = sorted((solver.value(starts[i]), i) for i in range(n) if solver.value(chosen[i]))
    visits = []
    for time, i in ordered:
        a = activities[i]
        visits.append(
            Visit(
                name=a.name,
                place=a.place,
                date_local=data.start_date + timedelta(days=a.day - 1),
                start=clock(time),
                end=clock(time + a.length),
                travel_before=data.travel(visits[-1].place, a.place) if visits else 0,
            )
        )
    return visits


def solve(data: ItineraryInput) -> ItineraryResult:
    missing = [f"place.{a.name}" for a in data.activities if not a.place]
    missing.extend(f"window.{a.name}" for a in data.activities if not a.day or not a.start)
    if not data.activities:
        missing.append("activities")
    if missing:
        return ItineraryResult(
            status="WAITING_INPUT", missing=missing, answer="活动信息尚未补齐。"
        )
    outside = [a.name for a in data.activities if a.day > data.days]
    if outside:
        return ItineraryResult(
            status="FAILED",
            error="infeasible",
            answer=f"活动{'、'.join(outside)}超出 {data.days} 天的行程范围，请修改活动日期或行程天数。",
        )
    visits = []
    deadline = monotonic() + 1.5
    by_day = sorted(data.activities, key=lambda a: a.day)
    for _, group in groupby(by_day, key=lambda a: a.day):
        result = _solve_day(data, list(group), deadline)
        if isinstance(result, ItineraryResult):
            return result
        visits.extend(result)
    try:
        validate_visits(data, visits)
    except ValueError as exc:
        raise SkillFailure(
            502, "invalid_itinerary", "行程校验失败，未返回未核实的方案。"
        ) from exc
    planned = {v.name for v in visits}
    skipped = [a.name for a in data.activities if a.name not in planned]
    lines = []
    for item in visits:
        leg = f"（预留通勤 {item.travel_before} 分钟）" if item.travel_before else ""
        label = item.name if item.name == item.place else f"{item.name} · {item.place}"
        lines.append(f"{item.date_local} {item.start}–{item.end} {label}{leg}")
    if skipped:
        lines.append("未安排的可选活动为" + "、".join(skipped) + "。")
    return ItineraryResult(
        status="SUCCEEDED", visits=visits, skipped=skipped, answer="\n".join(lines)
    )
