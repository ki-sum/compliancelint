"""Engine Q-065 (2026-12-11): answers read across sections do not depend on the JSON key order.

The obligation engine (context_skip_field), the record gates of the base module and the Art. 43 module flattened all
sections of compliance_answers into one dict, last key wins: the same answers gave different results by key order, and
a null overrode a definite answer. 17 field names occur in more than one section of the answers template.

core/answers.resolve_answers is the one reader now:
  - a null never overrides a definite answer;
  - a definite answer in _scope (the role section the validation gate reads; the Profiling Wizard's answers when the
    dashboard is connected) wins over an article section;
  - article sections that disagree on a shared fact count as unanswered;
  - every disagreement on a shared fact is reported (META-WARN-3), not settled silently.
"""
import itertools
import json
import os
import re
import tempfile

from conftest import _load_module
from core.answers import SHARED_ANSWER_FIELDS, resolve_answers
from core.context import ProjectContext, _build_answers_template
from core.protocol import BaseArticleModule


def _scan(module_dir: str, answers: dict) -> dict:
    module = _load_module(module_dir)
    BaseArticleModule.set_context(ProjectContext(compliance_answers=answers))
    result = module.scan(tempfile.mkdtemp())
    return {f.obligation_id: (f.level.value, f.description) for f in result.findings}


def _orders(sections: dict):
    for order in itertools.permutations(sections):
        yield {k: dict(sections[k]) for k in order}


# ── resolve_answers ──


def test_null_never_overrides_a_definite_answer():
    for answers in _orders({"_scope": {"is_importer": True}, "art23": {"is_importer": None}}):
        r = resolve_answers(answers)
        assert r.flat["is_importer"] is True
        assert r.conflicts == {}


def test_scope_wins_over_the_article_and_the_disagreement_is_reported():
    for answers in _orders({"_scope": {"is_distributor": False}, "art24": {"is_distributor": True}}):
        r = resolve_answers(answers)
        assert r.flat["is_distributor"] is False
        assert r.conflicts == {"is_distributor": {"_scope": False, "art24": True}}


def test_article_sections_that_disagree_count_as_unanswered():
    for answers in _orders({"art8": {"is_annex_i_product": True}, "art11": {"is_annex_i_product": False}}):
        r = resolve_answers(answers)
        assert r.flat["is_annex_i_product"] is None
        assert r.conflicts == {"is_annex_i_product": {"art11": False, "art8": True}}


def test_agreeing_sections_give_the_answer_without_a_report():
    r = resolve_answers({"art53": {"is_open_source_gpai": True}, "art54": {"is_open_source_gpai": True}})
    assert r.flat["is_open_source_gpai"] is True
    assert r.conflicts == {}


def test_every_duplicated_field_read_across_sections_is_a_shared_field():
    """A field name that occurs in more than one template section and is read through the flattened answers
    (context_skip_field of a record, or a `flat.get` in the scanner) must be a declared shared fact, so its
    disagreements are resolved by rule and reported. The other duplicates are read from their own section only."""
    sections: dict = {}
    for section, fields in _build_answers_template().items():
        if isinstance(fields, dict):
            for field in fields:
                sections.setdefault(field, set()).add(section)
    duplicated = {f for f, s in sections.items() if len(s) > 1}
    assert len(duplicated) == 17

    scanner = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    read_flat: set = set()
    for name in os.listdir(os.path.join(scanner, "obligations")):
        if name.endswith(".json"):
            with open(os.path.join(scanner, "obligations", name), encoding="utf-8") as f:
                for obl in json.load(f).get("obligations", []):
                    if obl.get("context_skip_field"):
                        read_flat.add(obl["context_skip_field"])
    sources = [os.path.join(scanner, "core", "protocol.py")] + [
        os.path.join(scanner, "modules", d, "module.py") for d in os.listdir(os.path.join(scanner, "modules"))
        if os.path.isfile(os.path.join(scanner, "modules", d, "module.py"))
    ]
    for path in sources:
        with open(path, encoding="utf-8") as f:
            src = f.read()
        read_flat |= set(re.findall(r'(?:flat|_answers_flat\(ctx\))\.get\("([a-z0-9_]+)"\)', src))
        read_flat |= set(re.findall(r'_shared_answer\(ctx, "([a-z0-9_]+)"\)', src))
    assert duplicated & read_flat == set(SHARED_ANSWER_FIELDS)


# ── the products' modules: same answers, same result, whatever the key order ──


def test_art24_same_result_in_every_key_order_scope_wins():
    sections = {
        "_scope": {"is_distributor": False},
        "art24": {"is_distributor": True, "has_pre_market_verification": None, "has_conformity_review": None,
                  "has_authority_documentation": None},
    }
    results = [_scan("art24-obligations-of-distributors", a) for a in _orders(sections)]
    assert all(r == results[0] for r in results[1:])
    levels = {oid: lv for oid, (lv, _) in results[0].items() if oid.startswith("ART24-")}
    # The automatable records (module code) and the manual ones (obligation engine) follow the same answer.
    assert set(levels.values()) == {"not_applicable"}
    assert len(levels) == 8


def test_art23_null_in_the_article_does_not_hide_the_scope_answer():
    sections = {"_scope": {"is_importer": True}, "art23": {"is_importer": None}}
    results = [_scan("art23-obligations-of-importers", a) for a in _orders(sections)]
    assert all(r == results[0] for r in results[1:])
    assert results[0]["ART23-OBL-4"][0] != "not_applicable"
    assert "[CONDITIONAL]" not in results[0]["ART23-OBL-4"][1]


def test_art43_and_art08_read_one_annex_i_answer_in_every_key_order():
    sections = {"art8": {"is_annex_i_product": None}, "art11": {"is_annex_i_product": True},
                "art43": {"has_internal_control_assessment": None, "has_change_management_procedures": None}}
    for module_dir in ("art43-conformity-assessment", "art08-compliance-with-requirements"):
        results = [_scan(module_dir, a) for a in _orders(sections)]
        assert all(r == results[0] for r in results[1:]), module_dir


def test_art53_art54_read_one_open_source_answer_in_every_key_order():
    sections = {"_scope": {"is_gpai_provider": True}, "art53": {"is_open_source_gpai": None},
                "art54": {"is_open_source_gpai": True}}
    for module_dir in ("art53-obligations-gpai-providers", "art54-gpai-authorised-representatives"):
        results = [_scan(module_dir, a) for a in _orders(sections)]
        assert all(r == results[0] for r in results[1:]), module_dir


# ── the report ──


def test_a_disagreement_is_reported_as_meta_warn_3():
    found = _scan("art24-obligations-of-distributors",
                  {"_scope": {"is_distributor": False}, "art24": {"is_distributor": True}})
    level, description = found["META-WARN-3"]
    assert level == "unable_to_determine"
    assert "_scope.is_distributor = false" in description
    assert "art24.is_distributor = true" in description


def test_no_report_when_the_answers_agree():
    found = _scan("art24-obligations-of-distributors",
                  {"_scope": {"is_distributor": True}, "art24": {"is_distributor": True}})
    assert "META-WARN-3" not in found
