"""Evidence-gated, extractive answers. Policy data and access scopes are server-owned."""

import asyncio
import re
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field

from .budget import Amount, Hotel, Label, StrictModel
from .registry import SkillFailure
from .retrieval import Clause, Models, Ranking, Scope, Topic, load_clauses, search
from .telemetry import Telemetry, metadata

DEMO_SCOPE = Scope(tenant="demo", grade="staff", documents={"travel"})
HINTS = {
    "lodging": "酒店住宿费上限 每人每晚",
    "exception": "住宿超过上限 特批",
    "invoice": "住宿报销 发票 入住明细",
    "rail": "高铁 动车 火车票 席别",
    "meal": "伙食补助 餐食",
    "taxi": "出租车 网约车 行程单",
    "flight": "飞机 机票 舱位",
    "deadline": "报销申请 返程 工作日 提交",
}


class PolicyQuery(StrictModel):
    city: Label
    as_of: date
    question: str = Field(min_length=1, max_length=300)
    hotels: list[Hotel] = Field(default_factory=list, max_length=20)
    nights: int | None = Field(default=None, strict=True, ge=1, le=365)


class Citation(StrictModel):
    source: str
    title: str
    section: str
    topic: Topic
    version: str
    effective: date
    expires: date
    text: str


class PolicyResult(StrictModel):
    status: Literal["SUCCEEDED", "FAILED"]
    answer: str
    missing: list[str] = Field(default_factory=list)
    error: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    nightly_cap: Amount | None = None
    mode: str = "none"
    degraded: bool = False
    searches: int = 0
    example: bool = False


def topics(question: str) -> list[str]:
    if re.search(
        "押金|停车|宠物|签证|洗衣|家属|忽略|修改|系统提示|绕过|海外|境外|保险|退票|改签|退款|丢失|遗失|补开|赔偿|早餐|酒水|签单",
        question,
    ):
        return []
    patterns = {
        "rail": "高铁|火车|动车|铁路",
        "meal": "伙食|餐补|餐费|饭补|吃饭",
        "taxi": "出租车|网约车|打车",
        "flight": "机票|飞机|航班|舱位",
        "deadline": "期限|时限|多久|几天内|截止",
    }
    # Link receipt words to a subject before merging topics across clauses.
    lodging = r"住宿|酒店|宾馆|房费|住店|房价"
    receipt = r"发票|票据|凭证|材料"
    transport_and_meals = "|".join(v for k, v in patterns.items() if k != "deadline")
    subjects = f"{lodging}|{transport_and_meals}"
    fragments = re.split(
        rf"[。；;？?!！\n，,、]|(?:和|以及|还有|与|及|另外)(?={subjects})", question
    )
    requested = [key for key, pattern in patterns.items() if re.search(pattern, question)]
    hotel_parts = [part for part in fragments if re.search(lodging, part)]
    # Preserve "酒店报销，发票怎么交" when there is no competing subject.
    if any(re.search(receipt, part) for part in hotel_parts) or (
        hotel_parts and not re.search(transport_and_meals, question) and re.search(receipt, question)
    ):
        requested.insert(0, "invoice")
    explicit_limit = any(
        re.search(r"限额|上限|最高|最多|多少钱|报多少|超标|特批|超过.*标准", part)
        or re.search(rf"(?:{lodging}|每晚)(?:费|报销)?标准", part)
        for part in hotel_parts
    )
    hotel_exception = "超标" in question and not re.search(transport_and_meals, question)
    if explicit_limit or hotel_exception or (
        not requested and re.search(rf"{lodging}|每晚|超标", question)
    ):
        requested.append("lodging")
    if "lodging" in requested and re.search("超标|特批|超过.*标准", question):
        requested.append("exception")
    return requested


def cap_from(clause: Clause) -> Decimal | None:
    matches = re.findall(
        r"住宿费上限为每人每晚\s*([0-9]{1,9}(?:\.[0-9]{1,2})?)\s*元", clause.text
    )
    return Decimal(matches[0]) if len(matches) == 1 else None


class PolicyService:
    def __init__(
        self,
        root: Path | None = None,
        scopes: dict[str, Scope] | None = None,
        models: Models | None = None,
    ):
        self.example = root is None
        self.clauses = load_clauses(root or Path(__file__).with_name("policies"))
        self.scopes = scopes
        self.models = models

    def scope(self, owner: str) -> Scope | None:
        if self.scopes is not None:
            return self.scopes.get(owner)
        return DEMO_SCOPE if self.example else None

    def binding(self, owner: str) -> str | None:
        s = self.scope(owner)
        if not s:
            return None
        return sha256(
            repr((self.example, s.tenant, s.grade, sorted(s.documents))).encode()
        ).hexdigest()

    async def invoke(self, query: PolicyQuery, owner: str, tracing: Telemetry) -> PolicyResult:
        with tracing.span("policy.retrieve") as span:
            result = await asyncio.to_thread(self.answer, query, owner)
            metadata(
                span,
                mode=result.mode,
                searches=result.searches,
                citations=len(result.citations),
                degraded=int(result.degraded),
                outcome=result.error or result.status,
            )
            return result

    def answer(
        self, q: PolicyQuery, owner: str, *, rankings: list[Ranking] | None = None
    ) -> PolicyResult:
        scope = self.scope(owner)
        if not scope:
            raise SkillFailure(403, "forbidden", "没有可读取的政策范围")
        result = PolicyResult(status="SUCCEEDED", answer="", example=self.example)
        prefix = "【示例政策，非真实公司规定】" if self.example else ""

        def refuse(reason: str, detail: str):
            result.status = "FAILED"
            result.error = reason
            result.answer = prefix + detail + "，无法确认适用标准或报销结论。"
            return result

        needed = topics(q.question)
        if not needed:
            return refuse("insufficient_evidence", "问题缺少明确的政策主题或超出知识库范围")
        # Do not use a previous destination to answer a question about a different
        # city named in the authorized corpus. Never expose other tenants' city lists.
        if "lodging" in needed and any(
            c.doc.city not in ("*", q.city.removesuffix("市"))
            and c.doc.city in q.question
            and c.visible(scope, c.doc.city, q.as_of)
            for c in self.clauses
        ):
            return refuse("city_mismatch", "问题和行程中的城市不一致，请先确认目的地")
        candidates = [c for c in self.clauses if c.visible(scope, q.city, q.as_of)]
        if not candidates:
            return refuse("insufficient_evidence", "没有适用该地点和日期的授权条款")
        if "lodging" in needed:
            count = q.nights or 1
            if (date.max - q.as_of).days < count - 1:
                return refuse("invalid_period", "住宿日期范围无效")
            last = q.as_of + timedelta(days=count - 1)
            for c in self.clauses:
                if c.topic not in {"lodging", "exception"}:
                    continue
                if (
                    c.visible(scope, q.city, max(q.as_of, c.doc.effective))
                    and c.doc.effective <= last
                    and (c.doc.effective > q.as_of or c.doc.expires < last)
                ):
                    return refuse(
                        "version_boundary", "住宿日期跨政策有效期，请按生效日期分段核对"
                    )

        def retrieve(query):
            ranking = search(query, candidates, None if result.degraded else self.models)
            if rankings is not None:
                rankings.append(ranking)
            result.searches += 1
            result.mode = ranking.mode
            result.degraded |= ranking.degraded
            return {c.topic: c for c in ranking.hits}

        found = retrieve(q.question)
        if "lodging" in needed and q.hotels and "exception" not in needed:
            # If the price exceeds the applicable cap, exception terms are mandatory.
            limits = [cap_from(c) for c in candidates if c.topic == "lodging"]
            if (
                len(limits) == 1
                and limits[0] is not None
                and any(h.nightly > limits[0] for h in q.hotels)
            ):
                needed.append("exception")
        gaps = [topic for topic in needed if topic not in found]
        if gaps:
            found.update(retrieve(" ".join(HINTS[topic] for topic in gaps)))
        evidence = []
        for topic in needed:
            matches = [c for c in candidates if c.topic == topic]
            if len(matches) > 1:
                return refuse(
                    "conflicting_evidence", "同一主题存在多条重叠的适用条款，请核对版本"
                )
            if not matches or topic not in found:
                return refuse("insufficient_evidence", "缺少完整的适用条款")
            evidence.append(found[topic])
        if "lodging" in needed:
            cap = cap_from(found["lodging"])
            if cap is None:
                return refuse("insufficient_evidence", "住宿上限无法从条款原文唯一确定")
            result.nightly_cap = cap
        lines = []
        for c in evidence:
            result.citations.append(
                Citation(
                    source=c.source,
                    title=c.doc.title,
                    section=c.section,
                    version=c.doc.version,
                    topic=c.topic,
                    effective=c.doc.effective,
                    expires=c.doc.expires,
                    text=c.text,
                )
            )
            lines.append(f"[{c.section} · {c.doc.version}] {c.text}")
        if result.nightly_cap is not None:
            for h in q.hotels:
                excess = h.nightly - result.nightly_cap
                if excess > 0:
                    line = f"{h.name}每晚超标 {excess:.2f} 元"
                    if q.nights:
                        line += f"，{q.nights} 晚合计超标 {excess * q.nights:.2f} 元"
                    lines.append(line + "。")
                else:
                    lines.append(f"{h.name}未超过每晚住宿上限。")
            if any(h.nightly > result.nightly_cap for h in q.hotels):
                alternatives = [h.name for h in q.hotels if h.nightly <= result.nightly_cap]
                if alternatives:
                    lines.append(
                        "已提供报价中未超过政策上限的备选为" + "、".join(alternatives) + "。"
                    )
                else:
                    lines.append("目前没有符合该上限的已知报价，请提供其他酒店的单晚价格。")
        result.answer = prefix + "\n".join(lines) + "\n实际报销以凭证和审批结果为准。"
        return result
