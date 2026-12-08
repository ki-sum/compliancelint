"""o3 output AE (2026-12-08): the review of the new wording before the readiness release. Only the items where o3 was
right against the text (adjudication: private docs/consensus-lock/o3-output-ae-2026-12-08-adjudication.md).
"""
import glob
import json
import os
import re

HERE = os.path.dirname(__file__)
OBLIGATIONS = os.path.join(HERE, "..", "obligations")


def _records(oid: str) -> list[tuple[str, dict]]:
    out = []
    for path in glob.glob(os.path.join(OBLIGATIONS, "*.json")):
        with open(path, encoding="utf-8") as f:
            out += [(os.path.basename(path), o) for o in json.load(f)["obligations"] if o["id"] == oid]
    assert out, oid
    return out


def _atoms(oid: str, file_prefix: str = "") -> dict[str, str]:
    for name, o in _records(oid):
        if name.startswith(file_prefix):
            return {a["atom"]: a["requirement"] for a in o["decomposed_atoms"]}
    raise AssertionError((oid, file_prefix))


def test_art6_3_exception_is_conjunctive():
    # Art. 6(3): no significant risk AND one of (a)-(d) AND no profiling (third subparagraph).
    atoms = _atoms("ART06-EXC-3")
    main = atoms["no_significant_risk"]
    assert "points (a) to (d)" in main and "profiling" in main
    for name in ("narrow_procedural_task", "improves_human_activity", "detects_patterns_no_replace", "preparatory_task"):
        text = atoms[name]
        assert not text.startswith("Exception applies if"), name
        assert "significant risk" in text and "profiling" in text, name


def test_art26_6_has_one_retention_duty():
    # The "unless provided otherwise ..." clause qualifies the single retention duty; no second SHALL atom.
    for name, o in _records("ART26-OBL-6"):
        atoms = {a["atom"] for a in o["decomposed_atoms"]}
        assert "deployer_retention_respects_data_protection" not in atoms, name
    art12 = [o for name, o in _records("ART26-OBL-6") if name.startswith("art12")][0]
    assert any(r["atom"] == "deployer_retention_respects_data_protection" for r in art12["_removed_atoms"])
    assert "unless provided otherwise in applicable Union or national law" in _atoms("ART26-OBL-6", "art12")["deployer_retains_logs_six_months"]


def test_art54_3_d_includes_integration_into_ai_systems():
    text = _atoms("ART54-OBL-3")["mandate_tasks_include_verification"]
    assert "including when the model is integrated into AI systems placed on the market or put into service in the Union" in text
    assert "including that referred to in point (b)" in text


def test_art60_4_h_covers_prospective_providers():
    atoms = _atoms("ART60-OBL-4")
    for name in ("deployers_informed", "provider_deployer_agreement"):
        assert atoms[name].startswith("Where the provider or prospective provider organises the testing"), name


def test_art72_4_scope_states_both_branches_with_their_conditions():
    o = _records("ART72-PER-1")[0][1]
    for text in (o["scope_limitation"], o["_context_skip_note"]):
        assert "already established" in text
        assert "placed on the market or put into service by financial institutions" in text
    assert "test_art72_per_1_never_becomes_a_finding_for_a_financial_institution" in o["_context_skip_note"]


# ── Art. 50 Guidelines: the published text is Commission document C(2026) 7702, OJ C, C/2026/6005 ──

GUIDELINES = os.path.join(HERE, "..", "interpretive-materials", "C2026-5054-art50-guidelines-2026-07-20.json")


def test_guidelines_material_names_the_published_commission_document():
    with open(GUIDELINES, encoding="utf-8") as f:
        meta = json.load(f)["_meta"]
    assert meta["doc_id"] == "C(2026) 7702"
    assert meta["publication_date"] == "2026-11-12"
    assert meta["lifecycle"]["supersedes"] == "C(2026) 5054 final"


CITING_FILES = [
    os.path.join(OBLIGATIONS, "art50-transparency-obligations.json"),
    os.path.join(HERE, "..", "modules", "art50-transparency-obligations", "interim-standard.json"),
    os.path.join(HERE, "..", "data", "answer_field_descriptions.json"),
]


def test_customer_citations_name_the_oj_publication():
    # C(2026) 5054 may remain only where a text records history: which PDF was cross-referenced (with its hash), the
    # interim standard's changelog, or as the earlier version next to the OJ citation.
    for path in CITING_FILES:
        with open(path, encoding="utf-8") as f:
            text = json.dumps(json.load(f), ensure_ascii=False)
        for m in re.finditer(r"C\(2026\) 5054", text):
            ctx = text[max(0, m.start() - 160): m.end() + 120]
            assert ("art50-guidelines-2026-07-20" in ctx or "v0.2.0" in ctx or "C/2026/6005" in ctx
                    or "SHA256 30861fc" in ctx), (os.path.basename(path), ctx)
        assert "C(2026) 7702 (Official Journal of the European Union, C/2026/6005)" in text, os.path.basename(path)
