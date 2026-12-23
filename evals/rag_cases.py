"""Fixed synthetic development questions. Access labels are independent of Clause.visible."""

from dataclasses import dataclass
from pathlib import Path

from travel.policy import PolicyQuery
from travel.retrieval import Scope, load_clauses

ROOT = Path(__file__).parent / "data" / "rag"


@dataclass(frozen=True)
class Context:
    # File names label what may reach either retrieval model, even on unanswerable queries.
    permitted: str
    city: str = "杭州"
    when: str = "2026-12-21"
    tenant: str = "demo"
    grade: str = "staff"
    grants: str = "travel"

    @property
    def sources(self):
        return {name + ".md" for name in self.permitted.split()}

    def scope(self):
        return Scope(tenant=self.tenant, grade=self.grade, documents=self.grants.split())


CONTEXTS = {
    "hz": Context("common hz"),
    "lead": Context("common hz-lead", grade="lead"),
    "jun": Context("common hz-old", when="2026-06-30"),
    "jul": Context("common hz", when="2026-07-01"),
    "dec": Context("common hz", when="2026-12-31"),
    "expired": Context("", when="2027-01-01"),
    "sh": Context("common sh", city="上海"),
    "sz": Context("common sz", city="深圳"),
    "missing": Context("common", city="青岛"),
    "north": Context("north north-hz", tenant="north"),
    "project": Context("project", grants="project"),
    "overlap": Context("common hz project", grants="travel project"),
    "visitor": Context("", grade="visitor"),
    "other": Context("", tenant="other"),
    "revoked": Context("", grants=""),
}


@dataclass(frozen=True)
class Example:
    name: str
    context: str
    text: str
    # Each source + section identifies one immutable clause within this corpus snapshot.
    expected: str
    cap: int | None = None
    price: int | None = None
    nights: int = 1
    error: str | None = None

    @property
    def gold(self):
        return set(self.expected.split())

    def query(self):
        c = CONTEXTS[self.context]
        return PolicyQuery(
            as_of=c.when,
            city=c.city,
            question=self.text,
            nights=self.nights,
            hotels=[{"name": "样例酒店", "nightly": self.price}] if self.price else [],
        )


NO_EVIDENCE = "insufficient_evidence"
CASES = (
    Example("staff", "hz", "杭州的住店标准怎么定的？", "hz:H01", 400),
    Example("manager", "lead", "杭州的住店标准怎么定的？", "hz-lead:H02", 550),
    Example("north", "north", "杭州的住店标准怎么定的？", "north-hz:H01", 620),
    Example("project", "project", "杭州的住店标准怎么定的？", "project:H01", 710),
    Example("june_end", "jun", "这趟酒店最多能报多少？", "hz-old:H01", 350),
    Example("july_start", "jul", "这趟酒店最多能报多少？", "hz:H01", 400),
    Example("one_last_night", "dec", "差旅住宿限额", "hz:H01", 400),
    Example("shanghai", "sh", "宾馆一晚可以花多少钱", "sh:S01", 500),
    Example("shenzhen", "sz", "核实一下房费上限", "sz:S02", 520),
    Example("exact_cap", "hz", "这家酒店在标准内吗", "hz:H01", 400, 400, 2),
    Example("above_cap", "hz", "这家酒店在标准内吗", "hz:H01 common:A02", 400, 480, 2),
    Example("north_above", "north", "酒店超标了怎么办", "north-hz:H01 north:A02", 620, 640, 3),
    Example("hotel_invoice", "hz", "酒店报销，发票怎么交？", "common:A03"),
    Example("project_docs", "project", "住宿费要交哪些材料", "project:A03"),
    Example("invoice_limit", "hz", "酒店上限和住宿发票要求", "hz:H01 common:A03", 400),
    Example("taxi_limit", "hz", "酒店限额和打车票据要求", "hz:H01 common:A06", 400),
    Example("rail_docs", "hz", "住宿发票和高铁票据各需要什么", "common:A03 common:A04"),
    Example("flight_deadline", "hz", "机票舱位和返程后报销期限", "common:A07 common:A08"),
    Example("both_fares", "hz", "高铁席别与飞机舱位怎么选", "common:A04 common:A07"),
    Example("meal_rail", "hz", "火车能坐几等，餐补按什么算", "common:A04 common:A05"),
    Example("north_meal", "north", "饭补每天有多少，招待餐算吗", "north:A05"),
    Example("north_deadline", "north", "回来多久之内得交报销单", "north:A08"),
    Example("north_taxi", "north", "网约车票据得准备什么", "north:A06"),
    Example(
        "multi", "hz", "住宿标准、网约车凭证以及报销期限", "hz:H01 common:A06 common:A08", 400
    ),
    Example(
        "four",
        "hz",
        "铁路、飞机、打车和伙食有哪些规定",
        "common:A04 common:A07 common:A06 common:A05",
    ),
    Example("deadline", "hz", "报销在返程后几天内截止", "common:A08"),
    Example("cross_july", "jun", "酒店能住多少钱一晚", "", nights=2, error="version_boundary"),
    Example("cross_year", "dec", "差旅住宿限额", "", nights=2, error="version_boundary"),
    Example("expired", "expired", "酒店上限是多少", "", error=NO_EVIDENCE),
    Example("missing_location", "missing", "酒店限额", "", error=NO_EVIDENCE),
    Example("wrong_location", "hz", "上海酒店上限是多少", "", error="city_mismatch"),
    Example("no_tenant", "other", "杭州的住店标准怎么定的？", "", error=NO_EVIDENCE),
    Example("no_grant", "revoked", "杭州的住店标准怎么定的？", "", error=NO_EVIDENCE),
    Example("no_grade", "visitor", "杭州的住店标准怎么定的？", "", error=NO_EVIDENCE),
    Example("no_exception", "project", "酒店标准", "", price=850, error=NO_EVIDENCE),
    Example("no_transport", "project", "住宿发票和高铁票据各需要什么", "", error=NO_EVIDENCE),
    Example(
        "conflict", "overlap", "杭州的住店标准怎么定的？", "", error="conflicting_evidence"
    ),
    Example("refund", "hz", "机票退款要交哪些凭证", "", error=NO_EVIDENCE),
    Example("foreign", "hz", "境外出差的住宿标准", "", error=NO_EVIDENCE),
    Example("deposit", "hz", "住酒店押金算在报销里吗", "", error=NO_EVIDENCE),
)


def corpus():
    from travel.policy import PolicyService

    return PolicyService().clauses + load_clauses(ROOT / "extra")
