import pytest
from travel.intents import _single_bill, _validate_output

from evals.scenarios import B, C, W


def test_targeted_repair_and_missing_quote(monkeypatch):
    pytest.importorskip("agentscope")
    pytest.importorskip("opentelemetry.sdk.trace")
    from test_language import run_stub
    from test_model import completion

    from evals import v2

    dev = {c.name: c for c in v2.frozen("dev")[0]}
    no_nights = {"limit": 331, "other_total": 0}
    bill = {"limit": 1356, "nights": 3, "other_total": 209}
    cases = [
        dev[n]
        for n in (
            "v2_no_nights_02",
            "v2_quote_gap_02",
            "v2_weather_and_sum_03",
            "v2_weather_and_sum_04",
        )
    ]
    results = [
        {"intents": [C, B], "budget": no_nights},
        {"intents": [B], "budget": no_nights},
        {"intents": [C], "budget": {**no_nights, "nights": 1}},
        {"intents": [W, B], "city": "杭州", "budget": {**bill, "other_total": 999}},
        {"intents": [W, B], "city": "杭州", "budget": bill},
        {
            "intents": [W, C, B],
            "city": "杭州",
            "budget": {"limit": 1882, "nights": 4, "other_total": 470},
        },
        {
            "intents": [W, B],
            "city": "杭州",
            "budget": {"limit": 1882, "nights": 4, "other_total": 470},
        },
    ]
    report = run_stub(monkeypatch, cases, [completion(raw) for raw in results])
    assert report["summary"]["passed"] == 4
    assert report["summary"]["repairs"] == report["summary"]["repair_accepted"] == 3
    assert report["summary"]["model_calls"] == 7


@pytest.mark.parametrize(
    "wrong",
    [
        {"limit": 209, "nights": 3, "other_total": 1356},
        {"limit": 1356, "nights": 3, "other_total": 999},
        {"limit": 1356, "nights": 3},
    ],
)
def test_bad_repair_never_runs_tools(monkeypatch, wrong):
    pytest.importorskip("agentscope")
    pytest.importorskip("opentelemetry.sdk.trace")
    from test_language import run_stub
    from test_model import completion

    from evals import v2

    case = next(c for c in v2.frozen("dev")[0] if c.name == "v2_weather_and_sum_03")
    results = [
        completion({"intents": [W, B], "city": "杭州", "budget": b})
        for b in ({"limit": 7890}, wrong)
    ]
    row = run_stub(monkeypatch, [case], results)["cases"][0]["turns"][0]
    assert row["repair"] and not row["repair_accepted"]
    assert row["http"] == 422 and row["final_field"] == "budget"
    assert not row["calls"] and not row["state"]


def test_only_one_unambiguous_bill_can_enable_repair():
    assert _single_bill("总预算400元，其他费用合计0元，青山每晚360元").nights is None
    for extra in (
        "总预算300元",
        "碧水每晚180元",
        "打车50元",
        "住3晚，住2晚",
        "住宿标准每晚300元",
    ):
        assert _single_bill(f"总预算400元，其他费用合计0元，青山每晚360元，{extra}") is None
    assert _single_bill("预算400元，帮忙算一下") is None


def test_pair_must_have_unambiguous_anchor():
    raw = {"intents": [C]}
    assert _validate_output(raw, "请问海风和青山哪家更便宜，青山每晚320元", ()).hotel_names == [
        "海风",
        "青山",
    ]
    for ask in (
        "想知道青山与另一家谁便宜",
        "青山和海风和风景谁更省钱",
        "晚霞与海风谁便宜",
        "青山和海风谁便宜，青山和明月谁便宜",
    ):
        assert _validate_output(raw, f"{ask}，青山每晚320元", ()).hotel_names is None
