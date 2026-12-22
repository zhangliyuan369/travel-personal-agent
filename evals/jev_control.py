"""Offline comparison on the known Jev subset. Never changes application routing."""

import json
import re
from collections import Counter
from dataclasses import replace

from travel.budget import REQUIRED
from travel.extraction import UnsupportedInput
from travel.intents import COMPARE, COST, WEATHER, _rules

from .e2e import run_case
from .jev import samples
from .scenarios import B, C, W


def signals(message):
    return sorted(k for k, p in ((W, WEATHER), (C, COMPARE), (B, COST)) if p.search(message))


def explicit_cost(message, labels):
    """Narrow ablation: only fully stated budget facts plus question clauses."""
    if B not in labels or not set(labels) <= {B, C}:
        return None
    if re.search(r"不要|不查|取消|不用|别查|订票|下单|付款|预订|支付|报销|政策", message):
        return None
    facts = []
    for clause in re.split(r"[,，。;；、？?]", message):
        clause = clause.strip()
        if not clause:
            continue
        if re.fullmatch(
            r"(?:总?预算|住|(?:非住宿|其他)费用合计|[一-龥]{1,12}每晚)[0-9]+(?:\.[0-9]{1,2})?(?:元|晚)",
            clause,
        ):
            facts.append(clause)
        elif not signals(clause) or re.search(r"\d", clause):
            return None
    try:
        patch = _rules("，".join(facts), set(), [])
    except (ValueError, UnsupportedInput):
        return None
    if patch is None or patch.intents or patch.budget is None:
        return None
    budget = patch.budget
    if any(getattr(budget, key) is None for key in REQUIRED):
        return None
    if C in labels and len(budget.hotels) < 2:
        return None
    return {"intents": labels, "budget": budget.model_dump(mode="json", exclude_none=True)}


def control(split):
    cases, digest = samples(split)
    summary = Counter()
    families = {}
    for case in cases:
        turn = case.turns[0]
        original = run_case(case, [], None, "bm25")
        row = original["turns"][0]
        if row["http"] not in (200, 422):
            raise ValueError("Unexpected baseline HTTP status")
        family = case.name.rsplit("_", 1)[0]
        counts = families.setdefault(family, Counter())
        counts["cases"] += 1
        if row["http"] == 200:
            counts["rules_pass"] += original["passed"]
            counts["intent_exact"] += "routing" not in row["trajectory"]
            counts["task_pass"] += original["passed"]
            continue
        # Only replay known parser misses. Never treat all HTTP 422s as eligible online.
        if _rules(turn.request, set(), []) is not None:
            raise ValueError("Unexpected rejection after parsing")
        counts["rejected"] += 1
        labels = signals(turn.request)
        updates = explicit_cost(turn.request, labels)
        counts["intent_exact"] += labels == sorted(turn.calls)
        if updates is None:
            counts["unresolved"] += 1
            continue
        candidate = replace(case, turns=(replace(turn, request=updates),))
        outcome = run_case(candidate, [], None, "bm25")
        counts["structured_checks"] += 1
        counts["task_pass"] += outcome["passed"]
    for counts in families.values():
        summary.update(counts)
    return {"sha256": digest, "summary": summary, "families": families}


if __name__ == "__main__":
    print(json.dumps({split: control(split) for split in ("dev", "test")}, indent=2))
