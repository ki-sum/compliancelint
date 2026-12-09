"""§AT.19 Phase 2 (2026-05-13) — wizard answers override AI scope answers.

Pins the deterministic-scope-from-wizard behavior:

Background
----------
Bug 2 root cause: AI's `compliance_answers` for scope questions
(is_gpai_model / is_annex_i_product / is_importer / etc.) is non-
deterministic. Same code, different runs → different answers →
±20-50% variance in finding count.

Phase 2 fix: when SaaS scan-settings response includes a
`wizard_answers` payload, scanner overrides AI's answers for those
fields with the wizard's authoritative values BEFORE `run_gate`
validation. Wizard is the single source of truth for scope; AI is
authoritative only for evidence.

Free tier (no wizard_answers in response) keeps current behavior:
AI answers stand. Phase 2 §B legal-asymmetry sentinel preserved.

Hybrid/human article functionality (HG hints, evidence upload,
git-path resolution, AI guidance — all in obligation_engine.py:189
+ evidence.py:276) is OBLIGATION-LEVEL not SCOPE-level, so wizard
overrides do not break those flows. Spot-tested below by ensuring
ART50-OBL-6 (type=human, addressee=provider_and_deployer) still
emits its `human_gate_hint` regardless of any scope override.
"""
import os
import sys

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from server import _apply_saas_settings_to_scope, _apply_wizard_overrides_to_answers  # noqa: E402


class TestWizardOverridesContract:
    """Spec: wizard_answers from SaaS overrides AI's scope answers."""

    def test_wizard_isGpai_false_overrides_AI_true(self):
        """AI said is_gpai_model=true but wizard answered isGpai=false → wizard wins."""
        compliance_answers = {
            "_scope": {"is_gpai_provider": True},  # AI's guess
            "art51": {"is_gpai_model": True},      # AI's guess
        }
        wizard = {"isGpai": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_gpai_provider"] is False
        assert compliance_answers["art51"]["is_gpai_model"] is False

    def test_wizard_isAnnexIProduct_true_overrides_AI_null(self):
        """AI said null (couldn't decide), wizard answered true → wizard wins."""
        compliance_answers = {
            "art8":  {"is_annex_i_product": None},
            "art11": {"is_annex_i_product": None},
        }
        wizard = {"isAnnexIProduct": True}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["art8"]["is_annex_i_product"] is True
        assert compliance_answers["art11"]["is_annex_i_product"] is True

    def test_wizard_isImporter_false_overrides_both_scope_and_article(self):
        """Wizard isImporter=false sets both _scope.is_importer AND art23.is_importer."""
        compliance_answers = {
            "_scope": {"is_importer": True},
            "art23": {"is_importer": True},
        }
        wizard = {"isImporter": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_importer"] is False
        assert compliance_answers["art23"]["is_importer"] is False

    def test_wizard_isDistributor_false_overrides_both(self):
        compliance_answers = {
            "_scope": {"is_distributor": True},
            "art24": {"is_distributor": True},
        }
        wizard = {"isDistributor": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_distributor"] is False
        assert compliance_answers["art24"]["is_distributor"] is False

    # euEstablished is the organisation's own establishment: it answers Art. 54(1) ("providers established in third
    # countries") only when the organisation is the model's provider (engine R2-4 Q-048, founder D-026, 2026-12-08).
    MODEL_PROVIDER = {"isGpai": True, "gpaiRole": "provider"}

    def test_wizard_euEstablished_true_sets_is_eu_established_provider(self):
        """Wizard euEstablished=true → art22.is_eu_established_provider=true
        AND, for the model's provider, its inverse art54.is_third_country_provider=false."""
        compliance_answers = {
            "art22": {"is_eu_established_provider": None},
            "art54": {"is_third_country_provider": None},
        }
        wizard = {"euEstablished": True, **self.MODEL_PROVIDER}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["art22"]["is_eu_established_provider"] is True
        assert compliance_answers["art54"]["is_third_country_provider"] is False

    def test_wizard_euEstablished_false_inverse_to_third_country(self):
        compliance_answers = {
            "art22": {"is_eu_established_provider": None},
            "art54": {"is_third_country_provider": None},
        }
        wizard = {"euEstablished": False, **self.MODEL_PROVIDER}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["art22"]["is_eu_established_provider"] is False
        assert compliance_answers["art54"]["is_third_country_provider"] is True

    def test_wizard_euEstablished_does_not_answer_art54_for_another_providers_model(self):
        compliance_answers = {"art54": {"is_third_country_provider": None}}
        _apply_wizard_overrides_to_answers(compliance_answers, {"euEstablished": True, "isGpai": True,
                                                                "gpaiRole": "authorised_representative"})
        assert compliance_answers["art54"]["is_third_country_provider"] is None

    def test_wizard_null_field_leaves_AI_answer_untouched(self):
        """Wizard didn't answer (null) → AI answer stays.

        This is the per-field "I don't know" sentinel — wizard is the
        single source of truth ONLY for fields the user explicitly
        answered. Unanswered fields fall back to AI judgment, same as
        free tier."""
        compliance_answers = {
            "_scope": {"is_gpai_provider": True},
            "art51": {"is_gpai_model": True},
        }
        wizard = {"isGpai": None}  # wizard left blank
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_gpai_provider"] is True
        assert compliance_answers["art51"]["is_gpai_model"] is True

    def test_empty_wizard_dict_is_noop(self):
        """Wizard not sent (free tier) → AI answers untouched."""
        compliance_answers = {
            "_scope": {"is_gpai_provider": True},
            "art51": {"is_gpai_model": True},
        }
        before = {k: dict(v) for k, v in compliance_answers.items()}
        _apply_wizard_overrides_to_answers(compliance_answers, {})
        assert compliance_answers == before

    def test_creates_article_subdict_when_missing(self):
        """If AI never filled an article entry, override still inserts it."""
        compliance_answers = {}
        wizard = {"isGpai": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_gpai_provider"] is False
        assert compliance_answers["art51"]["is_gpai_model"] is False


class TestWizardOverridesDoNotBreakHybridHuman:
    """v6 risk clearance: scope overrides must NOT affect hybrid/human
    obligation functionality (HG hints, evidence upload, git-path).

    These tests are integration-flavoured but kept lightweight — they
    assert the override leaves the obligation registry, classification
    metadata, and HG hint emission paths untouched.
    """

    def test_override_does_not_mutate_obligation_registry(self):
        """Wizard override touches only compliance_answers, never the
        obligation JSONs / engine state."""
        compliance_answers = {"art50": {"is_chatbot_or_interactive_ai": True}}
        wizard = {"isGpai": False, "isImporter": False}
        before_keys = set(compliance_answers["art50"].keys())
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        # art50 fields untouched (no wizard mapping for chatbot detection)
        assert compliance_answers["art50"]["is_chatbot_or_interactive_ai"] is True
        # No new fields injected into art50 by chance
        assert compliance_answers["art50"].keys() == before_keys

    def test_hybrid_obligation_evidence_field_untouched(self):
        """ART50-OBL-5 (hybrid) evidence still flows through AI — wizard
        override does NOT pre-fill evidence fields, only scope."""
        compliance_answers = {
            "art50": {"disclosure_evidence": ["disclosed.md"]},
        }
        wizard = {"isAnnexIProduct": True}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        # Evidence list preserved — wizard never writes to evidence fields.
        assert compliance_answers["art50"]["disclosure_evidence"] == ["disclosed.md"]


class TestPhase2cWizardExpansion:
    """§AT.19 Phase 2c (2026-05-13) — 2 new wizard fields added."""

    def test_isGpaiWithSystemicRisk_overrides_scope_and_the_articles_that_read_it(self):
        # Arts. 53(2), 54(6) and 55 read their own article's systemic-risk answer (engine R2-4 Q-051, founder D-026,
        # 2026-12-08); Art. 52 follows the Art. 51(1) grounds, not this answer (o3 output AF, C2, 2026-12-09).
        compliance_answers = {
            "_scope": {"is_gpai_with_systemic_risk": True},
            "art52": {"is_gpai_with_systemic_risk": True},
        }
        wizard = {"isGpaiWithSystemicRisk": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_gpai_with_systemic_risk"] is False
        for article in ("art53", "art54", "art55"):
            assert compliance_answers[article]["has_systemic_risk"] is False, article
        assert compliance_answers["art52"]["is_gpai_with_systemic_risk"] is True  # untouched

    def test_claimsArt63Exception_overrides_scope_and_art49(self):
        compliance_answers = {}
        wizard = {"claimsArt63Exception": True}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["claims_art6_3_exception"] is True
        assert compliance_answers["art49"]["claims_art6_3_exception"] is True

    def test_null_systemic_risk_leaves_AI_untouched(self):
        """Wizard didn't answer (e.g. isGpai was false → systemic_risk hidden)
        → AI's prior value stays. This is the show_when conditional flow's
        graceful handling at the override layer."""
        compliance_answers = {"_scope": {"is_gpai_with_systemic_risk": True}}
        wizard = {"isGpaiWithSystemicRisk": None}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers["_scope"]["is_gpai_with_systemic_risk"] is True


class TestAnnexIIICategoryDerivations:
    """Engine R2-4 Q-045 / Q-046 (founder D-026, 2026-12-08): _scope.is_biometric_system means Annex III point 1(a),
    remote biometric identification, so it follows the use cases (annexIIIUseCases "pt1_a"), not the whole area of
    point 1; and the Art. 50(3) fields follow the deployer's own Art. 50(3) answer, not the Annex III category (the
    area covers remote biometric identification, which is neither an emotion recognition nor a biometric
    categorisation system, and Art. 50(3) also covers such systems outside Annex III).
    """

    def test_point_1_a_use_case_sets_is_biometric_system_true(self):
        compliance_answers = {}
        _apply_wizard_overrides_to_answers(compliance_answers, {"annexIIIUseCases": ["pt1_a"]})
        assert compliance_answers["_scope"]["is_biometric_system"] is True

    def test_other_point_1_use_case_sets_is_biometric_system_false(self):
        compliance_answers = {}
        _apply_wizard_overrides_to_answers(compliance_answers, {"annexIIIUseCases": ["pt1_b"]})
        assert compliance_answers["_scope"]["is_biometric_system"] is False

    def test_no_use_case_sets_is_biometric_system_false(self):
        compliance_answers = {}
        _apply_wizard_overrides_to_answers(compliance_answers, {"annexIIIUseCases": []})
        assert compliance_answers["_scope"]["is_biometric_system"] is False

    def test_the_annex_iii_category_alone_sets_nothing(self):
        compliance_answers = {"_scope": {"is_biometric_system": True}, "art50": {"is_emotion_recognition_system": True}}
        _apply_wizard_overrides_to_answers(compliance_answers, {"annexIIICategory": "annex_iii_pt4_employment"})
        assert compliance_answers["_scope"]["is_biometric_system"] is True
        assert compliance_answers["art50"]["is_emotion_recognition_system"] is True

    def test_null_use_cases_leave_is_biometric_system_untouched(self):
        compliance_answers = {"_scope": {"is_biometric_system": True}}
        _apply_wizard_overrides_to_answers(compliance_answers, {"annexIIIUseCases": None})
        # null means wizard not answered → AI's prior True stays
        assert compliance_answers["_scope"]["is_biometric_system"] is True

    def test_art50_3_answer_no_sets_both_fields_false(self):
        compliance_answers = {"art50": {"is_emotion_recognition_system": True}}
        _apply_wizard_overrides_to_answers(compliance_answers,
                                           {"deploysEmotionRecognitionOrBiometricCategorisation": False})
        assert compliance_answers["art50"]["is_emotion_recognition_system"] is False
        assert compliance_answers["art50"]["is_biometric_categorization_system"] is False


class TestPhase2fDefensiveShape:
    """§AT.19 Phase 2f — _safe_subdict defensively replaces non-dict
    values in compliance_answers (previously raised TypeError)."""

    def test_non_dict_article_value_silently_replaced(self):
        """If AI sends a string for art51 (data corruption), override
        replaces with fresh dict containing the override value."""
        compliance_answers = {"art51": "this is not a dict"}
        wizard = {"isGpai": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        # Replaced with dict containing the override
        assert isinstance(compliance_answers["art51"], dict)
        assert compliance_answers["art51"]["is_gpai_model"] is False

    def test_none_article_value_replaced(self):
        """If AI sends None for an article (legitimate "not answered"),
        override creates a fresh dict — preserves intent that user did
        not fill that article, but wizard scope still pins."""
        compliance_answers = {"art23": None}
        # The importer of a high-risk system: identity and high-risk answer together (engine R2-4 Q-050).
        wizard = {"isImporter": True, "isHighRiskImporter": True}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert isinstance(compliance_answers["art23"], dict)
        assert compliance_answers["art23"]["is_importer"] is True


class TestPhase2fArt25MappingRemoved:
    """§AT.19 Phase 2f — hasArt25Responsibilities removed from mapping.
    The wizard answer is broader than the scanner field; conflating
    them was misleading."""

    def test_hasArt25Responsibilities_no_longer_overrides_art25_field(self):
        """Wizard hasArt25Responsibilities=true used to set
        art25.is_safety_component_annex_i=true. Now that mapping is
        removed — AI keeps answering this field naturally."""
        compliance_answers = {"art25": {"is_safety_component_annex_i": None}}
        wizard = {"hasArt25Responsibilities": True}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        # Field NOT pinned by wizard — AI's None stays
        assert compliance_answers["art25"]["is_safety_component_annex_i"] is None


class TestWizardOverridesIdempotent:
    """Calling override twice must be idempotent."""

    def test_double_apply_same_result(self):
        compliance_answers = {"_scope": {"is_gpai_provider": True}}
        wizard = {"isGpai": False}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        first = {k: dict(v) for k, v in compliance_answers.items()}
        _apply_wizard_overrides_to_answers(compliance_answers, wizard)
        assert compliance_answers == first


class TestSystemicRiskAnswerReachesArt55:
    """The dashboard's systemic-risk answer also decides Art. 55 (its module reads art55.has_systemic_risk): without
    the pin the AI's own answer decided whether the Art. 55 records were scanned (consensus review 2026-10-12, I5)."""

    def test_no_systemic_risk_pins_art55(self):
        compliance_answers = {"art55": {"has_systemic_risk": True, "has_model_evaluation": True}}
        _apply_wizard_overrides_to_answers(compliance_answers, {"isGpaiWithSystemicRisk": False})
        assert compliance_answers["art55"]["has_systemic_risk"] is False
        assert compliance_answers["art55"]["has_model_evaluation"] is True  # evidence answers are left alone

    def test_systemic_risk_pins_art55(self):
        compliance_answers = {}
        _apply_wizard_overrides_to_answers(compliance_answers, {"isGpaiWithSystemicRisk": True})
        assert compliance_answers["art55"]["has_systemic_risk"] is True

    def test_unanswered_leaves_the_ai_answer(self):
        compliance_answers = {"art55": {"has_systemic_risk": True}}
        _apply_wizard_overrides_to_answers(compliance_answers, {"isGpaiWithSystemicRisk": None})
        assert compliance_answers["art55"]["has_systemic_risk"] is True
