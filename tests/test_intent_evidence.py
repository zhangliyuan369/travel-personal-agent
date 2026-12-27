import pytest
from travel.intents import Rejected, _rules, _validate_output

W = "weather_query"
C = "trip_compare"
B = "budget_estimate"


@pytest.mark.parametrize(
    "text", ["苏州出门要防雨吗", "苏州冷不冷", "苏州大概多少度", "苏州阵雨多吗"]
)
def test_weather_cues_support_extraction(text):
    assert _validate_output({"intents": [W], "city": "苏州"}, text, ()).intents == [W]


@pytest.mark.parametrize("text", ["苏州酒店空调多少度", "苏州房间冷不冷", "苏州一共要花多少"])
def test_unrelated_weather_still_rejected(text):
    with pytest.raises(Rejected, match="ungrounded"):
        _validate_output({"intents": [W], "city": "苏州"}, text, ())


def test_implicit_city_and_hotel_suffix():
    assert _rules("给我一份目的地天气预报", set(), []).city is None
    assert _rules("给我一份青岛天气预报", set(), []).city == "青岛"
    assert _validate_output({"intents": [W], "city": "当地"}, "当地天气怎么样", ()).city is None
    assert _rules("比较松山和江海这两家酒店", set(), []).hotel_names == ["松山", "江海"]


def test_rules_parse_itemized_follow_up_costs_without_model():
    patch = _rules(
        "2026-12-26出发，住3晚，住全季每晚400元，其他费用800元。", set(), []
    )
    assert patch is not None
    assert patch.departure == "2026-12-26"
    assert patch.budget.nights == 3
    assert patch.budget.other_total == 800
    assert [(hotel.name, hotel.nightly) for hotel in patch.budget.hotels] == [("全季", 400)]


@pytest.mark.parametrize(
    "query",
    ["找低价那家，挑便宜的", "哪个方案更省", "两家房价差多少", "酒店比价", "两处的差价"],
)
def test_comparison_only_with_limit(query):
    message = f"{query}，预算1300元，君庭每晚300元，秋水每晚420元"
    patch = _validate_output({"intents": [C, B], "budget": {"limit": 1300}}, message, ())
    assert patch.intents == [C]


def test_additional_cost_task_requires_evidence():
    patch = _validate_output({"intents": [B, C]}, "酒店比价，并列出各自余额", ())
    assert patch.intents == [B, C]
    with pytest.raises(Rejected, match="ungrounded"):
        _validate_output({"intents": [C]}, "这两家超市哪个更省", ())
    with pytest.raises(Rejected, match="ungrounded"):
        _validate_output({"intents": [C]}, "单家酒店每晚500元", ())
    with pytest.raises(Rejected, match="ungrounded"):
        _validate_output(
            {"intents": [C], "budget": {"limit": 9000}}, "酒店比价，预算1300元", ()
        )


def test_weak_price_hint_cannot_remove_single_hotel_budget():
    message = "酒店房价低，住两晚能剩多少钱"
    assert _validate_output({"intents": [B]}, message, ()).intents == [B]


@pytest.mark.parametrize("label", [W, C])
def test_extra_task_diagnostic_only_names_the_rejected_intent(label):
    with pytest.raises(Rejected) as error:
        _validate_output({"intents": [B, label]}, "核算总费用，云海每晚380元", ())
    assert error.value.reason == "ungrounded"
    assert error.value.field == f"intents.{label}"


def test_rules_accept_common_chinese_month_day_and_combined_weather_budget_request():
    message = "12月29日去杭州出差3天，预算3000元，帮我查天气并核算住宿费用。"
    patch = _rules(message, set(), [])
    assert patch is not None
    assert patch.departure == "12月29日"
    assert patch.city == "杭州"
    assert patch.days == 3
    assert patch.budget.limit == 3000
    assert patch.intents == [W, B]


def test_rules_parse_natural_follow_up_with_bare_amount_and_adjacent_hotel_quote():
    patch = _rules(
        "住宿两晚上，1000，四季酒店，300元",
        set(),
        ["nights", "other_total", "hotels"],
    )
    assert patch is not None and patch.budget is not None
    assert patch.budget.nights == 2
    assert patch.budget.other_total == 1000
    assert [(hotel.name, hotel.nightly) for hotel in patch.budget.hotels] == [
        ("四季酒店", 300)
    ]
