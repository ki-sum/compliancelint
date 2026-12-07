"""A general-purpose AI model keeps its own scope track (engine REVIEW-QUEUE Q-008 item 1, 2026-12-07).

The dashboard's applicability engine (o3 output I, I3 and J, J4): when the subject includes a general-purpose AI model,
an exit of the AI system (Art. 3(1) definition, Art. 2(1) territorial scope, Art. 2(3) military, Art. 2(6) research)
removes the AI-system provisions only; the model provisions (Art. 51-55) follow the model's own scope answers
(Art. 2(1)(a) and (f); Art. 2(6) and (8)). The scanner's `_scope_gate` applied the AI-system exits to Art. 51-55 too,
so the same project read "AI Act not applicable" in the scanner and "GPAI model obligations apply" on the dashboard.
"""
import importlib.util
import os
import sys

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from core.context import ProjectContext  # noqa: E402
from core.protocol import BaseArticleModule, ComplianceLevel  # noqa: E402

_server_spec = importlib.util.spec_from_file_location("server", os.path.join(SCANNER_ROOT, "server.py"))
_server = importlib.util.module_from_spec(_server_spec)
_server_spec.loader.exec_module(_server)

NA = ComplianceLevel.NOT_APPLICABLE


def _load_module(article_dir_name: str):
    module_dir = os.path.join(SCANNER_ROOT, "modules", article_dir_name)
    sys.path.insert(0, module_dir)
    spec = importlib.util.spec_from_file_location(
        article_dir_name.replace("-", "_"), os.path.join(module_dir, "module.py"),
        submodule_search_locations=[module_dir],
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    BaseArticleModule.clear_index_cache()
    return mod.create_module()


def _scan(article_dir: str, scope: dict, tmp_path, art51: dict | None = None):
    answers = {"_scope": {"risk_classification": "minimal-risk", **scope}}
    if art51 is not None:
        answers["art51"] = art51
    ctx = ProjectContext(
        primary_language="python", risk_classification="minimal-risk", risk_classification_confidence="high",
        compliance_answers=answers,
    )
    mod = _load_module(article_dir)
    BaseArticleModule.set_context(ctx)
    BaseArticleModule.set_config(None)
    try:
        return mod.scan(str(tmp_path))
    finally:
        BaseArticleModule.set_context(None)


def _scope_exit(result) -> str | None:
    """The legal basis of a whole-article scope exit, or None when the article was assessed."""
    for f in result.findings:
        if f.obligation_id.endswith("-NOT-APPLICABLE"):
            return f.description.split("]")[0].lstrip("[")
    return None


GPAI_MODEL = {"is_gpai_model": True}
ART53 = "art53-obligations-gpai-providers"


def test_not_an_ai_system_but_a_gpai_model_keeps_art53(tmp_path):
    r = _scan(ART53, {"is_ai_system": False, "is_gpai_provider": True}, tmp_path, art51=GPAI_MODEL)
    assert _scope_exit(r) is None


def test_gpai_provider_answer_alone_keeps_art53(tmp_path):
    r = _scan(ART53, {"is_ai_system": False, "is_gpai_provider": True}, tmp_path)
    assert _scope_exit(r) is None


def test_not_an_ai_system_and_no_model_stays_out(tmp_path):
    r = _scan(ART53, {"is_ai_system": False, "is_gpai_provider": False}, tmp_path, art51={"is_gpai_model": False})
    assert _scope_exit(r) == "Art. 3(1)"


def test_ai_system_provisions_still_leave_for_a_gpai_model(tmp_path):
    r = _scan("art09-risk-management", {"is_ai_system": False, "is_gpai_provider": True}, tmp_path,
              art51=GPAI_MODEL)
    assert _scope_exit(r) == "Art. 3(1)"


def test_system_territorial_exit_does_not_remove_the_model(tmp_path):
    r = _scan(ART53, {"is_ai_system": True, "territorial_scope_applies": False, "is_gpai_provider": True}, tmp_path,
              art51=GPAI_MODEL)
    assert _scope_exit(r) is None


def test_system_military_and_research_exits_do_not_remove_the_model(tmp_path):
    for exit_field in ("is_military_defense", "is_research_only"):
        r = _scan(ART53, {"is_ai_system": True, exit_field: True, "is_gpai_provider": True}, tmp_path,
                  art51=GPAI_MODEL)
        assert _scope_exit(r) is None, exit_field


def test_model_territorial_exit_removes_the_model(tmp_path):
    r = _scan(ART53, {"is_ai_system": False, "is_gpai_provider": True, "gpai_territorial_scope_applies": False},
              tmp_path, art51=GPAI_MODEL)
    assert _scope_exit(r) == "Art. 2(1)(a) and (f)"


def test_model_research_exit_removes_the_model(tmp_path):
    r = _scan(ART53, {"is_ai_system": False, "is_gpai_provider": True, "gpai_research_only": True}, tmp_path,
              art51=GPAI_MODEL)
    assert _scope_exit(r) == "Art. 2(6) and (8)"


def test_wizard_sends_the_ai_system_definition_and_model_scope_answers():
    answers = _server._apply_wizard_overrides_to_answers({}, {
        "meetsAi3SystemDefinition": False,
        "gpaiTerritorialScopeApplies": False,
        "gpaiResearchOnly": True,
    })
    assert answers["_scope"]["is_ai_system"] is False
    assert answers["_scope"]["gpai_territorial_scope_applies"] is False
    assert answers["_scope"]["gpai_research_only"] is True


def test_model_scope_fields_are_in_the_scope_schema():
    from core.context import _BOOL_FIELDS
    assert {"gpai_territorial_scope_applies", "gpai_research_only"} <= set(_BOOL_FIELDS["_scope"])
