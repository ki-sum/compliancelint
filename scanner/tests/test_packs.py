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
        "obligations": "obligations/{slug}.json", "checklist": "checklists/{slug}.json",
        "obligation_id": r"^T-(?P<number>\d+)(?P<letter>)-(?P<tag>X)-(?P<seq>\d+)$",
        "provision_key": r"^art(?P<number>\d+)(?P<letter>)$",
        "finding_marker": r"^T-(?P<number>\d+)(?P<letter>)-NA$"}), encoding="utf-8")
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


def test_every_ai_act_obligation_id_parses_and_malformed_ids_do_not():
    from core.obligation_lookup import _unique_ids
    ids = list(_unique_ids())
    assert len(ids) >= 255 and all(packs.parse_obligation_id(i) for i in ids)
    assert packs.parse_obligation_id("ART04a-PERM-1") == {"number": 4, "letter": "a", "tag": "PERM", "seq": "1",
                                                         "article": "4a"}
    assert packs.parse_obligation_id("art05-pro-1ba", ignore_case=True)["article"] == "5"
    for bad in ("META-WARN-1", "ART05-PRO-1abc", "ART12-OBL-1 extra", "ART12-O-1", "", None):
        assert packs.parse_obligation_id(bad) is None, bad
    assert packs.parse_provision_key("art4a") == {"number": 4, "letter": "a"}
    assert packs.parse_provision_key("art12x") == {"number": 12, "letter": "x"}
    for bad in ("article12", "art12-x", "ART12", "art"):
        assert packs.parse_provision_key(bad) is None, bad


def test_tools_accept_lettered_article_ids(tmp_path):
    """ART04a-PERM-1 / -2 (Art. 4a, Regulation (EU) 2026/1744) are ids of the pack; the id checks of cl_update_finding,
    cl_update_finding_batch and cl_get_ai_observation rejected them as malformed before the pack's format was used."""
    import server
    single = json.loads(server.cl_update_finding(str(tmp_path), "ART04a-PERM-1", "acknowledge"))
    assert "Invalid finding ID format" not in single.get("error", "")
    batch = json.loads(server.cl_update_finding_batch(
        str(tmp_path), json.dumps([{"obligation_id": "ART04a-PERM-2", "action": "acknowledge"}])))
    assert all(e.get("error") != "Invalid finding ID format" for e in batch.get("validation_errors", []))
    observation = json.loads(server.cl_get_ai_observation(str(tmp_path), "ART04a-PERM-1"))
    assert "Invalid obligation_id format" not in observation.get("error", "")
    for tool_out in (server.cl_update_finding(str(tmp_path), "ART05-PRO-1abc", "acknowledge"),
                     server.cl_get_ai_observation(str(tmp_path), "ART05-PRO-1abc")):
        assert "Invalid" in json.loads(tool_out)["error"]


def test_finding_ids_include_the_whole_article_marker_and_odd_values_are_not_ids(tmp_path):
    """Review of engine/r3 (2026-12-14), F3 / F4: the scan's own marker ART16-NOT-APPLICABLE stays accepted where
    finding ids were before; values that are not text are not ids (no exception)."""
    import server
    assert packs.parse_finding_id("ART16-NOT-APPLICABLE") == {"number": 16, "letter": "", "tag": None, "seq": None,
                                                             "article": "16"}
    assert packs.parse_obligation_id("ART16-NOT-APPLICABLE") is None
    assert packs.parse_finding_id("ART12-OBL-1")["tag"] == "OBL"
    for odd in (5, {"a": 1}, ["art4"], None):
        assert packs.parse_obligation_id(odd) is None and packs.parse_finding_id(odd) is None
        assert packs.parse_provision_key(odd) is None
    out = json.loads(server.cl_update_finding(str(tmp_path), "ART16-NOT-APPLICABLE", "acknowledge"))
    assert "Invalid finding ID format" not in out.get("error", "")
    out = json.loads(server.cl_get_ai_observation(str(tmp_path), "ART111-NOT-APPLICABLE"))
    assert "Invalid obligation_id format" not in out.get("error", "")


def test_article_keys_of_the_gate_come_from_the_pack():
    from core.validation_gate import _ALL_ARTICLE_KEYS
    assert packs.provision_keys() <= _ALL_ARTICLE_KEYS and len(packs.provision_keys()) == 45
