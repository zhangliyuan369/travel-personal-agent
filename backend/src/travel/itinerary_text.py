"""Small, auditable grammar for day-relative windows and user-supplied transfers."""

import re
from dataclasses import dataclass, field

from .extraction import UnsupportedInput
from .itinerary import Activity, Schedule, Transfer

NUM = r"(?:[1-9][0-9]{0,2}|[一二两三四五六七八九十])"
NAME = r"[一-龥A-Za-z0-9·]{1,32}"
WINDOW = (
    rf"第({NUM})天\s*([0-9]{{1,2}}:[0-9]{{2}})\s*(?:到|至|-|–)\s*([0-9]{{1,2}}:[0-9]{{2}})\s*"
)
VISIT = rf"(必去|可选|有空去趟|有空去)({NAME}?)(?:(?:游览|停留)?([0-9]+)分钟)?"
MEETING = rf"(?:在({NAME}))?(?:开会|会议)"


def number(value: str) -> int:
    if value.isascii():
        return int(value)
    return "一二三四五六七八九十".index(value.replace("两", "二")) + 1


@dataclass
class Edit:
    activities: dict[str, Activity] = field(default_factory=dict)
    transfers: dict[tuple[str, str], Transfer] = field(default_factory=dict)
    meeting_place: str | None = None
    transfer_minutes: int | None = None

    def apply(self, old: Schedule | None) -> Schedule:
        base = old or Schedule()
        items = {a.name: a for a in base.activities}
        routes = {(r.origin, r.destination): r for r in base.transfers}
        for name, activity in self.activities.items():
            if name in items:
                # A clarification can supply just a missing time window or
                # change optionality. Preserve the already stated duration.
                previous = items[name]
                if name == "会议":
                    if not activity.place:
                        activity = activity.model_copy(update={"place": previous.place})
                else:
                    fields = previous.model_dump()
                    fields.update(activity.model_dump(exclude_none=True))
                    activity = Activity.model_validate(fields)
            items[name] = activity
        if self.meeting_place:
            if "会议" not in items:
                raise UnsupportedInput()
            if "会议" in self.activities and self.activities["会议"].place not in (
                None,
                self.meeting_place,
            ):
                raise UnsupportedInput()
            items["会议"] = items["会议"].model_copy(update={"place": self.meeting_place})
        routes.update(self.transfers)
        return Schedule(
            activities=list(items.values()),
            transfers=list(routes.values()),
            transfer_minutes=self.transfer_minutes
            if self.transfer_minutes is not None
            else base.transfer_minutes,
        )


def split_schedule(message: str) -> tuple[str, Edit | None]:
    edit = Edit()
    matched = False
    rest = []
    for raw in re.split("[，,。；;、]", message):
        clause = raw.strip().rstrip("？?")
        activity = None
        if re.fullmatch(r"(?:帮我|请)?(?:安排|规划)(?:一下)?(?:出差|旅游)?行程", clause):
            pass
        elif m := re.fullmatch(WINDOW + MEETING, clause):
            activity = Activity(
                name="会议",
                place=m[4],
                day=number(m[1]),
                start=m[2].zfill(5),
                end=m[3].zfill(5),
            )
        elif m := re.fullmatch(
            rf"第({NUM})天(上午|下午)({NUM})点到({NUM})点" + MEETING, clause
        ):
            hours = [number(m[3]), number(m[4])]
            if not all(1 <= h <= 11 for h in hours):
                raise UnsupportedInput()
            offset = 12 if m[2] == "下午" else 0
            activity = Activity(
                name="会议",
                place=m[5],
                day=number(m[1]),
                start=f"{hours[0] + offset:02d}:00",
                end=f"{hours[1] + offset:02d}:00",
            )
        elif m := re.fullmatch(rf"(?:{WINDOW})?" + VISIT, clause):
            activity = Activity(
                name=m[5],
                place=m[5],
                required=m[4] == "必去",
                day=number(m[1]) if m[1] else None,
                start=m[2].zfill(5) if m[2] else None,
                end=m[3].zfill(5) if m[3] else None,
                duration=int(m[6]) if m[6] else None,
            )
        elif m := re.fullmatch(rf"会议地点(?:是|为|改为)?({NAME})", clause):
            if edit.meeting_place is not None:
                raise UnsupportedInput()
            edit.meeting_place = m[1]
        elif m := re.fullmatch(rf"(?:从)?({NAME}?)到({NAME}?)通勤([0-9]+)分钟", clause):
            pair = (m[1], m[2])
            if pair in edit.transfers:
                raise UnsupportedInput()
            edit.transfers[pair] = Transfer(origin=m[1], destination=m[2], minutes=int(m[3]))
        elif m := re.fullmatch(r"(?:统一)?通勤(?:时间)?(?:改为)?([0-9]+)分钟", clause):
            if edit.transfer_minutes is not None:
                raise UnsupportedInput()
            edit.transfer_minutes = int(m[1])
        else:
            rest.append(raw)
            continue
        matched = True
        if activity:
            if activity.name in edit.activities:
                raise UnsupportedInput()
            edit.activities[activity.name] = activity
    return ("，".join(rest).strip(" ，"), edit) if matched else (message, None)
