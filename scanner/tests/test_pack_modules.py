"""The articles run from pack data (core/pack_module.py, packs/eu-ai-act/provisions).

The per-article modules (modules/*/module.py) were translated into this data and proved output-identical before they
were removed (R3.4 / R3.5: 436 contexts x 45 articles, full MCP output, 0 differences). Their directories remain for
the interim checklists and name the obligation files. The behaviour itself is covered by the article tests; this file
checks the wiring: one provision per module directory with matching identity, the vocabulary check passes, the loader
and the server use the pack data.
"""
import json
import os
import sys

import pytest

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from core import pack_format  # noqa: E402
from core.pack_module import (  # noqa: E402
    MODULES_DIR, PACKS_DIR, PackModule, article_entries, load_article_module, load_provision,
)

# The articles are the provisions; modules/ keeps a directory only for an article with an interim checklist (git does
# not keep empty directories), so it is not a list of the articles.
ENTRIES = sorted(article_entries())


def test_one_provision_per_article():
    entries = article_entries()
    assert len(entries) == 45
    tracked_dirs = {p.parent.name for p in MODULES_DIR.glob("art*/interim-standard.json")}
    assert tracked_dirs <= set(entries)
    for entry, path in entries.items():
        prov = load_provision(path)
        assert path.stem == prov["key"] == f"art{int(entry[3:].split('-')[0])}"
        assert prov["number"] == int(entry[3:].split("-")[0])
        assert (MODULES_DIR / entry / "module.py").exists() is False


def test_every_article_has_its_obligations_file():
    obligations = os.path.join(SCANNER_ROOT, "obligations")
    for entry in article_entries():
        assert os.path.isfile(os.path.join(obligations, f"{entry}.json")), entry


def test_provisions_use_only_the_vocabulary():
    """Top-level keys, gates, confidences and every named call / method / helper come from core/pack_format.py."""
    problems = []

    def walk(v, where):
        if isinstance(v, dict):
            if len(v) == 1:
                (kind, a), = v.items()
                if kind == "call" and isinstance(a, list) and a and not (
                        a[0] in pack_format.CALLS or a[0] in pack_format.QUALIFIED_CALLS
                        or a[0].rpartition(".")[0] in pack_format.CORE_HELPER_MODULES):
                    problems.append((where, a[0]))
                if kind == "method" and isinstance(a, list) and a[1] not in pack_format.METHODS:
                    problems.append((where, a[1]))
                if kind == "self" and isinstance(a, list) and a[0] not in pack_format.SELF_METHODS:
                    problems.append((where, a[0]))
                if kind == "new" and isinstance(a, list) and a[0] not in pack_format.CLASSES:
                    problems.append((where, a[0]))
            for x in v.values():
                walk(x, where)
        elif isinstance(v, list):
            for x in v:
                walk(x, where)

    for entry, path in article_entries().items():
        prov = load_provision(path)
        assert set(prov) <= pack_format.TOP_KEYS, entry
        assert prov["scan"]["gates"][0] == "scope" and set(prov["scan"]["gates"]) <= pack_format.GATES, entry
        assert prov["scan"]["confidence"] in pack_format.CONFIDENCES, entry
        walk(prov, entry)
    assert problems == []


def test_loader_builds_every_article():
    for entry in article_entries():
        mod = load_article_module(entry)
        assert isinstance(mod, PackModule)
        assert mod.module_dir == str(MODULES_DIR / entry)
        assert mod.explain().article_number == mod.article_number
    with pytest.raises(KeyError):
        load_article_module("art999-unknown")


def test_server_registers_and_loads_the_pack_articles(monkeypatch):
    import server
    assert sorted(server._module_paths) == ENTRIES
    monkeypatch.setattr(server, "_modules", {})
    monkeypatch.setattr(server, "_loaded_entries", set())
    server._ensure_all_modules_loaded()
    assert len(server._modules) == len(ENTRIES)
    assert all(isinstance(m, PackModule) for m in server._modules.values())


def test_provision_files_are_valid_json_in_utf8():
    for path in sorted((PACKS_DIR / "eu-ai-act" / "provisions").glob("*.json")):
        json.loads(path.read_text(encoding="utf-8"))


def test_interpreter_follows_python_where_the_review_found_differences(tmp_path):
    """Review of engine/r3 (2026-12-14), F6 / F7: generators are lazy, the assigned value is evaluated before the
    target, a missing argument is a TypeError, continue / break cannot leave a function."""
    mod = PackModule({"key": "art0", "number": 0, "title": "T", "slug": "art00-t",
                      "functions": {"f": {"params": ["a"], "method": False, "steps": [{"return": {"var": "a"}}]},
                                    "g": {"params": [], "method": False, "steps": [{"continue": True}]}}},
                     str(tmp_path))
    gen = {"comp": {"kind": "gen", "elt": {"sub": [{"var": "x"}, {"c": "k"}]},
                    "gens": [{"target": "x", "iter": {"var": "xs"}, "ifs": []}]}}
    # next() stops at the first item: the second item has no "k" and is never evaluated (Python: no KeyError)
    assert mod.evaluate({"call": ["next", [gen]]}, {"xs": [{"k": 1}, {}]}) == 1
    order = []
    env = {"d": {}, "log": order}
    logged = lambda tag, then: {"ifx": [{"method": [{"var": "log"}, "extend", [{"c": [tag]}]]}, then, then]}  # noqa: E731
    mod.run([{"setitem": [logged("target", {"var": "d"}), {"c": "k"}], "value": logged("value", {"c": 1})}], env)
    assert order == ["value", "target"] and env["d"] == {"k": 1}
    with pytest.raises(TypeError):
        mod.evaluate({"fn": ["f", [], {}]}, {})
    with pytest.raises(SyntaxError):
        mod.evaluate({"fn": ["g", [], {}]}, {})
