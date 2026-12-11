"""One reader for answers looked up across the sections of compliance_answers.

The obligation engine (context_skip_field), the record gates of the base module and some modules read a field without
knowing its section. They used to flatten all sections into one dict, last key wins: the same answers gave different
results by JSON key order, and a null overrode a definite answer (engine Q-065, 2026-12-11). Rules now:

  - a null is "not answered" and never overrides a definite answer;
  - a definite answer in `_scope` wins: it is the role section the validation gate decides Art. 23 / 24 on, and holds
    the Profiling Wizard's answers when the dashboard is connected;
  - article sections that disagree on a shared fact count as unanswered (the obligations depending on it stay open);
  - every disagreement on a shared fact is returned in `conflicts`, for the scan to report (META-WARN-3).

SHARED_ANSWER_FIELDS lists the fields that ask the same fact in several sections and are read across sections
(tests/test_answer_resolution.py keeps the list complete). The other repeated names (e.g. `reasoning` of Art. 6 and
Art. 51) mean different things per article and are read from their own section only; across sections the first
definite answer in sorted section order is taken, so the result never depends on key order.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SHARED_ANSWER_FIELDS = frozenset({"is_importer", "is_distributor", "is_annex_i_product", "is_open_source_gpai"})

_SCOPE = "_scope"


@dataclass
class ResolvedAnswers:
    flat: dict = field(default_factory=dict)
    # field -> {section: definite value} for each shared fact the sections disagree on
    conflicts: dict = field(default_factory=dict)


def resolve_answers(compliance_answers: dict | None) -> ResolvedAnswers:
    per_field: dict[str, list[tuple[str, Any]]] = {}
    sections = compliance_answers or {}
    for section in sorted(k for k, v in sections.items() if isinstance(v, dict)):
        for name, value in sections[section].items():
            per_field.setdefault(name, []).append((section, value))

    result = ResolvedAnswers()
    for name, entries in per_field.items():
        definite = [(s, v) for s, v in entries if v is not None]
        if not definite:
            result.flat[name] = None
            continue
        values = [v for _, v in definite]
        if all(v == values[0] for v in values[1:]):
            result.flat[name] = values[0]
            continue
        if name not in SHARED_ANSWER_FIELDS:
            result.flat[name] = values[0]
            continue
        result.conflicts[name] = dict(definite)
        scope = [v for s, v in definite if s == _SCOPE]
        result.flat[name] = scope[0] if scope else None
    return result


def describe_conflicts(conflicts: dict) -> str:
    """'_scope.is_distributor = false, art24.is_distributor = true; ...' (JSON spelling of the values)."""
    import json

    return "; ".join(
        ", ".join(f"{section}.{name} = {json.dumps(value)}" for section, value in sorted(by_section.items()))
        for name, by_section in sorted(conflicts.items())
    )
