"""Every scan result and action plan states the basis of the results (founder decision 2026-12-09): the results map the
answers the user's own AI assistant gave to pre-written rules, no person reviewed the case, and classification answers
(e.g. the risk class) are the user's. One fixed field, `results_basis`; the status values stay as they are."""
import json
import sys

import server
from core.results_basis import RESULTS_BASIS_NOTICE
from test_cl_scan_saved_levels import _context, _first_json, _project


def test_the_notice_states_the_three_facts():
    # o3 output AG, B1 (2026-12-09): the answers come from the assistant and from the user (questionnaire, connected
    # scans); the review that does not happen is one by ComplianceLint (the customer's own team reviews in Human Gates).
    assert "answers given by your own AI assistant and by you to pre-written rules" in RESULTS_BASIS_NOTICE
    assert "No person at ComplianceLint has reviewed your case" in RESULTS_BASIS_NOTICE
    assert "No person has reviewed" not in RESULTS_BASIS_NOTICE
    assert "classification answers (for example the risk class) are your answers" in RESULTS_BASIS_NOTICE


def test_single_article_scan(tmp_path):
    out = _first_json(server.cl_scan(_project(tmp_path), project_context=_context(), articles="50"))
    assert out["results_basis"] == RESULTS_BASIS_NOTICE


def test_several_article_scan(tmp_path):
    out = _first_json(server.cl_scan(_project(tmp_path), project_context=_context("art4"), articles="50,4"))
    assert out["results_basis"] == RESULTS_BASIS_NOTICE


def test_scan_all(tmp_path, monkeypatch):
    project = _project(tmp_path)
    (tmp_path / ".compliancelintrc").write_text(json.dumps({"saas_api_key": "test-key", "repo_name": "t"}))
    settings = {
        "roles": ["provider"], "riskClassification": "limited-risk", "is_provider": True, "is_deployer": False,
        "applicable_articles": ["art50"], "applicable_obligations": ["ART50-OBL-1"], "questionnaire": None,
        "enforcement_mode": "lenient", "tier_at_scan": "business",
    }
    monkeypatch.setattr(server, "_fetch_saas_scan_settings", lambda *a, **k: dict(settings))
    monkeypatch.setattr(server, "_fetch_effective_status_from_saas", lambda *a, **k: {})
    for name in ("core.classification_client", "scanner.core.classification_client"):
        mod = sys.modules.get(name)
        if mod is not None:
            monkeypatch.setattr(mod, "fetch_classifications", lambda *a, **k: None)
    out = _first_json(server.cl_scan_all(project, project_context=_context()))
    assert out["results_basis"] == RESULTS_BASIS_NOTICE


def test_action_plan(tmp_path):
    out = _first_json(server.cl_action_plan(str(tmp_path), regulation="eu-ai-act", article=50))
    assert out["results_basis"] == RESULTS_BASIS_NOTICE
