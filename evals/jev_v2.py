"""Dev-only control for intent classification with explicit cost facts. No model calls."""

import json
import re
from collections import Counter
from dataclasses import replace

from travel.budget import REQUIRED
from travel.extraction import UnsupportedInput
from travel.intents import _intent_evidence, _rules

from .e2e import run_case
from .jev_control import signals
from .scenarios import B, C
from .v2 import frozen


def cost_candidate(message):
    """For frozen synthetic questions only. Unknown clauses may contain other tasks."""
    if re.search(r"不要|不查|取消|不用|别查|订票|下单|付款|预订|支付|报销|政策", message):
        return None
    facts, questions = [], []
    for clause in re.split(r"[,，。;；、？?]", message):
        clause = clause.strip()
        if not clause:
            continue
        if re.fullmatch(
            r"住[0-9]+晚|(?:总?预算|(?:非住宿|其他)费用合计|[一-龥]{1,12}每晚)[0-9]+(?:\.[0-9]{1,2})?元",
            clause,
        ):
            facts.append(clause)
        elif re.search(r"\d|[一二三四五六七八九十两]+[天晚元]", clause):
            return None
        else:
            questions.append(clause)
    if not facts or not questions:
        return None
    try:
        patch = _rules("，".join(facts), set(), [])
    except (UnsupportedInput, ValueError):
        return None
    if not patch or patch.intents or not patch.budget:
        return None
    if any(getattr(patch.budget, key) is None for key in REQUIRED):
        return None
    weather, compare, total = _intent_evidence(message, patch)
    if weather or (compare and len(patch.budget.hotels) < 2):
        return None
    # Apply the planner's implicit budget convention when there is no comparison.
    labels = ([B] if total or not compare else []) + ([C] if compare else [])
    return {
        "intents": labels,
        "budget": patch.budget.model_dump(mode="json", exclude_none=True),
    }


def probe():
    cases, manifest = frozen("dev")
    counts = Counter()
    for case in cases:
        if case.group != "language":
            continue
        (turn,) = case.turns
        counts["language"] += 1
        if _rules(turn.request, set(), []) is not None:
            continue
        counts["rules_unmatched"] += 1
        updates = cost_candidate(turn.request)
        if not updates:
            continue
        counts["candidates"] += 1
        # Gold labels are accessed only after selection and prediction.
        expected = sorted(turn.calls)
        counts["keywords_exact"] += signals(turn.request) == expected
        counts["evidence_exact"] += sorted(updates["intents"]) == expected
        replay = replace(case, turns=(replace(turn, request=updates),))
        result = run_case(replay, [], None, "bm25")
        counts["structured_pass"] += result["passed"]
    return {"dev_sha256": manifest["sha256"], "summary": counts, "jev_calls": 0}


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
