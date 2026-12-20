"""S09/S10. Evaluate supplied CNY quotes independently of model and storage."""

from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Amount = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2, allow_inf_nan=False)]
Label = Annotated[str, Field(min_length=1, max_length=80)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Hotel(StrictModel):
    name: Label
    nightly: Amount


class Budget(StrictModel):
    """A partial single-room, overnight trip. None means unknown, never zero."""

    limit: Amount | None = None
    nights: int | None = Field(default=None, ge=1, le=365, strict=True)
    other_total: Amount | None = Field(
        default=None, description="全程除住宿外的费用合计，含交通、餐饮、活动等"
    )
    hotels: list[Hotel] | None = Field(default=None, min_length=1, max_length=20)
    nightly_cap: Amount | None = Field(default=None, description="用户提供的每晚住宿标准")

    @field_validator("hotels")
    @classmethod
    def distinct_quotes(cls, hotels: list[Hotel] | None) -> list[Hotel] | None:
        if hotels and len({h.name for h in hotels}) != len(hotels):
            raise ValueError("酒店选项名称不能重复，请用房型区分不同报价")
        return hotels

    def updated(self, fields: Self) -> Self:
        data = self.model_dump()
        data.update(fields.model_dump(exclude_unset=True))
        return type(self).model_validate(data)


class Change(Budget):
    @model_validator(mode="after")
    def nonempty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("请至少提供一项预算信息")
        return self


class Option(StrictModel):
    name: str
    lodging: Decimal
    total: Decimal
    balance: Decimal
    within_budget: bool
    lodging_excess: Decimal | None


class Assessment(StrictModel):
    status: Literal["WAITING_INPUT", "SUCCEEDED"]
    missing: list[str]
    options: list[Option]
    answer: str


REQUIRED = {
    "limit": "总预算（元）",
    "nights": "住宿晚数",
    "other_total": "全程非住宿费用合计（元，如无请填 0）",
    "hotels": "候选酒店及每晚报价（元）",
}


def assess(budget: Budget) -> Assessment:
    missing = [key for key in REQUIRED if getattr(budget, key) is None]
    if missing:
        return Assessment(
            status="WAITING_INPUT",
            missing=missing,
            options=[],
            answer="请补充" + "、".join(REQUIRED[key] for key in missing) + "。",
        )

    assert budget.nights is not None and budget.hotels is not None
    assert budget.other_total is not None and budget.limit is not None
    options = []
    lines = []
    for hotel in budget.hotels:
        lodging = hotel.nightly * budget.nights
        total = budget.other_total + lodging
        balance = budget.limit - total
        excess = None
        if budget.nightly_cap is not None:
            excess = max(Decimal(0), lodging - budget.nightly_cap * budget.nights)
        options.append(
            Option(
                name=hotel.name,
                lodging=lodging,
                total=total,
                balance=balance,
                within_budget=balance >= 0,
                lodging_excess=excess,
            )
        )
        result = f"结余 {balance:.2f}" if balance >= 0 else f"超预算 {-balance:.2f}"
        line = f"{hotel.name}合计 {total:.2f} 元，{result} 元"
        if excess is not None:
            line += f"，住宿超标 {excess:.2f} 元" if excess else "，住宿未超标"
        lines.append(line + "。")
    if all(not option.within_budget for option in options):
        gap = -max(option.balance for option in options)
        lines.append(f"所有方案均超预算，至少需节省 {gap:.2f} 元。")
    if budget.nightly_cap is None:
        lines.append("缺少住宿标准，无法判断是否超标。")
    else:
        lines.append("按所提供的住宿标准核算，实际报销以适用政策和审批为准。")
    return Assessment(status="SUCCEEDED", missing=[], options=options, answer="\n".join(lines))


class Comparison(Budget):
    """Alternative quotes for the same stay, with common non-hotel costs."""

    hotels: list[Hotel] = Field(min_length=2, max_length=20)


class Ranking(Assessment):
    cheapest: list[str]
    within_both_limits: list[str] | None
    price_spread: Decimal | None


def compare(budget: Comparison) -> Ranking:
    return rank(assess(budget))


def rank(assessment: Assessment) -> Ranking:
    """Rank the already costed options without repeating financial calculations."""
    options = sorted(assessment.options, key=lambda o: o.total)
    eligible = None
    if options and options[0].lodging_excess is not None:
        eligible = [o.name for o in options if o.within_budget and o.lodging_excess == 0]
    return Ranking(
        status=assessment.status,
        missing=assessment.missing,
        options=options,
        answer=assessment.answer,
        cheapest=[o.name for o in options if o.total == options[0].total],
        within_both_limits=eligible,
        price_spread=options[-1].total - options[0].total if options else None,
    )
