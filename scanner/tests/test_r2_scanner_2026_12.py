"""Engine M-Core R2 review, founder decisions D-026 (2026-12-08): the scanner's applicability where the engine's pack
(consolidated text 02024R1689-20260727) and the scanner disagreed, and the connected-scan mapping of the dashboard's
answers. Ids: the engine's expected-divergences file (XD-nnn), R2-4 list (c) (Cn) and REVIEW-QUEUE (Q-nnn).

Decision 1: an unanswered question never makes a record not applicable (it stays to check).
Decision 2: where the products disagree, the text decides. Decision 4: the cases where the pack followed a product
against the text. Decision 6: the queue items.
"""
import copy
import json
import os

import pytest

from conftest import _ctx_with, _load_module
from core.protocol import BaseArticleModule, ComplianceLevel
from server import _apply_wizard_overrides_to_answers

NA = ComplianceLevel.NOT_APPLICABLE


def _ctx(article_key="art4", answers=None, scope=None, **extra):
    ctx = _ctx_with(article_key, answers or {})
    ctx.compliance_answers["_scope"] = dict(scope or {})
    for key, value in extra.items():
        ctx.compliance_answers.setdefault(key, {}).update(value)
    return ctx


def _scan(module_dir, ctx, tmp_path):
    BaseArticleModule.set_context(ctx)
    BaseArticleModule.set_config(None)
    try:
        return _load_module(module_dir).scan(str(tmp_path))
    finally:
        BaseArticleModule.set_context(None)


def _level(result, oid):
    levels = [f.level for f in result.findings if f.obligation_id == oid]
    assert levels, (oid, [f.obligation_id for f in result.findings])
    return levels[0]


def _whole_na(result):
    return result.overall_level == NA and any(f.obligation_id.endswith("-NOT-APPLICABLE") for f in result.findings)


EXIT = {"is_ai_system": False}  # Art. 3(1)


# ── Decision 1: an AI-system exit with the model question open (XD-002, XD-021, XD-003) ──

def test_xd002_model_articles_stay_to_check_when_the_model_question_is_open(tmp_path):
    result = _scan("art53-obligations-gpai-providers", _ctx(scope=EXIT), tmp_path)
    assert not _whole_na(result)
    assert _level(result, "ART53-OBL-1a") != NA


def test_xd002_an_exit_removes_the_model_articles_when_there_is_no_model(tmp_path):
    ctx = _ctx(scope={**EXIT, "is_gpai_provider": False}, art51={"is_gpai_model": False})
    assert _whole_na(_scan("art53-obligations-gpai-providers", ctx, tmp_path))


@pytest.mark.parametrize("module_dir, model_record, other", [
    ("art91-documentation-duty", "ART91-OBL-5", None),
    ("art92-cooperation-with-evaluations", "ART92-OBL-5", None),
    ("art111-transitional-provisions", "ART111-OBL-3", "ART111-OBL-2"),
    ("art41-common-specifications", "ART41-OBL-5", None),
])
def test_xd021_xd003_model_records_outside_chapter_v_survive_an_ai_system_exit(tmp_path, module_dir, model_record, other):
    result = _scan(module_dir, _ctx(scope=EXIT), tmp_path)
    assert not _whole_na(result)
    assert _level(result, model_record) != NA
    if other:
        assert _level(result, other) == NA
    # ... and go when the answers say there is no model.
    ctx = _ctx(scope={**EXIT, "is_gpai_provider": False}, art51={"is_gpai_model": False})
    assert _whole_na(_scan(module_dir, ctx, tmp_path))


# ── Decision 2: the model provider's duties (XD-004, XD-017) ──

@pytest.mark.parametrize("module_dir, oid", [
    ("art91-documentation-duty", "ART91-OBL-5"),
    ("art92-cooperation-with-evaluations", "ART92-OBL-5"),
    ("art111-transitional-provisions", "ART111-OBL-3"),
])
def test_xd004_not_the_models_provider(tmp_path, module_dir, oid):
    # Art. 91(5): "The provider of the general-purpose AI model concerned, or its representative shall supply the
    # information requested." (92(5) the same) — so 91 / 92 also need the representative answer (o3 output AF, C3).
    ctx = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": False})
    assert _level(_scan(module_dir, ctx, tmp_path), oid) == NA
    assert _level(_scan(module_dir, _ctx(), tmp_path), oid) != NA


def test_xd017_art41_5_kept_for_a_model_provider_whose_system_is_not_high_risk(tmp_path):
    # Art. 41(5): "Where providers of high-risk AI systems or general-purpose AI models do not comply ..."
    ctx = _ctx(scope={"is_gpai_provider": True})
    ctx.risk_classification, ctx.risk_classification_confidence = "minimal-risk", "high"
    assert _level(_scan("art41-common-specifications", ctx, tmp_path), "ART41-OBL-5") != NA
    ctx = _ctx(scope={"is_gpai_provider": False})
    ctx.risk_classification, ctx.risk_classification_confidence = "minimal-risk", "high"
    assert _level(_scan("art41-common-specifications", ctx, tmp_path), "ART41-OBL-5") == NA


# ── Art. 54 (XD-005, XD-006, XD-019, XD-400, XD-401) and Art. 22(3) (XD-008) ──

def test_xd006_not_a_model_representative_open_keeps_the_representatives_duties(tmp_path):
    ctx = _ctx(art51={"is_gpai_model": False})
    result = _scan("art54-gpai-authorised-representatives", ctx, tmp_path)
    assert not _whole_na(result)
    assert _level(result, "ART54-OBL-3") != NA and _level(result, "ART54-OBL-5") != NA
    for oid in ("ART54-OBL-1", "ART54-OBL-2", "ART54-OBL-4", "ART54-EXC-6"):  # XD-005
        assert _level(result, oid) == NA, oid


def test_xd019_not_a_representative_removes_54_3_and_5(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": True, "is_authorised_representative": False}, art51={"is_gpai_model": True})
    result = _scan("art54-gpai-authorised-representatives", ctx, tmp_path)
    assert _level(result, "ART54-OBL-3") == NA and _level(result, "ART54-OBL-5") == NA
    assert _level(result, "ART54-OBL-1") != NA


def test_art54_goes_as_a_whole_only_when_both_sides_are_excluded(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": False})
    assert _whole_na(_scan("art54-gpai-authorised-representatives", ctx, tmp_path))


def test_xd400_systemic_risk_unanswered_keeps_the_open_source_models_duties(tmp_path):
    ctx = _ctx(art53={"is_open_source_gpai": True, "has_systemic_risk": None},
               art54={"is_open_source_gpai": True, "has_systemic_risk": None, "is_third_country_provider": True})
    assert _level(_scan("art53-obligations-gpai-providers", ctx, tmp_path), "ART53-OBL-1a") != NA
    result = _scan("art54-gpai-authorised-representatives", ctx, tmp_path)
    assert _level(result, "ART54-OBL-1") != NA and _level(result, "ART54-OBL-3") != NA


def test_xd401_art54_6_covers_the_whole_article(tmp_path):
    # Art. 54(6): "The obligation set out in this Article shall not apply to providers of general-purpose AI models
    # that are released under a free and open-source licence ..."
    ctx = _ctx(art54={"is_open_source_gpai": True, "has_systemic_risk": False, "is_third_country_provider": True})
    result = _scan("art54-gpai-authorised-representatives", ctx, tmp_path)
    for oid in ("ART54-OBL-1", "ART54-OBL-2", "ART54-OBL-3", "ART54-OBL-4", "ART54-OBL-5"):
        assert _level(result, oid) == NA, oid


def test_c21_the_open_source_exceptions_do_not_apply_with_systemic_risk(tmp_path):
    ctx = _ctx(art53={"is_open_source_gpai": True, "has_systemic_risk": True},
               art54={"is_open_source_gpai": True, "has_systemic_risk": True})
    assert _level(_scan("art53-obligations-gpai-providers", ctx, tmp_path), "ART53-EXC-2") == NA
    assert _level(_scan("art54-gpai-authorised-representatives", ctx, tmp_path), "ART54-EXC-6") == NA


def test_xd008_art22_3_needs_an_authorised_representative(tmp_path):
    # Art. 22(3): "The authorised representative shall perform the tasks specified in the mandate ..."
    ctx = _ctx(scope={"is_authorised_representative": False})
    assert _level(_scan("art22-authorised-representatives", ctx, tmp_path), "ART22-OBL-3") == NA
    assert _level(_scan("art22-authorised-representatives", _ctx(), tmp_path), "ART22-OBL-3") != NA


# ── Art. 2(12) (XD-010, C1) ──

OSS_SCOPE = {"is_open_source": True}
OSS_ART5 = {k: False for k in (
    "has_subliminal_manipulation", "has_exploitation_of_vulnerabilities", "has_ncii_generation", "has_csam_generation",
    "has_social_scoring", "has_predictive_policing", "has_facial_recognition_scraping",
    "has_emotion_recognition_workplace", "has_biometric_categorization", "has_real_time_biometric_id",
)}
OSS_ART50 = {"is_chatbot_or_interactive_ai": False, "is_generating_synthetic_content": False,
             "is_emotion_recognition_system": False, "is_biometric_categorization_system": False,
             "is_deep_fake_system": False, "publishes_public_interest_text": False}


def _oss_ctx(**overrides):
    ctx = _ctx(scope=OSS_SCOPE, art5=dict(OSS_ART5), art50=dict(OSS_ART50), art6={"is_high_risk": False})
    ctx.risk_classification, ctx.risk_classification_confidence = "minimal-risk", "high"
    for article, answers in overrides.items():
        ctx.compliance_answers[article].update(answers)
    return ctx


def test_xd010_open_source_exclusion_needs_every_blocker_answered_no(tmp_path):
    result = _scan("art05-prohibited-practices", _oss_ctx(), tmp_path)
    assert _whole_na(result) and "Art. 2(12)" in result.findings[0].description
    for article, field in (("art50", "is_deep_fake_system"), ("art5", "has_social_scoring"), ("art6", "is_high_risk")):
        ctx = _oss_ctx(**{article: {field: None}})
        assert not _whole_na(_scan("art05-prohibited-practices", ctx, tmp_path)), field
    # Art. 4 also holds Art. 4a(2) ("providers and deployers of other AI systems and models"): it stays for the model.
    assert not _whole_na(_scan("art04-ai-literacy", _oss_ctx(), tmp_path))


def test_c1_open_source_exclusion_keeps_the_model_records(tmp_path):
    result = _scan("art91-documentation-duty", _oss_ctx(), tmp_path)
    assert _level(result, "ART91-OBL-5") != NA


# ── Decision 2: Annex I Section A, Art. 10(1), Art. 27, Art. 43, Art. 49(3), Art. 50(6), Art. 111(4) ──

def test_xd150_xd301_a_no_to_the_art6_1_route_does_not_remove_the_section_a_records(tmp_path):
    for module_dir, oid, article in (("art08-compliance-with-requirements", "ART08-OBL-2", "art8"),
                                     ("art11-technical-documentation", "ART11-OBL-2", "art11"),
                                     ("art43-conformity-assessment", "ART43-OBL-3", "art43")):
        ctx = _ctx(**{article: {"is_annex_i_product": False}})
        assert _level(_scan(module_dir, ctx, tmp_path), oid) != NA, oid


def test_xd152_art10_1_needs_training(tmp_path):
    # Art. 10(1): "High-risk AI systems which make use of techniques involving the training of AI models with data ..."
    ctx = _ctx(art10={"uses_model_training": False})
    assert _level(_scan("art10-data-governance", ctx, tmp_path), "ART10-OBL-1") == NA


def test_xd251_c15_annex_iii_point_2_only(tmp_path):
    # Art. 27(1), 49(3), 86(1): "with the exception of high-risk AI systems ... listed in point 2 of Annex III"
    ctx = _ctx(art6={"annex_iii_categories": ["2"]})
    result = _scan("art27-fundamental-rights-impact", ctx, tmp_path)
    for oid in ("ART27-OBL-1", "ART27-OBL-2", "ART27-OBL-3"):
        assert _level(result, oid) == NA, oid
    assert _level(_scan("art49-registration", ctx, tmp_path), "ART49-OBL-3") == NA
    assert _level(_scan("art86-right-to-explanation", ctx, tmp_path), "ART86-OBL-1") == NA
    other = _ctx(art6={"annex_iii_categories": ["2", "5(b)"]})
    assert _level(_scan("art27-fundamental-rights-impact", other, tmp_path), "ART27-OBL-1") != NA


def test_c10_art27_listed_deployers(tmp_path):
    ctx = _ctx(art27={"is_public_law_or_annex_iii_5bc": False})
    result = _scan("art27-fundamental-rights-impact", ctx, tmp_path)
    assert _level(result, "ART27-OBL-1") == NA and _level(result, "ART27-OBL-2") == NA


def test_xd302_xd303_art49_3_reads_the_public_authority_deployer_answer(tmp_path):
    # Art. 49(3): "deployers that are public authorities ... or persons acting on their behalf"
    acting_for = _ctx(art49={"is_public_authority": False}, art71={"is_public_authority_deployer": True})
    assert _level(_scan("art49-registration", acting_for, tmp_path), "ART49-OBL-3") != NA
    neither = _ctx(art71={"is_public_authority_deployer": False})
    assert _level(_scan("art49-registration", neither, tmp_path), "ART49-OBL-3") == NA


def test_xd304_c13_art43_points(tmp_path):
    unreadable = _ctx(art6={"annex_iii_categories": ["remote biometric identification"]})
    assert _level(_scan("art43-conformity-assessment", unreadable, tmp_path), "ART43-OBL-1") != NA
    point_1 = _ctx(art6={"annex_iii_categories": ["1(b)"]})
    result = _scan("art43-conformity-assessment", point_1, tmp_path)
    assert _level(result, "ART43-OBL-2") == NA and _level(result, "ART43-OBL-1") != NA


def test_c20_art12_3_and_14_5_need_point_1_a(tmp_path):
    ctx = _ctx(art6={"annex_iii_categories": ["4(a)"]})
    assert _level(_scan("art12-record-keeping", ctx, tmp_path), "ART12-OBL-3a") == NA
    assert _level(_scan("art14-human-oversight", ctx, tmp_path), "ART14-OBL-5") == NA
    ctx = _ctx(art6={"annex_iii_categories": ["1(a)"]})
    assert _level(_scan("art12-record-keeping", ctx, tmp_path), "ART12-OBL-3a") != NA
    # Point 1 without a letter may be 1(a): nothing is concluded (decision 1, unanswered never concludes NA).
    ctx = _ctx(art6={"annex_iii_categories": ["1"]})
    assert _level(_scan("art12-record-keeping", ctx, tmp_path), "ART12-OBL-3a") != NA
    assert _level(_scan("art14-human-oversight", ctx, tmp_path), "ART14-OBL-5") != NA


def test_c16_real_world_testing(tmp_path):
    ctx = _ctx(art60={"conducts_real_world_testing": False}, art61={"conducts_real_world_testing": False})
    assert _level(_scan("art60-real-world-testing", ctx, tmp_path), "ART60-OBL-4") == NA
    assert _level(_scan("art61-informed-consent-testing", ctx, tmp_path), "ART61-OBL-1") == NA


def test_xd350_art50_6_goes_with_50_5(tmp_path):
    ctx = _ctx(art50={**OSS_ART50, "publishes_public_interest_text": False})
    result = _scan("art50-transparency-obligations", ctx, tmp_path)
    assert _level(result, "ART50-OBL-5") == NA
    assert _level(result, "ART50-OBL-6") == NA


def test_xd501_art111_4_before_2_december_2026(tmp_path):
    from datetime import date
    mod = _load_module("art111-transitional-provisions")
    scan_globals = type(mod).scan.__globals__
    original = scan_globals["_today"]
    ctx = _ctx(art50={"is_generating_synthetic_content": True})
    BaseArticleModule.set_context(ctx)
    try:
        scan_globals["_today"] = lambda: date(2026, 11, 30)
        assert _level(mod.scan(str(tmp_path)), "ART111-OBL-4") != NA
        scan_globals["_today"] = lambda: date(2026, 12, 2)
        assert _level(mod.scan(str(tmp_path)), "ART111-OBL-4") == NA
    finally:
        scan_globals["_today"] = original
        BaseArticleModule.set_context(None)


# ── C8: Art. 51 classifies the model, not only for its provider ──
# Art. 51(1): "A general-purpose AI model shall be classified as a general-purpose AI model with systemic risk if ...";
# the authorised representative of a third-country provider keeps the classification records (Art. 54(3)).

MODEL_INFORMATION = ("ART51-CLS-1", "ART51-CLS-2", "ART51-EMP-3")


def test_c8_classification_kept_for_the_models_representative(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": True}, art51={"is_gpai_model": True})
    result = _scan("art51-gpai-classification", ctx, tmp_path)
    assert not _whole_na(result)
    for oid in MODEL_INFORMATION:
        assert _level(result, oid) != NA, oid
    result = _scan("art52-classification-notification", ctx, tmp_path)
    assert _level(result, "ART52-OBL-6") != NA
    assert _level(result, "ART52-OBL-1") == NA and _level(result, "ART52-OBL-5") == NA  # the provider's duties


def test_c8_representative_question_open_keeps_the_classification(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": False}, art51={"is_gpai_model": True})
    assert not _whole_na(_scan("art51-gpai-classification", ctx, tmp_path))


def test_c8_neither_provider_nor_representative_removes_arts_51_and_52(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": False}, art51={"is_gpai_model": True})
    assert _whole_na(_scan("art51-gpai-classification", ctx, tmp_path))
    assert _whole_na(_scan("art52-classification-notification", ctx, tmp_path))


def test_c8_not_a_model_removes_arts_51_and_52_for_a_representative(tmp_path):
    ctx = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": True}, art51={"is_gpai_model": False})
    assert _whole_na(_scan("art51-gpai-classification", ctx, tmp_path))


# ── Q-059: JSON conditions of records the modules report themselves ──

def test_q059_af_c2_art52_follows_the_art51_1_grounds(tmp_path):
    # Art. 52(1) / (2): "a general-purpose AI model [that] meets the condition referred to in Article 51(1), point (a)";
    # Art. 52(5): "a provider whose model has been designated ... pursuant to paragraph 4". A general "not systemic risk"
    # answer does not exclude 52(1): under 52(2) a model meeting 51(1)(a) may be argued not to present systemic risk
    # (o3 output AF, C2, adjudicated 2026-12-09).
    model_provider = {"is_gpai_provider": True}
    scan = lambda **extra: _scan("art52-classification-notification",
                                 _ctx(scope=model_provider, art51={"is_gpai_model": True}, **extra), tmp_path)
    result = scan(art52={"systemic_risk_grounds": []})
    assert _level(result, "ART52-OBL-1") == NA and _level(result, "ART52-OBL-5") == NA
    assert _level(result, "ART52-OBL-6") != NA
    designated = scan(art52={"systemic_risk_grounds": ["commission_designation"]})
    assert _level(designated, "ART52-OBL-1") == NA and _level(designated, "ART52-OBL-5") != NA
    high_impact = scan(art52={"systemic_risk_grounds": ["high_impact_capabilities"]})
    assert _level(high_impact, "ART52-OBL-1") != NA and _level(high_impact, "ART52-OBL-5") == NA
    general_no = scan(art52={"is_gpai_with_systemic_risk": False})
    assert _level(general_no, "ART52-OBL-1") != NA and _level(general_no, "ART52-OBL-5") != NA
    assert _level(scan(), "ART52-OBL-1") != NA


def test_af_c2_grounds_reach_the_scanner():
    out = _override({"gpaiSystemicRiskGrounds": ["high_impact_capabilities"]})
    assert out["art52"]["systemic_risk_grounds"] == ["high_impact_capabilities"]
    assert "art52" not in _override({"gpaiSystemicRiskGrounds": None})


def test_af_c3_art91_5_and_92_5_bind_the_models_representative(tmp_path):
    # Art. 91(5) / 92(5): "The provider of the general-purpose AI model concerned, or its representative shall supply
    # the information requested."; Art. 111(3) addresses "Providers of general-purpose AI models" only.
    representative = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": True},
                          art51={"is_gpai_model": True})
    assert _level(_scan("art91-documentation-duty", representative, tmp_path), "ART91-OBL-5") != NA
    assert _level(_scan("art92-cooperation-with-evaluations", representative, tmp_path), "ART92-OBL-5") != NA
    assert _level(_scan("art111-transitional-provisions", representative, tmp_path), "ART111-OBL-3") == NA
    neither = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": False},
                   art51={"is_gpai_model": True})
    assert _level(_scan("art91-documentation-duty", neither, tmp_path), "ART91-OBL-5") == NA


def test_af_a1_a2_records():
    obl = {o["id"]: o for o in _obligations("art49-registration.json")["obligations"]}
    assert obl["ART49-OBL-5"]["addressee"] == "provider_and_deployer"  # Art. 49(5) names no registrant
    for o in _obligations("art09-risk-management.json")["obligations"]:
        if o["id"].startswith("ART09-OBL-"):
            assert o["scope_note"]["source"] == "Art. 9(3)", o["id"]  # "the risks referred to in this Article"


def _description(result, oid):
    return next(f.description for f in result.findings if f.obligation_id == oid)


def test_af_wording(tmp_path):
    points = _scan("art43-conformity-assessment", _ctx(art6={"annex_iii_categories": ["1(b)"]}), tmp_path)
    assert "none of which is in points 2 to 8" in _description(points, "ART43-OBL-2")
    no_25_1 = _scan("art25-value-chain-responsibilities", _ctx(art25={"has_rebranding_or_modification": False}), tmp_path)
    assert "detected" not in _description(no_25_1, "ART25-CLS-1")
    ruled_out = _scan("art25-value-chain-responsibilities", _ctx(art25={"considered_provider_art25_3": False}), tmp_path)
    assert "rule out" in _description(ruled_out, "ART25-CLS-3")
    applies = _scan("art25-value-chain-responsibilities", _ctx(art25={"considered_provider_art25_3": True}), tmp_path)
    assert "put into service under that name or trademark" in _description(applies, "ART25-CLS-3")


ANNEX_III_NOT_POINT_2 = (
    ("art27-fundamental-rights-impact", "ART27-OBL-1"),
    ("art49-registration", "ART49-OBL-3"),
    ("art71-eu-database", "ART71-OBL-3"),
    ("art86-right-to-explanation", "ART86-OBL-1"),
)


@pytest.mark.parametrize("module_dir,oid", ANNEX_III_NOT_POINT_2)
def test_q059_c15_not_annex_iii_other_than_point_2(module_dir, oid, tmp_path):
    # Art. 49(3), 71(3) ("in accordance with Article 49(3) and (4)"), 86(1), 27(1): Annex III other than point 2.
    ctx = _ctx(art86={"is_annex_iii_excluding_point_2": False})
    assert _level(_scan(module_dir, ctx, tmp_path), oid) == NA
    ctx = _ctx(art86={"is_annex_iii_excluding_point_2": True})
    assert _level(_scan(module_dir, ctx, tmp_path), oid) != NA


def test_q059_c15_point_2_only_covers_arts_71_3_and_86(tmp_path):
    ctx = _ctx(art6={"annex_iii_categories": ["2"]})
    assert _level(_scan("art71-eu-database", ctx, tmp_path), "ART71-OBL-3") == NA
    result = _scan("art86-right-to-explanation", ctx, tmp_path)
    assert _level(result, "ART86-EXC-2") == NA


def test_q059_art111_1_needs_an_annex_x_legacy_component(tmp_path):
    # Art. 111(1): "AI systems which are components of the large-scale IT systems established by the legal acts listed
    # in Annex X that have been placed on the market or put into service before 2 August 2027".
    ctx = _ctx(art111={"is_annex_x_legacy_system": False})
    assert _level(_scan("art111-transitional-provisions", ctx, tmp_path), "ART111-OBL-1") == NA
    assert _level(_scan("art111-transitional-provisions", _ctx(), tmp_path), "ART111-OBL-1") != NA


# ── Connected scans: the dashboard's answers reach the scanner (Q-044 to Q-051, Q-055) ──

def _override(wizard, answers=None):
    return _apply_wizard_overrides_to_answers(copy.deepcopy(answers or {}), wizard)


def test_q047_model_provider_needs_the_role():
    out = _override({"isGpai": True, "gpaiRole": "authorised_representative"})
    assert out["art51"]["is_gpai_model"] is True
    assert out["_scope"]["is_gpai_provider"] is False
    assert _override({"isGpai": True, "gpaiRole": "provider"})["_scope"]["is_gpai_provider"] is True
    assert "is_gpai_provider" not in _override({"isGpai": True}).get("_scope", {})


def test_q048_third_country_only_for_the_models_provider():
    assert _override({"isGpai": True, "gpaiRole": "provider", "euEstablished": False})["art54"]["is_third_country_provider"] is True
    assert "art54" not in _override({"isGpai": True, "gpaiRole": "authorised_representative", "euEstablished": True})


def test_q055_authorised_representative_covers_both_mandates():
    assert _override({"isAuthorisedRepresentative": False, "isGpai": True, "gpaiRole": "authorised_representative"})["_scope"]["is_authorised_representative"] is True
    assert _override({"isAuthorisedRepresentative": False, "isGpai": True, "gpaiRole": "none"})["_scope"]["is_authorised_representative"] is False
    assert "is_authorised_representative" not in _override({"isAuthorisedRepresentative": False, "isGpai": False}).get("_scope", {})


def test_q044_q045_art50_answers():
    out = _override({"interactsWithNaturalPersons": True, "generatesSyntheticContent": False, "deploysDeepFake": False,
                     "publishesAiGeneratedPublicInterestText": True,
                     "deploysEmotionRecognitionOrBiometricCategorisation": False,
                     "annexIIICategory": "annex_iii_pt1_biometrics"})
    art50 = out["art50"]
    assert art50["is_chatbot_or_interactive_ai"] is True and art50["is_generating_synthetic_content"] is False
    assert art50["is_deep_fake_system"] is False and art50["publishes_public_interest_text"] is True
    assert art50["is_emotion_recognition_system"] is False and art50["is_biometric_categorization_system"] is False
    # Yes: the AI's answer stands where it says which; otherwise both are left open.
    kept = _override({"deploysEmotionRecognitionOrBiometricCategorisation": True},
                     {"art50": {"is_emotion_recognition_system": True, "is_biometric_categorization_system": False}})
    assert kept["art50"]["is_emotion_recognition_system"] is True
    opened = _override({"deploysEmotionRecognitionOrBiometricCategorisation": True},
                       {"art50": {"is_emotion_recognition_system": False, "is_biometric_categorization_system": False}})
    assert opened["art50"]["is_emotion_recognition_system"] is None


def test_q046_biometric_system_is_point_1_a():
    assert _override({"annexIIIUseCases": ["pt1_b"]})["_scope"]["is_biometric_system"] is False
    assert _override({"annexIIIUseCases": ["pt1_a"]})["_scope"]["is_biometric_system"] is True
    assert "is_biometric_system" not in _override({"annexIIICategory": "annex_iii_pt1_biometrics"}).get("_scope", {})


def test_q050_importer_is_the_high_risk_importer():
    out = _override({"isImporter": True, "isHighRiskImporter": False, "isDistributor": True, "isHighRiskDistributor": True})
    assert out["art23"]["is_importer"] is False and out["_scope"]["is_importer"] is False
    assert out["art24"]["is_distributor"] is True


def test_c12_q054_art25_3_needs_the_product_manufacturers_name():
    # Art. 25(3): the product manufacturer is considered the provider "under either of the following circumstances:
    # (a) ... under the name or trademark of the product manufacturer; (b) ...". The dashboard's conclusion reaches
    # the scanner (Q-054).
    assert _override({"consideredProviderArt25_3": False})["art25"]["considered_provider_art25_3"] is False
    assert "art25" not in _override({"consideredProviderArt25_3": None})


def test_c12_art25_3_classification_follows_the_conclusion(tmp_path):
    safety = {"is_safety_component_annex_i": True}
    ctx = _ctx(art25={**safety, "considered_provider_art25_3": False})
    assert _level(_scan("art25-value-chain-responsibilities", ctx, tmp_path), "ART25-CLS-3") == NA
    ctx = _ctx(art25={**safety, "considered_provider_art25_3": True})
    assert _level(_scan("art25-value-chain-responsibilities", ctx, tmp_path), "ART25-CLS-3") == ComplianceLevel.PARTIAL
    ctx = _ctx(art25={"is_safety_component_annex_i": None, "considered_provider_art25_3": True})
    assert _level(_scan("art25-value-chain-responsibilities", ctx, tmp_path), "ART25-CLS-3") == ComplianceLevel.PARTIAL


# ── Q-061 (R2-4 (d) D2, D3): Art. 49(5) gets its record, Art. 9(3) becomes a scope note (255 records stay) ──

def _obligations(name):
    import json
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "obligations", name)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def test_d2_art49_5_has_its_record():
    obl = {o["id"]: o for o in _obligations("art49-registration.json")["obligations"]}
    assert obl["ART49-OBL-5"]["source"] == "Art. 49(5)"
    assert obl["ART49-OBL-5"]["source_quote"] == (
        "High-risk AI systems referred to in point 2 of Annex III shall be registered at national level.")
    assert obl["ART49-OBL-5"]["deontic_type"] == "obligation"


def test_d3_art9_3_is_a_scope_note_of_the_art9_2_records():
    data = _obligations("art09-risk-management.json")
    ids = [o["id"] for o in data["obligations"]]
    assert "ART09-OBL-3" not in ids
    quote = ("The risks referred to in this Article shall concern only those which may be reasonably mitigated or "
             "eliminated through the development or design of the high-risk AI system, or the provision of adequate "
             "technical information.")
    for o in data["obligations"]:
        if o["id"] in ("ART09-OBL-2a", "ART09-OBL-2b", "ART09-OBL-2c", "ART09-OBL-2d"):
            assert o["scope_note"] == {"source": "Art. 9(3)", "source_quote": quote}, o["id"]


def test_d3_art9_scan_reports_no_art9_3_record(tmp_path):
    result = _scan("art09-risk-management", _ctx(), tmp_path)
    assert all(f.obligation_id != "ART09-OBL-3" for f in result.findings)


def test_d2_art49_5_follows_annex_iii_point_2(tmp_path):
    # Art. 49(5): "High-risk AI systems referred to in point 2 of Annex III shall be registered at national level."
    assert _level(_scan("art49-registration", _ctx(), tmp_path), "ART49-OBL-5") != NA
    point_2 = _ctx(art6={"annex_iii_categories": ["2"]})
    assert _level(_scan("art49-registration", point_2, tmp_path), "ART49-OBL-5") != NA
    other = _ctx(art6={"annex_iii_categories": ["4(a)"]})
    assert _level(_scan("art49-registration", other, tmp_path), "ART49-OBL-5") == NA


def test_d2_art49_1_excepts_point_2(tmp_path):
    # Art. 49(1): "a high-risk AI system listed in Annex III, with the exception of high-risk AI systems referred to in
    # point 2 of Annex III".
    point_2 = _ctx(art6={"annex_iii_categories": ["2"]})
    assert _level(_scan("art49-registration", point_2, tmp_path), "ART49-OBL-1") == NA
    not_listed = _ctx(art86={"is_annex_iii_excluding_point_2": False})
    assert _level(_scan("art49-registration", not_listed, tmp_path), "ART49-OBL-1") == NA
    other = _ctx(art6={"annex_iii_categories": ["2", "4(a)"]})
    assert _level(_scan("art49-registration", other, tmp_path), "ART49-OBL-1") != NA


def test_q051_systemic_risk_and_open_source_reach_arts_53_and_54():
    out = _override({"isGpaiWithSystemicRisk": True, "gpaiOpenSourceException": True})
    for article in ("art53", "art54", "art55"):
        assert out[article]["has_systemic_risk"] is True, article
    assert out["art53"]["is_open_source_gpai"] is True and out["art54"]["is_open_source_gpai"] is True
    assert "art52" not in out  # Art. 52 follows the Art. 51(1) grounds, not this answer (o3 AF C2)


def test_ag_a2_grounds_description_names_the_presumption_and_the_external_designation():
    # o3 output AG, A2 (2026-12-09): Art. 51(2) presumes high-impact capabilities above 10^25 FLOP, and a Commission
    # designation is a decision outside the project — its absence from the project files is not an answer.
    from core.context import _FIELD_DESCRIPTIONS
    with open(os.path.join(os.path.dirname(__file__), "..", "obligations", "art51-gpai-classification.json"), encoding="utf-8") as f:
        presumption = next(o["source_quote"] for o in json.load(f)["obligations"] if o["id"] == "ART51-CLS-2")
    d = _FIELD_DESCRIPTIONS["art52"]["systemic_risk_grounds"]
    assert f"Art. 51(2): \"{presumption}\"" in d
    assert ("A designation is a decision of the Commission, not a fact of the project: that no designation appears in "
            "the project files does not show that there is none (answer null if you cannot determine it).") in d


def test_xd602_no_general_purpose_ai_model_no_model_concerned(tmp_path):
    # Engine XD-602 (2026-12-09): Art. 91(5) / 92(5) concern "the general-purpose AI model concerned"; with the model
    # answered no there is none, whatever the representative answer (as review F4 for the Art. 51 records).
    for rep in (None, True):
        no_model = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": rep}, art51={"is_gpai_model": False})
        r91 = _scan("art91-documentation-duty", no_model, tmp_path)
        r92 = _scan("art92-cooperation-with-evaluations", no_model, tmp_path)
        assert _level(r91, "ART91-OBL-5") == NA, rep
        assert _level(r92, "ART92-OBL-5") == NA, rep
        assert "no general-purpose AI model" in _description(r91, "ART91-OBL-5")
    open_model = _ctx(scope={"is_gpai_provider": False, "is_authorised_representative": None}, art51={"is_gpai_model": None})
    assert _level(_scan("art91-documentation-duty", open_model, tmp_path), "ART91-OBL-5") != NA


def test_art52_records_carry_no_general_systemic_risk_skip():
    # Engine note 2026-12-09: the records still named is_gpai_with_systemic_risk as context_skip_field — the reading
    # o3 AF C2 rejected; Art. 52(1) / (2) / (5) follow art52.systemic_risk_grounds (record gates).
    for o in _obligations("art52-classification-notification.json")["obligations"]:
        assert o.get("context_skip_field") != "is_gpai_with_systemic_risk", o["id"]


def test_grounds_unanswered_keeps_art52_to_check(tmp_path):
    # Decision 1: "null if you cannot determine it" must not become [] ("meets neither") on the way in - the answers
    # template pre-filled [] and the list coercion turned null into [] (found 2026-12-09 by the template test).
    from core.context import _build_answers_template
    assert _build_answers_template()["art52"]["systemic_risk_grounds"] is None
    model_provider = _ctx(scope={"is_gpai_provider": True}, art51={"is_gpai_model": True},
                          art52={"systemic_risk_grounds": None})
    result = _scan("art52-classification-notification", model_provider, tmp_path)
    assert _level(result, "ART52-OBL-1") != NA and _level(result, "ART52-OBL-5") != NA


def test_the_validation_gate_keeps_null_grounds():
    from core.validation_gate import _coerce_article_fields
    fields, log = _coerce_article_fields("art52", {"systemic_risk_grounds": None})
    assert fields["systemic_risk_grounds"] is None
    assert not [e for e in log if e["action"] == "to_list"]
    assert _coerce_article_fields("art52", {"systemic_risk_grounds": "high_impact_capabilities"})[0]["systemic_risk_grounds"] == ["high_impact_capabilities"]


def test_the_validation_gate_accepts_null_grounds():
    # Found by the full run (2026-12-09): cl_scan_all refused art52 with grounds null as a format error.
    from core.validation_gate import run_gate
    gate = run_gate({"art52": {"systemic_risk_grounds": None, "has_commission_notification": None}})
    assert "art52" not in gate.invalid_articles
    gate = run_gate({"art52": "NOT_APPLICABLE"})
    assert gate.coerced_answers["art52"]["systemic_risk_grounds"] is None  # a whole-article string concludes no grounds
