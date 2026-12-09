"""Engine M-Core R2 review, founder decision D-026 item 4 (2026-12-08): the scanner's not-high-risk gate works per
obligation where the article mixes duties about high-risk systems with duties that are not limited to them.

- Art. 49(2) (R2-4 C5): "Before placing on the market or putting into service an AI system for which the provider has
  concluded that it is not high-risk according to Article 6(3), that provider ... shall register themselves and that
  system in the EU database referred to in Article 71." The duty exists exactly when the system is classified not
  high-risk, so the class must not remove it.
- Art. 25(1)(c) (C6): a party "modify[ing] the intended purpose of an AI system ... which has not been classified as
  high-risk ... in such a way that the AI system concerned becomes a high-risk AI system" is considered a provider.
- Art. 25(1) (C11): the classification applies "in any of the following circumstances"; without one of them it does
  not apply (not "compliant").
- Art. 82 (C3): "although a high-risk AI system complies with this Regulation, it nevertheless presents a risk";
  Art. 111(2) concerns "operators of high-risk AI systems".

Quotes: consolidated text 02024R1689-20260727.
"""
from core.protocol import BaseArticleModule, ComplianceLevel
from core.validation_gate import compute_applicable_articles
from conftest import _ctx_with

NA = ComplianceLevel.NOT_APPLICABLE


def _not_high_risk(article_key: str, answers: dict):
    ctx = _ctx_with(article_key, answers)
    ctx.risk_classification = "not high-risk"
    ctx.risk_classification_confidence = "high"
    return ctx


def _levels(result, oid):
    return [f.level for f in result.findings if f.obligation_id == oid]


def _scan(module, ctx, tmp_path):
    BaseArticleModule.set_context(ctx)
    return module.scan(str(tmp_path))


# ── Art. 49(2) ──

def test_art49_2_applies_to_a_not_high_risk_system_whose_provider_relies_on_art6_3(art49_module, tmp_path):
    result = _scan(art49_module, _not_high_risk("art49", {"claims_art6_3_exception": True}), tmp_path)
    # The article is scanned (no whole-article NOT_APPLICABLE finding); ART49-OBL-2 applies.
    assert not any(f.obligation_id == "ART49-NOT-APPLICABLE" for f in result.findings)
    obl2 = [f for f in result.findings if f.obligation_id == "ART49-OBL-2"]
    assert [f.level for f in obl2] == [ComplianceLevel.UNABLE_TO_DETERMINE]
    assert "[APPLICABLE]" in obl2[0].description
    assert _levels(result, "ART49-OBL-1") == [NA]
    assert _levels(result, "ART49-OBL-3") == [NA]


def test_art49_2_stays_to_check_while_the_art6_3_question_is_open(art49_module, tmp_path):
    result = _scan(art49_module, _not_high_risk("art49", {}), tmp_path)
    obl2 = [f for f in result.findings if f.obligation_id == "ART49-OBL-2"]
    assert [f.level for f in obl2] == [ComplianceLevel.UNABLE_TO_DETERMINE]
    assert "[CONDITIONAL]" in obl2[0].description


def test_art49_2_goes_when_the_provider_does_not_rely_on_art6_3(art49_module, tmp_path):
    result = _scan(art49_module, _not_high_risk("art49", {"claims_art6_3_exception": False}), tmp_path)
    assert _levels(result, "ART49-OBL-2") == [NA]


def test_art49_1_and_3_reason_names_the_high_risk_class(art49_module, tmp_path):
    result = _scan(art49_module, _not_high_risk("art49", {}), tmp_path)
    obl1 = next(f for f in result.findings if f.obligation_id == "ART49-OBL-1")
    assert "high-risk AI systems" in obl1.description and "not high-risk" in obl1.description


# ── Art. 25(1) ──

def test_art25_1_c_classification_kept_for_a_not_high_risk_system(art25_module, tmp_path):
    result = _scan(art25_module, _not_high_risk("art25", {"has_rebranding_or_modification": True}), tmp_path)
    assert _levels(result, "ART25-CLS-1") == [ComplianceLevel.PARTIAL]
    assert _levels(result, "ART25-OBL-2") == [NA]
    assert _levels(result, "ART25-OBL-4") == [NA]


def test_art25_1_without_any_circumstance_is_not_applicable(art25_module, tmp_path):
    BaseArticleModule.set_context(_ctx_with("art25", {"has_rebranding_or_modification": False}))
    result = art25_module.scan(str(tmp_path))
    assert _levels(result, "ART25-CLS-1") == [NA]


# ── Art. 82, Art. 111(2) ──

def test_art82_not_applicable_for_a_not_high_risk_system(art82_module, tmp_path):
    result = _scan(art82_module, _not_high_risk("art82", {"has_corrective_action_procedure": False}), tmp_path)
    assert result.overall_level == NA


def test_art111_2_not_applicable_for_a_not_high_risk_system(art111_module, tmp_path):
    result = _scan(art111_module, _not_high_risk("art111", {"has_significant_change_tracking": False}), tmp_path)
    assert _levels(result, "ART111-OBL-2") == [NA]
    assert _levels(result, "ART111-OBL-3") != [NA]


def test_art111_2_kept_for_a_high_risk_system(art111_module, tmp_path):
    BaseArticleModule.set_context(_ctx_with("art111", {"has_significant_change_tracking": False}))
    result = art111_module.scan(str(tmp_path))
    assert _levels(result, "ART111-OBL-2") == [ComplianceLevel.NON_COMPLIANT]


# ── Article list of a confirmed not-high-risk scope (local derivation) ──

def test_article_list_keeps_arts_25_and_49_and_drops_82_for_a_not_high_risk_scope():
    applicable, skipped = compute_applicable_articles({
        "_saas_settings_active": True,
        "risk_classification": "not high-risk",
        "risk_classification_confidence": "high",
    })
    assert "art49" in applicable and "art25" in applicable
    assert "art82" in skipped and "art9" in skipped
