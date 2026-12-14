"""Which regulations the tools serve: installed packs (core/packs.py) and the plan's `entitled_packs` (engine D-033).

Enforcement is on the dashboard; the scanner's checks tell the user early. Scan settings without `entitled_packs`
cover the EU AI Act only; a regulation outside the list is answered "not in your plan", never with an empty or
not-applicable result.
"""
import json
import os
import sys

import pytest

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

import server  # noqa: E402
from core import packs  # noqa: E402

CONTEXT = json.dumps({"compliance_answers": {"_scope": {"is_ai_system": True, "risk_classification": "high-risk",
                                                        "risk_classification_confidence": "high"},
                                             "art4": {"has_ai_literacy_measures": True}}})


def _connected(_path):
    cfg = server.ProjectConfig()
    cfg.saas_api_key = "cl_test"
    return cfg


@pytest.fixture
def settings(monkeypatch):
    """Connected scans with the given scan settings."""
    holder = {}
    monkeypatch.setattr(server.ProjectConfig, "load", staticmethod(_connected))
    monkeypatch.setattr(server, "_fetch_saas_scan_settings", lambda *a, **k: holder.get("value"))
    return holder


def _call(tool, project, regulation):
    if tool == "cl_scan":
        return json.loads(server.cl_scan(project, CONTEXT, regulation=regulation, articles="4"))
    if tool == "cl_scan_all":
        return json.loads(server.cl_scan_all(project, CONTEXT, regulation=regulation))
    if tool == "cl_action_plan":
        return json.loads(server.cl_action_plan(project, regulation=regulation))
    return json.loads(server.cl_explain(regulation=regulation, article=4))


TOOLS = ["cl_scan", "cl_scan_all", "cl_action_plan", "cl_explain"]


@pytest.mark.parametrize("tool", TOOLS)
def test_a_regulation_that_is_not_installed_is_refused(tool, tmp_path):
    out = _call(tool, str(tmp_path), "eu-gdpr")
    assert out["error"] == "Regulation 'eu-gdpr' is not installed."
    assert "eu-ai-act" in out["fix"]


@pytest.mark.parametrize("tool", TOOLS)
def test_an_installed_pack_other_than_the_ai_act_is_not_served_yet(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(packs, "installed_packs", lambda packs_dir=None: ["eu-ai-act", "test-pack"])
    out = _call(tool, str(tmp_path), "test-pack")
    assert out["error"] == "Regulation 'test-pack' is installed, but the tools serve only 'eu-ai-act' so far."


@pytest.mark.parametrize("tool", ["cl_scan", "cl_scan_all", "cl_action_plan"])
def test_ai_act_outside_the_plan_is_not_in_your_plan(tool, tmp_path, settings):
    settings["value"] = {"entitled_packs": ["eu-nis2"], "roles": ["provider"]}
    out = _call(tool, str(tmp_path), "eu-ai-act")
    assert out["error"] == "Regulation 'eu-ai-act' is not in your plan."
    assert out["not_in_plan"] == "eu-ai-act"
    assert out["details"] == "Your plan covers: ['eu-nis2']."


@pytest.mark.parametrize("tool", ["cl_scan", "cl_scan_all", "cl_action_plan"])
@pytest.mark.parametrize("value", [{"entitled_packs": ["eu-ai-act", "eu-nis2"]}, {}])
def test_ai_act_in_the_plan_or_without_a_list_is_served(tool, value, tmp_path, settings):
    """With the AI Act listed, or without `entitled_packs` (D-033: the AI Act only), the tool runs as before."""
    settings["value"] = dict(value, roles=["provider"])
    out = _call(tool, str(tmp_path), "eu-ai-act")
    assert "not_in_plan" not in out
    if tool == "cl_scan":
        assert out["article_number"] == 4 and "findings" in out
    elif tool == "cl_scan_all":
        assert out["status"] == "needs_analysis_first"   # the next check (the context answers Art. 4 only)
    else:
        assert "actions" in out and "error" not in out


def test_entitlement_rule():
    assert server._entitled(None, "eu-ai-act") is True
    assert server._entitled({}, "eu-ai-act") is True
    assert server._entitled({}, "eu-nis2") is False
    assert server._entitled({"entitled_packs": ["eu-nis2"]}, "eu-nis2") is True
    assert server._entitled({"entitled_packs": []}, "eu-ai-act") is False
