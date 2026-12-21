"""Read-only personalization. No model output can select or write a memory."""

import re
import sqlite3
from contextlib import closing
from typing import Literal, Self

from pydantic import model_validator

from .budget import Option, StrictModel
from .extraction import UnsupportedInput
from .preferences import BRAND, HotelName, MemoryUnavailable, Preferences

Source = Literal["saved", "recent", "temporary"]


class HotelRequest(StrictModel):
    mode: Literal["saved", "recent", "temporary", "off"]
    hotel: HotelName | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (self.mode == "temporary") != (self.hotel is not None):
            raise ValueError("仅 temporary 需要提供酒店名")
        return self


class HotelChoice(StrictModel):
    source: Source
    preferred: HotelName | None = None
    profile_version: int | None = None
    selected_this_turn: bool = False
    unavailable: bool = False
    recommended: HotelName | None = None


def split_request(
    message: str, request: HotelRequest | None
) -> tuple[str, HotelRequest | None]:
    """Strip only complete preference clauses before rule/model extraction."""
    if "记住" in message or "保存偏好" in message:
        raise UnsupportedInput()
    rest = []
    extracted = False
    for part in re.split(r"[,，;；。]", message):
        clause = part.strip().rstrip("？?")
        if re.fullmatch(
            r"(?:酒店)?(?:还是)?按(?:照)?(?:我的?)?(?:之前|以前|历史|长期)(?:的)?偏好(?:选择)?",
            clause,
        ):
            directive = HotelRequest(mode="saved")
        elif clause in ("还是住刚才那家", "还是住刚才那家酒店", "按刚才的选择"):
            directive = HotelRequest(mode="recent")
        elif clause in ("这次不考虑酒店偏好", "不用之前的偏好"):
            directive = HotelRequest(mode="off")
        elif match := re.fullmatch(rf"这次(?:改成|改为|优先)?住({BRAND})", clause):
            name = match[1].strip()
            if not name or re.search(r"晚|每|还是|或者|不要|预订|付款|支付|下单", name):
                raise UnsupportedInput()
            directive = HotelRequest(mode="temporary", hotel=name)
        else:
            rest.append(part)
            continue
        if request is not None and request != directive:
            if request.mode == "temporary" and directive.mode in ("saved", "recent"):
                extracted = True
                continue
            if directive.mode != "temporary" or request.mode not in ("saved", "recent"):
                raise UnsupportedInput()
        extracted = True
        request = directive
    return ("，".join(rest).strip(" ，") if extracted else message), request


def _recent(store, owner: str, session_id: str, allowed: frozenset[str]) -> str | None:
    # Restrict to the last ten turns in this user's session, newest first.
    # Only direct user choices are eligible. Never learn from a recommendation.
    with closing(sqlite3.connect(store.path)) as db:
        rows = db.execute(
            """
            SELECT receipt FROM plan_turns
            WHERE owner=? AND json_extract(receipt, '$.session_id')=?
            ORDER BY rowid DESC LIMIT 10
        """,
            (owner, session_id),
        )
        for (receipt,) in rows:
            plan = store.schema.model_validate_json(receipt)
            item = plan.hotel_choice
            if item and item.selected_this_turn and set(plan.intents).issubset(allowed):
                return item.preferred
    return None


def resolve_choice(
    request: HotelRequest | None,
    previous: HotelChoice | None,
    profiles: Preferences,
    store,
    owner: str,
    session_id: str,
    allowed: frozenset[str],
) -> HotelChoice | None:
    if request is None:
        if not previous:
            return None
        if previous.source != "saved" and previous.preferred:
            return HotelChoice(source=previous.source, preferred=previous.preferred)
        request = HotelRequest(mode=previous.source)
    if request.mode == "off":
        return None
    if request.mode == "temporary":
        return HotelChoice(source="temporary", preferred=request.hotel, selected_this_turn=True)
    if request.mode == "recent":
        return HotelChoice(
            source="recent", preferred=_recent(store, owner, session_id, allowed)
        )
    try:
        profile = profiles.read(owner)
    except MemoryUnavailable:
        return HotelChoice(source="saved", unavailable=True)
    return HotelChoice(source="saved", preferred=profile.hotel, profile_version=profile.version)


def recommend(choice: HotelChoice, options: list[Option]) -> str:
    """Keep monetary facts intact and never relax either limit for a favorite."""
    if choice.unavailable:
        return "长期偏好暂时无法读取，已保留本次费用结果。"
    if not choice.preferred:
        return "未找到相应酒店偏好，请说明本次选择，例如“这次住全季”。"
    name = choice.preferred
    prefix = {"saved": "长期偏好", "recent": "本次会话上次选择", "temporary": "本次选择"}[
        choice.source
    ]
    line = f"{prefix}为{name}。"
    if not options:
        return line
    target = next((o for o in options if o.name == name), None)
    if not target:
        line += "当前核算结果未包含该酒店。"
    elif not target.within_budget:
        line += "该方案超出总预算。"
    elif target.lodging_excess:
        line += "该方案超过住宿标准。"
    elif target.lodging_excess is not None:
        choice.recommended = name
        return line + f"总预算和住宿标准均满足，优先推荐{name}。"
    if options[0].lodging_excess is None:
        return line + "未提供住宿标准，暂不推荐。"
    eligible = [o for o in options if o.within_budget and o.lodging_excess == 0]
    if not eligible:
        return line + "目前没有同时满足两项限制的方案。"
    choice.recommended = min(eligible, key=lambda option: option.total).name
    return line + f"按所给预算和住宿标准，可考虑{choice.recommended}。"
