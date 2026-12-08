"""Q-037 (2026-12-08): four wording points found when the engine re-checked the 2026-12-07 back-test corrections, and the
ART72-PER-1 skip field that names only one of the two systems Art. 72(4) covers.

Each expected phrase is the law's own wording (consolidated text 02024R1689-20260727).
"""
import glob
import json
import os

from core.obligation_engine import ObligationEngine

OBLIGATIONS = os.path.join(os.path.dirname(__file__), "..", "obligations")


def _record(oid: str) -> dict:
    for path in glob.glob(os.path.join(OBLIGATIONS, "*.json")):
        with open(path, encoding="utf-8") as f:
            for o in json.load(f)["obligations"]:
                if o["id"] == oid:
                    return o
    raise AssertionError(oid)


def _atom(oid: str, name: str) -> str:
    return next(a["requirement"] for a in _record(oid)["decomposed_atoms"] if a["atom"] == name)


def test_art60_4c_49_4_d_branch_states_identification_number_and_information():
    # Art. 60(4)(c): "... according to Article 49(4), point (d), with a Union-wide unique single identification number
    # and with the information specified therein"
    atom = _atom("ART60-OBL-4", "testing_registered")
    assert "Article 49(4), point (d), with a Union-wide unique single identification number and with the information specified therein" in atom


def test_art60_4c_general_branch_states_its_exception():
    # The general branch applies "with the exception of" the Annex III point 1, 6, 7 and point 2 providers.
    assert "with the exception of" in _atom("ART60-OBL-4", "testing_registered")


def test_art43_3_option_keeps_the_sectoral_condition():
    # Art. 43(3), sixth sentence: the option exists "provided that that manufacturer has applied harmonised standards to
    # ensure compliance with all the relevant requirements".
    atom = _atom("ART43-OBL-3", "self_assessment_option_condition")
    assert "provided that that manufacturer has applied harmonised standards to ensure compliance with all the relevant requirements" in atom
    assert "only if it has also applied harmonised standards" in atom


def test_art53_1b_trade_secret_proviso_governs_both_points():
    # Art. 53(1)(b): "Without prejudice to ... trade secrets ..., the information and documentation shall: (i) ...; and
    # (ii) contain, at a minimum, the elements set out in Annex XII".
    proviso = "Without prejudice to the need to observe and protect intellectual property rights and confidential business information or trade secrets"
    assert proviso in _atom("ART53-OBL-1b", "enables_downstream_understanding")
    assert proviso in _atom("ART53-OBL-1b", "annex_xii_minimum")


def test_art50_4_artistic_works_limit_the_transparency_obligations():
    # Art. 50(4): "the transparency obligations set out in this paragraph are limited to disclosure of the existence ..."
    atom = _atom("ART50-OBL-4", "artistic_works_reduced_disclosure")
    assert "the transparency obligations set out in this paragraph are limited to disclosure of the existence" in atom
    assert "disclosure SHALL be limited" not in atom


def test_art72_per_1_skip_field_limit_is_stated():
    # Art. 72(4) covers Annex I Section A products AND Annex III point 5 systems of financial institutions; the single
    # skip field is_annex_i_product cannot express the OR. The record must say so instead of implying an Annex I-only scope.
    o = _record("ART72-PER-1")
    assert o["context_skip_field"] == "is_annex_i_product"
    note = o["_context_skip_note"]
    assert "point 5 of Annex III" in note and "financial institution" in note
    assert "permission" in note


def test_art72_per_1_never_becomes_a_finding_for_a_financial_institution():
    # The behaviour the note relies on: a permission is never turned into a finding, whatever the skip field says.
    with open(os.path.join(OBLIGATIONS, "art72-post-market-monitoring.json"), encoding="utf-8") as f:
        engine = ObligationEngine(json.load(f))
    findings = engine.gap_findings([], compliance_answers={"art72": {"is_annex_i_product": False}})
    assert findings, "the other Art. 72 obligations still produce findings"
    assert all(f.obligation_id != "ART72-PER-1" for f in findings)
