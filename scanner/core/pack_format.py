"""The vocabulary of pack scanner behaviour data (packs/<pack>/provisions/*.json), run by core/pack_module.py.

The forms, the calls a provision may make, the base-class helpers and constants it may use and the core helper
modules whose public names it may read. Kept equal to the pack authoring tools' copy by their drift test.
"""
from __future__ import annotations

ENUMS = {"GapType", "ComplianceLevel", "Confidence"}
CLASSES = {"Finding", "ActionItem", "ActionPlan", "Explanation"}
# Builtins and helpers called by a plain name; "today" is the provisions' clock.
CALLS = {"len", "str", "bool", "int", "isinstance", "any", "all", "sorted", "list", "set", "next", "getattr",
         "applicable_from", "standard_status", "ObligationEngine", "today"}
# Functions of standard modules called as `<module>.<name>(...)`.
QUALIFIED_CALLS = {"date.fromisoformat", "dataclasses.replace"}
# Core helper modules whose public names a provision may use (constants and pure functions).
CORE_HELPER_MODULES = {"core.application_dates", "core.retention", "core.harmonised_standards"}
# Base-class helpers and constants of the scanner core (core/protocol.py).
SELF_METHODS = {"_not_applicable_result", "_set_not_applicable", "_answers_flat", "_shared_answer", "_load_obligations"}
SELF_CONSTS = {"_NOT_HIGH_RISK_VALUES"}
# Methods of built-in values and of the obligation engine.
METHODS = {"lower", "upper", "strip", "split", "startswith", "endswith", "replace", "items", "values", "keys",
           "update", "extend", "copy", "enrich_finding", "gap_findings"}
CMP = {"is", "is not", "==", "!=", "<", "<=", ">", ">=", "in", "not in"}
BIN = {"+", "-", "*", "%", "//", "/"}
GATES = {"scope", "high_risk_only"}
CONFIDENCES = {"LOW", "MEDIUM", "HIGH"}
TOP_KEYS = {"key", "number", "title", "slug", "scan", "action_plan", "explain", "consts", "functions"}
