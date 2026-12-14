"""The installed regulation packs (core/packs.py) and articles run from any pack (core/pack_module.py)."""
import json
import os
import sys

import pytest

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from core import packs  # noqa: E402
from core.pack_module import MODULES_DIR, article_entries, load_article_module  # noqa: E402

OBLIGATIONS_DIR = os.path.join(SCANNER_ROOT, "obligations")


def test_the_ai_act_is_the_installed_default_pack():
    assert packs.installed_packs() == ["eu-ai-act"]
    assert packs.DEFAULT_PACK == "eu-ai-act"
    m = packs.manifest("eu-ai-act")
    assert m["id"] == "eu-ai-act" and m["schema"] == packs.SCHEMA


def test_ai_act_files_stay_where_the_dashboard_reads_them():
    for entry in article_entries():
        assert packs.pack_file("eu-ai-act", "obligations", entry) == \
            packs.Path(OBLIGATIONS_DIR, f"{entry}.json").resolve()
        assert packs.pack_file("eu-ai-act", "checklist", entry) == (MODULES_DIR / entry / "interim-standard.json").resolve()
        assert os.path.isfile(os.path.join(OBLIGATIONS_DIR, f"{entry}.json"))


def test_unknown_and_malformed_packs_are_refused(tmp_path):
    with pytest.raises(packs.PackError, match="not installed"):
        packs.manifest("eu-gdpr")
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "pack.json").write_text(json.dumps({"schema": packs.SCHEMA, "id": "other"}), encoding="utf-8")
    with pytest.raises(packs.PackError, match="malformed"):
        packs.manifest("broken", tmp_path)


def _test_pack(root):
    """A self-contained pack: provisions, obligations and checklist under its own directory."""
    d = root / "test-pack"
    (d / "provisions").mkdir(parents=True)
    (d / "obligations").mkdir()
    (d / "checklists").mkdir()
    (d / "pack.json").write_text(json.dumps({
        "schema": packs.SCHEMA, "id": "test-pack", "title": "Test pack", "provisions": "provisions",
        "obligations": "obligations/{slug}.json", "checklist": "checklists/{slug}.json"}), encoding="utf-8")
    prov = {"key": "art1", "number": 1, "title": "One", "slug": "art01-one",
            "scan": {"gates": ["scope"], "confidence": "LOW", "steps": []},
            "action_plan": {"steps": [{"return": {"c": None}}]},
            "explain": {"steps": [{"return": {"c": "explained"}}]}}
    (d / "provisions" / "art1.json").write_text(json.dumps(prov), encoding="utf-8")
    (d / "obligations" / "art01-one.json").write_text(json.dumps({"obligations": [{"id": "T-1"}]}), encoding="utf-8")
    (d / "checklists" / "art01-one.json").write_text(json.dumps({"_metadata": {"standard_id": "t"}}), encoding="utf-8")
    return d


def test_a_self_contained_pack_loads_its_own_files(tmp_path, monkeypatch):
    _test_pack(tmp_path)
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path)
    assert packs.installed_packs() == ["test-pack"]
    assert sorted(article_entries("test-pack")) == ["art01-one"]
    mod = load_article_module("art01-one", "test-pack")
    assert mod.pack == "test-pack"
    assert mod._load_obligations() == {"obligations": [{"id": "T-1"}]}
    assert mod.compliance_checklist() == {"_metadata": {"standard_id": "t"}}
    assert mod.explain() == "explained"
    with pytest.raises(KeyError):
        load_article_module("art04-ai-literacy", "test-pack")
