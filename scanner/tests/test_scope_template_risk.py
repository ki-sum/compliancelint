"""The answers template carries the required _scope.risk_classification (acceptance run A1, 2026-10-07).

validation_gate.validate_scope requires _scope.risk_classification and _scope.is_ai_system, but the template that
cl_analyze_project returns built _scope from the boolean fields only — an AI filling the template exactly got the
"_scope.risk_classification is required" error (the subagent acting as the user's AI only avoided it because the tool
description says REQUIRED). The template now has the risk fields, and the field descriptions say what they take.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.context import _FIELD_DESCRIPTIONS, _build_answers_template  # noqa: E402
from core.validation_gate import validate_scope  # noqa: E402


def test_template_scope_has_the_required_risk_fields():
    scope = _build_answers_template()["_scope"]
    for key in ("risk_classification", "risk_classification_confidence", "risk_reasoning"):
        assert key in scope, key
    assert "is_ai_system" in scope


def test_scope_field_descriptions_name_the_values():
    desc = _FIELD_DESCRIPTIONS["_scope"]
    for value in ("prohibited", "high-risk", "limited-risk", "minimal-risk"):
        assert value in desc["risk_classification"], value
    for value in ("high", "medium", "low"):
        assert f"'{value}'" in desc["risk_classification_confidence"], value


def test_a_template_filled_in_place_passes_the_scope_gate():
    scope = dict(_build_answers_template()["_scope"])
    scope["is_ai_system"] = True
    scope["risk_classification"] = "high-risk"
    assert validate_scope(scope) == []


def _quote(file, oid):
    import json
    import os
    with open(os.path.join(os.path.dirname(__file__), "..", "obligations", file), encoding="utf-8") as f:
        return next(o["source_quote"] for o in json.load(f)["obligations"] if o["id"] == oid)


def test_risk_classification_quotes_the_regulation():
    # RDG A5 (engine Q-035, founder 2026-12-09): the description quotes Art. 5(1) and 6(1) to (3) instead of our own
    # summary ("an Annex III use case" is high-risk), and says which values are ComplianceLint's labels.
    desc = _FIELD_DESCRIPTIONS["_scope"]["risk_classification"]
    assert "The following AI practices shall be prohibited:" in desc
    # o3 output AG, E1 (2026-12-09): Art. 6(1a) to (1c) quoted, not only referred to; Art. 5(1) has points (ba) and (bb).
    assert _quote("art06-risk-classification.json", "ART06-CLS-1") in desc
    assert "(points (a), (b), (ba), (bb) and (c) to (h); see also Art. 5(1a) and (1b))" in desc
    assert "(points (a) to (h))" not in desc
    assert "The Art. 50 obligations are assessed by their own questions, whatever this value is." in desc
    assert _quote("art06-risk-classification.json", "ART06-CLS-2") in desc
    assert _quote("art06-risk-classification.json", "ART06-EXC-3") in desc
    assert "'limited-risk' and 'minimal-risk' are not terms of the Regulation" in desc
    assert "The value is your answer." in desc
    assert "an Annex III use case" not in desc
    assert "only the Art. 50 transparency obligations" not in desc
