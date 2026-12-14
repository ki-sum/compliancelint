"""A provision of a regulation pack run from its scanner behaviour data (packs/<pack>/provisions/<key>.json).

One generic BaseArticleModule replaces the per-article modules: the data carries what differs per provision (answer
mappings, texts, conditions, action items, the explanation), and the core helpers the article modules call stay the
same (scope and high-risk gates, context warnings, `_finding_from_answer`, the obligation engine, record gates, cap,
overall level). Expressions keep Python semantics exactly: `or` returns an operand, `is` is identity, f-string
conversions and format specs apply as in Python. The format is described in the pack authoring tools; its
vocabulary is core/pack_format.py. The pack data was produced from the former per-article modules (modules/*/
module.py, removed in R3.5) and proved output-identical to them before they were removed.
"""
from __future__ import annotations

import copy
import dataclasses
from functools import lru_cache
import importlib
import json
import operator
import os
from datetime import date, datetime, timezone
from pathlib import Path

from core.application_dates import applicable_from
from core.harmonised_standards import standard_status
from core.obligation_engine import ObligationEngine
from core.protocol import (
    ActionItem, ActionPlan, BaseArticleModule, ComplianceLevel, Confidence, Explanation, Finding, GapType, ScanResult,
)

from core.packs import DEFAULT_PACK, PACKS_DIR, pack_file, provisions_dir  # noqa: F401  (PACKS_DIR re-exported)
from core.pack_format import CORE_HELPER_MODULES as _CORE_HELPER_MODULES
from core.pack_format import METHODS as _METHODS
from core.pack_format import SELF_CONSTS as _SELF_CONSTS
from core.pack_format import SELF_METHODS as _SELF_METHODS

_ENUMS = {"GapType": GapType, "ComplianceLevel": ComplianceLevel, "Confidence": Confidence}
_CLASSES = {"Finding": Finding, "ActionItem": ActionItem, "ActionPlan": ActionPlan, "Explanation": Explanation}


def _getattr(obj, name, *default):
    if not isinstance(name, str) or name.startswith("_"):
        raise ValueError(f"private attribute {name}")
    return getattr(obj, name, *default)


def _today() -> date:
    """The clock of the provisions (`{"call": ["today", []]}`); module-level so tests and the harness can pin it."""
    return datetime.now(timezone.utc).date()


_CALLS = {"len": len, "str": str, "bool": bool, "int": int, "isinstance": isinstance, "any": any, "all": all,
          "sorted": sorted, "list": list, "set": set, "next": next, "applicable_from": applicable_from,
          "standard_status": standard_status, "ObligationEngine": ObligationEngine,
          "date.fromisoformat": date.fromisoformat, "dataclasses.replace": dataclasses.replace,
          "getattr": _getattr, "today": lambda: _today()}
_TYPES = {"list": list, "str": str, "dict": dict, "bool": bool, "int": int, "float": float}
_CMP = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt,
        ">=": operator.ge, "is": operator.is_, "is not": operator.is_not,
        "in": lambda a, b: a in b, "not in": lambda a, b: a not in b}
_BIN = {"+": operator.add, "-": operator.sub, "*": operator.mul, "%": operator.mod, "//": operator.floordiv,
        "/": operator.truediv}
_CONV = {None: lambda v: v, "s": str, "r": repr, "a": ascii}


class _Continue(Exception):
    pass


class _Break(Exception):
    pass


class _Return(Exception):
    def __init__(self, value):
        self.value = value


class PackModule(BaseArticleModule):
    """A provision of a pack, run from its scanner behaviour data."""

    def __init__(self, provision: dict, module_dir: str, pack: str = DEFAULT_PACK):
        super().__init__(module_dir=module_dir, article_number=provision["number"],
                         article_title=provision["title"])
        self.pack = pack
        self.provision = provision
        self.functions = provision.get("functions", {})
        self.consts: dict = {}
        self.run(provision.get("consts", []), self.consts)

    # ── expressions ──

    def evaluate(self, e, env: dict):
        (kind, a), = e.items()
        if kind == "c":
            return copy.deepcopy(a) if isinstance(a, (list, dict)) else a
        if kind == "var":
            if a in env:
                return env[a]
            if a in self.consts:
                return self.consts[a]
            return _TYPES[a]
        if kind == "core":
            return _core(a)
        if kind == "enum":
            cls, name = a.split(".")
            return getattr(_ENUMS[cls], name)
        if kind == "attr":
            if a[1].startswith("_"):
                raise ValueError(f"private attribute {a[1]}")
            return getattr(self.evaluate(a[0], env), a[1])
        if kind == "get":
            obj = self.evaluate(a[0], env)
            return obj.get(*[self.evaluate(x, env) for x in a[1:]])
        if kind == "answers":
            return env["ctx"].get_article_answers(self.evaluate(a, env))
        if kind == "method":
            if a[1] not in _METHODS:
                raise ValueError(f"method {a[1]}")
            return getattr(self.evaluate(a[0], env), a[1])(*[self.evaluate(x, env) for x in a[2]])
        if kind == "self":
            if a[0] not in _SELF_METHODS:
                raise ValueError(f"helper {a[0]}")
            return getattr(self, a[0])(*[self.evaluate(x, env) for x in a[1]],
                                        **{k: self.evaluate(v, env) for k, v in a[2].items()})
        if kind == "self_const":
            if a not in _SELF_CONSTS:
                raise ValueError(f"constant {a}")
            return getattr(self, a)
        if kind == "join":
            return self.evaluate(a[0], env).join(self.evaluate(a[1], env))
        if kind == "call":
            fn = _CALLS[a[0]] if a[0] in _CALLS else _core(a[0])
            kwargs = {k: self.evaluate(v, env) for k, v in a[2].items()} if len(a) > 2 else {}
            return fn(*[self.evaluate(x, env) for x in a[1]], **kwargs)
        if kind == "fn":
            return self._call_function(a[0], [self.evaluate(x, env) for x in a[1]],
                                       {k: self.evaluate(v, env) for k, v in a[2].items()})
        if kind == "new":
            return _CLASSES[a[0]](**{k: self.evaluate(v, env) for k, v in a[1].items()})
        if kind == "from_answer":
            return self._finding_from_answer(**{k: self.evaluate(v, env) for k, v in a.items()})
        if kind == "or":
            value = None
            for x in a:
                value = self.evaluate(x, env)
                if value:
                    return value
            return value
        if kind == "and":
            value = None
            for x in a:
                value = self.evaluate(x, env)
                if not value:
                    return value
            return value
        if kind == "not":
            return not self.evaluate(a, env)
        if kind == "neg":
            return -self.evaluate(a, env)
        if kind == "cmp":
            left = self.evaluate(a[0], env)
            for op, right_e in a[1]:
                right = self.evaluate(right_e, env)
                if not _CMP[op](left, right):
                    return False
                left = right
            return True
        if kind == "ifx":
            return self.evaluate(a[1], env) if self.evaluate(a[0], env) else self.evaluate(a[2], env)
        if kind == "f":
            out = []
            for part in a:
                if isinstance(part, str):
                    out.append(part)
                    continue
                value = _CONV[part["conv"]](self.evaluate(part["v"], env))
                spec = "" if part["spec"] is None else self.evaluate({"f": part["spec"]}, env)
                out.append(format(value, spec))
            return "".join(out)
        if kind == "bin":
            return _BIN[a[0]](self.evaluate(a[1], env), self.evaluate(a[2], env))
        if kind == "list":
            return [self.evaluate(x, env) for x in a]
        if kind == "tuple":
            return tuple(self.evaluate(x, env) for x in a)
        if kind == "dict":
            return {self.evaluate(k, env): self.evaluate(v, env) for k, v in a}
        if kind == "sub":
            return self.evaluate(a[0], env)[self.evaluate(a[1], env)]
        if kind == "comp":
            return self._comp(a, env)
        raise ValueError(f"unknown expression {kind}")

    def _call_function(self, name: str, args: list, kwargs: dict):
        spec = self.functions[name]
        params = spec["params"]
        if len(args) > len(params):
            raise TypeError(f"{name}() takes {len(params)} arguments, {len(args)} given")
        env = dict(zip(params, args))
        for k, v in kwargs.items():
            if k not in params or k in env:
                raise TypeError(f"{name}() got an unexpected or repeated argument {k}")
            env[k] = v
        for p in params:
            if p not in env:
                if p not in spec.get("defaults", {}):
                    raise TypeError(f"{name}() missing required argument: {p!r}")
                env[p] = self.evaluate(spec["defaults"][p], {})
        try:
            self.run(spec["steps"], env)
        except _Return as r:
            return r.value
        except (_Continue, _Break):
            raise SyntaxError(f"{name}(): continue / break outside a loop") from None
        return None

    def _comp(self, a: dict, env: dict):
        """List, dict and generator comprehensions; a generator is lazy as in Python (next() stops at the first item).
        As in Python, the first iterable is evaluated when the comprehension is built."""
        def walk(i: int, scope: dict, first=None):
            if i == len(a["gens"]):
                if a["kind"] == "dict":
                    yield self.evaluate(a["key"], scope), self.evaluate(a["value"], scope)
                else:
                    yield self.evaluate(a["elt"], scope)
                return
            g = a["gens"][i]
            for item in (first if first is not None else self.evaluate(g["iter"], scope)):
                inner = dict(scope)
                _bind(inner, g["target"], item)
                if all(self.evaluate(c, inner) for c in g["ifs"]):
                    yield from walk(i + 1, inner)

        items = walk(0, env, iter(self.evaluate(a["gens"][0]["iter"], env)))
        if a["kind"] == "dict":
            return dict(items)
        return items if a["kind"] == "gen" else list(items)

    # ── statements ──

    def run(self, steps: list, env: dict) -> None:
        for s in steps:
            if "let" in s:
                _bind(env, s["let"], self.evaluate(s["value"], env))
            elif "setattr" in s:
                if s["setattr"][1].startswith("_"):
                    raise ValueError(f"private attribute {s['setattr'][1]}")
                value = self.evaluate(s["value"], env)          # Python: the value first, then the target
                setattr(self.evaluate(s["setattr"][0], env), s["setattr"][1], value)
            elif "setitem" in s:
                value = self.evaluate(s["value"], env)
                target = self.evaluate(s["setitem"][0], env)
                target[self.evaluate(s["setitem"][1], env)] = value
            elif "append" in s:
                env[s["append"][0]].append(self.evaluate(s["append"][1], env))
            elif "do" in s:
                self.evaluate(s["do"], env)
            elif "for" in s:
                loop = s["for"]
                for item in self.evaluate(loop["iter"], env):
                    _bind(env, loop["target"], item)
                    try:
                        self.run(loop["steps"], env)
                    except _Continue:
                        continue
                    except _Break:
                        break
            elif s.get("continue"):
                raise _Continue()
            elif s.get("break"):
                raise _Break()
            elif "choose" in s:
                for branch in s["choose"]:
                    if "else" in branch:
                        self.run(branch["else"], env)
                        break
                    if self.evaluate(branch["when"], env):
                        self.run(branch["steps"], env)
                        break
            elif "return" in s:
                raise _Return(self.evaluate(s["return"], env))
            elif s.get("engine"):
                self._engine(env)
            elif "finish" in s:
                raise _Return(self._finish(env, s["finish"]["confidence"]))
            else:
                raise ValueError(f"unknown step {sorted(s)}")

    def _engine(self, env: dict) -> None:
        """The obligation-engine block every article module ran after its findings."""
        obligations = self._load_obligations()
        if obligations:
            ctx = env["ctx"]
            engine = ObligationEngine(obligations)
            findings = [engine.enrich_finding(f) for f in env["findings"]]
            gap_findings = engine.gap_findings(findings, ctx.compliance_answers if ctx else None)
            findings.extend(gap_findings)
            env["findings"] = findings
            env["details"]["obligation_coverage"] = {
                "total_obligations": len(engine.obligations),
                "covered_by_scan": len(engine.obligations) - len(gap_findings),
                "coverage_gaps": len([g for g in gap_findings if g.level != ComplianceLevel.NOT_APPLICABLE]),
                "gap_obligation_ids": [f.obligation_id for f in gap_findings],
            }

    # ── the pack's files (core/packs.py manifest) ──

    def _pack_json(self, kind: str) -> dict:
        path = pack_file(self.pack, kind, self.provision["slug"])
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def _load_obligations(self) -> dict:
        """The provision's obligations file, where the pack manifest puts it."""
        return self._pack_json("obligations")

    def compliance_checklist(self) -> dict:
        """The provision's interim checklist, where the pack manifest puts it."""
        return self._pack_json("checklist")

    def _method(self, name: str, env: dict):
        try:
            self.run(self.provision[name]["steps"], env)
        except _Return as r:
            return r.value
        raise ValueError(f"{self.provision['key']}.{name}: no return")

    # ── the module interface ──

    def scan(self, project_path: str) -> ScanResult:
        spec = self.provision["scan"]
        project_path = os.path.abspath(project_path)
        ctx = self._effective_ctx(project_path)
        for gate in spec["gates"]:
            na = (self._scope_gate if gate == "scope" else self._high_risk_only_check)(ctx, project_path)
            if na:
                return na
        env = {"ctx": ctx, "project_path": project_path}
        try:
            self.run(spec.get("pre", []), env)
            index = self._build_index(project_path)
            language = self._detect_language(project_path)
            env.update({"index": index, "language": language, "file_count": index.source_file_count,
                        "findings": self._ctx_warnings(ctx)})
            self.run(spec["steps"], env)
        except _Return as r:
            return r.value
        return self._finish(env, spec["confidence"])

    def _finish(self, env: dict, confidence: str) -> ScanResult:
        """The modules' closing sequence: record gates, cap, ScanResult."""
        findings = self._apply_record_gates(env["ctx"], env["findings"])
        findings = self._cap_findings(findings)
        return ScanResult(
            article_number=self.article_number,
            article_title=self.article_title,
            project_path=env["project_path"],
            scan_date=datetime.now(timezone.utc).isoformat(),
            files_scanned=env["file_count"],
            language_detected=env["language"],
            overall_level=self._compute_overall_level(findings),
            overall_confidence=getattr(Confidence, confidence),
            findings=findings,
            details=env["details"],
        )

    def explain(self) -> Explanation:
        return self._method("explain", {})

    def action_plan(self, scan_result: ScanResult) -> ActionPlan:
        return self._method("action_plan", {"scan_result": scan_result})


def _bind(env: dict, target, value) -> None:
    """Assigns a name, or unpacks into a list of names as Python does."""
    if isinstance(target, list):
        values = tuple(value)
        if len(values) != len(target):
            raise ValueError(f"cannot unpack {len(values)} values into {target}")
        env.update(zip(target, values))
    else:
        env[target] = value


def _core(qualified: str):
    """A public name of a core helper module (constants and pure functions)."""
    module, _, name = qualified.rpartition(".")
    if module not in _CORE_HELPER_MODULES or name.startswith("_"):
        raise ValueError(f"not a core helper: {qualified}")
    return getattr(importlib.import_module(module), name)


# The AI Act's module directories (its interim checklists; the pack manifest points there).
MODULES_DIR = Path(__file__).resolve().parent.parent / "modules"


def load_provision(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def provision_path(pack: str, key: str) -> Path:
    return provisions_dir(pack) / f"{key}.json"


def article_entries(pack: str = DEFAULT_PACK) -> dict[str, Path]:
    """{module directory name (the provision's slug, e.g. "art04-ai-literacy"): provision file} of a pack."""
    return dict(_article_entries(provisions_dir(pack)))


@lru_cache(maxsize=None)
def _article_entries(directory: Path) -> tuple:
    return tuple((load_provision(path)["slug"], path) for path in sorted(directory.glob("*.json")))


def load_article_module(entry: str, pack: str = DEFAULT_PACK) -> PackModule:
    """The article module of a module directory name: its provision data run by PackModule, with the obligations and
    checklist where the pack manifest puts them."""
    path = article_entries(pack).get(entry)
    if path is None:
        raise KeyError(f"no provision of {pack} for {entry}")
    return PackModule(load_provision(path), str(pack_file(pack, "checklist", entry).parent), pack)
