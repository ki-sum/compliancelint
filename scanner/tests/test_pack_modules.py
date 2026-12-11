"""Pack modules (core/pack_module.py) against the article modules: identical output.

The 45 article modules also exist as pack data (packs/eu-ai-act/provisions/<key>.json), run by one generic module;
the server loads it instead of modules/*/module.py with COMPLIANCELINT_PACK_MODULES=1. While both exist, this test
runs both on the same contexts and requires identical scan(), action_plan(), explain() and compliance_checklist()
output (scan_date aside). Contexts: the archetypes and generated answer sweeps from the answers template (every answer
true / false / null, with and without evidence and text; numbers at and around the 184-day minimum; before and after
2 December 2026; seeded random mixes that also vary the roles and the risk class).
"""
import copy
import importlib.util
import json
import os
import random
import sys
from datetime import date

import pytest

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from core import pack_module  # noqa: E402
from core.context import (  # noqa: E402
    _BOOL_FIELDS, _LIST_FIELDS, _NULLABLE_LIST_FIELDS, _NUMBER_FIELDS, ProjectContext, _build_answers_template,
)
from core.pack_module import PackModule, load_provision, provision_path  # noqa: E402
from core.protocol import BaseArticleModule  # noqa: E402

MODULES_DIR = os.path.join(SCANNER_ROOT, "modules")
ARCHETYPES_DIR = os.path.join(os.path.dirname(__file__), "archetypes")
ENTRIES = sorted(d for d in os.listdir(MODULES_DIR) if os.path.isfile(os.path.join(MODULES_DIR, d, "module.py")))
DEFAULT_TODAY = "2026-12-08"
SEED = 20261211


def _key(entry: str) -> str:
    return f"art{int(entry[3:].split('-')[0])}"


def _legacy(entry: str):
    module_dir = os.path.join(MODULES_DIR, entry)
    spec = importlib.util.spec_from_file_location(f"pack_parity_{entry.replace('-', '_')}",
                                                  os.path.join(module_dir, "module.py"),
                                                  submodule_search_locations=[module_dir])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.create_module()


def _pack(entry: str) -> PackModule:
    return PackModule(load_provision(provision_path("eu-ai-act", _key(entry))), os.path.join(MODULES_DIR, entry))


# ── contexts ──

_SCOPE = {"is_ai_system": True, "territorial_scope_applies": True, "is_open_source": False,
          "is_military_defense": False, "is_research_only": False, "is_biometric_system": False,
          "is_financial_institution": False, "is_distributor": False, "is_importer": False, "is_gpai_provider": True,
          "is_authorised_representative": False, "gpai_territorial_scope_applies": True, "gpai_research_only": False,
          "risk_classification": "high-risk", "risk_classification_confidence": "high",
          "risk_reasoning": "pack parity profile", "open_source_license": ""}
_ROLES = ("is_biometric_system", "is_financial_institution", "is_distributor", "is_importer", "is_gpai_provider",
          "is_authorised_representative")
_PATTERNS = {"true-full": (True, True), "true-empty": (True, False), "false-full": (False, True),
             "false-empty": (False, False), "null": (None, False)}


def _answers(pick, number=200) -> dict:
    out = {}
    for art, fields in _build_answers_template().items():
        if art.startswith("_"):
            continue
        section = {}
        for f in fields:
            value, filled = pick(art, f)
            if f in _BOOL_FIELDS.get(art, ()):
                section[f] = value
            elif f in _LIST_FIELDS.get(art, ()):
                section[f] = [f"{f} item A", f"{f} item B"] if filled else (
                    None if value is None and f in _NULLABLE_LIST_FIELDS.get(art, ()) else [])
            elif f in _NUMBER_FIELDS.get(art, ()):
                section[f] = number if filled else None
            else:
                section[f] = f"{f} text" if filled else ""
        out[art] = section
    return out


def _contexts() -> list[tuple[str, dict, str]]:
    """(id, project_context, today)."""
    items = []
    for fname in sorted(os.listdir(ARCHETYPES_DIR)):
        if fname.endswith(".json"):
            with open(os.path.join(ARCHETYPES_DIR, fname), encoding="utf-8") as f:
                arch = json.load(f)
            items.append((f"arch-{fname[:-5]}", arch["project_context"], arch.get("today") or DEFAULT_TODAY))

    def item(iid, answers, scope, today=DEFAULT_TODAY):
        answers["_scope"] = scope
        items.append((iid, {"primary_language": "python", "compliance_answers": answers}, today))

    for name, (v, filled) in _PATTERNS.items():
        for today in (DEFAULT_TODAY, "2026-11-30"):
            item(f"sweep-{name}-{today}", _answers(lambda a, f, v=v, filled=filled: (v, filled)), dict(_SCOPE), today)
    for days in (30, 183, 184):
        item(f"sweep-days-{days}", _answers(lambda a, f: (True, True), number=days), dict(_SCOPE))
    rng = random.Random(SEED)
    for i in range(30):
        scope = dict(_SCOPE)
        for r in _ROLES:
            scope[r] = rng.choice((True, False))
        if rng.random() < 0.2:
            scope["risk_classification"] = rng.choice(("limited-risk", "minimal-risk"))
        item(f"sweep-random-{i:02d}", _answers(lambda a, f: (rng.choice((True, False, None)), rng.random() < 0.5)),
             scope)
    return items


CONTEXTS = _contexts()


def _context(pc: dict) -> ProjectContext:
    """As the tools build it (from_dict also takes the risk class from _scope when the top level has none)."""
    return ProjectContext.from_dict(copy.deepcopy(pc))


def _output(mod, project) -> dict:
    try:
        result = mod.scan(project)
        out = {"scan": result.to_dict(), "action_plan": mod.action_plan(result).to_dict()}
    except Exception as e:  # noqa: BLE001 - an exception is an output to compare
        return {"error": f"{type(e).__name__}: {e}"}
    out["scan"].pop("scan_date", None)
    return json.loads(json.dumps(out, default=str))


@pytest.fixture
def clean_state(monkeypatch):
    monkeypatch.setattr(BaseArticleModule, "_current_config", None)
    monkeypatch.setattr(BaseArticleModule, "_current_context", None)
    BaseArticleModule.clear_index_cache()
    yield
    BaseArticleModule.clear_index_cache()


# ── tests ──

def test_every_module_has_its_provision():
    for entry in ENTRIES:
        prov = load_provision(provision_path("eu-ai-act", _key(entry)))
        mod = _legacy(entry)
        assert (prov["key"], prov["number"], prov["title"], prov["slug"]) == (
            _key(entry), mod.article_number, mod.article_title, entry)
    files = sorted(p.stem for p in (pack_module.PACKS_DIR / "eu-ai-act" / "provisions").glob("*.json"))
    assert files == sorted(_key(e) for e in ENTRIES)


@pytest.mark.parametrize("entry", ENTRIES)
def test_pack_module_output_equals_article_module(entry, tmp_path, monkeypatch, clean_state):
    legacy, pack = _legacy(entry), _pack(entry)
    assert pack.explain().to_dict() == legacy.explain().to_dict()
    assert pack.compliance_checklist() == legacy.compliance_checklist()
    legacy_globals = type(legacy).scan.__globals__
    differences = []
    for iid, pc, today in CONTEXTS:
        day = date.fromisoformat(today)
        if "_today" in legacy_globals:
            monkeypatch.setitem(legacy_globals, "_today", lambda d=day: d)
        monkeypatch.setattr(pack_module, "_today", lambda d=day: d)
        BaseArticleModule.set_context(_context(pc))
        want, got = _output(legacy, str(tmp_path)), _output(pack, str(tmp_path))
        if got != want:
            differences.append(iid)
    assert differences == []


def test_server_loads_pack_modules_with_the_switch(monkeypatch):
    import server
    monkeypatch.setattr(server, "_modules", {})
    monkeypatch.setattr(server, "_loaded_entries", set())
    monkeypatch.setenv("COMPLIANCELINT_PACK_MODULES", "1")
    entry = "art04-ai-literacy"
    server._load_module(entry)
    assert isinstance(server._modules[4], PackModule)
    assert server._modules[4].provision["slug"] == entry
    monkeypatch.setattr(server, "_modules", {})
    monkeypatch.setattr(server, "_loaded_entries", set())
    monkeypatch.delenv("COMPLIANCELINT_PACK_MODULES")
    server._load_module(entry)
    assert not isinstance(server._modules[4], PackModule)
