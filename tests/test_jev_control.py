import pytest

pytest.importorskip("opentelemetry.sdk.trace")
from evals.jev_control import control, explicit_cost, signals
from evals.scenarios import B, C, W


@pytest.mark.parametrize("split, baseline, added", [("dev", 50, 0), ("test", 20, 20)])
def test_frozen_control(split, baseline, added):
    report = control(split)["summary"]
    assert report["rules_pass"] == baseline
    assert report["intent_exact"] == report["cases"] == baseline + 20
    assert report["rejected"] == 20
    assert report["structured_checks"] == added
    assert report["unresolved"] == 20 - added
    assert report["task_pass"] == baseline + added


def test_do_not_turn_keywords_into_business_actions():
    # Counterexamples outside the scored set illustrate the known limits of this control.
    assert signals("帮我算算哪家酒店便宜") == sorted([B, C])
    assert signals("杭州明天会飘雨吗") == []
    assert signals("不要查天气，算算总费用") == sorted([B, W])
    facts = "预算600元，住2晚，其他费用合计0元，白鹭每晚240元"
    for clause in (
        "帮我付款",
        "顺便订票",
        "预算900元",
        "还有200元",
        "报销政策",
        "不要算总费用",
    ):
        message = f"算算总开销，{facts}，{clause}"
        assert explicit_cost(message, signals(message)) is None
    assert explicit_cost("算算总开销，预算600元", [B]) is None
    assert explicit_cost(f"比较哪家便宜，算算总费用，{facts}", [B, C]) is None


def test_v2_cost_probe_is_offline_and_dev_only(monkeypatch):
    from evals import jev_v2
    from evals.diagnostics import Provider

    def unexpected(*args):
        pytest.fail("No external model should be used")

    monkeypatch.setattr(Provider, "extractor", unexpected)
    report = jev_v2.probe()
    assert report["jev_calls"] == 0
    assert report["summary"] == {
        "language": 100,
        "rules_unmatched": 97,
        "candidates": 35,
        "keywords_exact": 5,
        "evidence_exact": 35,
        "structured_pass": 35,
    }


def test_v2_cost_probe_scope():
    from evals.jev_v2 import cost_candidate

    facts = "总预算1600元，住2晚，非住宿费用合计200元，海风每晚300元"
    assert cost_candidate(f"想知道最后能余多少，{facts}")["intents"] == [B]
    assert cost_candidate(f"比比房价，{facts}，晚霞每晚320元")["intents"] == [C]
    assert cost_candidate("结余多少，住2晚") is None
    for question in ("帮我付款", "看看气温", "总预算改为200元", "比比房价", "再住两晚"):
        assert cost_candidate(f"{question}，{facts}") is None
