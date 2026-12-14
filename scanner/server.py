"""
ComplianceLint — EU AI Act Compliance MCP Server

Provides tools for scanning projects against EU AI Act requirements.
Runs locally — ComplianceLint never receives the developer's code.

Architecture:
  - Modules are auto-discovered from the modules/ directory
  - Each module implements the ArticleModule protocol (core/protocol.py)
  - server.py provides the MCP interface, modules provide the logic
"""

import asyncio
import dataclasses
import json
import logging
import os
import sys
import re
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

CL_VERSION = "1.3.14"  # ComplianceLint version — displayed in UI, PDF, and scan metadata

logger = logging.getLogger("compliancelint")
logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s: %(message)s",
                    stream=sys.stderr)

# Add project root to path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from core.results_basis import RESULTS_BASIS_NOTICE
from core.context import analyze_project_metadata, ProjectContext
from core.protocol import BaseArticleModule, ScanResult
from core.config import ProjectConfig
from core.evidence import load_evidence, apply_evidence_to_findings
from core.error_response import dump_error
from core.obligation_lookup import unique_obligation_count
from core.packs import parse_finding_id, parse_obligation_id, parse_provision_key
from core import harmonised_standards as hs_texts
from core.upgrade_hint import (
    append_upgrade_hint,
    cache_tier,
    get_cached_tier,
)

# Optional MCP telemetry — silent no-op unless the user has explicitly
# opted in via cl_connect (writes ~/.compliancelint/sentry.json).
# Phase 1 (2026-05-22): init wiring. Phase 2 will add the cl_connect
# prompt + DSN fetch + file write. Phase 3 will add scrubbing + Tier 1
# filter list. Wrapped in try/except: telemetry MUST NEVER break the
# server, even if sentry-sdk import / init goes sideways.
try:
    from core.telemetry import init_if_opted_in
    init_if_opted_in()
except Exception:  # noqa: BLE001
    pass

mcp = FastMCP("compliancelint")

# Claude Code keeps a tool result in the conversation only up to 50,000 characters (25,000 tokens); a larger one is
# written to a file and the assistant gets the file path instead of the content. A tool may declare its own limit in
# `_meta["anthropic/maxResultSizeChars"]` (ceiling 500,000). Three tools return more than 50,000 characters on a
# real project, and the assistant has to read all of it: cl_analyze_project (the answers template, about 57,000),
# cl_scan_all (the summary of every article, about 60,000) and cl_action_plan for all articles (about 65,000).
_LARGE_RESULT_MAX_CHARS = 200_000


def _result_limit_options(max_chars: int) -> dict:
    """Keyword arguments for `@mcp.tool(...)` that declare the tool's result-size limit, where the installed mcp
    SDK can carry tool `_meta` (older 1.x releases cannot — the tool is then registered without it)."""
    import inspect

    if "meta" in inspect.signature(mcp.tool).parameters:
        return {"meta": {"anthropic/maxResultSizeChars": max_chars}}
    return {}

# ── Module Registry ──

_modules: dict[int, BaseArticleModule] = {}


def _discover_modules():
    """Register the articles of the AI Act pack (packs/eu-ai-act/provisions) by module directory name.

    Lazy strategy: only registers the provision files at startup (fast).
    Actual module loading happens on first use via _load_module().
    """
    from core.pack_module import article_entries

    try:
        entries = article_entries("eu-ai-act")
    except Exception as e:
        logger.warning("pack provisions not readable: %s", e)
        return
    for entry, path in entries.items():
        _module_paths[entry] = str(path)
    logger.info("Server ready — %d articles registered (lazy load)", len(entries))


def _load_module(entry: str) -> None:
    """Load a single article by module directory name (lazy, called on first use): its pack data, run by
    core/pack_module.PackModule."""
    if entry in _module_paths and entry not in _loaded_entries:
        try:
            from core.pack_module import load_article_module
            instance = load_article_module(entry)
            _modules[instance.article_number] = instance
            _loaded_entries.add(entry)
            logger.info("Loaded Art. %d (%s)", instance.article_number, instance.article_title)
        except Exception as e:
            logger.warning("Failed to load module %s: %s", entry, e)


def _ensure_all_modules_loaded() -> None:
    """Load all registered modules (called by scan-all tools)."""
    for entry in sorted(_module_paths.keys()):
        _load_module(entry)


# ── D7 (2026-06-15) Transient-AI retry helper for cl_scan_all ──────
# Module-level so unit tests can patch / drive it without spinning
# up a real article module. cl_scan_all wraps mod.scan() via this
# helper so a single AI timeout / rate-limit / network blip stops
# silently dropping that article's findings. Three attempts with
# exponential backoff (0.5s → 1s → 2s) absorb the common transient
# class; permanent errors re-raise so cl_scan_all's outer except
# branch records the article in failed_articles + forces overall
# coverage to "partial".
_AI_RETRY_ATTEMPTS = 3
_AI_RETRY_BACKOFFS = [0.5, 1.0, 2.0]  # seconds; len == attempts


def _scan_with_retry_module_level(art_num: int, mod, project_path: str):
    """Run mod.scan(project_path) with up to 3 retries on Exception.

    Returns the ScanResult on success. Raises the LAST exception when
    all attempts exhaust — cl_scan_all's outer except catches it and
    records the article in `failed_articles`.
    """
    import time as _t
    last_exc = None
    for attempt in range(_AI_RETRY_ATTEMPTS):
        try:
            res = mod.scan(project_path)
            if attempt > 0:
                logger.info(
                    "Art. %d scan succeeded on attempt %d/%d after %d transient failure(s)",
                    art_num, attempt + 1, _AI_RETRY_ATTEMPTS, attempt,
                )
            return res
        except Exception as scan_err:
            last_exc = scan_err
            if attempt < _AI_RETRY_ATTEMPTS - 1:
                wait = _AI_RETRY_BACKOFFS[attempt]
                logger.warning(
                    "Art. %d scan attempt %d/%d failed (%s); retrying in %.1fs",
                    art_num, attempt + 1, _AI_RETRY_ATTEMPTS, scan_err, wait,
                )
                _t.sleep(wait)
    raise last_exc


def _ensure_module_loaded(article_number: int) -> None:
    """Load only the module needed for a specific article scan."""
    # Find the module path that corresponds to this article number
    for entry in _module_paths:
        if f"art{article_number:02d}" in entry or f"art{article_number}-" in entry:
            _load_module(entry)
            return
    # Fallback: load all and let the caller handle missing
    _ensure_all_modules_loaded()


# ── Module registry (populated lazily) ──
_module_paths: dict[str, str] = {}   # entry_name → file path
_loaded_entries: set[str] = set()    # entries already loaded

# Register paths at startup (fast — no imports)
_discover_modules()


def _read_ai_provider(project_path: str) -> str:
    """Read ai_provider from .compliancelint/local/metadata.json (written by save_metadata)."""
    from core import paths as cl_paths
    meta_path = cl_paths.metadata_file_str(project_path)
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f).get("ai_provider", "")
        except (json.JSONDecodeError, OSError):
            pass
    return ""


# ── MCP Tools ──

@mcp.tool(**_result_limit_options(_LARGE_RESULT_MAX_CHARS))
def cl_analyze_project(project_path: str) -> str:
    """Analyze a project's structure and sample source code for compliance scanning.

    Returns project metadata (directory tree, manifests, source samples) as a
    STARTING POINT. You MUST then read the full codebase before filling
    compliance_answers. See DEEP SCAN REQUIREMENT below.

    ═══════════════════════════════════════════════════════════════════
    DEEP SCAN REQUIREMENT — READ BEFORE FILLING compliance_answers
    ═══════════════════════════════════════════════════════════════════

    The source_samples in this response are only 5 files × 2KB — a skeleton.
    A compliance verdict based only on these samples is UNRELIABLE and WRONG.

    Before filling any compliance_answers field, you MUST:
      1. Use Grep to SEARCH all source files for relevant patterns
         (see scanning_strategy in the response for per-article guidance)
      2. Read ALL files that match your searches
      3. Read ALL documentation files (README, docs/, *.md)
      4. Read ALL config files (package.json, requirements.txt, CI configs)

    If you cannot read the full codebase (e.g. too many files), set the field
    to null (UNABLE_TO_DETERMINE) — do NOT guess from partial information.

    WHY: This tool's credibility depends on thorough analysis. A compliance
    report based on 5 sample files will be wrong and users will distrust it.
    "I read 3 files and found no logging" is not a compliance verdict.

    ═══════════════════════════════════════════════════════════════════
    AI-FIRST WORKFLOW
    ═══════════════════════════════════════════════════════════════════

    Step 1: Call cl_analyze_project(path)
      -> Get the directory tree and file list
      -> Note which files and directories exist

    Step 2: SMART SCAN THE CODEBASE
      -> Use scanning_strategy from Step 1 response
      -> For each article: Grep for relevant patterns across ALL files
      -> Read the files that match (typically 20-50, not thousands)
      -> Read all documentation (README, docs/)
      -> Read all config files
      -> Report progress to user every ~20 files
      -> Only then fill in compliance_answers

    Step 3: Fill in _scope FIRST, then compliance_answers.

      A. Fill _scope (REQUIRED — determines which articles apply):
         "_scope": {
           "risk_classification": "prohibited" | "high-risk" | "limited-risk" | "minimal-risk",
           "risk_classification_confidence": "high" | "medium" | "low",
           "is_ai_system": true,
           "territorial_scope_applies": true,
           ... (other _scope fields from template)
         }

      B. Fill compliance_answers for ALL articles in the template.
         The scanner determines which articles are applicable based on _scope.
         Non-applicable articles will be auto-skipped (NOT_APPLICABLE).
         But you MUST fill all articles — the scanner enforces this.

      ╔═══════════════════════════════════════════════════════════════╗
      ║  CRITICAL RULES:                                            ║
      ║                                                             ║
      ║  1. Use template keys EXACTLY: "art50" not "art50_transparency"  ║
      ║  2. Boolean fields: true, false or null — never strings.    ║
      ║     Text fields take strings, list fields arrays, number    ║
      ║     fields numbers (compliance_answers_field_descriptions). ║
      ║  3. Fill ALL articles in the template, not just relevant ones║
      ║  4. _scope.risk_classification is REQUIRED                  ║
      ║  5. A duty addressed solely to another operator does not    ║
      ║     apply to this organisation in that capacity. Never      ║
      ║     answer false solely because the operator role does not  ║
      ║     apply (false means the required measure is missing). If ║
      ║     a _scope field covers the role (is_importer,            ║
      ║     is_distributor, is_gpai_provider,                       ║
      ║     is_authorised_representative), set it to false.         ║
      ║     Deployer and ordinary provider duties have no offline   ║
      ║     role field: answer null when the duty is inapplicable   ║
      ║     solely because of the operator role. The offline        ║
      ║     scanner displays null as "unable to determine", which   ║
      ║     is a tool limitation, not a legal finding. On a paid    ║
      ║     dashboard plan, duties excluded by the Profiling Wizard ║
      ║     are reported as not applicable: deployer duties where   ║
      ║     the answers do not establish deployer status; and       ║
      ║     ordinary provider duties where the answers establish    ║
      ║     neither provider status under Article 3(3) nor          ║
      ║     deemed-provider status under Article 25(1) or (3).      ║
      ║     Article 25(2) must be assessed separately because it    ║
      ║     can bind the initial provider after an Article 25(1)    ║
      ║     circumstance occurs, even though that initial provider  ║
      ║     is no longer considered the provider of the specific    ║
      ║     system.                                                 ║
      ╚═══════════════════════════════════════════════════════════════╝

      ╔═══════════════════════════════════════════════════════════════╗
      ║  EVIDENCE QUALITY RULES:                                    ║
      ║                                                             ║
      ║  For every _evidence array, each entry MUST include:        ║
      ║  1. The specific FILE PATH where evidence was found         ║
      ║     e.g. "src/logging.py: structlog configured with JSON"   ║
      ║  2. WHAT was found (not just "found" or "detected")         ║
      ║     e.g. "structlog.configure() with JSONRenderer on L21"   ║
      ║  3. If NOT found: say what was searched and where            ║
      ║     e.g. "Searched all .py/.ts files — no logging imports"  ║
      ║                                                             ║
      ║  NEVER write vague evidence like:                           ║
      ║    ❌ "Logging found"                                       ║
      ║    ❌ "Technical documentation detected"                    ║
      ║    ❌ "No evidence found"                                   ║
      ║  Instead:                                                   ║
      ║    ✅ "src/logging.py:21 — structlog.configure(JSONRenderer)"║
      ║    ✅ "README.md — 18 lines, covers purpose + risk class"   ║
      ║    ✅ "No *.md docs found in docs/ or project root"         ║
      ╚═══════════════════════════════════════════════════════════════╝

      Also include:
        "ai_model": "<REQUIRED — your model ID, e.g. claude-sonnet-4-6>"

    ⚠️  IMPORTANT: Always include "ai_model" in project_context. It is recorded
        in the compliance report as the model that performed the assessment.
        Without it, the report will show "not recorded" in the Assessed By field.

    Step 4: Call cl_scan_all(path, project_context=JSON_WITH_YOUR_ANSWERS)
      -> Scanner maps your answers to legal obligations -> findings with citations
      -> NO regex runs. The scanner trusts your answers completely.

    CONFIDENCE CALIBRATION:
      - "confidence": "high"   → you read the relevant files and are certain
      - "confidence": "medium" → you read the files but some ambiguity remains
      - "confidence": "low"    → you did not read enough files to be certain
      - null                   → you cannot determine this at all

    Args:
        project_path: Absolute path to the project directory.
    """
    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    metadata = analyze_project_metadata(project_path)

    # Phase 6 Task 16 — AI-first onboarding scaffolding. Adds
    # `_ai_recommended_scope` so AI clients can render a user-facing
    # summary and ask for confirmation BEFORE chaining cl_scan_all.
    # Spec §H.
    from core.ai_recommended_scope import build_ai_recommended_scope

    metadata["_ai_recommended_scope"] = build_ai_recommended_scope(
        metadata,
        tier_at_scan=get_cached_tier(project_path),
    )

    # v1.1.1 onboarding hint — when project has no api_key configured,
    # tell the AI to recommend cl_connect FIRST. Without cl_connect the
    # scanner has no wizard_answers and falls back to scanning all
    # obligations, producing a noisy unable_to_determine-heavy report
    # that wastes the user's first impression. This is by design (Free
    # tier "see everything" legal safety) but a fresh user has no way
    # to know that — so we tell the AI to surface the trade-off.
    cfg = ProjectConfig.load(project_path)
    if not cfg.saas_api_key:
        metadata["_onboarding_hint"] = {
            "user_state": "not_connected",
            "ai_instructions": (
                "This project has no dashboard connection yet. BEFORE you "
                "call cl_scan_all, you MUST first present the user with the "
                "two-mode choice below (in plain language, not tool names). "
                "Do NOT auto-pick — wait for their answer."
            ),
            "what_to_tell_user": (
                "Before I scan, you have two options:\n"
                "  (1) RECOMMENDED — connect this project to the "
                "ComplianceLint dashboard at compliancelint.dev (a free "
                "account is enough to connect). On a Starter plan or higher "
                "you can then run the Profiling Wizard there: you state "
                "your role(s) (Provider / Deployer / Importer / etc.) and "
                "answer questions about scope and use, and the risk class is "
                "concluded from your answers. The scan then reports the EU "
                "AI Act obligations that do not apply to you as not "
                "applicable — a focused report.\n"
                "  (2) Skip connecting — I'll scan immediately against all "
                f"{unique_obligation_count()} obligations. Most won't apply and will return 'unable "
                "to determine'. Legally safe, but noisy.\n"
                "Which would you like?"
            ),
            "if_user_picks_connect": (
                "Call cl_connect() — it will return a one-time auth URL. "
                "Give it to the user, wait for them to finish signing in "
                "in their browser (the Profiling Wizard, where their plan "
                "includes it, is run in the dashboard), then proceed to "
                "cl_scan_all."
            ),
            "if_user_picks_skip": (
                "Proceed directly to cl_scan_all. Filter the noisy "
                "unable_to_determine findings out of the user-facing "
                "summary; focus on actionable non_compliant items."
            ),
        }

    return append_upgrade_hint(
        json.dumps(metadata, indent=2, ensure_ascii=False),
        "cl_analyze_project",
        project_path=project_path,
    )


# ── Post-Scan Workflow Guidance ──────────────────────────────────────────
#
# Smart, contextual suggestions after scan/fix operations.
# Rules: value-driven (explain WHY), conditional (don't repeat), non-pushy.

def _fetch_saas_scan_settings(config, project_path: str) -> dict | None:
    """Fetch scan settings (roles, riskClassification) from SaaS API.

    Returns None on any error (network, auth, timeout) — scanner silently
    falls back to full 247-obligation scan.
    """
    import urllib.request
    import urllib.error

    if not config.saas_api_key:
        return None

    # We need repo_id — read from the PROJECT's .compliancelint/local/metadata.json (acceptance run E, 2026-10-08:
    # this read `config._project_path`, which ProjectConfig never sets, so it fell back to "." — the MCP server's
    # working directory. Clients that do not start the server in the project root silently got no dashboard settings.)
    try:
        import os
        from core import paths as cl_paths
        meta_path = cl_paths.metadata_file_str(project_path)
        if not os.path.isfile(meta_path):
            return None
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        repo_id = meta.get("repo_id")
        if not repo_id:
            return None
    except (OSError, json.JSONDecodeError):
        return None

    url = f"{config.saas_url}/api/v1/repos/{repo_id}/scan-settings"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {config.saas_api_key}",
        "Accept": "application/json",
    })

    try:
        # 15 s: a cold server took longer than the former 5 s (acceptance round 2, 2026-10-09).
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as e:
        logger.debug("SaaS scan-settings fetch failed (silent fallback): %s", e)

    return None


# Acceptance round 2 (2026-10-09): a connected scan whose dashboard settings could not be fetched used to fall back
# silently to the unscoped scan — the AI and the user did not learn that the Profiling Wizard answers were not applied.
_DASHBOARD_SETTINGS_UNAVAILABLE = (
    "Your dashboard settings (Profiling Wizard answers, roles, applicable obligations) could not be loaded, so this "
    "scan used only the answers in compliance_answers. Tell the user, then run the scan again; if it keeps happening, "
    "check the connection to the dashboard."
)


def _pack_refusal(regulation: str) -> dict | None:
    """None when the tools serve this regulation pack; otherwise the error to return. The pack must be installed
    (core/packs.py); the tools scan, explain and plan only the default pack (the EU AI Act) so far."""
    from core.packs import DEFAULT_PACK, installed_packs
    installed = installed_packs()
    if regulation not in installed:
        # o3 review of M-Core R3, 3a (engine adjudication 2026-12-14): a pack is an assessment, not the law; the
        # installed packs are named, not offered as a substitute.
        return {
            "error": f"The '{regulation}' assessment pack is not installed in this scanner.",
            "status": "PACK_NOT_INSTALLED",
            "details": f"Installed assessment packs: {'; '.join(_pack_label(p, installed) for p in installed)}.",
        }
    if regulation != DEFAULT_PACK:
        return {
            "error": f"Regulation '{regulation}' is installed, but the tools serve only '{DEFAULT_PACK}' so far.",
            "fix": f"Use regulation='{DEFAULT_PACK}'.",
            "details": f"Installed regulation packs: {installed}.",
        }
    return None


def _pack_label(pack: str, installed: list) -> str:
    """'EU AI Act (Regulation (EU) 2024/1689), regulation='eu-ai-act'' for an installed pack; its id otherwise."""
    from core.packs import manifest
    return f"{manifest(pack)['title']}, regulation='{pack}'" if pack in installed else pack


def _not_entitled(regulation: str, entitled: list) -> dict:
    """The answer for a regulation outside the account's plan (scan settings `entitled_packs`, engine D-033). The
    dashboard enforces it too; this check only tells the user early. o3 review of M-Core R3, 3b: the plan concerns the
    assessment and does not decide whether the law applies."""
    from core.packs import installed_packs, manifest
    installed = installed_packs()
    title = manifest(regulation)["title"] if regulation in installed else regulation
    names = [manifest(p)["title"] if p in installed else p for p in sorted(entitled)]
    return {
        "error": (
            f"The assessment of the {title} is not included in your plan. This does not determine whether that "
            "regulation applies to your organisation."
        ),
        "status": "PACK_NOT_ENTITLED",
        "details": f"Assessments included in your plan: {'; '.join(names) or 'none'}.",
        "not_in_plan": regulation,
    }


def _entitled(saas_settings, regulation: str) -> bool:
    """D-033: scan settings without `entitled_packs` cover the EU AI Act only; with it, the listed packs."""
    from core.packs import DEFAULT_PACK
    entitled = (saas_settings or {}).get("entitled_packs") if isinstance(saas_settings, dict) else None
    if not isinstance(entitled, list):
        return regulation == DEFAULT_PACK
    return regulation in entitled


def _apply_saas_scan_settings(ctx, config, project_path: str, tool: str, regulation: str = "eu-ai-act",
                              entitled_out: list | None = None) -> str:
    """Dashboard settings (roles / risk / applicability / wizard answers) onto the scan context when connected —
    cl_scan_all and, since acceptance run E (2026-10-08), cl_scan, which ignored them.

    Returns "applied", "unavailable" (connected, but the settings could not be fetched), "not_connected", or
    "not_entitled" (the settings' `entitled_packs` do not include the regulation; nothing is applied; the listed
    packs are added to `entitled_out`)."""
    if not config.saas_api_key:
        return "not_connected"
    saas_settings = _fetch_saas_scan_settings(config, project_path)
    if not saas_settings:
        logger.warning("%s — dashboard settings unavailable; scanning without them", tool)
        return "unavailable"
    if not _entitled(saas_settings, regulation):
        logger.warning("%s — %s is not in the plan (entitled_packs)", tool, regulation)
        if entitled_out is not None:
            entitled_out.extend(saas_settings.get("entitled_packs") or [])
        return "not_entitled"
    scope = ctx.compliance_answers.get("_scope", {})
    _apply_saas_settings_to_scope(scope, saas_settings)
    ctx.compliance_answers["_scope"] = scope
    # The dashboard's class is SaaS-confirmed: the modules read it from the context (high-risk-only checks of Arts.
    # 22-24 and the record gates), which was built from the AI's answers before the settings arrived (engine R2-4
    # XD-009 / Q-050, founder D-026, 2026-12-08).
    if scope.get("risk_classification") and saas_settings.get("riskClassification"):
        ctx.risk_classification = scope["risk_classification"]
        ctx.risk_classification_confidence = scope.get("risk_classification_confidence", "high")
    # §AT.19 Phase 2 (2026-05-13) — wizard answers override AI's
    # non-deterministic scope answers. Wizard is the single source
    # of truth for scope fields the user explicitly answered;
    # AI variance on those fields is structurally eliminated.
    # Free tier / unanswered fields fall back to AI's value.
    wizard_answers = saas_settings.get("wizard_answers")
    if wizard_answers:
        _apply_wizard_overrides_to_answers(ctx.compliance_answers, wizard_answers)
        logger.info(
            "%s — wizard overrides applied: %d fields",
            tool, sum(1 for v in wizard_answers.values() if v is not None),
        )
    logger.info(
        "%s — SaaS settings applied: roles=%s, risk=%s",
        tool, saas_settings.get("roles"), saas_settings.get("riskClassification"),
    )
    return "applied"


def _apply_saas_settings_to_scope(scope: dict, saas_settings: dict) -> dict:
    """Merge SaaS scan-settings into the scanner's _scope dict.

    Pure function — extracted from cl_scan_all so it can be unit-tested
    without HTTP mocking. Mutates scope in place AND returns it.

    Sets:
      - _saas_settings_active = True
      - is_provider / is_deployer / is_authorised_representative /
        is_importer / is_distributor (booleans)
      - is_product_manufacturer (boolean, v3 C10 2026-06-14)
      - risk_classification / risk_classification_confidence (when
        SaaS supplies a non-empty riskClassification)

    Three response shapes supported:

      v3 (2026-06-14): top-level effective flags are pre-computed
          server-side via effectiveV3(identity AND high-risk). The
          new is_product_manufacturer key surfaces the Art 25(3)
          identity override. wizard_answers payload exposes both
          layers separately (identity keys + isHighRisk* keys) so
          downstream override logic (_apply_wizard_overrides_to_answers)
          can target either.
      Modern (R5-F2 2026-04-27): response includes pre-computed
          effective flags (`is_provider`, `is_deployer`, etc.) but
          derived from F11 OR-reconciliation (roles[] OR wizard
          boolean). Null = user has not confirmed → leave AI scope
          alone. v3 is a superset of modern; scanner treats them
          identically for the 5 legacy keys.
      Legacy: response only has roles[] + riskClassification.
          Fall back to the original roles[]-only derivation
          (False when role missing) so older SaaS deployments
          keep working until upgrade.

    Detection: presence of any `is_<role>` key in the response means
    the server is the modern/v3 shape. The 5 legacy keys ship together;
    v3 adds is_product_manufacturer alongside them.
    """
    scope["_saas_settings_active"] = True
    roles = saas_settings.get("roles") or []

    role_flag_keys = {
        "is_provider": "provider",
        "is_deployer": "deployer",
        "is_importer": "importer",
        "is_distributor": "distributor",
        "is_authorised_representative": "authorised_representative",
    }
    has_effective = any(k in saas_settings for k in role_flag_keys)

    for scope_key, role_str in role_flag_keys.items():
        if has_effective:
            # Modern/v3 SaaS: honor server-computed effective flag.
            # null → don't override (let AI-supplied value stand).
            eff = saas_settings.get(scope_key)
            if eff is not None:
                scope[scope_key] = bool(eff)
        else:
            # Legacy SaaS: roles[]-only derivation (pre-R5-F2 behaviour).
            scope[scope_key] = role_str in roles

    # v3 C10 (2026-06-14) — is_product_manufacturer extraction. Pure
    # identity field (no high-risk follow-up; Art 25(3) makes PM a
    # provider for all integrated AI regardless of risk). Three-state
    # passthrough: bool(eff) when SaaS sent true/false; absent when
    # SaaS omitted (legacy shape) or sent null.
    pm = saas_settings.get("is_product_manufacturer")
    if pm is not None:
        scope["is_product_manufacturer"] = bool(pm)

    risk = saas_settings.get("riskClassification")
    if risk:
        scope["risk_classification"] = risk
        scope["risk_classification_confidence"] = "high"

    # ── Phase 2 §B (2026-04-29) ──────────────────────────────────────
    # SaaS Applicability Engine output. The new 6 keys carry the
    # SaaS-computed applicable lists + questionnaire + enforcement +
    # tier + engine version. Scanner uses these directly INSTEAD of
    # re-deriving locally — see compute_applicable_articles() three-
    # state semantics: key absent → legacy local fallback; key=None
    # → free-tier "all 44 / all 247"; key=list → exactly that set.
    #
    # Key presence detection: Phase 2 SaaS always emits all 6 keys
    # (even with null values for free tier). Legacy SaaS emits NONE
    # of them. The check `"applicable_articles" in saas_settings` is
    # therefore the version flag — present means Phase 2-aware
    # response, absent means legacy. Each key is then propagated to
    # scope with its appropriate default.
    is_phase2_response = "applicable_articles" in saas_settings
    if is_phase2_response:
        scope["_applicable_articles_from_saas"] = saas_settings.get(
            "applicable_articles"
        )
        scope["_applicable_obligations_from_saas"] = saas_settings.get(
            "applicable_obligations"
        )
        scope["_saas_questionnaire"] = saas_settings.get("questionnaire")
        # Spec §B legal-safe: enforcement_mode default is "lenient" —
        # never silently escalate to "strict" on a missing field.
        scope["_saas_enforcement_mode"] = (
            saas_settings.get("enforcement_mode") or "lenient"
        )
        tier = saas_settings.get("tier_at_scan") or "free"
        scope["_saas_tier_at_scan"] = tier
        scope["_saas_engine_version"] = saas_settings.get("_engine_version")
        # Phase 5 Task 15 — cache tier for cross-tool upgrade-hint footer.
        # Stash on scope; the calling tool persists it to disk if it has
        # access to project_path (kept here as a string so multiple tools
        # in the same call chain don't all write the same cache).
        scope["_tier_to_cache"] = tier
    else:
        # Legacy SaaS (pre-Phase 2 deployment) — set the same keys to
        # safe defaults so downstream code can detect the absence-of-
        # narrowing without `key in scope` checks. Critical: enforcement
        # MUST default to "lenient" for legacy — this is the rule that
        # protects existing customers from getting strict gates applied
        # the day Phase 2 ships.
        scope["_saas_enforcement_mode"] = "lenient"
    return scope


# §AT.19 Phase 2 (2026-05-13) — wizard answers override AI scope answers.
#
# Bug 2 root cause: AI's `compliance_answers` for scope questions
# (`is_gpai_model`, `is_annex_i_product`, `is_importer`, etc.) is
# non-deterministic. Same code, different runs → different answers →
# ±20-50% finding count variance for real paid users (kisum's daily
# routine had this masked by prompt-pinning but real users don't).
#
# Phase 2 fix: when SaaS sends `wizard_answers` in scan-settings response,
# scanner overrides AI's answers for scope fields with the wizard's
# authoritative values BEFORE `run_gate` validation. Wizard is the single
# source of truth for SCOPE; AI is authoritative only for EVIDENCE.
#
# Free tier (no wizard_answers) → no override → AI variance persists.
# This is the Phase 2 §B legal-asymmetry sentinel: legal-safety requires
# free users to "see everything", so we don't constrain their scope
# answers either.
#
# Hybrid/human article functionality (HG hints, evidence upload, git-path
# resolution, AI guidance — all in scanner/core/obligation_engine.py:189
# + scanner/core/evidence.py:276) is OBLIGATION-LEVEL, not SCOPE-level.
# Wizard overrides touch only `compliance_answers` scope fields, never
# the obligation JSON registry or evidence pipeline. Pinned by
# tests/test_wizard_overrides.py::TestWizardOverridesDoNotBreakHybridHuman.

# Map: wizard answer key → list of (article_key, scanner_field_name) pairs
# to override when the wizard has answered. Per-wizard-field mappings are
# centralised here (scanner-side) because the scanner-side schema is the
# authority for what fields exist in compliance_answers.
#
# Inverse fields (e.g. is_third_country_provider = !euEstablished) are
# handled separately below — they need polarity flip not direct copy.
_WIZARD_TO_SCANNER_FIELDS: dict = {
    "isAnnexIProduct": [
        ("art8", "is_annex_i_product"),
        ("art11", "is_annex_i_product"),
    ],
    # "Is it a general-purpose AI model" — not "is this organisation its provider", which needs the role for the model
    # (_apply_wizard_overrides_to_answers; engine R2-4 XD-307 / Q-047, founder D-026, 2026-12-08).
    "isGpai": [
        ("art51", "is_gpai_model"),
    ],
    # Importer / distributor, the authorised representative and the Art. 50(3) answer are derived in
    # _apply_wizard_overrides_to_answers (engine R2-4 Q-050, Q-055, Q-044).
    "isOpenSource": [
        ("_scope", "is_open_source"),
    ],
    # Template-gap task (2026-10-04): ART10-OBL-6 (Art. 10(6)) applies only to systems developed without
    # training techniques; skipped when art10.uses_model_training is true.
    "usesTrainingData": [
        ("art10", "uses_model_training"),
    ],
    "isMilitaryDefense": [
        ("_scope", "is_military_defense"),
    ],
    "isResearchOnly": [
        ("_scope", "is_research_only"),
    ],
    "territorialScopeApplies": [
        ("_scope", "territorial_scope_applies"),
    ],
    # 2026-12-07 (engine REVIEW-QUEUE Q-008): the Art. 3(1) definition answer and the general-purpose AI model's own
    # scope answers, so the scanner applies the same model track as the dashboard (protocol._scope_gate).
    "meetsAi3SystemDefinition": [
        ("_scope", "is_ai_system"),
    ],
    "gpaiTerritorialScopeApplies": [
        ("_scope", "gpai_territorial_scope_applies"),
    ],
    "gpaiResearchOnly": [
        ("_scope", "gpai_research_only"),
    ],
    "euEstablished": [
        ("art22", "is_eu_established_provider"),
    ],
    # §AT.19 Phase 2f (2026-05-13) — hasArt25Responsibilities REMOVED
    # from mapping. The wizard question covers Art.25(1)(supplier),
    # Art.25(2), Art.25(3)(safety component), Art.25(4)(component
    # supplier) — a BROAD union. Scanner field
    # `is_safety_component_annex_i` only matches Art.25(3) specifically.
    # Conflating broad "any Art.25" with narrow "safety component" was
    # misleading. Only 1 obligation (ART25-CLS-3) cascades on this
    # field; AI variance impact is minimal. Let AI answer naturally.
    #
    # If we add a wizard question specifically about Art.25(3) in
    # future, restore the mapping here.
    # §AT.19 Phase 2c (2026-05-13) — wizard expansion +2 questions
    # Arts. 53(2), 54(6) and 55 read the systemic-risk answer of their own article (engine R2-4 Q-051, 2026-12-08);
    # Art. 52 follows the Art. 51(1) grounds instead (gpaiSystemicRiskGrounds below; o3 output AF, C2).
    "isGpaiWithSystemicRisk": [
        ("_scope", "is_gpai_with_systemic_risk"),
        ("art53", "has_systemic_risk"),
        ("art54", "has_systemic_risk"),
        ("art55", "has_systemic_risk"),
    ],
    # Art. 25(3)(a) / (b): the dashboard's conclusion on the product manufacturer (engine R2-4 C12, Q-054).
    "consideredProviderArt25_3": [("art25", "considered_provider_art25_3")],
    # Art. 53(2) / 54(6): the open-source model exception (engine R2-4 Q-051).
    "gpaiOpenSourceException": [
        ("art53", "is_open_source_gpai"),
        ("art54", "is_open_source_gpai"),
    ],
    # Art. 50(1), (2), (4): the dashboard's answers decide on a connected scan (engine R2-4 Q-044, 2026-12-08).
    "interactsWithNaturalPersons": [
        ("art50", "is_chatbot_or_interactive_ai"),
    ],
    "generatesSyntheticContent": [
        ("art50", "is_generating_synthetic_content"),
    ],
    "deploysDeepFake": [
        ("art50", "is_deep_fake_system"),
    ],
    "publishesAiGeneratedPublicInterestText": [
        ("art50", "publishes_public_interest_text"),
    ],
    "claimsArt63Exception": [
        ("_scope", "claims_art6_3_exception"),
        # ART49-OBL-2 cascades on this. Scanner JSON's context_skip_field
        # is "claims_art6_3_exception" (snake_case, art6_3 not art63).
        ("art49", "claims_art6_3_exception"),
    ],
}


def _overall_verdict(levels: list, failed_articles: list) -> str:
    """Worst-case summary of the per-article levels. Nothing assessed (every article not_applicable) is
    "not_applicable"; compliant with some not_applicable and nothing undecided is "compliant" (acceptance round 2,
    2026-10-09 — both fell to "unable_to_determine")."""
    if "non_compliant" in levels:
        return "non_compliant"
    if failed_articles:
        # Permanent AI-call failure on at least one article → partial coverage, never green-with-gaps.
        return "partial"
    if "partial" in levels:
        return "partial"
    assessed = [lv for lv in levels if lv != "not_applicable"]
    if not assessed:
        return "not_applicable"
    if all(lv == "compliant" for lv in assessed):
        return "compliant"
    return "unable_to_determine"


_SCAN_LEVELS = ("non_compliant", "partial", "unable_to_determine", "not_applicable", "compliant")
_FINDINGS_UNIT = "findings (one per obligation)"
_SCAN_TOTALS_EXPLANATION = (
    "Three counts of the same scan — say which one you quote. "
    "articles_by_ai_assessment counts ARTICLES by their overall result. The two findings rows count individual "
    "obligations (one finding per obligation). findings_by_ai_assessment is the AI's own assessment in this scan. "
    "findings_as_recorded_on_dashboard is what cl_sync records: a verdict detected from the code is recorded as it "
    "is; for an obligation that needs human judgment the AI's verdict is a hypothesis, and the dashboard holds the "
    "finding as 'needs review' until a person confirms it in Human Gates or attaches evidence. The dashboard's "
    "Non-Compliant and Compliant numbers are this third count, limited to the obligations of the configured role "
    "and updated by Human Gates answers and evidence."
)


def _one_finding_per_obligation(findings_by_article: dict) -> list:
    """Every obligation once, as the dashboard stores a scan: a module may also report another article's obligation
    (the Art. 12 module reports ART19-OBL-1b / -2 and ART26-OBL-6); the finding of the obligation's own article wins,
    otherwise the first one reported (the dashboard applies the same rule). Findings without an obligation id are
    all kept. findings_by_article: {article number: [{obligation_id, level, ...}]} — not modified."""
    chosen: dict = {}
    others: list = []
    for article, findings in findings_by_article.items():
        for f in findings:
            oid = f.get("obligation_id") or ""
            parsed = parse_finding_id(oid)
            if not parsed:
                others.append(f)
                continue
            own = parsed["number"] == int(article)
            if oid not in chosen or (own and not chosen[oid][0]):
                chosen[oid] = (own, f)
    return [f for _, f in chosen.values()] + others


def _scan_totals(overall_by_article: dict, findings_by_article: dict) -> dict:
    """Totals of a cl_scan_all run, each with its unit. A real scan (2026-10-10) was reported in the terminal as
    "15 articles non-compliant" and shown on the dashboard as "Non-Compliant 2 of 145 findings": the first counts
    articles by the AI's assessment (34 findings), the second counts findings after cl_sync's post-process, which
    holds the AI's verdict on a human-judgment obligation as "needs review". Nothing in the response said so.

    overall_by_article: {article number: overall level}. findings_by_article: {article number: [{obligation_id,
    level, ...}]} — not modified."""
    def by_level(levels):
        return {level: sum(1 for lv in levels if lv == level) for level in _SCAN_LEVELS}

    overall_levels = list(overall_by_article.values())
    findings = _one_finding_per_obligation(findings_by_article)
    ai_levels = [f.get("level") for f in findings]

    recorded = {"non_compliant": 0, "needs_review": 0, "not_applicable": 0, "compliant": 0}
    if findings:
        # Same rewrite cl_sync applies before uploading; on copies.
        for f in _apply_approach_b_post_process([dict(f) for f in findings]):
            level = f.get("level")
            # The dashboard records "partial" (and anything it does not know) as needs review.
            recorded[level if level in ("non_compliant", "not_applicable", "compliant") else "needs_review"] += 1

    return {
        "explanation": _SCAN_TOTALS_EXPLANATION,
        "articles_by_ai_assessment": {"unit": "articles", "total": len(overall_levels), **by_level(overall_levels)},
        "findings_by_ai_assessment": {"unit": _FINDINGS_UNIT, "total": len(ai_levels), **by_level(ai_levels)},
        "findings_as_recorded_on_dashboard": {"unit": _FINDINGS_UNIT, "total": sum(recorded.values()), **recorded},
    }


def _apply_approach_b_post_process(findings: list) -> list:
    """§AT.19 Phase 2d (2026-05-13) — Approach (b) post-process.

    Hybrid obligations (`automation_level == "partial"`) should NOT
    consume AI's compliance answers to determine COMPLIANT/NC status,
    because:
      1. AI judgment on legal-interpretation half is non-deterministic
         (Bug 2 root cause for the 176 hybrid obligations).
      2. HG attestation flow (cl_update_finding + SaaS HG wizard) is
         the legally-correct completion path — user must explicitly
         affirm with evidence.

    Per-obligation logic:
      - Look up obligation's automation_level via obligation_lookup.
      - If level == "partial", rewrite the finding to UTD + HG hint.
      - If level == "full" or "manual" or unknown → leave finding as-is.
        (full = AI is authoritative for code detection;
         manual = already emits UTD+HG via gap_findings.)

    Mutates findings list IN PLACE and also returns it (caller convenience).

    Pinned by tests/test_approach_b_post_process.py.
    """
    from core.obligation_lookup import lookup_obligation
    HG_HINT = (
        "Complete this Human Gate at "
        "https://compliancelint.dev/dashboard → Human Gates "
        "(your dashboard renders this as a clickable link). "
        "Or in your MCP IDE, ask your AI: "
        "\"Update compliance for {obl_id} — I have evidence at <path>\" "
        "(your AI calls cl_update_finding under the hood)."
    )
    for f in findings:
        if not isinstance(f, dict):
            continue
        oid = f.get("obligation_id", "")
        if not oid:
            continue
        row = lookup_obligation(oid)
        if not row:
            continue
        auto = row.get("automation_assessment", {}) or {}
        level = auto.get("level", "")
        # Manual obligations too (acceptance round 2, 2026-10-09): modules such as Art. 82 map the AI's answer to
        # COMPLIANT / NON_COMPLIANT, so a manual duty read NON_COMPLIANT before any human answered.
        if level not in ("partial", "manual"):
            continue
        # A manual obligation is reset only when a module mapped the AI's answer to a verdict; the gap finding
        # (already UNABLE_TO_DETERMINE + Human Gates hint) stays as emitted.
        if level == "manual" and f.get("level") not in ("compliant", "non_compliant"):
            continue
        # §AT.19 root cause fix (2026-05-14) — preserve NOT_APPLICABLE
        # emitted by scanner modules. NA is a deterministic
        # context-driven decision (module's context_skip_field /
        # prerequisites matched the user's profile), not AI variance.
        # Rewriting it to UTD made non-high-risk providers see Art
        # 41/43/47/49/60/61/71/72/73/82/86/111 as "needs Human Gate"
        # when they should stay NA.
        #
        # Variance-elimination intent preserved for C/NC/UTD where AI
        # judgment legitimately fluctuates between scans.
        if f.get("level") == "not_applicable":
            continue
        # Rewrite to UTD + HG hint. Preserve original obligation_id +
        # source_quote + article (already part of f). Replace level,
        # description, human_gate_hint.
        # A detected prohibition (Art. 5) stays amber, but the AI's detection
        # text is kept — founder decision C2 (2026-10-02).
        detection = ""
        if f.get("level") == "non_compliant" and row.get("deontic_type") == "prohibition":
            detection = f"AI detection: {f.get('description', '')} "
        f["level"] = "unable_to_determine"
        if level == "manual":
            f["description"] = (
                f"[COVERAGE GAP — manual] {row.get('source', oid)}: {detection}"
                f"This obligation requires human judgment. {auto.get('human_judgment_needed') or ''}"
            ).strip()
            f["human_gate_hint"] = HG_HINT.replace("{obl_id}", oid)
            f["confidence"] = "low"
            continue
        f["description"] = (
            f"[HYBRID — needs Human Gates attestation] {row.get('source', oid)}: "
            f"{detection}"
            f"This obligation requires both code-level evidence AND human "
            f"legal-interpretation judgment. AI cannot determine compliance "
            f"unilaterally. Provide evidence + attestation via "
            f"cl_update_finding('{oid}', 'provide_evidence', ...) "
            f"in your MCP IDE, or the SaaS Human Gates wizard."
        )
        f["human_gate_hint"] = HG_HINT.replace("{obl_id}", oid)
        # Clear stale C/NC confidence — UTD means "we don't know".
        f["confidence"] = "low"
    return findings


def _apply_wizard_overrides_to_answers(
    compliance_answers: dict, wizard_answers: dict | None,
) -> dict:
    """Override AI's scope answers with wizard truth.

    Mutates compliance_answers in place AND returns it. For each wizard
    field that has a non-null answer, writes the value to every
    (article, field) mapping listed in `_WIZARD_TO_SCANNER_FIELDS`.

    Inverse semantics handled inline (currently: euEstablished →
    is_third_country_provider on art54). Add more inverse cases below
    if future wizard fields need polarity flip.

    Free tier path: when `wizard_answers` is None or empty, this is a
    no-op — AI's scope answers stand. Preserves Phase 2 §B legal-
    asymmetry sentinel.

    Per-field null in wizard means "user did not answer" → leave AI's
    value. This is intentional: wizard is authoritative ONLY for fields
    the user explicitly answered.

    Idempotent: calling twice with the same wizard payload produces the
    same result.

    §AT.19 Phase 2f (2026-05-13) — defensive shape check: if an article
    key in compliance_answers is not a dict (data corruption from AI
    sending a string), the value is overwritten with a fresh dict
    containing the override. Without this guard, override would raise
    TypeError on non-dict values. Trade-off: silently overwriting may
    lose AI's prior intent for that article, but the only call path
    is post-validation_gate which already coerces dict shapes.
    """
    if not wizard_answers:
        return compliance_answers

    def _safe_subdict(art_key: str) -> dict:
        """Get-or-create an article subdict. Replaces non-dict values
        defensively (Phase 2f)."""
        existing = compliance_answers.get(art_key)
        if not isinstance(existing, dict):
            compliance_answers[art_key] = {}
        return compliance_answers[art_key]

    # Standard direct-copy overrides.
    for wizard_key, mappings in _WIZARD_TO_SCANNER_FIELDS.items():
        val = wizard_answers.get(wizard_key)
        if val is None:
            continue
        for art_key, field_name in mappings:
            article_dict = _safe_subdict(art_key)
            article_dict[field_name] = bool(val)

    # Art. 51(1) grounds, a list: "high_impact_capabilities" (point (a)), "commission_designation" (point (b));
    # [] = neither. Art. 52(1) / (2) and 52(5) are decided from them (o3 output AF, C2, 2026-12-09).
    grounds = wizard_answers.get("gpaiSystemicRiskGrounds")
    if isinstance(grounds, list):
        _safe_subdict("art52")["systemic_risk_grounds"] = [
            g for g in grounds if g in ("high_impact_capabilities", "commission_designation")
        ]

    role = wizard_answers.get("gpaiRole")
    is_gpai = wizard_answers.get("isGpai")

    # Provider of the general-purpose AI model: the model answer AND the organisation's role for it (engine R2-4
    # XD-307 / Q-047, founder D-026, 2026-12-08).
    if is_gpai is False or role in ("none", "authorised_representative"):
        _safe_subdict("_scope")["is_gpai_provider"] = False
    elif is_gpai is True and role == "provider":
        _safe_subdict("_scope")["is_gpai_provider"] = True

    # Art. 54(1): providers "established in third countries". euEstablished is the organisation's own establishment, so
    # it answers the question only when the organisation is the model's provider (engine R2-4 Q-048).
    eu = wizard_answers.get("euEstablished")
    if eu is not None and is_gpai is True and role == "provider":
        _safe_subdict("art54")["is_third_country_provider"] = not bool(eu)

    # Authorised representative (Art. 3(5): "a written mandate from a provider of an AI system or a general-purpose AI
    # model"). The dashboard asks the role for the AI system (an Art. 22 mandate) and the role for the model (an Art.
    # 54 mandate) apart; the scanner's answer covers both, so it is yes when either is yes and no only when both are
    # no (engine R2-4 Q-055, founder D-026). Otherwise the AI's answer stands.
    system_ar = wizard_answers.get("isAuthorisedRepresentative")
    model_ar = None if role is None else role == "authorised_representative"
    if system_ar is True or model_ar is True:
        _safe_subdict("_scope")["is_authorised_representative"] = True
    elif system_ar is False and model_ar is False:
        _safe_subdict("_scope")["is_authorised_representative"] = False

    # Importer / distributor of a HIGH-RISK system: the identity answer and the high-risk follow-up together, as the
    # dashboard's effective flag (Art. 23(1) "Before placing a high-risk AI system on the market, importers ..."; engine
    # R2-4 Q-050).
    for identity_key, high_risk_key, article, field in (
        ("isImporter", "isHighRiskImporter", "art23", "is_importer"),
        ("isDistributor", "isHighRiskDistributor", "art24", "is_distributor"),
    ):
        identity, high_risk = wizard_answers.get(identity_key), wizard_answers.get(high_risk_key)
        effective = False if (identity is False or high_risk is False) else (True if identity and high_risk else None)
        if effective is not None:
            _safe_subdict("_scope")[field] = effective
            _safe_subdict(article)[field] = effective

    # Art. 12(3) / 14(5): is_biometric_system means Annex III point 1(a), remote biometric identification — the use
    # case, not the whole area of point 1 (engine R2-4 Q-046).
    use_cases = wizard_answers.get("annexIIIUseCases")
    if isinstance(use_cases, list):
        _safe_subdict("_scope")["is_biometric_system"] = "pt1_a" in use_cases

    # Art. 50(3): the deployer's own answer decides, not the Annex III category (engine R2-4 XD-308 / Q-045). One
    # dashboard answer covers both scanner fields: no -> both no; yes -> the AI's answers stand when one of them is
    # yes, otherwise both are left open (which of the two it is was not asked).
    art50_3 = wizard_answers.get("deploysEmotionRecognitionOrBiometricCategorisation")
    if art50_3 is not None:
        art50 = _safe_subdict("art50")
        fields = ("is_emotion_recognition_system", "is_biometric_categorization_system")
        if art50_3 is False:
            for f in fields:
                art50[f] = False
        elif not any(art50.get(f) is True for f in fields):
            for f in fields:
                art50[f] = None

    return compliance_answers


def _check_paid_completion_gate(ctx, project_path: str):
    """Phase 4 Task 12b — Evidence completeness gate (post-2026-04-29).

    Reads `_scope._saas_questionnaire` + `_scope._saas_enforcement_mode`
    (already populated by `_apply_saas_settings_to_scope`), loads
    on-disk evidence counts via `load_state`, and delegates to the pure
    `enforce_paid_completion` function. Returns:

        None       — proceed with scan (ok / lenient / no questionnaire
                     / state-load failure → safe fallback to proceed)
        str (JSON) — early-return shape with status, prompt_to_user,
                     auto_action_on_yes="cl_sync",
                     then_continue="cl_scan_all", pending_obligations.

    Spec safe-fallback rule (§B): infrastructure failures during the
    state read MUST NOT block the scan. Hiding obligations is 100x
    worse than over-reporting; same applies to over-blocking.
    """
    scope = ctx.compliance_answers.get("_scope", {}) if ctx else {}
    questionnaire = scope.get("_saas_questionnaire")
    if not questionnaire:
        return None

    enforcement_mode = scope.get("_saas_enforcement_mode") or "lenient"

    # B1 self-audit follow-up 2026-04-30 — read per-OID answers from
    # ctx.compliance_answers._oid_answers if AI client filled it. None
    # means legacy AI client → skip answer check (evidence-only legacy
    # behavior, no regression).
    oid_answers = ctx.compliance_answers.get("_oid_answers") if ctx else None
    if oid_answers is not None and not isinstance(oid_answers, dict):
        # Defensive — corrupted shape, treat as None
        oid_answers = None

    from core.state import load_state
    from core.enforce_paid_completion import (
        enforce_paid_completion,
        evidence_counts_from_state,
    )

    # Distinguish two failure modes (B4 self-audit follow-up 2026-04-30):
    #   1. "No articles dir" — load_state internally returns empty state
    #      (no exception). This is legitimate zero state for never-scanned
    #      projects; gate runs with empty counts. No warning.
    #   2. "Articles dir EXISTS but read fails" — listdir raises (perm
    #      denied / disk error / corruption). load_state's per-file
    #      try/except can't shield this; it bubbles to here.
    #
    # The 2nd path used to log at WARNING + return None silently. Customers
    # who shipped under "strict mode" would have their gate bypassed
    # without any visible signal in scan output — regulator audit risk.
    # Fix: log at ERROR with traceback AND mutate scope so cl_scan_all
    # surfaces the warning to the user. Still proceed (legal-asymmetry
    # safe — over-blocking is also a harm).
    try:
        state = load_state(project_path)
        evidence_counts = evidence_counts_from_state(state)
    except Exception as e:
        logger.error(
            "paid completion gate: state load failed (%s: %s) — gate "
            "would silently bypass without surfacing. Articles dir "
            "likely corrupted or unreadable. cl_scan_all will surface "
            "to user via _paid_gate_state_load_warning in scope.",
            type(e).__name__,
            e,
            exc_info=True,
        )
        scope["_paid_gate_state_load_warning"] = (
            f"Paid completion gate could not read evidence state "
            f"({type(e).__name__}: {e}). Scan proceeded but the gate "
            f"was bypassed — strict-mode enforcement was effectively "
            f"disabled for this scan. Check filesystem permissions on "
            f".compliancelint/local/articles and re-run."
        )
        return None

    # Obligations that do not apply yet (obligation JSON `applicable_from`,
    # e.g. ART05-PRO-1ba/1bb until 2026-12-02) are not required.
    from core import application_dates
    from core.obligation_lookup import lookup_obligation
    applicable_from = {}
    for oid in questionnaire:
        row = lookup_obligation(oid)
        if row and row.get("applicable_from"):
            applicable_from[oid] = row["applicable_from"]

    result = enforce_paid_completion(
        questionnaire=questionnaire,
        evidence_counts=evidence_counts,
        enforcement_mode=enforcement_mode,
        oid_answers=oid_answers,
        applicable_from=applicable_from,
        today=application_dates._today(),
    )

    if result.warnings:
        for w in result.warnings:
            logger.info("paid completion gate (lenient): %s", w)

    if result.status == "ok":
        return None

    return json.dumps(
        {
            "status": result.status,
            "prompt_to_user": result.prompt_to_user,
            "auto_action_on_yes": result.auto_action_on_yes,
            "then_continue": result.then_continue,
            "pending_obligations": result.pending,
        }
    )


def _build_post_scan_hint(project_path: str, nc_count: int = 0, score_pct: int = -1) -> str:
    """Build contextual post-scan guidance.

    Returns a hint string to append to scan output. Empty string if no hint needed.

    Logic:
      - No API key → suggest cl_connect (one-time discovery)
      - Has API key + auto_sync → already handled, no hint
      - Has API key + manual sync → suggest cl_sync with value reason
        - First time (no previous sync): introduce the feature
        - Score changed or NC items found: recommend tracking progress
    """
    config = ProjectConfig.load(project_path)

    # Auto-sync users: already syncing, no hint needed
    if config.saas_api_key and config.auto_sync:
        return ""

    # No API key: suggest connecting (discovery)
    if not config.saas_api_key:
        return (
            "\n\n--- Compliance Tracking ---\n"
            "Run cl_connect() to create your free dashboard.\n"
            "Then cl_sync() to save results. ComplianceLint never receives your code.\n"
            "Track compliance progress over time and generate audit-ready PDF reports."
        )

    # Has API key, manual sync mode: suggest sync with value reason
    # Check if they've synced before by looking for sync metadata
    from core import paths as cl_paths
    meta_path = cl_paths.metadata_file_str(project_path)
    has_synced = False
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            has_synced = bool(meta.get("last_sync_at"))
        except (json.JSONDecodeError, OSError):
            pass

    if not has_synced:
        # First time with API key but never synced
        return (
            "\n\n--- Compliance Tracking ---\n"
            "Run cl_sync() to save this scan to your dashboard.\n"
            "Each sync creates a timestamped snapshot — useful for tracking\n"
            "compliance progress and providing audit evidence."
        )

    if nc_count > 0:
        # Has NC items — recommend tracking the fix journey
        return (
            "\n\n--- Compliance Tracking ---\n"
            f"Found {nc_count} non-compliant items. After applying fixes,\n"
            "re-scan and run cl_sync() to record your improvement.\n"
            "Auditors value seeing the compliance progression over time."
        )

    # Fully compliant or no significant change — no hint
    return ""


# ── Unified Multi-Regulation API ──────────────────────────────────────────
#
# These are the canonical tools. The per-article tools below are kept as
# thin wrappers for backward compatibility but will be deprecated.

@mcp.tool()
def cl_scan(
    project_path: str,
    project_context: str = "",
    regulation: str = "eu-ai-act",
    articles: str = "all",
    ai_provider: str = "",
) -> str:
    """Scan a project for compliance with a regulation.

    Unified scanning entry point. Scans one or more articles from a regulation.

    **Requires `cl_connect` for full functionality** (free at compliancelint.dev).
    The 5 SaaS-side classification fields (detection_method, what_to_scan,
    rationale, confidence, human_judgment_needed) are fetched per-article
    from the SaaS endpoint at scan time. Without an api_key in
    ~/.compliancelint/config.json, scanning falls back to degraded mode:
    obligation list + automation `level` only — no detection logic,
    no scan messages. The scanner emits a one-time stderr notice in
    degraded mode telling the user to run `cl_connect`.

    Args:
        project_path: Absolute path to the project directory to scan.
        project_context: JSON string with AI-enriched project context.
            Call cl_analyze_project() first, read the codebase, then pass your answers.
        regulation: Which regulation to scan against. Currently supported:
            - "eu-ai-act" (default) — EU AI Act (Regulation (EU) 2024/1689, as amended by Regulation (EU) 2026/1744)
            Future: "gdpr", "nist-ai-rmf", etc.
        articles: Which articles to scan. Options:
            - "all" (default) — scan all articles (returns summary)
            - Single number: "12" — scan only Article 12
            - Comma-separated: "9,12,14" — scan multiple articles
            - JSON array: "[9, 12, 14]" — scan multiple articles
        ai_provider: Your FULL AI model identifier including version number
            (e.g. "Anthropic Claude Opus 4.6", "OpenAI GPT-4o", "Google Gemini 2.5 Pro").
            You MUST fill this with your exact model name and version — it is recorded in the
            compliance report for audit traceability. Do NOT abbreviate.
    """
    refusal = _pack_refusal(regulation)
    if refusal:
        return json.dumps({"error": refusal.pop("error"), **refusal})

    # Parse project context
    ctx = None
    if project_context:
        try:
            ctx = ProjectContext.from_json(project_context)
        except (json.JSONDecodeError, TypeError) as e:
            return dump_error(f"Invalid project_context JSON: {e}")

        # Dashboard settings, as cl_scan_all (acceptance run E, 2026-10-08: single-article scans ignored them).
        entitled: list = []
        if _apply_saas_scan_settings(ctx, ProjectConfig.load(project_path), project_path, "cl_scan", regulation,
                                     entitled) == "not_entitled":
            refusal = _not_entitled(regulation, entitled)
            return json.dumps({"error": refusal.pop("error"), **refusal})

        # ── Validation Gate for per-article scan ──
        from core.validation_gate import run_gate
        gate = run_gate(ctx.compliance_answers)
        if gate.coerce_log:
            logger.info("cl_scan — validation gate auto-fixed %d issues", len(gate.coerce_log))
            ctx.compliance_answers = gate.coerced_answers

        # Hard reject on validation failures (same as cl_scan_all)
        if gate.scope_errors:
            return json.dumps({
                "error": "Cannot scan: system classification is missing or incomplete in compliance_answers.",
                "scope_errors": gate.scope_errors,
                "fix": "Fill in risk_classification (e.g., 'high-risk' or 'limited-risk') in the _scope section of compliance_answers.",
            })
        # A single-article scan needs the requested articles' answers only (found on the production site,
        # 2026-10-21: cl_scan(articles="50") asked for Art. 4, 5, 6 and 111 too); "all" keeps the full check.
        _requested = _requested_article_keys(articles)
        if _requested is not None:
            gate.missing_articles = [a for a in gate.missing_articles if a in _requested]
            gate.invalid_articles = {k: v for k, v in gate.invalid_articles.items() if k in _requested}
            # all_valid was computed over every article — recompute it for the requested ones
            gate.all_valid = not gate.missing_articles and not gate.invalid_articles and not gate.scope_errors
        if gate.missing_articles:
            return json.dumps({
                "status": "needs_analysis_first",
                "for_user": (
                    f"I have answers for most articles but still need to check "
                    f"{len(gate.missing_articles)} more before I can finish the scan. "
                    f"Let me read a few more files to fill those in."
                ),
                "ai_instructions": (
                    f"Grep + Read the relevant codebase for the missing_articles "
                    f"and then re-call cl_scan with the complete template. For "
                    f"articles where evidence truly cannot be determined from "
                    f"code, set the field to null (UNABLE_TO_DETERMINE)."
                ),
                "missing_articles": sorted(gate.missing_articles),
            })
        if not gate.all_valid:
            return json.dumps({
                "status": "blocked_strict",
                "for_user": (
                    f"My answers for {len(gate.invalid_articles)} articles aren't in "
                    f"the format the scanner expects. Let me fix them and retry."
                ),
                "ai_instructions": (
                    "Format errors: boolean fields must be literal true, false, "
                    "or null — not strings like \"true\" or \"yes\". Fix the "
                    "listed entries and re-call cl_scan."
                ),
                "invalid_articles": gate.to_error_response()["errors"],
            })

    # Parse articles parameter
    if articles == "all":
        # Delegate to cl_scan_all logic
        return cl_scan_all(project_path, project_context, ai_provider=ai_provider)

    # Parse article numbers
    article_numbers = []
    try:
        # Try JSON array first: [9, 12, 14]
        parsed = json.loads(articles)
        if isinstance(parsed, list):
            article_numbers = [int(a) for a in parsed]
        elif isinstance(parsed, int):
            article_numbers = [parsed]
    except (json.JSONDecodeError, ValueError):
        # Try comma-separated: "9,12,14" or single: "12"
        for part in articles.split(","):
            part = part.strip()
            if part.isdigit():
                article_numbers.append(int(part))

    if not article_numbers:
        return json.dumps({
            "error": f"Invalid articles parameter: '{articles}'",
            "fix": "Use 'all', a single number (e.g. '12'), comma-separated (e.g. '9,12,14'), or JSON array (e.g. '[9,12,14]')",
        })

    # Save AI provider metadata if provided
    if ai_provider:
        from core.state import save_metadata
        save_metadata(project_path, ai_provider=ai_provider)

    # §AG.2 (2026-05-04) — Recital interpretive layer surfaced at the
    # top of cl_scan output. AI consumers reading findings benefit
    # from the same Recital grounding that cl_explain surfaces, keyed
    # by article number for quick lookup.
    from core.obligation_lookup import recitals_for_article as _recitals_for_article
    # v1.1.6 (2026-08-11) — Bug C fix: swap the full Layer 2 payload
    # (192 KB for Art 50 → total cl_scan hit 283 KB and blew past
    # Claude Code's ~25k-token MCP response cap) for the SUMMARY tier.
    # AI consumers get doc metadata (SHA256 + source_url + counts) in
    # the scan response and fetch verbatim atoms on demand via
    # cl_explain(obligation_id=..., limit=..., offset=...). Generic
    # tiering — no assumptions about any specific AI client's cap.
    from core.layer2_loader import (
        get_materials_summary_for_article as _l2_summary_for_article,
        get_atoms_for_obligation as _l2_atoms_for_obligation,
    )
    related_recitals_by_article: dict[str, list[dict]] = {}
    # Layer 2 SUMMARY (v1.1.6) — doc metadata + per-obligation atom
    # counts (~1 KB/article). Full atoms live in
    # cl_explain(obligation_id=...). Full payload was 192 KB/article
    # for Art 50 pre-1.1.6.
    interpretive_materials_by_article: dict[str, list[dict]] = {}
    for art_num in article_numbers:
        recs = _recitals_for_article(art_num)
        if recs:
            related_recitals_by_article[str(art_num)] = recs
        l2_summary = _l2_summary_for_article(art_num)
        if l2_summary:
            interpretive_materials_by_article[str(art_num)] = l2_summary

    # Single article → return full findings + post-scan hint
    if len(article_numbers) == 1:
        output = _scan_single_article(article_numbers[0], project_path, context=ctx, regulation=regulation)
        # Inject related_recitals into the single-article JSON so
        # consumers see the same shape regardless of how many articles
        # were requested. Defensive parse — if _scan_single_article
        # returned non-JSON for some reason, leave output unchanged.
        try:
            single_payload = json.loads(output)
            if isinstance(single_payload, dict):
                if related_recitals_by_article:
                    single_payload["related_recitals_by_article"] = related_recitals_by_article
                if interpretive_materials_by_article:
                    single_payload["interpretive_materials_by_article"] = interpretive_materials_by_article
                # The same totals as cl_scan_all, and the dashboard's current numbers when connected (series-2
                # recording, 2026-10-25, QA #34: without them the assistant told the user it could not give counts).
                single_payload["totals"] = _scan_totals(
                    {article_numbers[0]: single_payload.get("overall_level")},
                    {article_numbers[0]: [f for f in single_payload.get("findings") or [] if isinstance(f, dict)]},
                )
                _apply_dashboard_overlay(single_payload, _fetch_effective_status_from_saas(project_path))
                # v1.1.6 (2026-08-11) — Per-finding Layer 2 enrichment
                # replaces the old `interpretive_atoms[:3]` inline dump
                # (~3.5 KB × 8 findings = 28 KB) with just the count +
                # a deep-dive hint. AI consumers fetch verbatim atoms
                # via cl_explain(obligation_id=..., limit=10, offset=0).
                for finding in single_payload.get("findings", []) or []:
                    if not isinstance(finding, dict):
                        continue
                    oid = finding.get("obligation_id") or finding.get("obligationId")
                    if not oid or not isinstance(oid, str):
                        continue
                    atoms = _l2_atoms_for_obligation(oid)
                    if atoms:
                        finding["interpretive_atoms_total"] = len(atoms)
                        finding["interpretive_atoms_deep_dive"] = (
                            f"cl_explain(obligation_id='{oid}', "
                            f"limit=10, offset=0)"
                        )
                output = json.dumps(single_payload, indent=2, default=str)
        except json.JSONDecodeError:
            pass

        # v1.1.6 (2026-08-11 Bug D fix) — post-scan hints go into a
        # `_meta` field in the JSON, not as trailing markdown text.
        # Previously ended with "\n\n--- Results synced ---" or a
        # multi-line hint block, both of which broke naive
        # `json.loads(full_output)` in downstream consumers with an
        # "Extra data: line N column 1" error (JSON body + trailing
        # text). append_upgrade_hint() already merges into `_meta`,
        # so we co-locate our own sync/hint metadata there for a
        # single parseable JSON response.
        config = ProjectConfig.load(project_path)
        meta_extras: dict = {}
        if config.saas_api_key and config.auto_sync:
            try:
                sync_result = cl_sync(project_path)
                sync_data = json.loads(sync_result)
                if sync_data.get("status") == "synced":
                    meta_extras["sync_status"] = {
                        "status": "synced_to_dashboard",
                        "scan_id": sync_data.get("scan_id"),
                        "dashboard_url": sync_data.get("dashboard_url"),
                    }
            except Exception as e:
                logger.debug("Auto-sync after scan failed: %s", e)
        else:
            hint_text = _build_post_scan_hint(project_path)
            if hint_text.strip():
                meta_extras["post_scan_hint"] = hint_text.strip()
        if meta_extras:
            try:
                parsed = json.loads(output)
                if isinstance(parsed, dict):
                    existing_meta = parsed.get("_meta") or {}
                    if isinstance(existing_meta, dict):
                        existing_meta.update(meta_extras)
                        parsed["_meta"] = existing_meta
                    else:
                        parsed["_meta"] = meta_extras
                    output = json.dumps(parsed, indent=2, default=str)
            except json.JSONDecodeError:
                pass
        # B3 self-audit follow-up 2026-04-30 — single-article path
        # was silently bypassing the upgrade_hint wrap. The
        # multi-article path below DOES wrap. AST static contract
        # only verified "function calls append_upgrade_hint somewhere",
        # not "every return path wraps". This is the kind of
        # regression that motivated writing the runtime e2e tests.
        return append_upgrade_hint(output, "cl_scan", project_path=project_path)

    # Multiple articles → scan each, persist full results to state,
    # but return compact summaries to stay within MCP response limits.
    results = {}
    overall_for_totals: dict[int, str] = {}
    findings_for_totals: dict[int, list] = {}
    for art_num in article_numbers:
        # Full scan + persist to state.json (complete data saved locally)
        result_json = _scan_single_article(art_num, project_path, context=ctx, regulation=regulation)
        # Build compact summary for MCP response
        try:
            result_data = json.loads(result_json)
            findings = result_data.get("findings", [])
            overall = result_data.get("compliance_summary", {}).get("overall", "unknown")

            # Sort findings by severity, take top 5
            _level_order = {"non_compliant": 0, "partial": 1, "unable_to_determine": 2,
                            "not_applicable": 3, "compliant": 4}
            if isinstance(findings, list):
                sorted_f = sorted(findings, key=lambda f: _level_order.get(f.get("level", ""), 5))
                top = [
                    {"obligation_id": f.get("obligation_id", ""),
                     "level": f.get("level", ""),
                     "description": (f.get("description", "") or "")[:200]}
                    for f in sorted_f[:5]
                    if "[COVERAGE GAP" not in (f.get("description", "") or "")
                ]
            else:
                top = []

            results[f"article_{art_num}"] = {
                "overall": overall,
                "finding_count": len(findings) if isinstance(findings, list) else 0,
                "top_findings": top,
                "note": f"Full findings saved to state. Use cl_scan(articles=\"{art_num}\") for details.",
            }
            overall_for_totals[art_num] = overall
            findings_for_totals[art_num] = [f for f in findings if isinstance(f, dict)] if isinstance(findings, list) else []
        except json.JSONDecodeError:
            results[f"article_{art_num}"] = {"error": "Failed to parse scan result"}

    several_report = {
        "results_basis": RESULTS_BASIS_NOTICE,  # founder decision 2026-12-09
        "regulation": regulation,
        "articles_scanned": article_numbers,
        "totals": _scan_totals(overall_for_totals, findings_for_totals),
        "results": results,
        # §AG.2 — Recital interpretive layer keyed by article number
        # (same shape as cl_action_plan). Empty when no covered article
        # has mapped Recitals.
        "related_recitals_by_article": related_recitals_by_article,
        # Layer 2 SUMMARY tier (v1.1.6 2026-08-11) — doc metadata
        # (SHA256, source_url, publication_date, binding_nature) +
        # per-obligation atom counts. Verbatim atom text on demand via
        # cl_explain(obligation_id=..., limit=..., offset=...). Pilot
        # doc: EC Guidelines C(2026) 5054 final (304 Art 50 atoms).
        "interpretive_materials_by_article": interpretive_materials_by_article,
    }
    _apply_dashboard_overlay(several_report, _fetch_effective_status_from_saas(project_path))
    output = json.dumps(several_report, indent=2, default=str)

    # v1.1.6 (2026-08-11 Bug D fix) — same _meta migration as
    # single-article path above so downstream json.loads() gets a
    # single parseable JSON with no trailing text.
    config = ProjectConfig.load(project_path)
    meta_extras: dict = {}
    if config.saas_api_key and config.auto_sync:
        try:
            sync_result = cl_sync(project_path)
            sync_data = json.loads(sync_result)
            if sync_data.get("status") == "synced":
                meta_extras["sync_status"] = {
                    "status": "synced_to_dashboard",
                    "scan_id": sync_data.get("scan_id"),
                    "dashboard_url": sync_data.get("dashboard_url"),
                }
        except Exception as e:
            logger.debug("Auto-sync after scan failed: %s", e)
    else:
        hint_text = _build_post_scan_hint(project_path)
        if hint_text.strip():
            meta_extras["post_scan_hint"] = hint_text.strip()
    if meta_extras:
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict):
                existing_meta = parsed.get("_meta") or {}
                if isinstance(existing_meta, dict):
                    existing_meta.update(meta_extras)
                    parsed["_meta"] = existing_meta
                else:
                    parsed["_meta"] = meta_extras
                output = json.dumps(parsed, indent=2, default=str)
        except json.JSONDecodeError:
            pass

    return append_upgrade_hint(output, "cl_scan", project_path=project_path)


@mcp.tool()
def cl_explain(
    regulation: str = "eu-ai-act",
    article: int = 0,
    obligation_id: str = "",
    limit: int = 10,
    offset: int = 0,
) -> str:
    """Explain a regulation article — or deep-dive one obligation's
    Layer 2 interpretive atoms.

    Two modes:

    (1) Article mode — call with `article=N` (existing behaviour).
        Returns the article summary, verbatim Layer 1 obligations,
        related Recitals, and a SUMMARY tier of Layer 2 documents
        (doc metadata + per-obligation atom counts). Verbatim Layer 2
        atoms are NOT inlined — fetch on demand via mode (2).

    (2) Obligation deep-dive mode — call with `obligation_id="ART50-OBL-1"`.
        Returns paginated Layer 2 atoms for that specific obligation,
        each with verbatim_text + paragraph_ref + source PDF metadata.
        Use `limit` (default 10, max 20) and `offset` for pagination.

    v1.1.6 (2026-08-11 Bug C fix): swapped the full Layer 2 payload
    (~192 KB for Art 50) for the summary tier so responses fit inside
    any AI client's MCP cap (Claude Code ~25k tokens ≈ 100 KB).
    Verbatim atoms surface on demand via mode (2), 10 atoms at a time.

    Args:
        regulation: Which regulation (default: "eu-ai-act").
        article: Article number to explain (mode 1). Ignored when
            obligation_id is set.
        obligation_id: Obligation atom id (mode 2), e.g. "ART50-OBL-1".
            Mode selector: presence flips from article-mode to
            per-obligation deep-dive.
        limit: Mode 2 only — atoms per response (default 10, max 20).
        offset: Mode 2 only — starting atom index (0-based).
    """
    refusal = _pack_refusal(regulation)
    if refusal:
        return dump_error(refusal.pop("error"), **refusal)

    # Mode 2 — per-obligation deep dive. Takes priority when both
    # obligation_id and article are provided (obligation_id is more
    # specific).
    if obligation_id:
        from core.layer2_loader import get_atoms_for_obligation
        # Clamp limit to [1, 20] — 20 atoms × ~1160 bytes = ~24 KB,
        # a safe upper bound below Claude Code's ~25k-token MCP cap.
        try:
            n = int(limit)
        except (TypeError, ValueError):
            n = 10
        capped_limit = max(1, min(20, n))
        try:
            o = int(offset)
        except (TypeError, ValueError):
            o = 0
        capped_offset = max(0, o)

        all_atoms = get_atoms_for_obligation(obligation_id)
        total = len(all_atoms)
        page = all_atoms[capped_offset : capped_offset + capped_limit]
        has_more = (capped_offset + capped_limit) < total
        next_offset = capped_offset + capped_limit if has_more else None

        payload = {
            "mode": "obligation_deep_dive",
            "obligation_id": obligation_id,
            "atoms": page,
            "total_atoms": total,
            "offset": capped_offset,
            "limit": capped_limit,
            "has_more": has_more,
            "next_offset": next_offset,
            "disclaimer": (
                "Each atom's `verbatim_text` is quoted word for word from the "
                "published text named by `source_url` (checked against it; "
                "no-break spaces are written as spaces and footnote markers "
                "are left out). Cite "
                "using `doc_id` + `paragraph_ref` + `source_url` for "
                "hallucination-free provenance. Paginate remaining atoms "
                "by re-calling with offset=next_offset when has_more=true."
            ),
        }
        if total == 0:
            payload["fix"] = (
                f"No Layer 2 atoms attach to obligation_id='{obligation_id}'. "
                "Verify the id (case-insensitive) or call "
                "cl_explain(article=N) to see coverage counts per obligation."
            )
        return append_upgrade_hint(
            json.dumps(payload, indent=2, ensure_ascii=False),
            "cl_explain",
        )

    # Mode 1 — article summary.
    _ensure_module_loaded(article)
    if article in _modules:
        explanation = _modules[article].explain()
        # Q1 anti-hallucination enrichment: pull the article's verbatim
        # obligation atoms from the committed JSON + a direct EUR-Lex
        # URL + an explicit disclaimer telling the AI consumer the
        # prose summary fields are paraphrased and the verbatim law
        # text lives in `verbatim_obligations`. Without these fields,
        # an AI agent reading cl_explain output cannot distinguish our
        # summary from the regulation itself and may amplify paraphrase
        # drift across multiple AI hops.
        from core.obligation_lookup import (
            obligations_for_article,
            eur_lex_url_for_article,
            recitals_for_article,
        )
        payload = explanation.to_dict()
        payload["verbatim_obligations"] = obligations_for_article(article)
        payload["eur_lex_official_url"] = eur_lex_url_for_article(article)
        # §AD.5 — Recital interpretive layer (added 2026-05-04, see
        # feedback_recital_text_no_retype.md). Each Recital is verbatim
        # from docs/sources/eu-ai-act-2024-1689-en.pdf; LLMs never retype.
        # Per Kisum decision: full text inline (no links), customer's own
        # AI can interpret further.
        payload["related_recitals"] = recitals_for_article(article)
        # Layer 2 SUMMARY tier (v1.1.6 2026-08-11) — doc metadata +
        # per-obligation atom counts. Verbatim atoms on demand via
        # cl_explain(obligation_id=..., limit=..., offset=...). Full
        # payload was ~192 KB for Art 50 pre-1.1.6 (blew past MCP cap).
        from core.layer2_loader import get_materials_summary_for_article
        payload["interpretive_materials"] = get_materials_summary_for_article(article)
        payload["disclaimer"] = (
            "Prose fields (one_sentence, official_summary, recital, "
            "compliance_checklist_summary) are ComplianceLint's "
            "paraphrased summary, NOT verbatim regulation text. The "
            "verbatim EU AI Act text — character-for-character from "
            "EUR-Lex — is in the `verbatim_obligations` array (each "
            "entry's `source_quote` field) and in `related_recitals` "
            "(each entry's `source_quote`, drawn from the official "
            "Regulation (EU) 2024/1689 PDF via pdfplumber). "
            "Layer-2 interpretive materials from EU authorities "
            "(EC Guidelines etc.) are surfaced here in SUMMARY tier — "
            "doc metadata + per-obligation atom counts. Fetch verbatim "
            "atoms (with paragraph anchors + source SHA256) on demand "
            "via cl_explain(obligation_id='ART50-OBL-N', limit=10, "
            "offset=0). Use these arrays as ground truth when quoting "
            "the regulation; consult `eur_lex_official_url` for the "
            "canonical Act PDF."
        )
        return append_upgrade_hint(
            json.dumps(payload, indent=2, ensure_ascii=False),
            "cl_explain",
        )
    return append_upgrade_hint(
        json.dumps({
            "error": f"Article {article} explanation not yet available.",
            "fix": f"Available articles: {sorted(_modules.keys())}.",
        }),
        "cl_explain",
    )




def _build_ai_classification_guidance(
    results: dict,
    saas_configured: bool,
) -> dict | None:
    """Phase 3 (2026-05-21) — pure helper for cl_scan_all guidance block.

    Returns a guidance dict telling the IDE AI to follow up with
    per-obligation classification via cl_update_finding_batch (with
    ai_choose + ai_answer_why per item), OR None when guidance
    shouldn't surface (saas not configured, no candidate obligations).

    Walks the cl_scan_all `results` dict (`{"article_N": {...}}`) and
    extracts obligation_ids from non-NA findings. NA findings are
    skipped because applicability engine already determined they don't
    apply — per-obligation AI judgment on NA obligations is wasted work.

    Pure function (no side effects, no IO) so it's unit-testable in
    isolation without standing up the full cl_scan_all path.
    """
    if not saas_configured:
        # No cl_connect → no SaaS endpoint to land observations →
        # don't nudge the AI to do classification work that has
        # nowhere to go. Returns None so cl_scan_all omits the
        # guidance section entirely (graceful absence).
        return None

    candidate_obligation_ids: list[str] = []
    try:
        for _art_key, art_summary in results.items():
            if not isinstance(art_summary, dict):
                continue
            art_findings = art_summary.get("findings", [])
            if not isinstance(art_findings, list):
                continue
            for f in art_findings:
                if not isinstance(f, dict):
                    continue
                obl_id = f.get("obligation_id", "")
                if not obl_id:
                    continue
                # Skip pure NA findings — applicability engine has
                # already determined these obligations don't apply,
                # so per-obligation AI judgment is wasted work.
                level = (f.get("level") or "").lower()
                if level == "not_applicable":
                    continue
                candidate_obligation_ids.append(obl_id)
    except (AttributeError, TypeError) as e:
        # Defensive: a malformed result shouldn't blow up the
        # whole scan report. Log + return None to omit guidance.
        logger.warning("ai_classification_guidance build failed: %s", e)
        return None

    if not candidate_obligation_ids:
        return None

    return {
        "next_step_for_ai": (
            "Per-obligation AI classification (Phase 3 2026-05-21). "
            "After reviewing the scan findings above, form a per-obligation "
            "judgment for each finding in `results.article_N.findings[]` and "
            "write all judgments to the dashboard so the user sees your view "
            "alongside their wizard answers."
        ),
        "step_1_read_prior_observation": (
            "BEFORE forming each judgment, call cl_get_ai_observation"
            "(project_path, obligation_id=...) to fetch any prior AI "
            "observation. If your new judgment differs from prior, "
            "explain WHY it changed in your ai_answer_why so the user can "
            "follow your reasoning (convention only — there is no "
            "server-side check that flags un-acknowledged flips; the "
            "AI-vs-user red dot is the real safety signal)."
        ),
        "step_2_form_judgment": (
            "Read source_quote + decomposed_atoms (in scanner obligation "
            "JSONs) + the scanner's evidence_summary on this finding + any "
            "URL/file evidence the user cited (FETCH IT YOURSELF via your "
            "WebFetch/Read tool — see cl_update_finding docstring for the "
            "AI-First URL handling rule). Form ai_choose: 'yes' if evidence "
            "specifically + sufficiently satisfies obligation, 'no' if "
            "evidence contradicts or clearly fails, 'needs_review' if "
            "vague/partial/unreachable."
        ),
        "step_3_batch_write": (
            "Call cl_update_finding_batch with one item per obligation. "
            "Each item must include action + obligation_id + ai_choose + "
            "ai_answer_why (min 20 chars; explain WHY based on evidence)."
        ),
        "batch_call_template": [
            {
                "obligation_id": "<from finding.obligation_id>",
                "action": "acknowledge",
                "ai_choose": "yes|no|needs_review",
                "ai_answer_why": "<2-4 sentences, MIN 20 chars, "
                                 "evidence-grounded reasoning>",
            }
        ],
        "candidate_obligation_ids": candidate_obligation_ids,
        "scope_note": (
            f"{len(candidate_obligation_ids)} obligations have findings in "
            f"this scan and would benefit from per-obligation AI judgment. "
            f"Obligations the applicability engine already marked NA are "
            f"excluded (no point classifying things that don't apply)."
        ),
    }


@mcp.tool(**_result_limit_options(_LARGE_RESULT_MAX_CHARS))
def cl_scan_all(project_path: str, project_context: str = "", ai_provider: str = "", regulation: str = "eu-ai-act") -> str:
    """Scan a project for ALL available compliance checks in a regulation.

    Returns a SUMMARY report — one row per article with overall status and
    top findings. For detailed findings, use cl_scan(regulation=..., articles="N").

    The `totals` block counts the same scan three ways (articles by AI assessment, findings by AI
    assessment, findings as recorded on the dashboard) — name the unit when you report a number.

    For best results, call cl_analyze_project() first, then pass your
    understanding as project_context. This enables context-aware scanning
    (e.g., knowing which files are generated, which framework is used).

    Args:
        project_path: Absolute path to the project directory to scan.
        project_context: Optional JSON string with AI-enriched project context.
            See cl_analyze_project() output for the recommended workflow.
    """
    import concurrent.futures

    _ARTICLE_TIMEOUT_SECS = 30   # max seconds per article before giving up
    refusal = _pack_refusal(regulation)
    if refusal:
        return json.dumps({"error": refusal.pop("error"), **refusal})

    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    # Save AI provider metadata if provided
    if ai_provider:
        from core.state import save_metadata
        save_metadata(project_path, ai_provider=ai_provider)

    # Phase 6 Task 16 — AI-first onboarding for missing project_context.
    # Old behavior was a hostile hard error ("Cannot scan: project_context
    # is required..."). New behavior returns the same structured-prompt
    # JSON shape as Task 12b's pending_evidence so AI clients can chain
    # cl_analyze_project → cl_scan_all without surfacing the error to
    # the user. Spec §H.
    if not project_context:
        return json.dumps({
            "status": "needs_analysis_first",
            "prompt_to_user": (
                "I need to analyze the project structure before scanning. "
                "Want me to run cl_analyze_project to detect frameworks "
                "and AI libraries first?"
            ),
            "auto_action_on_yes": "cl_analyze_project",
            "then_continue": "cl_scan_all",
        })
    try:
        ctx = ProjectContext.from_json(project_context)
    except (json.JSONDecodeError, TypeError) as e:
        return dump_error(f"Invalid project_context JSON: {e}")

    # ── SaaS Source of Truth: fetch role/risk settings if connected ──
    config = ProjectConfig.load(project_path)
    entitled: list = []
    dashboard_settings = _apply_saas_scan_settings(ctx, config, project_path, "cl_scan_all", regulation, entitled)
    if dashboard_settings == "not_entitled":
        refusal = _not_entitled(regulation, entitled)
        return json.dumps({"error": refusal.pop("error"), **refusal})

    # ── Validation Gate: coerce + validate compliance_answers ──
    from core.validation_gate import run_gate
    gate = run_gate(ctx.compliance_answers)

    if gate.coerce_log:
        logger.info("cl_scan_all — validation gate auto-fixed %d issues", len(gate.coerce_log))
        # Apply coerced answers back to context
        ctx.compliance_answers = gate.coerced_answers

    if gate.scope_errors:
        # _scope is missing or incomplete — HARD REJECT.
        # Cannot determine which articles apply without risk_classification.
        logger.error("cl_scan_all — _scope validation failed, rejecting scan")
        return json.dumps({
            "error": "Cannot scan: system classification is missing or incomplete in compliance_answers.",
            "scope_errors": gate.scope_errors,
            "fix": (
                "Fill in risk_classification (e.g., 'high-risk' or 'limited-risk') in the "
                "_scope section of compliance_answers. Also set is_ai_system (true/false). "
                "Use the compliance_answers_template from cl_analyze_project()."
            ),
        })

    if gate.missing_articles:
        # Applicable articles not filled — HARD REJECT.
        logger.error("cl_scan_all — %d applicable articles missing: %s",
                      len(gate.missing_articles), gate.missing_articles)
        return json.dumps({
            "status": "needs_analysis_first",
            "for_user": (
                f"I have answers for most of the EU AI Act articles that apply to "
                f"this project but still need to check {len(gate.missing_articles)} "
                f"more before I can finish the full scan. Let me look at a few more "
                f"files."
            ),
            "ai_instructions": (
                f"You declared a scope that makes these articles applicable but "
                f"didn't include them in compliance_answers. Either Grep + Read the "
                f"relevant codebase areas to fill in true/false answers, or set "
                f"each missing article's fields to null (UNABLE_TO_DETERMINE) if "
                f"evidence can't be derived from code. Re-call cl_scan_all."
            ),
            "missing_articles": sorted(gate.missing_articles),
        })

    if not gate.all_valid:
        # Format errors in articles — HARD REJECT
        logger.error("cl_scan_all — %d articles have format errors: %s",
                     len(gate.invalid_articles), list(gate.invalid_articles.keys()))
        return json.dumps({
            "error": f"Cannot scan: {len(gate.invalid_articles)} articles have format errors in compliance_answers.",
            "invalid_articles": gate.to_error_response()["errors"],
            "fix": (
                "Fix the format errors above and re-submit. Each boolean field must be "
                "exactly true, false, or null — not a string. Use the compliance_answers_template."
            ),
        })

    # Phase 4 Task 12b — paid-tier evidence completeness gate.
    # Soft pre-check (NOT hard reject): in strict mode + missing
    # evidence, return AI-first prompt JSON so AI clients chain
    # cl_sync → cl_scan_all automatically. Lenient mode logs warnings
    # and proceeds. Spec §B + §H.
    # Acceptance run E (founder 2026-10-08: do not block the scan, list the missing evidence): the check no longer blocks the scan — every
    # paid tier is "strict", so once a repo had synced a paying user could not rescan until each required obligation
    # had evidence and an answer, and the suggested cl_sync → cl_scan_all chain returned the same refusal. The
    # obligations still missing something come back with the scan result (`pending_evidence`).
    paid_gate = _check_paid_completion_gate(ctx, project_path)
    pending_evidence = None
    if paid_gate is not None:
        pending_rows = json.loads(paid_gate).get("pending_obligations") or []
        if pending_rows:
            pending_evidence = {
                "count": len(pending_rows),
                "obligations": pending_rows[:50],
                "note": (
                    f"The scan ran. {len(pending_rows)} obligation(s) still need evidence and/or an answer on the "
                    "dashboard (Human Gates questionnaire, evidence upload). They are listed here — tell the user; "
                    "they do not block scanning."
                ),
            }

    # Lazy-load all modules now (deferred from startup)
    logger.info("cl_scan_all — loading all modules...")
    _ensure_all_modules_loaded()
    logger.info("cl_scan_all — %d modules loaded, starting scan...", len(_modules))

    # config already loaded above (before SaaS settings fetch)
    BaseArticleModule.set_config(config)
    BaseArticleModule.set_context(ctx)
    _save_last_context(project_path, ctx)

    # Apply config overrides and generate warnings based on final context values
    _dummy = list(_modules.values())[0] if _modules else None
    ctx_warnings = _dummy._ctx_warnings(_dummy._effective_ctx(project_path)) if _dummy else []

    # Determine which modules to scan
    # 1. Apply explicit skip_articles from config (user override)
    modules_to_scan = {k: v for k, v in _modules.items()
                       if k not in config.skip_articles} if config.skip_articles else dict(_modules)

    # NOTE: High-risk article skipping is handled by BaseArticleModule._skip_if_not_high_risk()
    # in protocol.py. Each module checks ctx.risk_classification during scan().
    # Pass risk_classification in _scope to enable this:
    #   "_scope": { "risk_classification": "not high-risk", "risk_classification_confidence": "high" }

    def _scan_with_retry(art_num: int, mod, project_path_local):
        """Run mod.scan(project_path) with up to 3 retries on Exception.

        2026-06-15 D7 — transient-AI-failure retry. cl_scan_all calls
        one AI provider per article. Without retry, a single timeout /
        rate-limit / network blip silently drops that article's findings
        → daily auto-scan on a "bad day" shows ~5-6 missing articles →
        user sees mystery dips on the Compliance Journey chart
        (verified on prod 2026-06-15 for kisum's repo: 6/5 missing
        art9-15, 6/14 missing art9, art12-15). Three attempts with
        exponential backoff absorb the common transient class;
        permanent errors still surface as failed_articles in the
        response report. Delegates to module-level
        `_scan_with_retry_module_level` so unit tests can exercise the
        retry policy without standing up an entire concrete article
        module.
        """
        return _scan_with_retry_module_level(art_num, mod, project_path_local)

    # Articles the dashboard's applicability engine excludes (only when the dashboard sent its list).
    _scope_now = ctx.compliance_answers.get("_scope", {}) if ctx else {}
    saas_excluded = (
        set(gate.skipped_articles) if gate is not None and "_applicable_articles_from_saas" in _scope_now else set()
    )
    _saas_obls = _scope_now.get("_applicable_obligations_from_saas")
    saas_obligations = set(_saas_obls) if isinstance(_saas_obls, list) and _saas_obls else None

    # {article number: [{obligation_id, level, description}]} of every finding, for the totals.
    findings_for_totals: dict[int, list[dict]] = {}

    def _scan_one(art_num: int, mod) -> dict:
        """Run a single article scan and return a compact summary dict."""
        try:
            # Ensure risk_classification from _scope is available on ctx
            # (_scope fields are stored in compliance_answers, not on ctx attributes)
            effective_ctx = mod._effective_ctx(project_path)
            if ctx and not effective_ctx.risk_classification:
                scope = ctx.compliance_answers.get("_scope", {})
                if scope.get("risk_classification"):
                    effective_ctx.risk_classification = scope["risk_classification"]
                    effective_ctx.risk_classification_confidence = scope.get("risk_classification_confidence", "")
                    effective_ctx.risk_reasoning = scope.get("risk_reasoning", "")
            skip_result = mod._high_risk_only_check(effective_ctx, project_path)
            if skip_result is None and f"art{art_num}" in saas_excluded:
                # The dashboard's applicability engine excludes the article for this repo (Profiling Wizard
                # answers) — §16.1 Anna: deployer, not high-risk → no Art 26. compute_applicable_articles listed it as
                # skipped but every module was scanned anyway (acceptance run E, 2026-10-08).
                skip_result = mod._not_applicable_result(
                    project_path, effective_ctx.primary_language or "unknown", f"ART{art_num:02d}",
                    legal_basis="dashboard applicability profile",
                    reason=(
                        "The repo's applicability profile on the ComplianceLint dashboard (Profiling Wizard "
                        "answers) excludes this article. Change the answers there if they are wrong."
                    ),
                )
            if skip_result is not None:
                result = skip_result
            else:
                result = _scan_with_retry(art_num, mod, project_path)
            if saas_obligations is not None:
                _apply_dashboard_obligation_list(result, mod, saas_obligations)
            # Inject AI model attribution
            if ctx and getattr(ctx, "ai_model", ""):
                result.assessed_by = ctx.ai_model

            # Persist to state.json (same as _scan_single_article)
            try:
                from core.state import save_article_result
                state_data = result.to_dict() if hasattr(result, 'to_dict') else {
                    "article_number": art_num,
                    "overall_level": result.overall_level.value if hasattr(result.overall_level, 'value') else str(result.overall_level),
                    "overall_confidence": result.overall_confidence.value if hasattr(result.overall_confidence, 'value') else str(result.overall_confidence),
                    "scan_date": result.scan_date,
                    "findings": {
                        f.obligation_id: {
                            "status": "open",
                            "level": f.level.value if hasattr(f.level, 'value') else str(f.level),
                            "confidence": f.confidence.value if hasattr(f.confidence, 'value') else str(f.confidence),
                            "description": f.description,
                            "remediation": f.remediation,
                            "source_quote": f.source_quote,
                        }
                        for f in result.findings
                    },
                }
                save_article_result(project_path, art_num, state_data)
            except Exception as e:
                logger.warning("Could not save state for Art. %d: %s", art_num, e)

            # Report the levels the findings were saved with — evidence provided upgrades partial / unable to
            # determine to compliant — and the overall level that follows (QA #38).
            from core.protocol import ComplianceLevel as _CL
            saved_levels = _saved_finding_levels(project_path, art_num)
            scan_levels: dict[str, str] = {}
            for f in result.findings:
                s = saved_levels.get(f.obligation_id or "")
                current = f.level.value if hasattr(f.level, "value") else str(f.level)
                if s and s.get("level") and s["level"] != current:
                    try:
                        f.level = _CL(s["level"])
                    except ValueError:
                        continue
                    scan_levels[f.obligation_id] = current
            if scan_levels:
                result.overall_level = mod._compute_overall_level(result.findings)

            # Build compact summary — top findings by severity only
            level_order = {"non_compliant": 0, "partial": 1, "unable_to_determine": 2,
                           "not_applicable": 3, "compliant": 4}
            sorted_findings = sorted(
                result.findings,
                key=lambda f: level_order.get(f.level.value if hasattr(f.level, 'value') else str(f.level), 5)
            )
            top_findings = [
                {
                    "obligation_id": f.obligation_id,
                    "level": f.level.value if hasattr(f.level, 'value') else str(f.level),
                    "description": (f.description or "")[:200],
                    **({"level_in_this_scan": scan_levels[f.obligation_id]} if f.obligation_id in scan_levels else {}),
                }
                for f in sorted_findings[:5]
                if "[COVERAGE GAP" not in (f.description or "")
            ]

            findings_for_totals[art_num] = [
                {
                    "obligation_id": f.obligation_id,
                    "level": f.level.value if hasattr(f.level, 'value') else str(f.level),
                    "description": f.description or "",
                }
                for f in result.findings
            ]

            return {
                "overall": result.overall_level.value,
                "finding_count": len(result.findings),
                "top_findings": top_findings,
                "assessed_by": result.assessed_by or "",
                "note": f"Use cl_scan(articles=\"{art_num}\") for full findings.",
            }
        except Exception as e:
            logger.error("Art. %d scan ERROR: %s", art_num, e)
            return {"error": str(e), "overall": "unable_to_determine"}

    results = {}
    articles_scanned = []
    overall_levels = []
    overall_by_article: dict[int, str] = {}

    # ── Phased execution order ──
    # Phase 1: Art.4 (AI literacy) + Art.5 (prohibitions) — universal, no prerequisites
    # Phase 2: Art.6 (risk classification) — determines Art.9-15+ applicability
    # Phase 3: Art.50 (transparency) + Art.51-55 (GPAI) — no high-risk prerequisite
    # Phase 4: Art.9-15, 17-19, 26, 27, 43, 47, 48, 49, 72, 73, 86 — high-risk obligations
    _PHASE_ORDER = [
        (4, 5),        # Phase 1: universal obligations (all AI systems)
        (6,),          # Phase 2: risk classification
        (50, 51, 52, 53, 54, 55),  # Phase 3: general transparency + GPAI
        (8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 41, 43, 47, 48, 49, 60, 61, 71, 72, 73, 80, 82, 86, 91, 92, 111),  # Phase 4: high-risk + authority powers + transitional
    ]

    def _run_article(art_num, mod):
        """Run one article with timeout, return summary."""
        logger.info("Scanning Art. %d...", art_num)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_scan_one, art_num, mod)
            try:
                return future.result(timeout=_ARTICLE_TIMEOUT_SECS)
            except concurrent.futures.TimeoutError:
                logger.error("Art. %d TIMEOUT", art_num)
                return {
                    "error": f"Scan timed out after {_ARTICLE_TIMEOUT_SECS}s.",
                    "fix": f"Use cl_scan(articles=\"{art_num}\") to retry.",
                    "overall": "unable_to_determine",
                }

    # Recital interpretive layer: the NUMBERS of the Recitals related to each scanned article. The single-article
    # tools (cl_explain, cl_scan and cl_action_plan for one article) return the verbatim text; here it was 78 % of the
    # response (253,852 of 324,637 characters on a full scan, 2026-10-10) and pushed it past what an AI client keeps
    # in the conversation, so the assistant no longer saw the scan summary itself (founder decision 2026-10-11).
    from core.obligation_lookup import recitals_for_article as _recitals_for_article
    related_recital_numbers_by_article: dict[str, list[int]] = {}

    for phase in _PHASE_ORDER:
        for art_num in phase:
            if art_num not in modules_to_scan:
                continue
            mod = modules_to_scan[art_num]
            summary = _run_article(art_num, mod)

            key = f"article_{art_num}"
            results[key] = summary
            title = mod.article_title
            status = summary.get("overall", "error")
            articles_scanned.append(f"Art. {art_num} ({title}): {status}")
            overall_levels.append(summary.get("overall", "unable_to_determine"))
            overall_by_article[art_num] = summary.get("overall", "unable_to_determine")

            recs = _recitals_for_article(art_num)
            if recs:
                related_recital_numbers_by_article[str(art_num)] = [r.get("number") for r in recs]

            # Note: Art.6 scan checks documentation quality, not risk level.
            # Risk classification comes from AI-provided ctx.risk_classification.
            # _high_risk_only_check() in each module handles gating.

    # ── Cache git commit SHAs for cl_sync (memory: bug_mcp_tool_hang.md) ──
    # cl_sync MUST NOT call git in MCP stdio context (Windows hangs 5-7 min,
    # timeout=2 doesn't fire — regressed 3 times: pre-2026-04-16, 8aec693,
    # 0a5d94db+96ede258). cl_scan_all derives SHAs once here, persists to
    # metadata.json, cl_sync reads from cache.
    #
    # The two _derive_* helpers themselves call git subprocess, which has
    # the same Windows MCP-stdio race. Wrap in _safely_derive_with_timeout
    # (3s hard timeout via threadpool — fires reliably even when subprocess
    # child handle hangs). Worst case: cache stays empty, cl_sync falls back
    # to (None, None) — graceful, dashboard accepts both as nullable.
    try:
        head_sha = _safely_derive_with_timeout(_derive_head_commit_sha, project_path, slog=logger)
        first_sha = _safely_derive_with_timeout(_derive_first_commit_sha, project_path, slog=logger)
        from core.state import save_commit_shas
        save_commit_shas(project_path, head_sha, first_sha)
    except Exception as e:
        logger.warning("Could not cache commit SHAs: %s", e)

    # 2026-06-15 — list articles whose scan failed after retries. When
    # any article fails permanently, the overall report is marked
    # "partial" so the dashboard can flag a partial-coverage scan
    # instead of treating it as a clean run with mysterious dips.
    failed_articles = sorted(
        int(k.replace("article_", ""))
        for k, v in results.items()
        if isinstance(v, dict) and "error" in v
    )

    overall = _overall_verdict(overall_levels, failed_articles)

    report = {
        "results_basis": RESULTS_BASIS_NOTICE,  # founder decision 2026-12-09
        "report_type": "compliance_scan_summary",
        "project": project_path,
        "overall_compliance": overall,
        "articles_scanned": articles_scanned,
        "total_modules": len(modules_to_scan),
        "regulation": "EU AI Act (Regulation (EU) 2024/1689, as amended by Regulation (EU) 2026/1744)",
        "scan_date": datetime.now(timezone.utc).isoformat(),
        "config": {
            "loaded": config.has_config,
            "skip_articles": config.skip_articles,
        } if config.has_config else None,
        "context_warnings": [w.__dict__ for w in ctx_warnings] if ctx_warnings else [],
        # "applied" / "unavailable" / "not_connected" (acceptance round 2, 2026-10-09).
        "dashboard_settings": dashboard_settings,
        **({"dashboard_settings_warning": _DASHBOARD_SETTINGS_UNAVAILABLE} if dashboard_settings == "unavailable" else {}),
        "validation_gate": {
            "coerce_fixes": len(gate.coerce_log) if gate.coerce_log else 0,
            "coerce_details": gate.coerce_log[:10] if gate.coerce_log else [],
            "invalid_articles": gate.to_error_response()["errors"] if not gate.all_valid else [],
            "note": (
                "Your compliance_answers had format issues that were auto-corrected. "
                "Next time, use the exact keys and types from compliance_answers_template. "
                "Boolean fields must be true/false/null, not strings."
            ) if gate.coerce_log else None,
        } if gate else {},
        # B4 self-audit follow-up 2026-04-30 — surface paid completion
        # gate's state-load failures so customers don't ship "strict
        # mode passed" claims when the gate actually bypassed silently.
        # Set by _check_paid_completion_gate when load_state raises.
        "paid_gate_warning": (
            ctx.compliance_answers.get("_scope", {}).get("_paid_gate_state_load_warning")
            if ctx else None
        ),
        **({"pending_evidence": pending_evidence} if pending_evidence else {}),
        # 2026-06-15 — articles whose AI scan failed all 3 retries.
        # Empty when scan was fully successful. When non-empty,
        # overall_compliance is forced to "partial" above so the
        # dashboard can flag partial-coverage scans visibly instead
        # of treating them as clean runs with mystery dips.
        "failed_articles": failed_articles,
        "totals": _scan_totals(overall_by_article, findings_for_totals),
        "results": results,
        "related_recital_numbers_by_article": related_recital_numbers_by_article,
        "related_recitals_note": (
            "Recital numbers only. For the verbatim Recital text related to an article, call cl_explain(article=N)."
        ),
        "next_steps": (
            "IMPORTANT: Do not stop here. Your job is to help the user reach full compliance.\n\n"
            "1. REVIEW the findings above. For each NC or NEEDS_REVIEW article:\n"
            "   - Read the specific files mentioned in the evidence\n"
            "   - Identify exactly what code/docs changes would fix the finding\n"
            "   - Propose a concrete fix plan to the user\n\n"
            "2. ASK the user: 'I found N issues. I can fix the most impactful one first "
            "(Art.X with Y findings). Should I start?'\n\n"
            "3. If user agrees: modify the code, then re-scan to verify the fix worked.\n\n"
            "4. REPEAT until all findings are COMPLIANT or the user decides to stop.\n\n"
            "5. For findings that require human judgment (NEEDS_REVIEW with no code fix), "
            "ask the user to confirm with cl_update_finding.\n\n"
            "Do NOT just display this report and wait. Proactively help the user fix issues."
        ),
        "disclaimer": (
            "AI-assisted compliance assessment, not a legal opinion. "
            "All findings require human review and legal counsel."
        ),
    }

    # If validation gate found errors, prepend fix instructions to next_steps
    if gate and not gate.all_valid:
        invalid_keys = sorted(gate.invalid_articles.keys())
        fix_instruction = (
            f"VALIDATION GATE: {len(invalid_keys)} article(s) had format errors in "
            f"compliance_answers and were scanned with incomplete data: {', '.join(invalid_keys)}.\n"
            f"Fix the errors listed in validation_gate.invalid_articles and re-scan "
            f"ONLY those articles using cl_scan(article=N, project_context=...) with corrected answers.\n"
            f"Each boolean field must be exactly true, false, or null — not a string.\n"
            f"Use the required_schema in each error entry as your template.\n\n"
        )
        report["next_steps"] = fix_instruction + report["next_steps"]

    # Phase 3 (2026-05-21) — AI classification guidance for IDE AI.
    # Built via pure helper `_build_ai_classification_guidance` so the
    # logic is unit-testable in isolation (without standing up a full
    # cl_scan_all integration). Helper returns None when guidance
    # shouldn't surface (saas not configured, or no candidate
    # obligations); cl_scan_all attaches to report only when present.
    guidance = _build_ai_classification_guidance(
        results=results,
        saas_configured=bool(config.saas_api_key and config.saas_url),
    )
    if guidance is not None:
        report["ai_classification_guidance"] = guidance

    # v1.1.6 (2026-08-11 Bug D fix) - same rule as single-article
    # cl_scan: all hints and sync status go into report['_meta'],
    # not as trailing markdown text. Downstream json.loads() gets
    # one parseable JSON with no 'Extra data' error.
    nc_total = sum(
        1 for r in results.values() if isinstance(r, dict) and r.get('overall') == 'non_compliant'
    )
    meta_extras: dict = {}
    scope = gate.coerced_answers.get('_scope', {}) if gate else {}
    if not scope.get('_saas_settings_active'):
        meta_extras['role_configuration_hint'] = (
            f'This scan checked all {unique_obligation_count()} obligations across all roles. '
            'To narrow it, run the Profiling Wizard at '
            'compliancelint.dev/dashboard -> [repo] -> Settings -> Run '
            'Wizard (Starter plan or higher): you state your role(s) and '
            'answer questions about scope and use, and the risk class is '
            'concluded from your answers. With the wizard answers applied: '
            'obligations that do not apply to your stated role(s) and your '
            'system are reported as not applicable; the compliance score '
            'reflects the remaining obligations; Human Gates show only your '
            'required actions. After syncing (cl_sync), the dashboard shows '
            'a notice when the AI scan and your wizard answers lead to '
            'different risk classes.'
        )
    if config.saas_api_key and config.auto_sync:
        try:
            sync_result = cl_sync(project_path)
            sync_data = json.loads(sync_result)
            if sync_data.get('status') == 'synced':
                meta_extras['sync_status'] = {
                    'status': 'synced_to_dashboard',
                    'scan_id': sync_data.get('scan_id'),
                    'dashboard_url': sync_data.get('dashboard_url'),
                }
        except Exception as e:
            logger.debug('Auto-sync after scan_all failed: %s', e)
    else:
        hint_text = _build_post_scan_hint(project_path, nc_count=nc_total)
        if hint_text.strip():
            meta_extras['post_scan_hint'] = hint_text.strip()
    if meta_extras:
        existing_meta = report.get('_meta') or {}
        if isinstance(existing_meta, dict):
            existing_meta.update(meta_extras)
            report['_meta'] = existing_meta
        else:
            report['_meta'] = meta_extras

    # The dashboard's view — Human Gates answers and evidence applied (after the auto-sync above, if any).
    if dashboard_settings == "applied":
        _apply_dashboard_overlay(report, _fetch_effective_status_from_saas(project_path))

    output = json.dumps(report, indent=2, default=str)

    # Phase 5 Task 15 — cross-AI-client paywall hint footer.
    # Cache fresh tier from this scan's SaaS response if available,
    # otherwise append based on previously cached tier.
    _scope = ctx.compliance_answers.get("_scope", {}) if isinstance(ctx.compliance_answers, dict) else {}
    _tier_now = _scope.get("_tier_to_cache")
    if _tier_now:
        cache_tier(project_path, _tier_now)
    output = append_upgrade_hint(output, "cl_scan_all", project_path=project_path, tier=_tier_now)
    return output


@mcp.tool()
def cl_action_guide(obligation_id: str) -> str:
    """Return verbatim EUR-Lex content + decomposed obligation atoms
    for a specific obligation_id.

    Q3 self-audit follow-up 2026-04-30 — was a thin "go to dashboard"
    redirect; now surfaces the anti-hallucination IP that lives in
    `scanner/obligations/art*.json` (public) plus SaaS-side enrichment:

      - `source` ("Art. 26(2)") — human-readable section reference
      - `source_quote` — verbatim EUR-Lex text (NEVER paraphrased)
      - `addressee` ("provider" / "deployer" / etc.)
      - `decomposed_atoms[]` — our team's decomposition of the
        obligation into testable atoms (atom / description /
        requirement)
      - `automation_level` ("full" / "partial" / "manual")
      - `human_judgment_needed` — what a human must judge that code
        scanning cannot determine (**SaaS-side**, requires `cl_connect`)

    Plus the legacy fields for backward compat:
      - `obligation_id`, `title`, `is_human_gate`, `dashboard_url`,
        `note`

    AI clients render this directly to the user. ChatGPT can't match
    this because it doesn't have our decomposed_atoms IP — that's
    the value-add over generic LLM Q&A.

    **§AA Option C (2026-05-02)**: `human_judgment_needed` and the
    other 4 detection-related fields (detection_method / what_to_scan
    / confidence / rationale) live in the SaaS layer. Without an api_key
    in ~/.compliancelint/config.json, this tool returns the public
    fields only (source / source_quote / decomposed_atoms / level).
    Run `cl_connect` to unlock the SaaS fields (free at
    compliancelint.dev).

    Args:
        obligation_id: The obligation ID (e.g., "ART26-OBL-2").
    """

    # Validate obligation ID format. Accept the full atom taxonomy currently
    # in the obligation JSONs: OBL, CLS (classification), EXC (exception),
    # COM (compliance), EMP, CON, PER, PERM, PRO, SAV. Pre-2026-06-16 this
    # regex only accepted OBL-N, which silently rejected ~25-30% of valid
    # IDs (e.g., ART06-CLS-1 / ART06-EXC-3 are the entire Art. 6 risk-
    # classification + Art. 6(3) derogation surface) — caught during the
    # ai2study walkthrough when AI tried cl_action_guide on every applicable
    # obligation and got 3/14 rejected with a misleading "invalid format"
    # error. The accepted tag list mirrors what `scripts/audit-atom-tags.py`
    # would generate from the JSONs; widen the regex (don't pin specific
    # tags) if a new atom kind ships and isn't reflected here yet.
    # The ID is upper-cased before matching, so the letter suffix must be
    # matched as [A-Z] (1a / 2b / 1ba / 1bb). Until 2026-10-02 it was
    # [a-z]?, which rejected all 83 letter-suffixed IDs (e.g. every
    # ART05-PRO-1x) — tests/test_cl_action_guide_oid_format.py.
    # Lettered articles (ART04a-PERM-1, Art 4a inserted by Reg (EU) 2026/1744): [A-Z]? after the number.
    if not parse_obligation_id(obligation_id, ignore_case=True):
        return append_upgrade_hint(
            json.dumps({
                "error": f"Invalid obligation ID format: {obligation_id}",
                "fix": "Use format like ART26-OBL-2 (or ART06-CLS-1, ART06-EXC-3, etc. for non-OBL atom tags).",
            }),
            "cl_action_guide",
        )

    obl_id = obligation_id.upper()

    # Pull verbatim obligation JSON (anti-hallucination payload)
    from core.obligation_lookup import (
        lookup_obligation,
        extract_action_guide_fields,
        recitals_for_article,
    )

    row = lookup_obligation(obl_id)

    # §AD.5b — derive article number from the OID for Recital lookup.
    # OID validation above already enforced ^ART\d+-<TAG>-\d+ so this match
    # cannot fail; we still guard defensively against future format drift.
    # A lettered article (Art. 4a) has no Recital index entry of its own: 0 as before.
    _parsed = parse_obligation_id(obl_id, ignore_case=True)
    _article_num = _parsed["number"] if _parsed and not _parsed["letter"] else 0

    # Known Human Gate obligations (curated list — these have
    # structured-form support on the SaaS dashboard)
    HUMAN_GATES = {
        "ART26-OBL-2": "Human Oversight Assignment",
        "ART26-OBL-6": "Log Retention Policy",
        "ART26-OBL-7": "Worker Notification",
        "ART26-OBL-9": "Data Protection Impact Assessment (DPIA)",
        "ART27-OBL-1": "Fundamental Rights Impact Assessment (FRIA)",
    }
    is_known_gate = obl_id in HUMAN_GATES

    # Title strategy:
    #   1. If in HUMAN_GATES, use the curated short title (UI-friendly)
    #   2. Else if in obligation JSON, derive from atom or fallback
    #      to the OID
    if is_known_gate:
        title = HUMAN_GATES[obl_id]
    elif row and row.get("decomposed_atoms"):
        first_atom = row["decomposed_atoms"][0] if row["decomposed_atoms"] else {}
        title = first_atom.get("description") or f"Obligation {obl_id}"
    else:
        title = f"Obligation {obl_id}"

    response = {
        # Echo the ID as shipped (ART05-PRO-1ba), not the upper-cased lookup key.
        "obligation_id": row["id"] if row and row.get("id") else obl_id,
        "title": title,
        "is_human_gate": is_known_gate,
        "status": "pending",
        "message": (
            "This Human Gate requires structured questionnaire completion. "
            "Complete it at your ComplianceLint dashboard."
            if is_known_gate else
            f"Obligation {obl_id} may require manual verification. "
            "Check your ComplianceLint dashboard for guidance."
        ),
        "dashboard_url": "https://compliancelint.dev/dashboard",
        "note": "Human Gates cannot be completed from the IDE. The dashboard provides guided forms for each obligation.",
    }

    # Enriched fields when the OID is known. For unknown OIDs (typo /
    # OID format valid but no matching JSON entry) we omit these
    # rather than fabricate empty stubs — the caller can detect
    # absence to tell the user "I don't recognize this obligation".
    if row is not None:
        response.update(extract_action_guide_fields(row))

    # §AD.5b — Recital interpretive layer (added 2026-05-04, see
    # feedback_recital_text_no_retype.md). Full verbatim Recital text
    # for the OID's parent article. Empty list when no Recitals reference
    # the article OR when recitals.json is unavailable.
    if _article_num:
        response["related_recitals"] = recitals_for_article(_article_num)

    return append_upgrade_hint(json.dumps(response), "cl_action_guide")


_OBLIGATION_INDEX: tuple[dict[str, list[str]], dict[str, list[str]]] | None = None


def _obligation_index() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(source → obligation ids, article key → obligation ids) from scanner/obligations/*.json, loaded once. The
    article key keeps a letter suffix ("4" vs "4a"): Art. 4a (Omnibus) is a separate article."""
    global _OBLIGATION_INDEX
    if _OBLIGATION_INDEX is None:
        import glob as _glob
        import re as _re
        by_source: dict[str, list[str]] = {}
        by_article: dict[str, list[str]] = {}
        for path in sorted(_glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "obligations", "*.json"))):
            with open(path, "r", encoding="utf-8") as f:
                for obl in json.load(f).get("obligations", []):
                    oid = obl.get("id", "")
                    parsed = parse_obligation_id(oid)
                    if not parsed:
                        continue
                    by_source.setdefault(obl.get("source", ""), []).append(oid)
                    by_article.setdefault(parsed["article"], []).append(oid)
        _OBLIGATION_INDEX = (by_source, by_article)
    return _OBLIGATION_INDEX


def _action_obligation_ids(action: dict) -> list[str]:
    """The obligations an action-plan entry is about (acceptance run A6, 2026-10-07): its obligation_id when set,
    else the obligations whose `source` equals its article reference ("Art. 12(2)(a)" → ART12-OBL-2a), else every
    obligation of the article(s) it cites ("Art. 4", "Art. 9(1)-(2)", "Arts. 8-15")."""
    import re as _re
    oid = action.get("obligation_id") or action.get("obligationId")
    if isinstance(oid, str) and oid:
        return [oid]
    ref = action.get("article")
    if not isinstance(ref, str) or not ref.strip():
        return []
    by_source, by_article = _obligation_index()
    if ref.strip() in by_source:
        return list(by_source[ref.strip()])
    ids: list[str] = []
    for m in _re.finditer(r"Arts?\.\s*(\d+)([a-z]?)(?:\s*-\s*(\d+))?", ref):
        first = int(m.group(1))
        last = int(m.group(3)) if m.group(3) else first
        keys = [f"{first}{m.group(2)}"] if m.group(2) else [str(n) for n in range(first, last + 1)]
        for key in keys:
            for o in by_article.get(key, []):
                if o not in ids:
                    ids.append(o)
    return ids


_AUTOMATION_LEVELS: dict[str, str] | None = None


def _automation_level(oid: str) -> str:
    """The obligation's automation_assessment.level (full / partial / manual) from scanner/obligations/*.json, or ""."""
    global _AUTOMATION_LEVELS
    if _AUTOMATION_LEVELS is None:
        import glob as _glob
        levels: dict[str, str] = {}
        for path in sorted(_glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "obligations", "*.json"))):
            with open(path, "r", encoding="utf-8") as f:
                for obl in json.load(f).get("obligations", []):
                    levels[obl.get("id", "")] = (obl.get("automation_assessment") or {}).get("level", "")
        _AUTOMATION_LEVELS = levels
    return _AUTOMATION_LEVELS.get(oid, "")


def _action_where(oids: list[str], questionnaire: set) -> str:
    """Where an action-plan entry is answered (QA #39): "human_gates" when a person answers every one of its
    obligations in the dashboard's Human Gates — in the repo's questionnaire and not settled from the code (automation
    level partial or manual) —, "project" when none is (the code or the project's documents change; Art. 50(1) and
    50(2) are in the questionnaire for their evidence but checked in the code), "both" when it covers both kinds."""
    gates = [o in questionnaire and _automation_level(o) != "full" for o in oids]
    if gates and all(gates):
        return "human_gates"
    if any(gates):
        return "both"
    return "project"


def _dashboard_status_for(oids: list[str], saas_status_map: dict[str, str]) -> str | None:
    """COMPLIANT / NOT_APPLICABLE when every obligation of the action that the dashboard lists has that status;
    None otherwise. Obligations the dashboard does not list (not applicable — omitted — or not in the scan) do not
    block; an action none of whose obligations is listed gets None."""
    listed = [saas_status_map[o] for o in oids if o in saas_status_map]
    if not listed:
        return None
    if all(s == "COMPLIANT" for s in listed):
        return "COMPLIANT"
    if all(s == "NOT_APPLICABLE" for s in listed):
        return "NOT_APPLICABLE"
    return None


def _requested_article_keys(articles: str) -> set[str] | None:
    """The article keys ("art50") a cl_scan `articles` argument names; None for "all" or anything unparseable (the
    full check then applies)."""
    if not isinstance(articles, str) or articles.strip().lower() == "all":
        return None
    try:
        parsed = json.loads(articles)
        numbers = parsed if isinstance(parsed, list) else [parsed]
    except (json.JSONDecodeError, TypeError):
        numbers = [p for p in articles.split(",") if p.strip()]
    try:
        return {f"art{int(str(n).strip())}" for n in numbers}
    except ValueError:
        return None


def _apply_dashboard_obligation_list(result, mod, applicable: set) -> None:
    """Obligations the dashboard's applicability engine excludes (applicable_obligations) are not applicable even when
    an article's module reports them — e.g. Art 12's module reports ART26-OBL-6 (deployer log keeping), excluded for a
    deployer that is not high-risk (§16.1; acceptance run E, 2026-10-08). The article's overall level is computed again
    from the findings afterwards: Art. 111 read "unable_to_determine" with all four findings not applicable (found on
    the production site, 2026-10-22). cl_scan_all and cl_scan both apply it."""
    from core.protocol import ComplianceLevel as _CL
    changed = False
    for f in result.findings:
        oid = f.obligation_id or ""
        if oid.endswith(("-NOT-APPLICABLE", "-SCAN")) or oid in applicable:
            continue
        if f.level != _CL.NOT_APPLICABLE:
            f.level = _CL.NOT_APPLICABLE
            f.description = (
                "Not applicable per the repo's applicability profile on the ComplianceLint dashboard "
                "(Profiling Wizard answers). " + (f.description or "")
            ).strip()
            changed = True
    if changed:
        result.overall_level = mod._compute_overall_level(result.findings)


def _saved_finding_levels(project_path: str, article_number: int) -> dict[str, dict]:
    """{obligation_id: {"level", "status"}} as the article's last scan was saved (.compliancelint/local/articles)."""
    from core.state import _article_path
    try:
        with open(_article_path(project_path, article_number), "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        oid: {"level": f.get("level"), "status": f.get("status")}
        for oid, f in (saved.get("findings") or {}).items() if isinstance(f, dict)
    }


def _saved_level_note(level: str, status: str | None) -> str:
    if status == "evidence_provided":
        return (f"Saved as {level}: evidence was provided for this obligation (cl_update_finding), so the scan's own "
                "level is upgraded; cl_sync puts this level on the dashboard.")
    return f"Saved as {level}; cl_sync puts this level on the dashboard."


def _overall_from_finding_dicts(findings: list[dict]) -> str:
    """The article's overall level from its findings, as BaseArticleModule._compute_overall_level computes it."""
    levels = [f.get("level") for f in findings if isinstance(f, dict) and not f.get("is_informational")]
    if not levels:
        return "unable_to_determine"
    active = [lv for lv in levels if lv != "not_applicable"]
    if not active:
        return "not_applicable"
    if all(lv == "compliant" for lv in active):
        return "compliant"
    if "non_compliant" in active:
        return "non_compliant"
    if "partial" in active:
        return "partial"
    return "unable_to_determine"


def _report_saved_levels(data: dict, project_path: str, article_number: int) -> None:
    """A scan report gives each finding the level its scan was saved with (series-2 recording, 2026-10-25, QA #38):
    a finding with evidence provided is saved as compliant when the scan finds it partial or unable to determine, and
    the dashboard shows that level after cl_sync — the scan's own level ("partial") made the assistant contradict
    the dashboard. The scan's level stays in `level_in_this_scan`; the article's overall level follows."""
    saved = _saved_finding_levels(project_path, article_number)
    changed = False
    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        s = saved.get(f.get("obligation_id") or "")
        if not s or not s.get("level") or s["level"] == f.get("level"):
            continue
        f["level_in_this_scan"] = f.get("level")
        f["level"] = s["level"]
        f["level_note"] = _saved_level_note(s["level"], s.get("status"))
        changed = True
    if changed:
        overall = _overall_from_finding_dicts(data.get("findings") or [])
        data["overall_level"] = overall
        if isinstance(data.get("compliance_summary"), dict):
            data["compliance_summary"]["overall"] = overall


def _apply_dashboard_overlay(report: dict, status_map: dict[str, str]) -> None:
    """Make a scan report agree with the dashboard once Human Gates answers and evidence are applied (found on the
    production site, 2026-10-21: after the obligations were confirmed in Human Gates — dashboard Compliant — a rescan
    still listed them under `pending_evidence` and said overall "partial").

    `status_map` = the dashboard's effective statuses (_fetch_effective_status_from_saas; not-applicable obligations are
    not listed). Pending items that are COMPLIANT there are dropped; `totals.findings_on_dashboard_now` and
    `dashboard_overall` report what the dashboard shows now. An empty map (not connected, unreachable) changes nothing.
    """
    if not status_map:
        return
    pending = report.get("pending_evidence")
    if isinstance(pending, dict):
        rows = [r for r in pending.get("obligations") or [] if status_map.get(r.get("obligation_id")) != "COMPLIANT"]
        if rows:
            pending["obligations"] = rows
            pending["count"] = len(rows)
        else:
            report.pop("pending_evidence", None)
    now, overall = _dashboard_counts(status_map)
    totals = report.setdefault("totals", {})
    totals["findings_on_dashboard_now"] = now
    if isinstance(totals.get("explanation"), str):
        totals["explanation"] += (
            " findings_on_dashboard_now is what the dashboard shows as of the last cl_sync — with the Human Gates answers"
            " and the evidence applied; cl_sync reports the numbers after its upload, quote those when the user asks"
            " where the project stands."
        )
    report["dashboard_overall"] = overall


def _dashboard_counts(status_map: dict[str, str]) -> tuple[dict, str]:
    """The dashboard's effective statuses as counts (`findings_on_dashboard_now`) and its overall level."""
    counts = {"compliant": 0, "non_compliant": 0, "needs_review": 0}
    for status in status_map.values():
        if status == "COMPLIANT":
            counts["compliant"] += 1
        elif status == "NON_COMPLIANT":
            counts["non_compliant"] += 1
        else:
            counts["needs_review"] += 1
    overall = "non_compliant" if counts["non_compliant"] else "needs_review" if counts["needs_review"] else "compliant"
    return {"unit": "findings (one per obligation, not-applicable ones not listed)", **counts}, overall


def _articles_from_earlier_scans(articles: dict, window_seconds: int = 600) -> dict[str, str]:
    """Articles whose saved scan is older than the newest one by more than `window_seconds` (a scan of all articles
    saves them within seconds): after a rescan of some articles, these were not rescanned and the upload carries their
    earlier results. {article key: scan_date}."""
    dates = {}
    for key, art in articles.items():
        raw = art.get("scan_date") if isinstance(art, dict) else None
        if not isinstance(raw, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        dates[key] = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc), raw)
    if not dates:
        return {}
    newest = max(d for d, _ in dates.values())
    return {k: raw for k, (d, raw) in dates.items() if (newest - d).total_seconds() > window_seconds}


def _saas_project_id(project_path: str, config: ProjectConfig) -> str | None:
    """The project id the SaaS knows this project by: the one cl_sync sends.

    `project_id` of .compliancelintrc (written by `npx compliancelint init`, for git repositories), else the UUID cached
    in .compliancelint/local/project.json. Read only: an id generated here would be one the SaaS has never seen. Never
    calls git (it can hang in MCP context, bug_mcp_tool_hang.md). Engine Q-064 (2026-12-10): the AI-observation tools
    read a local/meta.json that no scanner code writes, so they never found an id.
    """
    if config.project_id:
        return config.project_id
    from core import paths as cl_paths
    pj_file = cl_paths.project_file_str(project_path)
    if os.path.isfile(pj_file):
        try:
            with open(pj_file, "r", encoding="utf-8") as _f:
                data = json.load(_f)
        except (OSError, json.JSONDecodeError):
            return None
        return (data.get("project_id") or None) if isinstance(data, dict) else None
    return None


def _fetch_effective_status_from_saas(project_path: str) -> dict[str, str]:
    """§AT.19 Phase 4 (2026-05-13) — cross-surface consistency overlay.

    Fetches per-obligation EFFECTIVE compliance status from the SaaS
    dashboard's `/api/v1/projects/{project_id}/effective-status` endpoint
    so `cl_action_plan` (and any other scanner tool that calls this) can
    agree with what the user sees in the dashboard.

    Pre-Phase-4 drift: `cl_action_plan` returned raw scanner verdicts,
    ignoring SaaS-side `finding_responses` (wizard attestations,
    evidence uploads, rebuts). A user who attested to ART10-OBL-1 in
    the dashboard's HG wizard saw COMPLIANT there but still got
    "do ART10-OBL-1" in the IDE AI's `cl_action_plan` output.

    Returns:
        Map of obligation_id → effective status string. Empty dict when:
          - No api_key configured (caller should degrade silently)
          - Project not registered on SaaS
          - HTTP error / network failure (best-effort overlay)
          - No scan exists yet

    Never raises — overlay is best-effort and must not block the action
    plan if the dashboard is unreachable.
    """
    try:
        config = ProjectConfig.load(project_path)
        if not config.saas_api_key:
            return {}
        config.project_id = _saas_project_id(project_path, config) or ""
        saas_url = config.saas_url or "https://compliancelint.dev"
        if config.project_id:
            url = f"{saas_url}/api/v1/projects/{config.project_id}/effective-status"
        elif config.repo_name:
            # No project_id (it is written by `npx compliancelint init`, for git repos only): look the repo up by the
            # rc's repo_name, as cl_sync does (acceptance run A5b, 2026-10-07).
            from urllib.parse import quote
            url = f"{saas_url}/api/v1/repos/effective-status?repo={quote(config.repo_name, safe='')}"
        else:
            return {}
        import subprocess as _sp
        curl_flags = {}
        if hasattr(_sp, "CREATE_NO_WINDOW"):
            curl_flags["creationflags"] = _sp.CREATE_NO_WINDOW
        result = _sp.run(
            [
                "curl", "-s", "-S", "--max-time", "8",
                "-X", "GET", url,
                "-H", f"Authorization: Bearer {config.saas_api_key}",
                "-w", "\n%{http_code}",
            ],
            capture_output=True, text=True, timeout=10, **curl_flags,
        )
        lines = result.stdout.strip().rsplit("\n", 1)
        body_str = lines[0] if len(lines) > 1 else ""
        http_code = int(lines[-1]) if lines[-1].isdigit() else 0
        if http_code != 200 or not body_str:
            return {}
        body = json.loads(body_str)
        obligations = body.get("obligations") or {}
        if not isinstance(obligations, dict):
            return {}
        # Type guard — accept only string values.
        return {str(k): str(v) for k, v in obligations.items() if isinstance(v, str)}
    except Exception:
        # Network / parse / config failure — overlay is best-effort.
        return {}


@mcp.tool(**_result_limit_options(_LARGE_RESULT_MAX_CHARS))
def cl_action_plan(project_path: str, regulation: str = "eu-ai-act", article: int = 0) -> str:
    """Generate a human action plan for compliance.

    Scans articles and combines action items into a prioritized plan.
    Items requiring human judgment are marked accordingly.

    **Requires `cl_connect` for full action-plan content.** The plan
    surfaces detection_method + human_judgment_needed for each
    obligation, both of which live SaaS-side (§AA Option C). Without
    an api_key the tool still returns one entry per obligation but
    those fields are empty strings — the plan degrades to "scan all,
    review all" without specific detection guidance. Free sign-up at
    compliancelint.dev.

    §AT.19 Phase 4 (2026-05-13) — cross-surface overlay: actions whose
    obligation_id is already COMPLIANT or NOT_APPLICABLE in the SaaS
    dashboard (via wizard attestation / evidence upload / rebut) are
    downgraded to LOW priority + tagged
    `already_attested_in_dashboard=true`. The user sees these
    "done elsewhere" entries instead of being told to redo work they
    already attested to. Mismatch is logged in
    `dashboard_overlay_summary` for debugging.

    Args:
        project_path: Absolute path to the project directory.
        regulation: Which regulation (default: "eu-ai-act").
        article: Specific article number (0 = all articles).
    """
    refusal = _pack_refusal(regulation)
    if refusal:
        return json.dumps({"error": refusal.pop("error"), **refusal})

    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    _ensure_all_modules_loaded()

    # This project's last scan context from disk, so the plan works in a new MCP process and never uses another
    # project's in-memory context (acceptance run A5a, 2026-10-07).
    saved_ctx = _load_last_context(project_path)
    if saved_ctx is not None:
        BaseArticleModule.set_context(saved_ctx)

    # Check if project context is available (needed for scanning)
    if not BaseArticleModule.get_context():
        return json.dumps({
            "error": "No project context available. Run a scan first (cl_scan or cl_scan_all) before generating an action plan.",
            "fix": "Scan your project first (cl_scan or cl_scan_all), then request the action plan.",
        })

    # §AD.5b — Recital interpretive layer (full verbatim text, keyed
    # by article number). Same pattern as cl_explain.related_recitals.
    from core.obligation_lookup import recitals_for_article
    # v1.1.6 (2026-08-11 Bug C fix) — SUMMARY tier for Layer 2 to keep
    # cl_action_plan responses under MCP caps. Full atoms on demand via
    # cl_explain(obligation_id=..., limit=..., offset=...).
    from core.layer2_loader import (
        get_materials_summary_for_article,
        get_atoms_for_obligation,
    )
    related_recitals_by_article: dict[str, list[dict]] = {}
    # Layer 2 SUMMARY tier (v1.1.6) — doc metadata + per-obligation
    # atom counts. Pilot: 304 Art 50 atoms from C(2026) 5054 final.
    interpretive_materials_by_article: dict[str, list[dict]] = {}

    all_actions = []
    articles_covered = []
    # Obligations this project's scan finds not applicable: an action about only those is left out like one the
    # dashboard profile excludes (e1 to-do list, 2026-10-26: Art. 111(4) is always not applicable in the scan).
    scan_not_applicable: set = set()

    # The repo's applicability profile on the dashboard (Profiling Wizard answers), as the scan uses it: the plan covers
    # what applies to this repo. Series-2 recording, 2026-10-25 (QA #39): for a limited-risk chatbot the plan listed
    # 78 actions over all 45 article modules — GPAI systemic-risk duties as CRITICAL, high-risk duties as HIGH.
    plan_settings = _fetch_saas_scan_settings(ProjectConfig.load(project_path), project_path)
    if isinstance(plan_settings, dict) and not _entitled(plan_settings, regulation):
        refusal = _not_entitled(regulation, plan_settings.get("entitled_packs", []))
        return json.dumps({"error": refusal.pop("error"), **refusal})
    applicable_obligations: set | None = None
    human_gate_obligations: set = set()
    applicable_article_numbers: set | None = None
    if (isinstance(plan_settings, dict) and isinstance(plan_settings.get("applicable_obligations"), list)
            and plan_settings["applicable_obligations"]):
        applicable_obligations = set(plan_settings["applicable_obligations"])
        questionnaire = plan_settings.get("questionnaire")
        human_gate_obligations = set(questionnaire) if isinstance(questionnaire, dict) else set()
        if isinstance(plan_settings.get("applicable_articles"), list):
            # Article modules are keyed by number: a lettered article (art4a) has none.
            applicable_article_numbers = {
                k["number"] for a in plan_settings["applicable_articles"]
                if (k := parse_provision_key(a)) and not k["letter"]
            }

    target_articles = [article] if article > 0 else sorted(_modules.keys())
    if applicable_article_numbers is not None:
        target_articles = [a for a in target_articles if a in applicable_article_numbers]
    for art_num in target_articles:
        if art_num not in _modules:
            all_actions.append({
                "priority": "LOW",
                "article": f"Art. {art_num}",
                "action": f"Article {art_num} is not available in this version of ComplianceLint.",
                "details": f"Available articles: {sorted(_modules.keys())}",
                "effort": "N/A",
                "action_type": "error",
            })
            continue
        mod = _modules[art_num]
        try:
            scan_result = mod.scan(project_path)
            from core.protocol import ComplianceLevel as _CL
            scan_not_applicable.update(
                f.obligation_id for f in scan_result.findings
                if getattr(f, "obligation_id", None) and f.level == _CL.NOT_APPLICABLE)
            plan = mod.action_plan(scan_result)
            all_actions.extend(plan.actions)
            articles_covered.append(f"Art. {art_num} ({mod.article_title})")
            # §AD.5b — attach Recitals for this article (empty list when none).
            recitals = recitals_for_article(art_num)
            if recitals:
                related_recitals_by_article[str(art_num)] = recitals
            # Layer 2 attach — SUMMARY tier only (v1.1.6). AI consumers
            # deep-dive per-obligation via cl_explain(obligation_id=...).
            l2_summary = get_materials_summary_for_article(art_num)
            if l2_summary:
                interpretive_materials_by_article[str(art_num)] = l2_summary
        except Exception as e:
            all_actions.append({
                "priority": "HIGH",
                "article": f"Art. {art_num}",
                "action": f"Module error: {e}",
                "details": "Could not scan this article. Check module configuration.",
                "effort": "N/A",
                "action_type": "error",
            })

    # Convert action objects to dicts first (uniform shape for overlay).
    action_dicts = []
    for a in all_actions:
        if hasattr(a, "to_dict"):
            action_dicts.append(a.to_dict())
        elif isinstance(a, dict):
            action_dicts.append(a)

    # Layer 2 (2026-08-10) — enrich each action with its obligation's
    # attached interpretive atoms, capped to top-3 to keep the action
    # entry manageable. Full atom list still available in
    # `interpretive_materials_by_article` for the article. Cap = 3 so
    # each action carries concrete EC-authoritative guidance without
    # ballooning the payload; AI can drill into the full doc via the
    # per-article key when needed.
    for action_dict in action_dicts:
        oid = action_dict.get("obligation_id") or action_dict.get("obligationId")
        if not oid or not isinstance(oid, str):
            continue
        atoms = get_atoms_for_obligation(oid)
        if atoms:
            action_dict["interpretive_atoms"] = atoms[:3]
            action_dict["interpretive_atoms_total"] = len(atoms)

    # Keep an action only when one of its obligations applies to the repo; name those obligations, and say whether a
    # person answers it in Human Gates (the repo's questionnaire) or the project has to change (QA #39).
    if applicable_obligations is not None:
        kept, not_applicable_refs = [], []
        for action_dict in action_dicts:
            oids = _action_obligation_ids(action_dict)
            relevant = [o for o in oids if o in applicable_obligations and o not in scan_not_applicable]
            if oids and not relevant:
                not_applicable_refs.append(str(action_dict.get("article") or ""))
                continue
            action_dict["obligation_ids"] = relevant
            action_dict["where"] = action_dict.get("where") or _action_where(relevant, human_gate_obligations)
            kept.append(action_dict)
        action_dicts = kept
        dashboard_applicability = {
            "applied": True,
            "actions_not_applicable": {"count": len(not_applicable_refs), "articles": sorted(set(not_applicable_refs))},
            "note": (
                "Only the obligations that apply to this repo under its Profiling Wizard answers on the dashboard. "
                "`where`: human_gates = a person answers it in the dashboard's Human Gates (with evidence where "
                "required); project = the code or the project's documents have to change; both = it covers "
                "obligations of both kinds."
            ),
        }
    else:
        # Without the dashboard there is no Human Gates to route to.
        for action_dict in action_dicts:
            action_dict.pop("where", None)
        dashboard_applicability = {
            "applied": False,
            "note": (
                "Not limited to what applies to this repo: the project is not connected to the ComplianceLint "
                "dashboard, or its settings could not be loaded, so every article is planned and many actions may not "
                "apply. Connect with cl_connect and complete the Profiling Wizard on the dashboard, then ask again."
            ),
        }

    # §AT.19 Phase 4 (2026-05-13) — Cross-surface overlay. Fetch
    # effective status from SaaS dashboard (Channel B overlay applied)
    # so actions whose obligation_id is COMPLIANT / NOT_APPLICABLE in
    # the dashboard are downgraded + tagged. Without this, AI in the
    # IDE keeps nagging users about obligations they already attested
    # to in the dashboard HG wizard.
    saas_status_map = _fetch_effective_status_from_saas(project_path)
    overlay_summary = {
        "fetched_from_dashboard": bool(saas_status_map),
        "actions_marked_already_attested": 0,
        "actions_marked_na_in_dashboard": 0,
    }
    if saas_status_map:
        for action_dict in action_dicts:
            # ActionItems carry an article reference, not an obligation id — map it (acceptance run A6, 2026-10-07:
            # matching on action.obligation_id never marked anything).
            oids = action_dict.get("obligation_ids") or _action_obligation_ids(action_dict)
            if not oids:
                continue
            dashboard_status = _dashboard_status_for(oids, saas_status_map)
            if dashboard_status is not None:
                action_dict["obligation_ids"] = oids
            if dashboard_status == "COMPLIANT":
                action_dict["already_attested_in_dashboard"] = True
                action_dict["dashboard_status"] = "COMPLIANT"
                action_dict["priority"] = "LOW"
                action_dict["details"] = (
                    (action_dict.get("details") or "")
                    + " | NOTE: This obligation is already marked COMPLIANT in the "
                    "ComplianceLint dashboard (via wizard attestation, evidence "
                    "upload, or other Channel B attestation). The user judged "
                    "this complete — do not nag them to redo it. Surface this "
                    "entry to confirm the attestation is still appropriate given "
                    "current code, but do not treat it as outstanding work."
                ).strip(" |")
                overlay_summary["actions_marked_already_attested"] += 1
            elif dashboard_status == "NOT_APPLICABLE":
                action_dict["already_attested_in_dashboard"] = True
                action_dict["dashboard_status"] = "NOT_APPLICABLE"
                action_dict["priority"] = "LOW"
                action_dict["details"] = (
                    (action_dict.get("details") or "")
                    + " | NOTE: This obligation has been marked NOT_APPLICABLE "
                    "in the dashboard (user rebut / wizard scope flip). Skip it "
                    "unless the user's profile has changed since the attestation."
                ).strip(" |")
                overlay_summary["actions_marked_na_in_dashboard"] += 1

    # Sort by priority (overlay-downgraded actions now bucket to LOW).
    priority_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    action_dicts.sort(key=lambda x: priority_order.get(x.get("priority", "LOW"), 4))

    combined_plan = {
        "results_basis": RESULTS_BASIS_NOTICE,  # founder decision 2026-12-09
        "project": project_path,
        "articles_covered": articles_covered,
        "total_actions": len(action_dicts),
        "critical": sum(1 for a in action_dicts if a.get("priority") == "CRITICAL"),
        "high": sum(1 for a in action_dicts if a.get("priority") == "HIGH"),
        "medium": sum(1 for a in action_dicts if a.get("priority") == "MEDIUM"),
        "low": sum(1 for a in action_dicts if a.get("priority") == "LOW"),
        "actions": action_dicts,
        "dashboard_applicability": dashboard_applicability,
        **(
            {"by_where": {
                where: sum(1 for a in action_dicts if a.get("where") == where)
                for where in ("human_gates", "project", "both")
            }}
            if applicable_obligations is not None else {}
        ),
        # §AT.19 Phase 4 (2026-05-13) — overlay diagnostics. Tells the AI
        # client whether dashboard overlay was applied + how many actions
        # were downgraded. Empty / zero values when api_key missing or
        # SaaS unreachable; AI should fall back to raw scanner verdicts.
        "dashboard_overlay_summary": overlay_summary,
        # §AD.5b — Recital interpretive layer keyed by article number. Empty dict when no covered article has
        # mapped Recitals OR when recitals.json is unavailable. A plan for ONE article carries the verbatim Recital
        # text (decision 2026-05-04). A plan for ALL articles carries the Recital numbers: the text was 254,222 of
        # 328,871 characters there (2026-10-11) and pushed the plan past what an AI client keeps in the
        # conversation, so the assistant no longer saw the actions themselves (founder decision 2026-10-11).
        **(
            {"related_recitals_by_article": related_recitals_by_article}
            if article > 0
            else {
                "related_recital_numbers_by_article": {
                    art: [r.get("number") for r in recs] for art, recs in related_recitals_by_article.items()
                },
                "related_recitals_note": (
                    "Recital numbers only. For the verbatim Recital text related to an article, call "
                    "cl_explain(article=N) or cl_action_plan(article=N)."
                ),
            }
        ),
        # Layer 2 (2026-08-10) — EU-authoritative interpretive materials
        # keyed by article number. Pilot: 304 atoms on Art 50 from EC
        # Guidelines C(2026) 5054 final. Each atom carries byte-verbatim
        # text + paragraph anchor + source PDF URL + SHA256 for
        # hallucination-free citation. Empty dict when no covered article
        # has mapped Layer 2 materials.
        "interpretive_materials_by_article": interpretive_materials_by_article,
        "disclaimer": (
            hs_texts.ACTION_PLAN_DISCLAIMER + " "
            + (
                "Verbatim EU AI Act Recital text in `related_recitals_by_article` is drawn from "
                "the official Regulation (EU) 2024/1689 PDF (via pdfplumber) — use as ground "
                "truth when interpreting the Articles. "
                if article > 0
                else "`related_recital_numbers_by_article` lists the EU AI Act Recitals related to each article; "
                "fetch the verbatim text (official Regulation (EU) 2024/1689 PDF, via pdfplumber) with "
                "cl_explain(article=N) and use it as ground truth when interpreting the Articles. "
            )
            + "Layer-2 EU-authoritative interpretive materials in "
            "`interpretive_materials_by_article[]` are SUMMARY tier "
            "(v1.1.6) — doc metadata + per-obligation atom counts; "
            "fetch verbatim atoms via cl_explain(obligation_id=..., "
            "limit=10, offset=0). Per-action top-3 in "
            "`interpretive_atoms[]` carry byte-verbatim EC Guidelines / "
            "CoP / EDPB text with paragraph anchors — cite these when "
            "generating concrete how-to-fix guidance for the user."
        ),
    }
    return append_upgrade_hint(
        json.dumps(combined_plan, indent=2, ensure_ascii=False, default=str),
        "cl_action_plan",
        project_path=project_path,
    )


@mcp.tool()
def cl_check_updates() -> str:
    """Check for EU AI Act regulation updates.

    Returns the current status of relevant standards and upcoming deadlines.
    """
    from core import application_dates, harmonised_standards

    _check_updates_response = json.dumps({
        "last_checked": application_dates._today().isoformat(),
        "regulation_text_version": application_dates.regulation_text_version(),
        # Art. 113 / Art. 111 dates as amended by Regulation (EU) 2026/1744 —
        # scanner/data/application_dates.json; status computed against today.
        "upcoming_deadlines": application_dates.milestones_status(),
        "standards_status": [
            # harmonised standards cited in the OJ — core/harmonised_standards.py
            *(
                {
                    "standard": f"{std['reference']} — {std['title']}",
                    "status": harmonised_standards.update_check_status(std),
                    "presumption_of_conformity_from": std["presumption_from"],
                }
                for std in harmonised_standards.CITED_STANDARDS
            ),
            {
                "standard": "ISO/IEC DIS 24970 — AI System Logging",
                "status": "Draft International Standard",
                "relevance": "Directly relevant to Art. 12 compliance",
            },
        ],
        "modules_loaded": [
            f"Art. {n} ({m.article_title})" for n, m in sorted(_modules.items())
        ],
        "note": "Regulation tracking will be automated in future versions.",
        "scanner_update": _check_latest_version(),
    }, indent=2)
    return append_upgrade_hint(_check_updates_response, "cl_check_updates")


@mcp.tool()
def cl_interim_standard(article_number: int) -> str:  # Tool name kept for backward compat
    """Show the ComplianceLint compliance checklist for a specific article.

    ⚠️  This is ComplianceLint's INTERIM checklist — NOT an EU / ISO /
    CEN-CENELEC official standard. It fills the gap until official
    harmonized standards are published. The output payload includes
    a top-level `is_official_standard: false` flag and a
    `non_official_banner` so AI consumers do not mistake this for
    binding legal text.

    Args:
        article_number: The article number (e.g., 12 for Article 12).
    """
    _ensure_module_loaded(article_number)
    if article_number in _modules:
        standard = _modules[article_number].compliance_checklist()
        if standard:
            # §AD.5b — Recital interpretive layer.
            from core.obligation_lookup import recitals_for_article as _recitals_lookup
            _related_recitals = _recitals_lookup(article_number)

            # Q2 anti-misinterpretation enrichment: surface the
            # "not official" signal at the TOP LEVEL of the payload,
            # not buried inside _metadata.disclaimer. AI consumers
            # often quote top-level fields as authoritative; we must
            # make the non-official status impossible to miss.
            md = standard.get("_metadata", {}) if isinstance(standard, dict) else {}
            awaiting = ""
            if isinstance(md, dict):
                awaiting = str(md.get("awaiting_standard", "") or "")
            from core.harmonised_standards import STANDARD_STATUS, cited_for_article
            _cited = cited_for_article(article_number)
            # legal review 2026-10-21 — the article's text from core/harmonised_standards.py
            awaiting = STANDARD_STATUS.get(article_number, awaiting)

            enriched = {
                "is_official_standard": False,
                "non_official_banner": (
                    "⚠️ This is ComplianceLint's INTERIM compliance "
                    "checklist for the EU AI Act. It is NOT an "
                    "official EU / ISO / CEN-CENELEC standard and "
                    "carries no binding legal authority. Use it as a "
                    "practical implementation guide; consult the "
                    "official consolidated text of Regulation (EU) 2024/1689, as amended by "
                    "Regulation (EU) 2026/1744, for "
                    "binding requirements."
                ),
                "superseded_when": (
                    awaiting
                    or "An official harmonized standard has not been "
                    "announced for this article yet."
                ),
                # Harmonised standards cited in the OJ for this article (empty when none).
                "official_harmonised_standards": _cited,
                # §AD.5b — Recital interpretive layer (full verbatim
                # text). Empty list when no Recitals reference this
                # article OR when recitals.json is unavailable.
                "related_recitals": _related_recitals,
            }
            # Merge: new top-level fields first so they appear at the
            # head of the JSON, then existing payload (which keeps
            # _metadata.disclaimer for redundancy).
            if isinstance(standard, dict):
                enriched.update(standard)
            return append_upgrade_hint(
                json.dumps(enriched, indent=2, ensure_ascii=False),
                "cl_interim_standard",
            )
        return append_upgrade_hint(
            json.dumps({
                "error": f"No compliance checklist file found for Article {article_number}.",
                "fix": "This article's module exists but the checklist is not yet available.",
                "details": "The module exists but its interim-standard.json is missing.",
            }),
            "cl_interim_standard",
        )

    return append_upgrade_hint(
        json.dumps({
            "error": f"No module available for Article {article_number}.",
            "fix": f"Available articles: {sorted(_modules.keys())}.",
            "details": "More compliance checklists will be added as articles are decomposed.",
        }),
        "cl_interim_standard",
    )


@mcp.tool()
def cl_update_finding(
    project_path: str,
    obligation_id: str,
    action: str,
    evidence_type: str = "",
    evidence_value: str = "",
    justification: str = "",
    ai_choose: str = "",
    ai_answer_why: str = "",
) -> str:
    """Update a single compliance finding with evidence, rebuttal, or status change.

    ⚠️  If you need to update more than 3 findings, use cl_update_finding_batch instead.
    It accepts article-level evidence (one file covers all findings in an article)
    and requires only one user approval for the entire batch.

    ── Phase 3 (2026-05-21): AI Observation per finding ──
    When you (the IDE AI) form a per-obligation judgment, ALSO pass:
      ai_choose:      "yes" | "no" | "needs_review"
      ai_answer_why:  2-4 sentence explanation (MIN 20 chars enforced
                      server-side; anti-laziness invariant)

    Prior-observation read-back convention — AI-First flow YOU (the IDE
    AI) should follow (the MCP is a thin protocol layer, NOT an AI invoker):

      1. BEFORE forming your judgment, call cl_get_ai_observation
         (project_path, obligation_id=...) to fetch any prior AI
         observation for this obligation. This issues a GET to the
         SaaS endpoint — no AI invocation, just a read.
      2. IF a prior observation exists AND your judgment will differ
         from it, fold the prior into your own reasoning:
         "Prior observation said {prior.ai_choose} because:
          {prior.ai_answer_why}. I'm about to write {new.ai_choose}.
          Why did my judgment change?" — and answer that question
         honestly in your ai_answer_why so the user can follow your
         reasoning when they next open the dashboard.
      3. Call cl_update_finding with your new ai_choose +
         ai_answer_why. There is NO server-side check that flags an
         un-acknowledged flip — the AI-vs-user red dot (Phase 3) is
         the user-facing safety signal that catches divergence between
         your judgment and the user's wizard answer. Explaining a
         self-flip in ai_answer_why is convention, not enforcement.
      4. The SaaS POST response ALSO returns the prior + a `changed`
         flag (in result["ai_observation"]["prior"] +
         result["ai_observation"]["changed"]) — useful as
         after-the-fact confirmation that the prior you read in step 1
         matches the prior the server had at write time.

    Per kisum 2026-05-21 design decisions A (min 20 chars), C (one
    obligation per call), D (REPLACE on UPSERT — no history kept;
    prior-fetch reads current row before each write), F (ai_choose +
    ai_answer_why naming).

    ── Phase 4 (2026-05-21): URL / file:// evidence handling (AI-First) ──
    When the evidence the user is citing is a URL (https://, http://) or
    a local file path (file://, /abs/path, relative repo path that you
    haven't already read), YOU (the IDE AI) MUST fetch / read it
    YOURSELF using your built-in WebFetch / Read tools BEFORE forming
    ai_choose + ai_answer_why. Per kisum 2026-05-21 design decision:
    URL fetching is the IDE AI's native capability (with its own user-
    consent dialog + context-window management); MCP does NOT
    re-implement it. AI-First principle — don't duplicate what the
    host AI already does.

    Flow:
      1. User cites URL/file as evidence
      2. You (IDE AI) call your WebFetch/Read tool — the IDE prompts the
         user for permission (same UX as any other fetch/read)
      3. User approves → you analyse the fetched content
      4. You call cl_update_finding with ai_choose + ai_answer_why
         based on what you actually read
      5. If user DECLINES the fetch (or URL is unreachable):
         ai_choose="needs_review",
         ai_answer_why="Evidence URL not fetched (user declined or
                       unreachable: {short reason}). Cannot verify
                       whether content satisfies obligation."

    Do NOT form an ai_choose="yes" verdict on URL/file evidence you
    haven't actually read — that's hallucinated attestation, which is
    the exact failure mode the AI Observation surface exists to prevent.

    HOW USERS INVOKE THIS — natural-language prompts in their MCP IDE.
    The AI is responsible for translating the user's intent into a
    correctly-formed cl_update_finding call. Users do NOT type the
    function name themselves.

    Example user prompts that should result in cl_update_finding calls:
      • "I have evidence for Art.50 transparency in docs/transparency.md
         — please update the finding"
         → AI calls cl_update_finding(<path>, "ART50-OBL-1",
           "provide_evidence", "repo_file", "docs/transparency.md")

      • "Mark ART51-OBL-1 as not applicable — we are not a GPAI provider"
         → AI calls cl_update_finding(<path>, "ART51-OBL-1", "rebut",
           justification="System is not a GPAI model per Art. 3(63)
           definition. Narrow task-specific recommender, no general
           capability across distinct tasks.")

      • "Defer ART9-OBL-1 risk-management documentation until Q3"
         → AI calls cl_update_finding(<path>, "ART09-OBL-1", "defer",
           justification="Targeted Q3 2026 — risk-management process
           formalization underway, draft in docs/risk/")

      • "We already addressed the ART12 logging gap — file is
         src/logging.py line 34"
         → AI calls cl_update_finding(<path>, "ART12-OBL-1",
           "provide_evidence", "git_path", "src/logging.py:34")

    IMPORTANT — AI MUST VERIFY EVIDENCE BEFORE CALLING THIS TOOL:

    Before calling cl_update_finding with action="provide_evidence", you MUST:
    1. READ the finding's description to understand what the obligation requires
    2. READ the evidence the user is providing (file, URL, or text)
    3. EVALUATE whether the evidence ACTUALLY satisfies the legal requirement
    4. Only call this tool if the evidence is SPECIFIC and SUFFICIENT

    REJECT vague evidence like:
    - "I think it's fine" → Ask: "What specifically satisfies Art.X requirement?"
    - "We have docs somewhere" → Ask: "Where exactly? Please provide the file path."
    - "Partially done" → Do NOT attest. Ask what remains to be done.

    ACCEPT specific evidence like:
    - "docs/risk-management.md Section 2 lists 7 identified risks with mitigations"
    - "src/logging.py implements structlog with JSON output, retention 365 days"
    - "Confirmed: system is high-risk under Annex III 5(b), classification accepted"

    This is critical: evidence_provided findings are upgraded to COMPLIANT on next scan.
    Poor evidence → false COMPLIANT → legal liability for the user.

    Actions:
      - provide_evidence: Attach verified evidence to a finding (AI MUST verify first)
      - rebut: Challenge a finding with justification (suppression)
      - acknowledge: Mark a finding as acknowledged (accepted risk)
      - defer: Defer remediation to a later date
      - resolve: Mark as fixed, pending re-scan verification

    Requires a previous scan (state.json must exist). Does NOT trigger a re-scan.

    Attester identity is automatically read from:
      1. .compliancelintrc "attester" field (name/email/role)
      2. Git config (user.name / user.email)
      3. If neither available, the operation is rejected.

    Args:
        project_path: Absolute path to the project directory.
        obligation_id: The obligation to update (e.g. "ART12-OBL-1").
        action: One of: provide_evidence, rebut, acknowledge, defer, resolve.
        evidence_type: v4 storage kind for provide_evidence — one of:
            text          — inline declaration (specific, not vague)
            repo_file     — file path in the repo
            git_path      — repo path[:line], e.g. "src/api.py:34"
            url_reference — external URL (second-class — flag durability caveat)
        evidence_value: The evidence content (file path, repo path[:line],
            URL, or inline text per evidence_type).
        justification: Reason for rebuttal (for rebut action).
    """

    # Validate obligation_id format: ART{N}-OBL-{N}, ART{N}-EXC-{N}, ART{N}-CLS-{N}, ART04a-PERM-1, etc. (the pack's),
    # or the whole-article marker ART{N}-NOT-APPLICABLE of a scan
    if not obligation_id or not parse_finding_id(obligation_id):
        return json.dumps({
            "error": f"Invalid finding ID format: '{obligation_id}'.",
            "fix": "Check your findings on the ComplianceLint dashboard, or run cl_scan to see obligation IDs.",
            "details": "Expected format: ART{N}-OBL-{N} (e.g. ART12-OBL-1, ART50-OBL-2).",
        })

    # Validate action
    _VALID_ACTIONS = {"provide_evidence", "rebut", "acknowledge", "defer", "resolve"}
    if action not in _VALID_ACTIONS:
        return json.dumps({
            "error": f"Invalid action: '{action}'.",
            "fix": f"Use one of: {sorted(_VALID_ACTIONS)}.",
        })

    # Read attester identity (config > git config > reject)
    from core.config import ProjectConfig
    config = ProjectConfig.load(project_path)
    attester = config.get_attester(project_path)

    if attester is None:
        return json.dumps({
            "error": "Cannot submit evidence without your name and email (for the audit trail).",
            "fix": (
                "Add attester_name and attester_email to .compliancelintrc. "
                "If the user already ran cl_connect(), their email should be in .compliancelintrc. "
                "If not, ask the user: 'What name and email should I use for the compliance audit trail?' "
                "Then write attester_name and attester_email to .compliancelintrc and retry."
            ),
            "example": {
                "attester_name": "User's full name",
                "attester_email": "user@company.com",
                "attester_role": "Developer (optional)",
            },
        })

    from core.state import update_finding
    result = update_finding(
        project_path=project_path,
        obligation_id=obligation_id,
        action=action,
        evidence_type=evidence_type,
        evidence_value=evidence_value,
        justification=justification,
        attester=attester,
    )

    # Phase 3 (2026-05-21): AI Observation per finding. POST to SaaS endpoint
    # AFTER local update succeeds. Fire-and-warn: a SaaS-side failure is
    # logged but does NOT fail the local update — graceful degradation if
    # the user is offline or saas_url is unreachable.
    if ai_choose and ai_answer_why:
        ai_obs_result = _post_ai_observation(
            project_path=project_path,
            obligation_id=obligation_id,
            ai_choose=ai_choose,
            ai_answer_why=ai_answer_why,
            source="mcp_update",
        )
        if ai_obs_result is not None:
            result["ai_observation"] = ai_obs_result

    return json.dumps(result, indent=2, default=str)


def _post_ai_observation(
    project_path: str,
    obligation_id: str,
    ai_choose: str,
    ai_answer_why: str,
    source: str,
) -> dict | None:
    """Phase 3 (2026-05-21) — POST one AI observation to SaaS.

    Reads the saas config from .compliancelintrc and the project id cl_sync sends (_saas_project_id).
    Returns the SaaS response dict (with prior + changed flag for cross-
    verify bookkeeping) on success, None on any failure (logged silently;
    the local update succeeds regardless).

    Validation duplicated client-side for fast-fail / better error msg
    (server still re-validates — defense in depth).
    """
    import urllib.request
    import urllib.error

    if ai_choose not in {"yes", "no", "needs_review"}:
        logger.warning(
            "cl_update_finding: invalid ai_choose=%r (must be yes/no/needs_review) — observation NOT posted",
            ai_choose,
        )
        return None
    if len(ai_answer_why.strip()) < 20:
        logger.warning(
            "cl_update_finding: ai_answer_why too short (%d chars, min 20) — observation NOT posted",
            len(ai_answer_why.strip()),
        )
        return None

    from core.config import ProjectConfig
    config = ProjectConfig.load(project_path)
    saas_url = (config.saas_url or "").rstrip("/")
    saas_api_key = config.saas_api_key
    if not saas_url or not saas_api_key:
        logger.debug("cl_update_finding: no SaaS configured (cl_connect not run) — ai_observation skipped")
        return None

    # The project id cl_sync sends (engine Q-064).
    project_id = _saas_project_id(project_path, config)
    if not project_id:
        logger.debug(
            "cl_update_finding: no project id (run `npx compliancelint init` in the project) — ai_observation skipped"
        )
        return None

    url = f"{saas_url}/api/v1/projects/{project_id}/ai-observation"
    body = json.dumps(
        {
            "obligation_id": obligation_id,
            "ai_choose": ai_choose,
            "ai_answer_why": ai_answer_why.strip(),
            "source": source,
        },
        ensure_ascii=True,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {saas_api_key}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
            logger.warning(
                "cl_update_finding: ai_observation POST returned HTTP %d (continuing without)",
                resp.status,
            )
            return None
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as e:
        logger.warning("cl_update_finding: ai_observation POST failed: %s (continuing without)", e)
        return None


@mcp.tool()
def cl_get_ai_observation(
    project_path: str,
    obligation_id: str = "",
) -> str:
    """Phase 3 (2026-05-21) — read AI Observation(s) for an obligation.

    The prior-fetch counterpart of cl_update_finding's ai_choose /
    ai_answer_why params. Use this BEFORE forming a new judgment for
    an obligation so you can detect prior reasoning + augment your own
    judgment with the prior context (per the AI-First read-back
    convention documented in cl_update_finding).

    Args:
        project_path: Absolute path to the project directory.
        obligation_id: Optional. If provided, returns ONLY that
            obligation's observation (or null if none). If omitted,
            returns the FULL map { obligation_id: observation } for
            every obligation in the latest scan that has an
            ai_observation row.

    Returns: JSON. Two shapes depending on obligation_id:
      - Single (obligation_id given):
          { "project_id": "...", "obligation_id": "...",
            "observation": { ai_choose, ai_answer_why, source,
                             finding_id, updated_at } | null }
      - Map (obligation_id omitted):
          { "project_id": "...", "scan_id": "...",
            "observations": { "<oid>": { ai_choose, ... }, ... } }

    Graceful degradation (returns null observation / empty map):
      - cl_connect not run (no saas_url / saas_api_key)
      - no project id (`npx compliancelint init` not run in the project)
      - SaaS POST endpoint unreachable / 4xx-5xx
    None of these are errors — the IDE AI should treat absence as
    "no prior to read back" and proceed to form a fresh judgment
    without prior context.
    """
    import urllib.request
    import urllib.error

    if obligation_id and not parse_finding_id(obligation_id):
        return json.dumps({
            "error": f"Invalid obligation_id format: '{obligation_id}'.",
            "details": "Expected format: ART{N}-OBL-{N} (e.g. ART12-OBL-1).",
        })

    from core.config import ProjectConfig
    config = ProjectConfig.load(project_path)
    saas_url = (config.saas_url or "").rstrip("/")
    saas_api_key = config.saas_api_key
    if not saas_url or not saas_api_key:
        # cl_connect not run — return empty graceful result so the
        # IDE AI can proceed as "no prior context available".
        return json.dumps({
            "project_id": None,
            "observations": {} if not obligation_id else None,
            "observation": None if obligation_id else None,
            "note": "SaaS not configured (cl_connect not run) — no prior observation lookup possible",
        })

    # The project id cl_sync sends (engine Q-064).
    project_id = _saas_project_id(project_path, config)
    if not project_id:
        return json.dumps({
            "project_id": None,
            "observations": {} if not obligation_id else None,
            "observation": None if obligation_id else None,
            "note": "No project id for this project — run `npx compliancelint init` in the project (it writes "
                    "project_id to .compliancelintrc), then cl_sync",
        })

    url = f"{saas_url}/api/v1/projects/{project_id}/ai-observation"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {saas_api_key}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                logger.warning(
                    "cl_get_ai_observation: SaaS GET returned HTTP %d (returning empty)",
                    resp.status,
                )
                return json.dumps({
                    "project_id": project_id,
                    "observations": {} if not obligation_id else None,
                    "observation": None if obligation_id else None,
                })
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as e:
        logger.warning("cl_get_ai_observation: SaaS GET failed: %s (returning empty)", e)
        return json.dumps({
            "project_id": project_id,
            "observations": {} if not obligation_id else None,
            "observation": None if obligation_id else None,
        })

    observations = body.get("observations", {}) if isinstance(body, dict) else {}

    if obligation_id:
        single = observations.get(obligation_id)
        return json.dumps({
            "project_id": project_id,
            "obligation_id": obligation_id,
            "observation": single,  # dict or None
        }, indent=2)

    return json.dumps({
        "project_id": project_id,
        "scan_id": body.get("scan_id") if isinstance(body, dict) else None,
        "observations": observations,
    }, indent=2)


@mcp.tool()
def cl_update_finding_batch(
    project_path: str,
    updates: str,
) -> str:
    """Update multiple compliance findings in one call.

    Use this instead of calling cl_update_finding repeatedly. One approval from
    the user covers the entire batch — no need to approve each finding separately.

    IMPORTANT — same evidence quality rules as cl_update_finding apply:
    AI MUST verify each piece of evidence is specific and sufficient.

    ── Two modes ──

    Mode 1: Per-obligation updates (explicit)
    Each update targets a specific obligation_id:
    [
      {"obligation_id": "ART09-OBL-1", "action": "provide_evidence",
       "evidence_type": "repo_file", "evidence_value": "docs/risk-management.md"},
      {"obligation_id": "ART50-EXC-1", "action": "rebut",
       "justification": "System is not deployed in biometric context"}
    ]

    Phase 3 (2026-05-21): each per-obligation item MAY also include
    `ai_choose` ("yes"/"no"/"needs_review") + `ai_answer_why` (2-4 sentence
    explanation, min 20 chars). When present, the MCP POSTs an AI
    observation to SaaS after the local update succeeds.

    Cross-verify anti-hallucination flow — AI-First (per cl_update_finding
    docstring): YOU (IDE AI) should fetch prior observations via
    cl_get_ai_observation BEFORE forming new judgments, so you can
    augment your own reasoning when flipping a verdict. The SaaS POST
    response ALSO returns prior + a `changed` flag (in each item of
    result["ai_observations"]) — useful as after-the-fact confirmation
    that your pre-write fetch saw the same prior as the server. An
    ai_answer_why that silently flips a verdict without acknowledging
    the prior reasoning is the exact failure mode this surface exists
    to prevent.

    Article-level items DO NOT auto-mint observations — the AI must
    classify each expanded obligation separately if needed.

    Example with AI observation:
    [
      {"obligation_id": "ART09-OBL-1", "action": "provide_evidence",
       "evidence_type": "repo_file", "evidence_value": "docs/risk-management.md",
       "ai_choose": "yes",
       "ai_answer_why": "docs/risk-management.md Section 2 lists 7 identified risks with mitigations and is dated 2026-04, satisfying the continuous risk management requirement of Art 9(1)."}
    ]

    Phase 4 (2026-05-21): URL / file:// evidence — AI-First. Same rule
    as cl_update_finding: YOU (IDE AI) must fetch/read the URL or file
    YOURSELF before forming ai_choose. Use your WebFetch / Read tool
    (which prompts the user for consent through the IDE's standard
    dialog). If the user declines or fetch fails:
      "ai_choose": "needs_review",
      "ai_answer_why": "Evidence URL not fetched (user declined or
                       unreachable: {reason}). Cannot verify."
    Do NOT hallucinate ai_choose="yes" on unread URLs — that's the
    exact failure mode this surface exists to prevent.

    Mode 2: Article-level evidence (recommended for bulk evidence)
    Use "article" instead of "obligation_id" — one piece of evidence auto-applies
    to ALL open findings in that article:
    [
      {"article": "art9", "action": "provide_evidence",
       "evidence_type": "repo_file", "evidence_value": "docs/risk-management.md"},
      {"article": "art12", "action": "provide_evidence",
       "evidence_type": "git_path", "evidence_value": "src/logging_middleware.py:34"}
    ]
    This expands internally: art9 with 11 open findings → 11 updates, all pointing
    to the same evidence file. Much more natural than listing each obligation.

    You can mix both modes in one batch.

    Args:
        project_path: Absolute path to the project directory.
        updates: JSON array of update objects (per-obligation or article-level).

    Returns: JSON with updated count, errors, and per-item details.
    """

    # Parse updates JSON
    try:
        updates_list = json.loads(updates)
    except (json.JSONDecodeError, TypeError) as e:
        return dump_error(f"Invalid updates JSON: {e}")

    if not isinstance(updates_list, list):
        return dump_error("updates must be a JSON array")

    if len(updates_list) == 0:
        return dump_error("updates array is empty")

    # ── Separate article-level items from obligation-level items ──
    article_items = []
    obligation_items = []
    for upd in updates_list:
        if not isinstance(upd, dict):
            continue
        if upd.get("article") and not upd.get("obligation_id"):
            article_items.append(upd)
        else:
            obligation_items.append(upd)

    # Expand article-level evidence into per-obligation updates
    expanded_from_articles = []
    if article_items:
        from core.state import expand_article_evidence
        expanded_from_articles = expand_article_evidence(project_path, article_items)

    # Validate obligation-level items
    errors = []
    valid_updates = []
    _VALID_ACTIONS = {"provide_evidence", "rebut", "acknowledge", "defer", "resolve"}

    for i, upd in enumerate(obligation_items):
        if not isinstance(upd, dict):
            errors.append({"index": i, "error": "Update must be an object"})
            continue
        obl_id = upd.get("obligation_id", "")
        action = upd.get("action", "")
        if not obl_id or not parse_finding_id(obl_id):
            errors.append({"index": i, "obligation_id": obl_id, "error": "Invalid finding ID format"})
            continue
        if action not in _VALID_ACTIONS:
            errors.append({"index": i, "obligation_id": obl_id, "error": f"Invalid action: {action}"})
            continue
        valid_updates.append(upd)

    # Combine: expanded article-level + validated obligation-level
    valid_updates = expanded_from_articles + valid_updates

    if not valid_updates:
        return dump_error("No valid updates in batch", validation_errors=errors)

    # Resolve attester (once for entire batch)
    from core.config import ProjectConfig
    config = ProjectConfig.load(project_path)
    attester = config.get_attester(project_path)

    if attester is None:
        return json.dumps({
            "error": "Cannot submit evidence without your name and email (for the audit trail).",
            "fix": "Add attester_name and attester_email to .compliancelintrc.",
        })

    # Execute batch update
    from core.state import update_findings_batch
    result = update_findings_batch(
        project_path=project_path,
        updates=valid_updates,
        attester=attester,
    )

    if errors:
        result["validation_errors"] = errors
    if expanded_from_articles:
        result["article_expansion"] = {
            "article_items_received": len(article_items),
            "obligations_expanded": len(expanded_from_articles),
        }

    # Phase 3 (2026-05-21): per-item AI Observation. Each batch item may
    # include `ai_choose` + `ai_answer_why`. For items that do, POST one
    # ai_observation per (obligation_id) to SaaS after the local batch
    # update succeeds. Article-level items don't get observations here —
    # observations are per-obligation, and article-level evidence is
    # auto-expanded above; the AI would need to classify each expanded
    # obligation separately (which it can via a separate batch).
    ai_observation_results: list[dict] = []
    for upd in obligation_items:
        obl_id = upd.get("obligation_id", "")
        ai_choose_val = upd.get("ai_choose", "")
        ai_answer_why_val = upd.get("ai_answer_why", "")
        if not (obl_id and ai_choose_val and ai_answer_why_val):
            continue
        posted = _post_ai_observation(
            project_path=project_path,
            obligation_id=obl_id,
            ai_choose=ai_choose_val,
            ai_answer_why=ai_answer_why_val,
            source="mcp_update",
        )
        if posted is not None:
            ai_observation_results.append(posted)
    if ai_observation_results:
        result["ai_observations"] = ai_observation_results

    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def cl_verify_evidence(project_path: str) -> str:
    """Load and return compliance evidence declared by the project maintainer.

    Reads compliance-evidence.json from the project root and returns
    structured verification instructions for each evidence item.

    IMPORTANT — AI CLIENT WORKFLOW (v4 storage kinds):
    Every item ships with a `verification_instruction` the AI client must follow.
    For each item, judge whether the cited content adequately satisfies the
    obligation. Reject vague text. Accept specific evidence.
      - storage_kind="text"          → Judge the inline declaration directly.
      - storage_kind="repo_file"     → Use Read to inspect the file bytes.
      - storage_kind="git_path"      → Use Read on the cited path[:line].
      - storage_kind="url_reference" → Use WebFetch on the URL. Flag the
                                       second-class durability caveat in the
                                       final report.

    After verification, synthesize scan findings + evidence into a final report:
      - Finding was NON_COMPLIANT + evidence verified adequate → COMPLIANT (verified)
      - Finding was NON_COMPLIANT + evidence inadequate → still NON_COMPLIANT
      - Finding was NON_COMPLIANT + url_reference verified → COMPLIANT with
        second-class caveat (durability/provenance not proven)

    Args:
        project_path: Absolute path to the project directory.
    """
    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    evidence = load_evidence(project_path)

    if evidence.load_error:
        return json.dumps({
            "error": f"Failed to parse compliance-evidence.json: {evidence.load_error}",
            "fix": (
                "Check that compliance-evidence.json is valid JSON and uses v4 storage "
                "kinds: text, repo_file, git_path, url_reference. Pre-v4 kinds (url, "
                "file, attestation, screenshot, google_drive, github) are rejected."
            ),
            "details": f"File: {evidence.evidence_file}",
        })

    if not evidence.has_evidence:
        return json.dumps({
            "evidence_file": evidence.evidence_file,
            "found": False,
            "fix": (
                "Create a compliance-evidence.json file in your project root to declare "
                "evidence for obligations that cannot be detected from source code alone "
                "(e.g., external Terms of Service, Privacy Policy URLs, configuration files)."
            ),
            "schema_example": {
                "evidence": {
                    "ART13": {
                        "storage_kind": "url_reference",
                        "location": "https://yourcompany.com/terms",
                        "description": "Terms of Service including AI system description and limitations",
                        "provided_by": "Legal Team"
                    },
                    "ART50-ai-disclosure": {
                        "storage_kind": "repo_file",
                        "location": "docs/legal/ai-disclosure.md",
                        "description": "AI interaction disclosure page shown to users on first login",
                        "provided_by": "Legal Team"
                    },
                    "ART12-OBL-6": {
                        "storage_kind": "git_path",
                        "location": "src/logging/retention.py:12",
                        "description": "Log retention configured for 12 months at line 12.",
                        "provided_by": "DevOps Team"
                    },
                    "ART09-OBL-1": {
                        "storage_kind": "text",
                        "description": "Risk-management process documented in docs/risk.md §2 (7 risks identified, mitigations listed).",
                        "provided_by": "Compliance Team"
                    }
                }
            }
        })

    summary = evidence.to_summary_dict()
    summary["found"] = True
    summary["verification_instructions"] = (
        "Process each item in the 'items' array. Every item carries a "
        "'verification_instruction' field — follow it. Judge adequacy strictly: "
        "reject vague text, accept specific evidence. For url_reference items, "
        "flag the second-class durability/provenance caveat in your report. "
        "Use related_recitals_by_article for the official interpretive context "
        "behind each obligation when judging evidence adequacy.\n\n"
        "§AT.19 Phase 4 (2026-05-13) — INCONSISTENCY CHECK (load-bearing): "
        "For each evidence item, cross-check the user's description / note "
        "AGAINST the resulting finding status. If the description contains "
        "language suggesting INCOMPLETENESS (e.g., 'Part 2 to follow', "
        "'second batch coming later', 'TODO: upload remaining files', "
        "'placeholder pending', 'WIP', 'temporary', 'will replace', "
        "'see also: missing doc') BUT the finding is marked COMPLIANT, "
        "flag this as an INCONSISTENCY in your final report. The user "
        "may have clicked Save with an incomplete attestation — surface "
        "this so they can either complete the upload or downgrade the "
        "status. Same applies to placeholder content like 'TBD', "
        "'lorem ipsum', or single-line summaries claiming to cover "
        "entire articles. The dashboard cannot detect this; only AI "
        "natural-language judgement can. Inconsistencies do NOT change "
        "the status automatically — they appear as a separate "
        "'inconsistencies' section in your output so the user decides."
    )

    # §AG.2 (2026-05-04 evening) — Recital interpretive layer keyed
    # by article number. Each evidence item references an obligation
    # ID (e.g., "ART13", "ART50-ai-disclosure", "ART12-OBL-6"); we
    # extract the article number and surface its Recitals so the AI
    # consumer can ground evidence-adequacy judgement in the official
    # text instead of guessing what the regulation actually requires.
    from core.obligation_lookup import recitals_for_article as _recitals_for_article
    related_recitals_by_article: dict[str, list[dict]] = {}
    items = summary.get("items") or []
    if isinstance(items, list):
        article_nums: set[int] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("obligation_id") or item.get("id") or "")
            parsed = parse_finding_id(oid, ignore_case=True)
            if parsed:
                article_nums.add(parsed["number"])
        for art_num in sorted(article_nums):
            recs = _recitals_for_article(art_num)
            if recs:
                related_recitals_by_article[str(art_num)] = recs
    summary["related_recitals_by_article"] = related_recitals_by_article

    return append_upgrade_hint(
        json.dumps(summary, indent=2, ensure_ascii=False),
        "cl_verify_evidence",
        project_path=project_path,
    )


# ── Internal helpers ──

def _save_last_context(project_path: str, ctx, scanned_article: int | None = None) -> None:
    """Keep the scan's project context on disk for cl_action_plan (best effort — never fails a scan).

    scanned_article: the one article this call scanned, or None for a scan of all articles. A scan of one article
    keeps the saved answers of an article it was given no answers for (absent, or present with nothing filled in):
    cl_action_plan rescans each article with this context. Answers given for another article are saved, because a
    module may read them (Art. 19 reads the Art. 12 answers, Art. 43 the Art. 6 answers). Series-3 recording
    (2026-10-28): a rescan of Art. 9 and 13 with the answers of 12 articles replaced the saved answers of the other
    33, and the plan fell from 85 to 44 actions.
    """
    try:
        if not isinstance(ctx, ProjectContext):
            return
        from core import paths as cl_paths
        to_save = ctx
        if scanned_article is not None and isinstance(ctx.compliance_answers, dict):
            saved = _load_last_context(project_path)
            if saved is not None and isinstance(saved.compliance_answers, dict):
                own_key = f"art{scanned_article}"
                answers = dict(saved.compliance_answers)
                for key, value in ctx.compliance_answers.items():
                    if key in (own_key, "_scope") or key not in answers or not _answers_left_empty(value):
                        answers[key] = value
                to_save = dataclasses.replace(ctx, compliance_answers=answers)
        cl_paths.ensure_local_dir(project_path)
        cl_paths.last_context_file(project_path).write_text(to_save.to_json(), encoding="utf-8")
    except Exception as e:  # disk full / permissions — the scan result matters more
        logger.warning("could not save last_context.json: %s", e)


def _answers_left_empty(article_answers) -> bool:
    """True for an article's answers with nothing filled in (the template's null / "" / [] values)."""
    if not isinstance(article_answers, dict):
        return article_answers in (None, "", [], {})
    return all(v in (None, "", [], {}) for v in article_answers.values())


def _load_last_context(project_path: str):
    """The project context saved by the last scan of this project, or None."""
    try:
        from core import paths as cl_paths
        f = cl_paths.last_context_file(project_path)
        if not f.is_file():
            return None
        return ProjectContext.from_json(f.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("could not read last_context.json: %s", e)
        return None


def _scan_single_article(article_number: int, project_path: str, context=None, regulation: str = "eu-ai-act") -> str:
    """Scan a project for a specific article's compliance.

    Args:
        article_number: Article number to scan.
        project_path: Absolute path to the project directory.
        context: ProjectContext object (parsed, not JSON string).
        regulation: Which regulation to scan against (default: "eu-ai-act").
    """
    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    from core.scanner_log import get_scanner_logger
    slog = get_scanner_logger(project_path)
    slog.info("scan: article %d started (regulation=%s)", article_number, regulation)

    # Lazy-load the module if not yet loaded
    logger.info("Art. %d — loading module...", article_number)
    _ensure_module_loaded(article_number)

    if article_number not in _modules:
        return json.dumps({
            "error": f"Article {article_number} module not available.",
            "fix": f"Available articles: {sorted(_modules.keys())}.",
        })

    logger.info("Art. %d — scanning %s...", article_number, project_path)

    mod = _modules[article_number]

    # Context is required — return clear error immediately rather than letting
    # scan() raise RuntimeError mid-execution (which can corrupt the MCP pipe on Windows)
    if context is None:
        logger.error("Art. %d — no project_context provided", article_number)
        return json.dumps({
            "error": (
                "project_context is required. Call cl_analyze_project() first, "
                "understand the project, then pass your enriched context JSON."
            ),
            "fix": "Call cl_analyze_project() first, then pass its output as project_context.",
            "details": f"Article {article_number} requires project context for scanning.",
        })

    BaseArticleModule.set_context(context)
    _save_last_context(project_path, context, scanned_article=article_number)

    try:
        result = mod.scan(project_path)
    except Exception as e:
        logger.error("Art. %d — scan ERROR: %s", article_number, e)
        return dump_error(str(e), article=article_number, type=type(e).__name__)

    # The dashboard's obligation list, as in cl_scan_all (2026-10-22: a single-article scan ignored it).
    _saas_obls = (context.compliance_answers.get("_scope") or {}).get("_applicable_obligations_from_saas")
    if isinstance(_saas_obls, list) and _saas_obls:
        _apply_dashboard_obligation_list(result, mod, set(_saas_obls))

    # Inject AI model attribution once at the ScanResult level (not per-finding)
    if context and getattr(context, "ai_model", ""):
        result.assessed_by = context.ai_model

    logger.info("Art. %d — scan complete: %s, %d findings", article_number, result.overall_level.value, len(result.findings))

    data = result.to_dict()

    # §AT.19 Phase 2d revision (2026-05-13): Approach (b) post-process
    # MOVED to cl_sync (server.py:cl_sync) so the IDE AI client sees the
    # art module's original verdict (preserves AI-hypothesis UX), while
    # SaaS dashboard receives post-process'd UTD+HG-hint findings (Bug 2
    # structural fix). This way the IDE experience stays informative
    # (user can read "AI thinks X but you should attest") and the
    # dashboard enforces attestation discipline.

    # Apply evidence annotations — evidence may explain non-compliant findings
    evidence = load_evidence(project_path)
    if evidence.has_evidence and "findings" in data:
        data["findings"] = apply_evidence_to_findings(data["findings"], evidence)
        data["evidence_summary"] = {
            "evidence_file_found": True,
            "total_evidence_items": evidence.total_items if hasattr(evidence, "total_items") else len(evidence.items),
            "note": (
                "Evidence annotations added to relevant findings. "
                "Call cl_verify_evidence() for full verification instructions."
            ),
        }

    # Per-article application dates (Art. 113 as amended) — scanner/data/application_dates.json
    from core import application_dates
    _dates = application_dates.article(article_number)

    # Scan metadata — which files Claude actually read (from _scan_metadata in compliance_answers)
    scan_meta = {}
    if context and hasattr(context, "compliance_answers"):
        raw_meta = context.compliance_answers.get("_scan_metadata", {})
        if raw_meta:
            files_read = raw_meta.get("files_read", [])
            total = raw_meta.get("total_project_files")
            notes = raw_meta.get("scan_notes", "")
            scan_meta = {
                "files_read_count": len(files_read) if isinstance(files_read, list) else 0,
                "total_project_files": total,
                "coverage_pct": (
                    round(len(files_read) / total * 100) if isinstance(files_read, list) and total else None
                ),
                "scan_notes": notes,
            }

    # The basis of the results, first in the output (founder decision 2026-12-09).
    data = {"results_basis": RESULTS_BASIS_NOTICE, **data}
    data["compliance_summary"] = {
        "article": f"Art. {article_number} ({mod.article_title})",
        "overall": result.overall_level.value,
        "regulation": "EU AI Act (Regulation (EU) 2024/1689, as amended by Regulation (EU) 2026/1744)",
        "regulation_text_version": application_dates.regulation_text_version(),
        "applicable_from": _dates["applicable_from"],
        **({"applicable_from_annex_i": _dates["applicable_from_annex_i"]}
           if "applicable_from_annex_i" in _dates else {}),
        **({"applicable_from_exceptions": _dates["exceptions"]} if "exceptions" in _dates else {}),
        # The module's own interim standard ID; None when the article has none.
        "compliance_checklist_version": (mod.compliance_checklist().get("_metadata") or {}).get("standard_id"),
        "compliance_checklist_note": (
            "ComplianceLint interim standard — operational interpretation of EU AI Act obligations "
            "pending official harmonised standards."
        ),
        "assessed_by": result.assessed_by or "not provided — set ai_model in project_context",
        "scan_date": result.scan_date,
        "scan_coverage": scan_meta or {"note": "not reported — add _scan_metadata to compliance_answers for audit trail"},
        "terminology": {
            "COMPLIANT": "Full compliance confirmed by AI assessment. Human legal sign-off still required.",
            "PARTIAL": "AI found supporting evidence. Human verification required before legal sign-off.",
            "NON_COMPLIANT": "AI found no evidence of compliance, or found prohibited patterns. Human review required.",
            "UNABLE_TO_DETERMINE": (
                "AI could not assess this obligation from available project information. "
                "Use ask mode (scan_mode=ask) for guided evidence collection."
            ),
            "NOT_APPLICABLE": "This article does not apply to this system based on risk classification.",
        },
        "disclaimer": (
            "This report is an AI-assisted compliance assessment, not a legal opinion. "
            "All findings require human review and legal counsel before use in regulatory submissions."
        ),
    }

    # Generate evidence_requests for ask mode
    # Only for PROCESS-type non-compliant findings that don't already have evidence
    config = ProjectConfig.load(project_path)
    if config.is_ask_mode:
        evidence_requests = _build_evidence_requests(
            article_number, mod.article_title, data.get("findings", [])
        )
        if evidence_requests:
            data["evidence_requests"] = evidence_requests
            data["ai_instruction"] = (
                "REQUIRED ACTION — scan_mode=ask is active. Multi-round evidence evaluation:\n\n"
                "STEP 1 — ASK (one question at a time):\n"
                "  For each item in evidence_requests, show the user the 'question' field.\n"
                "  Wait for their response before asking the next question.\n\n"
                "STEP 2 — EVALUATE (after user provides evidence):\n"
                "  - If URL: use WebFetch to fetch the content. Evaluate against acceptance_criteria.\n"
                "  - If file: use Read tool to read the file. Evaluate against acceptance_criteria.\n"
                "  - If attestation/description only: accept as ATTESTED (cannot be verified).\n"
                "  Report your evaluation using the evaluation_format structure:\n"
                "    status: COMPLIANT | NON_COMPLIANT | NEEDS_MORE\n"
                "    criteria_met: which obligation atoms are satisfied\n"
                "    criteria_missing: which atoms are still not satisfied\n"
                "    specific_ask: (if NEEDS_MORE) the exact follow-up question\n\n"
                "STEP 3 — FOLLOW UP (if status=NEEDS_MORE):\n"
                "  Ask the user the specific_ask question. Evaluate again. Repeat until\n"
                "  status is COMPLIANT or NON_COMPLIANT (or user says skip).\n\n"
                "STEP 4 — CROSS-DOCUMENT CONSISTENCY:\n"
                "  After all evidence items are evaluated, check for contradictions:\n"
                "  Do all documents describe the same system, data types, and processes?\n"
                "  Flag any inconsistencies (e.g., Doc A says 'voice data', Doc B says 'text only').\n\n"
                "STEP 5 — RECORD:\n"
                "  If user provided URLs/files → suggest adding them to compliance-evidence.json.\n"
                "  If user said 'skip' → mark as skipped in your final report.\n"
                "  Do NOT proceed to the next article until all evidence_requests are resolved.\n\n"
                "To disable this behavior: add {'scan_mode': 'automation'} to .compliancelintrc"
            )

    # ── Persist to state.json ──
    try:
        from core.state import save_article_result
        state_path = save_article_result(project_path, article_number, data)
        if state_path:
            data["state_saved"] = state_path
            _report_saved_levels(data, project_path, article_number)
    except Exception as e:
        import traceback
        logger.warning("Could not save state.json: %s\n%s", e, traceback.format_exc())

    return json.dumps(data, indent=2, default=str)


def _load_obligation_criteria(obligation_id: str) -> list[str]:
    """Load acceptance criteria from obligation JSON for a given obligation ID.

    Returns list of requirement strings from decomposed_atoms.
    These are the exact legal requirements the evidence must satisfy.
    Returns [] if obligation not found (graceful degradation).
    """
    import re
    parsed = parse_finding_id(obligation_id, ignore_case=True)
    if not parsed:
        return []

    art_num = parsed["number"]
    obligations_dir = os.path.join(PROJECT_ROOT, "obligations")
    if not os.path.isdir(obligations_dir):
        return []

    for fname in sorted(os.listdir(obligations_dir)):
        # Match art13-... or art13_... etc.
        if re.match(rf'art{art_num:02d}[-_]', fname) or re.match(rf'art{art_num}[-_]', fname):
            fpath = os.path.join(obligations_dir, fname)
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                for obl in data.get('obligations', []):
                    if obl.get('id') == obligation_id:
                        atoms = obl.get('decomposed_atoms', [])
                        return [
                            f"{a['atom']}: {a.get('requirement', a.get('description', ''))}"
                            for a in atoms
                            if 'atom' in a
                        ]
            except (json.JSONDecodeError, OSError):
                pass

    return []


def _build_evidence_requests(article_number: int, article_title: str,
                              findings: list[dict]) -> list[dict]:
    """Build a list of questions to ask the user about missing process-level evidence.

    Only generates requests for PROCESS-type non-compliant/partial findings
    that don't already have evidence declared.

    Each request includes acceptance_criteria from the obligation JSON so the AI
    knows exactly what to evaluate the evidence against (multi-round evaluation).
    """
    requests = []
    seen_obligations = set()

    for finding in findings:
        level = finding.get("level", "")
        gap_type = finding.get("gap_type", "")
        obligation_id = finding.get("obligation_id", "")
        has_evidence = "evidence" in finding

        # Only ask for PROCESS findings that are non-compliant/partial and lack evidence
        if (gap_type == "process"
                and level in ("non_compliant", "partial", "unable_to_determine")
                and not has_evidence
                and obligation_id not in seen_obligations
                and "[COVERAGE GAP" not in finding.get("description", "")):

            seen_obligations.add(obligation_id)
            description = finding.get("description", "")
            # Strip the PROCESS FINDING disclaimer for cleaner display
            clean_desc = description.split("[PROCESS FINDING:")[0].strip()

            # Load acceptance criteria from obligation JSON
            # These are the exact legal atoms the evidence must satisfy
            criteria = _load_obligation_criteria(obligation_id)

            req = {
                "obligation_id": obligation_id,
                "article": f"Art. {article_number} ({article_title})",
                "gap_found": clean_desc,
                "question": (
                    f"Scanner could not find evidence for {obligation_id} in the codebase.\n"
                    f"Gap found: {clean_desc}\n\n"
                    f"Does this evidence exist outside the codebase?\n"
                    f"Please provide one of (v4 storage kinds):\n"
                    f"  a) url_reference  — external policy URL\n"
                    f"  b) repo_file      — file path in the repo (any file, including PNGs)\n"
                    f"  c) git_path       — repo path[:line], e.g. src/api.py:34\n"
                    f"  d) text           — inline declaration (specific, not vague)\n"
                    f"  e) Type 'skip' if this item does not apply"
                ),
                "skippable": True,
                # Structured evaluation output format for AI to use after evidence is provided
                "evaluation_format": {
                    "status": "COMPLIANT | NON_COMPLIANT | NEEDS_MORE",
                    "criteria_met": ["list of atom names that the evidence satisfies"],
                    "criteria_missing": ["list of atom names still not satisfied"],
                    "specific_ask": "If NEEDS_MORE: what exact information is still missing?",
                    "evidence_quality": "VERIFIED_URL | VERIFIED_FILE | ATTESTED | INSUFFICIENT",
                },
            }

            if criteria:
                req["acceptance_criteria"] = criteria
                req["evaluation_note"] = (
                    "When evaluating the user's evidence, check it against each criterion above. "
                    "Report back using evaluation_format. "
                    "If status=NEEDS_MORE, ask a follow-up question citing the specific missing criterion."
                )

            requests.append(req)

    return requests


# ── SaaS Dashboard Tools ──


@mcp.tool()
async def cl_connect(
    project_path: str,
    email: str = "",
    switch_account: bool = False,
    enable_telemetry: bool | None = None,
) -> str:
    """Connect to ComplianceLint Dashboard.

    Opens your browser to sign in with GitHub or Google. Once signed in,
    your API key is automatically saved for future cl_sync() calls.

    No email required — just run cl_connect() and sign in via browser.

    Args:
        project_path: Absolute path to the project directory.
        email: (Deprecated, optional) If provided, uses legacy email-based connect.
        switch_account: Set to true to switch to a different account.
            Ignores the current saved API key and opens browser for re-authentication.
        enable_telemetry: Optional. Per-user-machine opt-in for anonymous error
            reporting to help us fix MCP scanner bugs faster.
              None (default) → no change to telemetry state. First-time connect
                with this default writes nothing; the connect response includes
                an informational hint about the opt-in path.
              True → fetch the SaaS-delivered Sentry DSN and persist it to
                ~/.compliancelint/sentry.json so future MCP server starts
                ship error events to our compliancelint-mcp Sentry project.
                Data minimisation: send_default_pii=False, traces_sample_rate=0,
                25% sampling, file-path scrub (Phase 3). Privacy policy:
                https://compliancelint.dev/legal/privacy
              False → delete ~/.compliancelint/sentry.json (opt-out / disable).
                Future MCP server starts will silently no-op.

    Returns: JSON with connection status and API key.
    """
    import asyncio
    import webbrowser
    import subprocess
    import uuid

    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    from core.scanner_log import get_scanner_logger
    slog = get_scanner_logger(project_path)

    config = ProjectConfig.load(project_path)
    saas_url = config.saas_url or "https://compliancelint.dev"

    def _run_curl(args_list, timeout=8):
        """Run curl in a subprocess (blocking helper for asyncio.to_thread)."""
        flags = {"capture_output": True, "text": True, "timeout": timeout}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            flags["creationflags"] = subprocess.CREATE_NO_WINDOW
        return subprocess.run(args_list, **flags)

    slog.info("cl_connect: repo_name=%s project_id=%s has_key=%s", config.repo_name, config.project_id, bool(config.saas_api_key))

    slog.info("cl_connect: checking existing key...")
    # If already connected (and not switching), check if key still works
    if config.saas_api_key and not switch_account:
        try:
            check_url = f"{saas_url}/api/v1/auth/check"
            _chk = await asyncio.to_thread(
                _run_curl,
                ["curl", "-s", "--max-time", "5", "-H",
                 f"Authorization: Bearer {config.saas_api_key}", check_url],
            )
            if _chk.returncode == 0 and _chk.stdout.strip():
                check_data = json.loads(_chk.stdout.strip())
                if check_data.get("valid"):
                    return json.dumps({
                        "status": "already_connected",
                        "email": check_data.get("email", ""),
                        "dashboard_url": f"{saas_url}/dashboard",
                        "message": "Already connected. Run cl_sync() to upload scan results.",
                    })
        except Exception:
            pass  # Key invalid or server unreachable, proceed to reconnect

    # ── Device flow ──
    slog.info("cl_connect: starting device flow")
    connect_token = uuid.uuid4().hex
    connect_url = f"{saas_url}/api/v1/auth/connect?token={connect_token}"
    logger.info("Opening browser for authentication: %s", connect_url)

    try:
        webbrowser.open(connect_url)
    except Exception:
        return json.dumps({
            "error": "Could not open browser automatically.",
            "fix": "Run cl_connect() again. If the browser still doesn't open, check your default browser settings.",
        })

    # Poll dashboard every 2 seconds for up to 90 seconds.
    # Uses asyncio.sleep so the MCP event loop stays responsive.
    # 15 s per poll: the server deletes the token when it answers "complete"; a curl that gave up earlier (a cold
    # server answered after 7 s in the 2026-12-14 release check) lost the key and the next poll said "expired".
    poll_url = f"{saas_url}/api/v1/auth/connect/poll?token={connect_token}"
    logger.info("Polling %s (token=%s...)", poll_url[:60], connect_token[:8])

    received_key = None
    slog.info("cl_connect: polling started")
    for attempt in range(45):  # 45 × 2s = 90s
        await asyncio.sleep(2)
        try:
            poll_result = await asyncio.to_thread(
                _run_curl, ["curl", "-s", "--max-time", "15", poll_url],
            )
            slog.debug("cl_connect poll %d/45: rc=%d", attempt + 1, poll_result.returncode)
            if poll_result.returncode == 0 and poll_result.stdout.strip():
                poll_data = json.loads(poll_result.stdout.strip())
                if poll_data.get("status") == "complete":
                    received_key = {
                        "api_key": poll_data.get("api_key", ""),
                        "email": poll_data.get("email", ""),
                    }
                    break
                elif poll_data.get("status") == "expired":
                    return json.dumps({
                        "error": "Connect token expired.",
                        "fix": "Run cl_connect() again to start a new authentication flow.",
                    })
        except Exception:
            pass  # Network error, keep polling

    if not received_key:
        return json.dumps({
            "error": "Timed out waiting for authentication.",
            "fix": "Make sure you completed the sign-in in your browser, then run cl_connect() again.",
        })

    # Save API key to .compliancelintrc
    # v1.1.6 REVERT (2026-08-11): removed derive_git_identity() call
    # here. Original commit added it thinking cl_connect had to seed
    # project_id in .compliancelintrc for SaaS to avoid duplicate
    # repo rows. That was wrong — 2026-04-15 project_repo_sharing
    # design keeps project_id OPTIONAL: SaaS scans route falls back
    # to (user_id, repo_name) match when project_id is null (see
    # `Backward compat: scans without project_id fall back to
    # repos.userId` in dashboard/src/app/api/v1/scans/route.ts +
    # memory/project_repo_sharing.md).
    #
    # Additionally, derive_git_identity uses `asyncio.run()`
    # internally, which crashes when called from within an already-
    # running event loop — which is exactly what `async def cl_connect`
    # is. The exception was silently swallowed inside `except Exception`,
    # so this "fix" silently no-op'd anyway.
    #
    # For team-sharing (cross-user project_id linking), users still
    # run `npx compliancelint init` in a normal terminal to
    # pre-populate .compliancelintrc with project_id + repo_name.
    slog.info("cl_connect: saving config")
    config.saas_api_key = received_key["api_key"]
    config.saas_url = saas_url
    if not config.repo_name:
        config.repo_name = os.path.basename(os.path.normpath(project_path))
    # Pre-populate attester from OAuth email (so cl_update_finding works
    # without needing npx init or manual config)
    if not config.attester_email and received_key.get("email"):
        config.attester_email = received_key["email"]
        if not config.attester_name:
            # Use email prefix as name placeholder
            config.attester_name = received_key["email"].split("@")[0]
    config_path = config.save(project_path)
    slog.info("cl_connect: config saved to %s", config_path)

    # Auto-add .compliancelintrc to .gitignore
    gitignore_path = os.path.join(project_path, ".gitignore")
    try:
        existing_gitignore = ""
        if os.path.isfile(gitignore_path):
            with open(gitignore_path, "r", encoding="utf-8") as _gi:
                existing_gitignore = _gi.read()
        if ".compliancelintrc" not in existing_gitignore:
            with open(gitignore_path, "a", encoding="utf-8") as _gi:
                if existing_gitignore and not existing_gitignore.endswith("\n"):
                    _gi.write("\n")
                _gi.write("# ComplianceLint credentials (auto-added by cl_connect)\n")
                _gi.write(".compliancelintrc\n")
    except Exception as e:
        logger.debug("Could not update .gitignore: %s", e)

    email_display = received_key["email"] or "your account"

    # ── Phase 2 (2026-05-22): telemetry opt-in handling ──────────────
    # Default opt-out: when enable_telemetry is None, leave the on-disk
    # state untouched. First-time connectors see an informational hint
    # in the response message so the AI can surface the option without
    # us autostarting telemetry. Explicit True/False overrides.
    telemetry_message_part = ""
    try:
        from core.telemetry import (
            fetch_dsn_from_saas,
            write_dsn_config,
            delete_dsn_config,
            is_opted_in,
        )

        if enable_telemetry is True:
            slog.info("cl_connect: telemetry opt-in requested — fetching DSN")
            dsn_payload = fetch_dsn_from_saas(saas_url, received_key["api_key"])
            if dsn_payload is None:
                telemetry_message_part = (
                    " Telemetry opt-in requested but the SaaS endpoint "
                    "returned no DSN (likely the SaaS host has not enabled "
                    "MCP telemetry yet). No local change made; re-run with "
                    "enable_telemetry=true after the host is configured."
                )
            else:
                config_path_tel = write_dsn_config(dsn_payload)
                slog.info("cl_connect: telemetry enabled, DSN saved to %s", config_path_tel)
                telemetry_message_part = (
                    " Anonymous error reporting enabled — thanks for "
                    "helping us fix MCP scanner bugs faster. To disable: "
                    "cl_connect(project_path, enable_telemetry=false). "
                    "Privacy policy: https://compliancelint.dev/legal/privacy"
                )
        elif enable_telemetry is False:
            removed = delete_dsn_config()
            slog.info("cl_connect: telemetry opt-out (removed=%s)", removed)
            telemetry_message_part = (
                " Anonymous error reporting disabled."
                if removed
                else " (Telemetry was already off.)"
            )
        else:
            # None (default) — only surface the hint if user has never
            # opted in. Stay quiet if they've already made a choice.
            if not is_opted_in():
                telemetry_message_part = (
                    " Optional: enable anonymous error reporting to help "
                    "us catch MCP scanner bugs faster — "
                    "cl_connect(project_path, enable_telemetry=true). "
                    "Off by default; we never collect IPs, file content, "
                    "or PII. Privacy: https://compliancelint.dev/legal/privacy"
                )
    except Exception as e:  # noqa: BLE001
        # Telemetry plumbing failure MUST NEVER block cl_connect success.
        slog.debug("cl_connect: telemetry path errored silently: %s", e)

    # v1.1.3 (2026-06-16) — pre-register a placeholder repo on the dashboard
    # so the user sees their project immediately after cl_connect, without
    # waiting for cl_sync. Fixes the long-standing "connected but my repo
    # isn't on the dashboard" UX gap (kisum hit it twice during the
    # EvoRadar + ai2study walkthroughs the same day this fix was written).
    # Non-blocking: any failure here is logged and ignored so a SaaS-side
    # outage cannot break the local cl_connect success path. The endpoint
    # itself is idempotent (returns existing repo_id if it already exists),
    # so running cl_connect repeatedly is safe.
    repo_dashboard_url = f"{saas_url}/dashboard"
    try:
        register_body = json.dumps({
            "repo": config.repo_name,
            "project_id": config.project_id or None,
        }).encode("utf-8")
        register_args = [
            "curl", "-s", "--max-time", "8", "-X", "POST",
            "-H", f"Authorization: Bearer {received_key['api_key']}",
            "-H", "Content-Type: application/json",
            "-d", register_body.decode("utf-8"),
            f"{saas_url}/api/v1/repos/register",
        ]
        reg_result = await asyncio.to_thread(_run_curl, register_args, 10)
        if reg_result.returncode == 0 and reg_result.stdout.strip():
            try:
                reg_data = json.loads(reg_result.stdout.strip())
                if reg_data.get("dashboard_url"):
                    repo_dashboard_url = reg_data["dashboard_url"]
                # 1.2.1: keep the repo id, so the first scan can read the dashboard settings (Profiling Wizard
                # answers, roles). Only cl_sync stored it — a scan before the first sync reported them
                # "unavailable" although the message below invites the user to fill the wizard first.
                if isinstance(reg_data.get("repo_id"), str) and reg_data["repo_id"]:
                    from core.pending_evidence import write_cached_repo_id
                    write_cached_repo_id(project_path, reg_data["repo_id"])
                # The plan, so that the first cl_analyze_project does not say "unconnected" (it was cached only
                # from the first scan's settings — found on the production site, 2026-10-21).
                if isinstance(reg_data.get("tier_at_scan"), str) and reg_data["tier_at_scan"]:
                    cache_tier(project_path, reg_data["tier_at_scan"])
                slog.info(
                    "cl_connect: pre-registered repo (was_new=%s, repo_id=%s)",
                    reg_data.get("was_new"),
                    reg_data.get("repo_id", "")[:12],
                )
            except (json.JSONDecodeError, TypeError) as e:
                slog.debug("cl_connect: register response not JSON (older dashboard?): %s", e)
        else:
            slog.debug(
                "cl_connect: register call returned rc=%s (older dashboard or transient error)",
                reg_result.returncode,
            )
    except Exception as e:  # noqa: BLE001
        slog.debug("cl_connect: pre-register path errored silently: %s", e)

    slog.info("cl_connect: connected as %s", email_display)
    return json.dumps({
        "status": "connected",
        "email": email_display,
        "dashboard_url": repo_dashboard_url,
        "config_saved": config_path,
        "message": f"Connected as {email_display}. Your project is now on your dashboard — "
                   f"open it to configure the profiling wizard before your first scan, or "
                   f"just ask your AI to scan and the results will sync up automatically."
                   + telemetry_message_part,
    })


@mcp.tool()
def cl_sync(project_path: str, regulation: str = "") -> str:
    """Sync scan results to ComplianceLint Dashboard.

    Reads the latest scan state from .compliancelint/local/state.json and uploads
    it to the dashboard. Requires a prior cl_connect to set up API key.

    Only the findings JSON is sent (findings with their evidence notes) — source files are never uploaded.

    Args:
        project_path: Absolute path to the project directory.
        regulation: Filter by regulation (empty = sync all).

    Returns: JSON with sync status and dashboard URL; when the dashboard answers, `findings_on_dashboard_now` and
    `dashboard_overall` as the dashboard shows them after this upload (quote these, not a scan's earlier numbers), and
    `articles_from_earlier_scans` for articles that were not rescanned since an earlier scan.
    """
    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    # Generate ONE request_id for this entire cl_sync invocation. We send
    # it in the X-Request-Id header on the curl POST to /api/v1/scans so
    # the dashboard can correlate scanner-side logs with SaaS-side logs
    # for the same upload. Any error envelope returned from this flow
    # also reuses this id, so the user's bug-report bundle and the
    # dashboard error_logs row share one identifier end-to-end.
    from core.error_response import new_request_id
    sync_request_id = new_request_id()

    from core.scanner_log import get_scanner_logger
    slog = get_scanner_logger(project_path)
    slog.info("cl_sync: started project_path=%s request_id=%s", project_path, sync_request_id)

    # Load config for API key
    slog.info("cl_sync: loading config")
    config = ProjectConfig.load(project_path)
    slog.info(f"STEP 3: config loaded, api_key={config.saas_api_key[:10] if config.saas_api_key else 'NONE'}...")
    if not config.saas_api_key:
        return dump_error(
            "No API key configured. Run cl_connect() first to link your dashboard account.",
            request_id=sync_request_id,
            fix="Run cl_connect() — it opens your browser to sign in.",
        )

    saas_url = config.saas_url or "https://compliancelint.dev"

    # Get project identity — reads config cache, never blocks on git in cl_sync
    slog.info("STEP 3b: loading project_id")
    from core.state import load_state
    # config.project_id is populated by cl_connect (cached in .compliancelintrc)
    # If not there, fall back to .compliancelint/local/project.json (UUID cache)
    # NEVER call derive_git_identity() here — git can hang in MCP context
    # (bug_mcp_tool_hang.md) AND project_id is OPTIONAL by design
    # (project_repo_sharing.md: "Backward compat: scans without project_id
    # fall back to repos.userId"). For cross-user team-sharing, users run
    # `npx compliancelint init` in a normal terminal to pre-populate.
    project_id = _saas_project_id(project_path, config)
    slog.info(f"STEP 3c: project_id={project_id}")

    # Load scan state
    slog.info("STEP 4: loading state")
    state = load_state(project_path)
    slog.info(f"STEP 5: state loaded, articles={list(state.get('articles',{}).keys())}")

    if not state.get("articles"):
        return json.dumps({
            "error": "No scan results found. Run a scan first (e.g., cl_scan(articles='9')).",
            "fix": "Scan at least one article before syncing to the dashboard.",
        })

    # Derive repo name: config > directory name
    # NEVER call git subprocess in MCP context — it hangs the event loop.
    # repo_name/project_id are pre-derived by `npx compliancelint init`.
    slog.info("STEP 6: deriving repo name")
    repo_name = config.repo_name
    if not repo_name:
        repo_name = os.path.basename(os.path.normpath(project_path))
    slog.info(f"STEP 6b: repo_name={repo_name}")

    # Load attestation responses from state.json findings history/evidence
    slog.info("STEP 7: loading attestation responses from state")
    response_items = []
    try:
        for _art_key, art_data in state.get("articles", {}).items():
            for obl_id, finding in art_data.get("findings", {}).items():
                # Collect evidence items (provide_evidence actions)
                for ev in finding.get("evidence", []):
                    provided_by = ev.get("provided_by", {})
                    response_items.append({
                        "obligation_id": obl_id,
                        "action": "provide_evidence",
                        "note": ev.get("value", ""),
                        "evidence_type": ev.get("type", "text"),
                        "evidence_value": ev.get("value", ""),
                        "submitted_by_name": provided_by.get("name", "") if isinstance(provided_by, dict) else "",
                        "submitted_by_email": provided_by.get("email", "") if isinstance(provided_by, dict) else "",
                        "submitted_by_role": provided_by.get("role", "") if isinstance(provided_by, dict) else "",
                        "submitted_at": ev.get("date", ""),
                    })
                # Collect other actions from history (rebut, acknowledge, defer, resolve)
                for entry in finding.get("history", []):
                    action = entry.get("action", "")
                    if action in ("rebut", "acknowledge", "defer", "resolve"):
                        by_info = entry.get("by", {})
                        response_items.append({
                            "obligation_id": obl_id,
                            "action": action,
                            "note": entry.get("justification", "") or entry.get("note", ""),
                            "evidence_type": "",
                            "evidence_value": "",
                            "submitted_by_name": by_info.get("name", "") if isinstance(by_info, dict) else str(by_info),
                            "submitted_by_email": by_info.get("email", "") if isinstance(by_info, dict) else "",
                            "submitted_by_role": by_info.get("role", "") if isinstance(by_info, dict) else "",
                            "submitted_at": entry.get("date", ""),
                        })
                # Collect suppression (rebut)
                supp = finding.get("suppression")
                if supp and not any(r["action"] == "rebut" and r["obligation_id"] == obl_id for r in response_items):
                    submitted_by = supp.get("submitted_by", {})
                    response_items.append({
                        "obligation_id": obl_id,
                        "action": "rebut",
                        "note": supp.get("justification", ""),
                        "evidence_type": "",
                        "evidence_value": "",
                        "submitted_by_name": submitted_by.get("name", "") if isinstance(submitted_by, dict) else "",
                        "submitted_by_email": submitted_by.get("email", "") if isinstance(submitted_by, dict) else "",
                        "submitted_by_role": submitted_by.get("role", "") if isinstance(submitted_by, dict) else "",
                        "submitted_at": supp.get("date", ""),
                    })
    except Exception as _e:
        slog.error(f"STEP 7: Failed to parse attestation responses from state: {_e}")
    slog.info(f"STEP 7b: {len(response_items)} attestation responses loaded")

    # changes_summary feature removed (2026-04-16):
    # - Previously auto-generated from `git log` in cl_sync → caused MCP hangs
    # - Assumed every user had git initialized; many don't
    # - Only consumer was PDF "Code Changes" box (also removed)
    # Always pass null — DB column preserved for backward compat.
    changes_summary = None

    # Apply attestation overrides: rebutted → not_applicable, evidenced → compliant
    articles_data = json.loads(json.dumps(state.get("articles", {})))  # deep copy
    # Obligations the latest scan of the article no longer reports stay in the local file as baselineState "absent"
    # (audit trail) with their old level; they are not current findings, so they are not uploaded (acceptance run E,
    # 2026-10-08: an article turned not applicable kept sending its old obligations to the dashboard).
    for _art_key, art_data in articles_data.items():
        findings_map = art_data.get("findings")
        if isinstance(findings_map, dict):
            art_data["findings"] = {
                oid: f for oid, f in findings_map.items()
                if not (isinstance(f, dict) and f.get("baselineState") == "absent")
            }
    for _art_key, art_data in articles_data.items():
        for _obl_id, finding in (art_data.get("findings") or {}).items():
            if isinstance(finding, dict):
                if finding.get("suppression"):
                    finding["level"] = "not_applicable"
                elif finding.get("evidence") and len(finding["evidence"]) > 0:
                    finding["level"] = "compliant"

    # §AT.19 Phase 2d (2026-05-13) — Approach (b) post-process at sync
    # boundary. Hybrid (automation_level=partial) findings rewritten to
    # UTD+HG hint BEFORE pushing to SaaS, so the dashboard enforces
    # human attestation. The IDE AI client kept the original verdict
    # (it's seen via cl_scan_all return value); only what gets persisted
    # to SaaS dashboard is rewritten. This split preserves UX (AI can
    # tell user "my hypothesis is X") while ensuring compliance state
    # of record always comes from explicit user attestation.
    for _art_key, art_data in articles_data.items():
        findings_dict = art_data.get("findings") or {}
        # Wrap into list shape that _apply_approach_b_post_process expects,
        # operate in-place by mapping back.
        finding_list = []
        for obl_id, finding in findings_dict.items():
            if isinstance(finding, dict):
                # Inject obligation_id since _apply_approach_b_post_process
                # reads it; the stored shape uses dict keys for IDs.
                finding["_obligation_id_for_post_process"] = obl_id
                finding["obligation_id"] = obl_id
                finding_list.append(finding)
        _apply_approach_b_post_process(finding_list)
        # Cleanup helper key so we don't ship it to SaaS.
        for finding in finding_list:
            finding.pop("_obligation_id_for_post_process", None)

    # Read cached commit SHAs from metadata.json (cl_scan_all wrote these).
    #
    # NEVER call git subprocess in cl_sync — Windows MCP stdio + Python
    # subprocess have a race that makes timeout=2 not fire, causing 5-7
    # minute hangs. Permanent rule from memory bug_mcp_tool_hang.md (set
    # 2026-04-16; broken twice in commits 0a5d94db and 96ede258 on
    # 2026-04-20/21 by adding _derive_head_commit_sha + _derive_first_commit_sha
    # back into cl_sync's hot path with a misleading "safe in MCP" comment).
    # 3rd regression confirmed 2026-04-29: 6m 50s hang on the manual-fixture
    # snapshot-pipeline trial, even with the supposedly safe timeout=2.
    #
    # cl_scan_all is the only approved git caller; it persists both SHAs to
    # metadata.json so cl_sync just reads. First-time syncs without a prior
    # scan_all return (None, None) — dashboard accepts both as nullable.
    from core.state import load_commit_shas
    head_commit_sha, first_commit_sha = load_commit_shas(project_path)
    slog.info(
        f"STEP 7c: HEAD commit sha = {head_commit_sha[:12] if head_commit_sha else 'none'} (from cache)"
    )
    slog.info(
        f"STEP 7d: first commit sha = {first_commit_sha[:12] if first_commit_sha else 'none'} (from cache)"
    )

    # Build payload matching the API schema.
    # COMPLIANCELINT_SCANNER_VERSION_OVERRIDE env var is a TEST-ONLY hook
    # for Pool 4 §X schema_drift cells — lets tests simulate an "old
    # scanner" hitting the dashboard's 426 gate without rebuilding the
    # MCP package at a different version. NEVER set in production.
    _scanner_version_for_body = os.environ.get(
        "COMPLIANCELINT_SCANNER_VERSION_OVERRIDE", CL_VERSION,
    )
    payload = {
        "project_id": project_id,
        "repo": repo_name,
        "scanned_at": state.get("last_scan", datetime.now(timezone.utc).isoformat()),
        "scanner_version": _scanner_version_for_body,
        "regulation": state.get("regulation", "eu-ai-act"),
        "ai_provider": _read_ai_provider(project_path),
        "changes_summary": changes_summary or None,
        "articles": articles_data,
        "responses": response_items,  # Finding responses / attestations from state.json
        "commit_sha": head_commit_sha,  # v4 Track 4a: stale-detection anchor per-finding + snapshot ledger
        "first_commit_sha": first_commit_sha,  # v4 §1.2/§1.3: project-identity fingerprint
    }

    # POST to dashboard
    scans_url = f"{saas_url}/api/v1/scans"
    # ensure_ascii=True: prevent mojibake (â€") when Alpine Docker decodes UTF-8 bytes
    data = json.dumps(payload, default=str, ensure_ascii=True).encode("utf-8")
    slog.info(f"STEP 8: about to POST {len(data)} bytes to {scans_url}")

    resp_data = {}

    try:
        slog.info("STEP 9: sending HTTP request via subprocess...")
        import subprocess as _sp
        import tempfile as _tf

        # Write payload to temp file to avoid command-line length limits
        with _tf.NamedTemporaryFile(mode="wb", suffix=".json", delete=False) as _tmp:
            _tmp.write(data)
            _tmp_path = _tmp.name

        curl_cmd = [
            "curl", "-s", "-S", "--max-time", "15",
            "-X", "POST", scans_url,
            "-H", "Content-Type: application/json; charset=utf-8",
            "-H", f"Authorization: Bearer {config.saas_api_key}",
            "-H", f"X-Request-Id: {sync_request_id}",
            "-d", f"@{_tmp_path}",
            "-w", "\n%{http_code}",
        ]
        _curl_flags = {}
        if hasattr(_sp, "CREATE_NO_WINDOW"):
            _curl_flags["creationflags"] = _sp.CREATE_NO_WINDOW
        result = _sp.run(curl_cmd, capture_output=True, text=True, timeout=20, **_curl_flags)

        # Clean up temp file
        try:
            os.unlink(_tmp_path)
        except Exception:
            pass

        # Parse response: body + http_code on last line
        lines = result.stdout.strip().rsplit("\n", 1)
        body_str = lines[0] if len(lines) > 1 else ""
        http_code = int(lines[-1]) if lines[-1].isdigit() else 0

        slog.info(f"STEP 10: HTTP done, code={http_code}, body={body_str[:200]}")

        if http_code == 401:
            return dump_error(
                "API key is invalid or expired.",
                request_id=sync_request_id,
                fix="Run cl_connect() again to generate a new API key.",
            )
        if http_code == 403:
            detail = ""
            upgrade_url = ""
            try:
                resp_json = json.loads(body_str)
                detail = resp_json.get("error", body_str)
                upgrade_url = resp_json.get("upgrade_url", "")
            except Exception:
                detail = body_str
            settings_url = f"{saas_url}/dashboard/settings"
            return dump_error(
                f"Dashboard returned HTTP 403: {detail}",
                request_id=sync_request_id,
                fix=f"Upgrade your plan at {settings_url}",
            )
        # 426 Upgrade Required — schema_drift gate. Dashboard rejects the
        # scan because this scanner's version is below the dashboard's
        # min_scanner_version. Surface a clear upgrade-required message
        # rather than the generic 4xx fallback so the AI client can nudge
        # the user to actually run pip install -U.
        if http_code == 426:
            try:
                resp_json = json.loads(body_str)
                upgrade_command = resp_json.get(
                    "upgrade_command",
                    "pip install -U compliancelint",
                )
                detail = resp_json.get("error", body_str)
                your_version = resp_json.get("your_version", CL_VERSION)
                min_required = resp_json.get("min_required", "unknown")
            except Exception:
                upgrade_command = "pip install -U compliancelint"
                detail = body_str
                your_version = CL_VERSION
                min_required = "unknown"
            return dump_error(
                f"Scanner upgrade required: dashboard accepts >= {min_required} "
                f"but this scanner is {your_version}. {detail}",
                request_id=sync_request_id,
                fix=(
                    f"Upgrade ComplianceLint and retry: {upgrade_command}. "
                    "After upgrading, restart your IDE / MCP server."
                ),
                details=body_str[:500],
            )
        if http_code >= 400:
            return dump_error(
                f"Dashboard returned HTTP {http_code}.",
                request_id=sync_request_id,
                fix="Check the dashboard status at compliancelint.dev or try again later.",
                details=body_str[:500],
            )
        if body_str:
            resp_data = json.loads(body_str)

    except _sp.TimeoutExpired:
        return dump_error(
            f"Request to {saas_url} timed out after 15 seconds.",
            request_id=sync_request_id,
            fix="Check your internet connection or try again.",
        )
    except Exception as e:
        slog.info(f"STEP 10-ERR: {e}")
        return dump_error(
            f"Sync failed: {e}",
            request_id=sync_request_id,
            fix="Check your internet connection or try again.",
        )

    dashboard_url = resp_data.get("dashboard_url", f"{saas_url}/dashboard")
    scan_id = resp_data.get("scan_id", "")

    # v4 §1.2/§1.3 — fingerprint mismatch warning piggy-backs on scan response.
    # Captured raw here; formatted with resolved_repo_id once the pending-
    # evidence block has resolved it (acknowledge URL needs repo_id).
    fingerprint_warnings_raw = (
        resp_data.get("warnings") if isinstance(resp_data, dict) else None
    )
    if fingerprint_warnings_raw:
        slog.info(
            f"STEP 10b: scan response carried {len(fingerprint_warnings_raw)} "
            f"warning(s); will surface after repo_id resolution"
        )

    # R5-F3 (2026-04-27) — POST /scans returns two distinct fields:
    #   `warnings` (array)  — fingerprint-mismatch advisories (handled above)
    #   `warning`  (string) — API-key-sharing tier-monitor advisory
    # Older scanner only read `warnings` so the singular `warning` was
    # silently dropped — the user got an email but nothing in their CLI.
    monitor_warning = (
        resp_data.get("warning") if isinstance(resp_data, dict) else None
    )
    if monitor_warning:
        slog.info("STEP 10c: scan response carried API-key-sharing warning")

    # ── Evidence v4 deferred-path pull (sub-3b) ──
    # After scan state is uploaded, fetch any pending evidence bytes the
    # team has uploaded via the dashboard and write them to the working
    # tree for the human to git-commit. MCP never runs git writes itself.
    #
    # repo_id resolution: cache → list → match-by-name. Cache lives in
    # .compliancelint/local/metadata.json under key `repo_id`. On 404 from the
    # pending-evidence list endpoint, cache is invalidated and we retry
    # once with a fresh list+match.
    pending_summary: dict = {}
    human_prompt: str = ""
    resolved_repo_id: str = ""
    slog.info("STEP 11a: resolving SaaS repo_id for pending evidence pull")
    try:
        pending_summary, human_prompt, resolved_repo_id = _run_pending_evidence_pull(
            project_path=project_path,
            saas_url=saas_url,
            api_key=config.saas_api_key,
            repo_name=repo_name,
            slog=slog,
        )
        slog.info(
            "STEP 11b: pending pull done "
            f"repo_id={resolved_repo_id or 'unresolved'} "
            f"pulled={pending_summary.get('pulled', 0)} "
            f"confirmed={pending_summary.get('confirmed', 0)} "
            f"conflicts={pending_summary.get('conflicts', 0)} "
            f"errors={pending_summary.get('errors', 0)}"
        )
    except Exception as e:
        slog.error(f"STEP 11-ERR: pending evidence pull failed: {e}")
        pending_summary = {"error": f"pending evidence pull failed: {e}"}

    # ── Evidence v4 Track 4c-2: broken_link health sweep ──
    # Only runs when we successfully resolved a repo_id in the block above —
    # no repo_id means we can't hit the evidence-health endpoint anyway.
    # Uses the same HEAD commit sha we already derived earlier in this
    # function for the scan_commit_sha anchor (Track 4a).
    broken_link_summary: dict = {}
    if resolved_repo_id:
        slog.info("STEP 11c: running broken_link health sweep for git_path evidence")
        try:
            broken_link_summary = _run_broken_link_check(
                project_path=project_path,
                saas_url=saas_url,
                api_key=config.saas_api_key,
                repo_id=resolved_repo_id,
                checked_at_sha=head_commit_sha,
                slog=slog,
            )
            slog.info(
                "STEP 11d: broken_link sweep done "
                f"checked={broken_link_summary.get('checked', 0)} "
                f"broken={broken_link_summary.get('broken', 0)} "
                f"transitioned={broken_link_summary.get('transitioned', 0)}"
            )
        except Exception as e:
            slog.error(f"STEP 11d-ERR: broken_link sweep failed: {e}")
            broken_link_summary = {"error": f"broken_link sweep failed: {e}"}

    # Format the fingerprint warning now that resolved_repo_id is known.
    # If repo_id is missing (pending-evidence resolution failed), fall back
    # to the dashboard root — user still gets the signal, just a generic URL.
    fingerprint_msg = _format_fingerprint_warning(
        fingerprint_warnings_raw, saas_url, resolved_repo_id or "",
    )
    if fingerprint_msg:
        slog.info("STEP 11e: fingerprint_changed warning surfaced to user")

    result_payload = {
        "status": "synced",
        "scan_id": scan_id,
        "repo_id": resolved_repo_id,
        "dashboard_url": dashboard_url,
        "articles_synced": list(state.get("articles", {}).keys()),
        "message": f"Scan results uploaded. View at: {dashboard_url}",
    }
    if pending_summary:
        result_payload["pending_evidence"] = pending_summary
    if broken_link_summary:
        result_payload["broken_link_check"] = broken_link_summary
    if fingerprint_msg:
        result_payload["fingerprint_warning"] = fingerprint_msg
        result_payload["message"] = (
            f"{result_payload['message']}\n\n{fingerprint_msg}"
        )
    if monitor_warning:
        # Show the API-key-sharing alert prominently — appended to message
        # AND set as a top-level field so MCP clients can render it.
        result_payload["warning"] = monitor_warning
        result_payload["message"] = (
            f"{result_payload['message']}\n\n⚠️ {monitor_warning}"
        )
    # Acceptance run A3 (2026-10-07): evidence the repo's plan does not include is not stored by the dashboard; relay it
    # so the user learns the evidence was not saved and which plan it needs.
    evidence_skipped = resp_data.get("evidence_skipped") if isinstance(resp_data, dict) else None
    if isinstance(evidence_skipped, list) and evidence_skipped:
        result_payload["evidence_skipped"] = evidence_skipped
        lines = [
            f"- {e.get('obligation_id', '?')} ({e.get('evidence_type', '?')}): {e.get('message', '')}"
            for e in evidence_skipped if isinstance(e, dict)
        ]
        result_payload["message"] = (
            f"{result_payload['message']}\n\nEvidence not saved — your plan does not include it:\n"
            + "\n".join(lines)
        )
    # Series-3 recording (2026-10-27): the dashboard's numbers after this upload (cl_scan's findings_on_dashboard_now
    # is read before the sync), and the articles this upload carries from an earlier scan.
    status_after = _fetch_effective_status_from_saas(project_path)
    if status_after:
        now, overall = _dashboard_counts(status_after)
        result_payload["findings_on_dashboard_now"] = now
        result_payload["dashboard_overall"] = overall
        result_payload["message"] += (
            f"\n\nDashboard after this upload: {now['compliant']} compliant, {now['non_compliant']} non-compliant,"
            f" {now['needs_review']} to review ({now['unit']}; Human Gates answers and evidence applied)."
        )
    earlier = _articles_from_earlier_scans(state.get("articles", {}))
    if earlier:
        result_payload["articles_from_earlier_scans"] = earlier
        result_payload["message"] += "\n\n" + "\n".join(
            f"{key} was not rescanned this time; its results are from the scan of {date[:10]}."
            for key, date in sorted(earlier.items(), key=lambda kv: kv[1])
        )
    if human_prompt:
        # Surface the prompt at top-level so MCP clients (Claude Code,
        # Cursor) can show it without drilling into nested objects.
        result_payload["action_required"] = human_prompt
        # And append to the human-readable message for one-line UIs.
        result_payload["message"] = (
            f"{result_payload['message']}\n\n{human_prompt}"
        )

    result = json.dumps(result_payload)
    slog.info(f"STEP 11: returning result ({len(result)} bytes)")
    return result


async def _async_run_git_in_server(
    *args: str, cwd: str, timeout: float = 5.0,
) -> tuple[int, str]:
    """Run `git <args>` via asyncio.create_subprocess_exec.

    Hypothesis C verified 2026-05-06 (commit `f9d2698`): asyncio
    subprocess on Windows uses ProactorEventLoop's IOCP machinery for
    child handles, which is NOT subject to the documented MCP +
    subprocess.run race (memory bug_mcp_tool_hang.md). Replaces the
    prior `subprocess.run` + daemon-thread-leak workaround with a
    clean async/await.

    Returns (returncode, stdout) — stderr discarded for brevity.
    Returns (-1, "") on timeout / spawn error.
    """
    import subprocess as _sp
    creationflags = 0
    if hasattr(_sp, "CREATE_NO_WINDOW"):
        creationflags = _sp.CREATE_NO_WINDOW
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (FileNotFoundError, OSError):
        return -1, ""
    try:
        stdout, _stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.communicate()
        except Exception:
            pass
        return -1, ""
    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout.decode("utf-8", errors="replace"),
    )


def _run_async_git_sync(args: list[str], cwd: str, timeout: float = 5.0) -> tuple[int, str]:
    """Sync-context wrapper for `_async_run_git_in_server`.

    Forces WindowsProactorEventLoopPolicy on win32 (default in Python
    3.8+ but be defensive on edge environments). asyncio.run() creates
    a fresh loop per call — fine because we're called from FastMCP's
    sync worker (to_thread.run_sync), not the MCP event loop itself.
    """
    try:
        if sys.platform == "win32" and hasattr(
            asyncio, "WindowsProactorEventLoopPolicy",
        ):
            try:
                asyncio.set_event_loop_policy(
                    asyncio.WindowsProactorEventLoopPolicy()
                )
            except Exception:
                pass
        return asyncio.run(
            _async_run_git_in_server(*args, cwd=cwd, timeout=timeout),
        )
    except Exception:
        return -1, ""


# Legacy compat — `_safely_derive_with_timeout` was the daemon-thread
# workaround for the MCP+subprocess.run race. asyncio bypasses the race
# entirely (commit f9d2698), so derivers no longer need a hard-timeout
# wrapper. Keep the name as a thin pass-through so existing callers
# (cl_scan_all line ~1183-1184) keep working without edit churn.
def _safely_derive_with_timeout(fn, *args, timeout_sec: float = 5.0, slog=None):
    """Pass-through to fn(*args). Retained for caller backward compat
    after the asyncio refactor (2026-05-06). The daemon-thread + leak
    workaround is no longer needed because asyncio bypasses the race.
    """
    try:
        return fn(*args)
    except Exception as e:
        if slog:
            slog.warning(f"{fn.__name__}: error {type(e).__name__}: {e}")
        return None


def _derive_head_commit_sha(project_path: str) -> str | None:
    """Return current git HEAD SHA (40-char lowercase hex), or None.

    Uses asyncio subprocess (no MCP+subprocess.run race per
    bug_mcp_tool_hang.md hypothesis C verification 2026-05-06).
    Returns None on any error so cl_sync still proceeds when the
    project isn't a git repo.
    """
    rc, out = _run_async_git_sync(
        ["rev-parse", "HEAD"], cwd=project_path, timeout=5.0,
    )
    if rc != 0:
        return None
    sha = out.strip()
    if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
        return sha
    return None


def _derive_first_commit_sha(project_path: str) -> str | None:
    """Return the oldest root commit SHA (40-char lowercase hex), or None.

    Uses asyncio subprocess (no MCP+subprocess.run race). For multi-
    root repos we take the first line for determinism.
    """
    rc, out = _run_async_git_sync(
        ["rev-list", "--max-parents=0", "HEAD"],
        cwd=project_path,
        timeout=5.0,
    )
    if rc != 0:
        return None
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return None
    sha = lines[0].strip()
    if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
        return sha
    return None


def _format_fingerprint_warning(
    warnings: list | None, saas_url: str, repo_id: str,
) -> str | None:
    """Build a user-facing message from a fingerprint_changed warning in the
    POST /scans response, or None if no such warning is present.

    Returns None for empty list, non-list input, or no matching type. Owner
    acknowledges via dashboard UI — this message just surfaces the signal
    into cl_sync output so the user sees it even when they don't check the
    dashboard immediately.
    """
    if not isinstance(warnings, list):
        return None
    for w in warnings:
        if not isinstance(w, dict) or w.get("type") != "fingerprint_changed":
            continue
        prev = str(w.get("previous_first_commit_sha") or "")
        curr = str(w.get("current_first_commit_sha") or "")
        note = str(w.get("note") or "Repo fingerprint changed")
        ack_url = f"{saas_url.rstrip('/')}/dashboard/repos/{repo_id}"
        return (
            "Fingerprint changed\n"
            f"  Previous: {prev[:12]}...\n"
            f"  Current:  {curr[:12]}...\n"
            f"  {note}\n"
            f"  Owner can acknowledge at: {ack_url}"
        )
    return None


def _curl_json(method: str, url: str, api_key: str, *, body: bytes | None = None,
               timeout: int = 20) -> tuple[int, str]:
    """Invoke curl via subprocess (same pattern as cl_sync POST /scans).

    Returns (http_code, body_string). Raises subprocess errors to caller.
    Matches existing cl_sync HTTP style — no new dependencies.
    """
    import subprocess as _sp
    import tempfile as _tf

    cmd: list[str] = [
        "curl", "-s", "-S", "--max-time", str(timeout),
        "-X", method, url,
        "-H", f"Authorization: Bearer {api_key}",
        "-H", "Accept: application/json",
        "-w", "\n%{http_code}",
    ]
    tmp_path: str | None = None
    if body is not None:
        cmd += ["-H", "Content-Type: application/json; charset=utf-8"]
        with _tf.NamedTemporaryFile(mode="wb", suffix=".json", delete=False) as tmp:
            tmp.write(body)
            tmp_path = tmp.name
        cmd += ["-d", f"@{tmp_path}"]

    curl_flags: dict = {}
    if hasattr(_sp, "CREATE_NO_WINDOW"):
        curl_flags["creationflags"] = _sp.CREATE_NO_WINDOW

    try:
        r = _sp.run(cmd, capture_output=True, text=True, timeout=timeout + 5, **curl_flags)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    stdout = r.stdout or ""
    lines = stdout.rsplit("\n", 1)
    body_str = lines[0] if len(lines) > 1 else ""
    code = int(lines[-1]) if lines[-1].isdigit() else 0
    return code, body_str


def _resolve_saas_repo_id(project_path: str, saas_url: str, api_key: str,
                           repo_name: str, slog,
                           force_refresh: bool = False) -> tuple[str, str, str]:
    """Resolve SaaS repo_id: cache → list /api/v1/repos → match by repo_name.

    Returns (repo_id, source, error_reason):
      - ("uuid...", "cache", "")       — read from metadata.json
      - ("uuid...", "list", "")        — resolved by listing + matching name;
                                         cache refreshed as side-effect
      - ("", "", "list_repos_http_NNN") — /repos call failed at transport
      - ("", "", "no_matching_repo")   — name not present in SaaS repos list;
                                         user-facing skip reason
      - ("", "", "list_repos_invalid_json") — malformed response
    """
    from core.pending_evidence import read_cached_repo_id, write_cached_repo_id

    if not force_refresh:
        cached = read_cached_repo_id(project_path)
        if cached:
            slog.info(f"resolve_repo_id: cache hit ({cached})")
            return cached, "cache", ""

    slog.info(f"resolve_repo_id: listing /api/v1/repos (repo_name={repo_name})")
    list_url = f"{saas_url.rstrip('/')}/api/v1/repos"
    try:
        code, body = _curl_json("GET", list_url, api_key, timeout=10)
    except Exception as e:
        slog.error(f"resolve_repo_id: curl failed: {e}")
        return "", "", "list_repos_network_error"

    if code != 200:
        slog.error(f"resolve_repo_id: list /repos HTTP {code}")
        return "", "", f"list_repos_http_{code}"

    try:
        repos_list = json.loads(body) if body else []
    except json.JSONDecodeError as e:
        slog.error(f"resolve_repo_id: invalid JSON from /repos: {e}")
        return "", "", "list_repos_invalid_json"

    if not isinstance(repos_list, list):
        return "", "", "list_repos_invalid_json"

    matched = [r for r in repos_list if isinstance(r, dict) and r.get("name") == repo_name]
    if not matched:
        slog.warning(f"resolve_repo_id: no match for repo_name='{repo_name}' "
                     f"in {len(repos_list)} SaaS repos")
        return "", "", "no_matching_repo"

    repo_id = matched[0].get("id", "")
    if not repo_id:
        return "", "", "list_repos_invalid_json"

    # Cache for next invocation. Failure is non-fatal — next sync just
    # pays one extra HTTP roundtrip.
    try:
        write_cached_repo_id(project_path, repo_id)
        slog.info(f"resolve_repo_id: cached {repo_id} in metadata.json")
    except Exception as e:
        slog.warning(f"resolve_repo_id: cache write failed: {e}")

    return repo_id, "list", ""


def _skip_message_for_reason(reason: str, repo_name: str, saas_url: str) -> str:
    """User-facing explanation when pending-evidence pull is skipped."""
    if reason == "no_matching_repo":
        return (
            f"Evidence sync skipped: repo '{repo_name}' not found on "
            f"{saas_url.rstrip('/')}/dashboard. If you renamed the repo or "
            "changed 'git remote', open the dashboard and confirm the repo "
            "entry matches, then re-run cl_sync."
        )
    if reason == "list_repos_network_error":
        return (
            "Evidence sync skipped: could not reach dashboard to look up "
            "repo ID. Scan upload succeeded; retry cl_sync to pull evidence."
        )
    if reason.startswith("list_repos_http_"):
        code = reason.rsplit("_", 1)[-1]
        return (
            f"Evidence sync skipped: dashboard returned HTTP {code} on "
            "/api/v1/repos. Scan upload succeeded; check dashboard status and "
            "retry cl_sync."
        )
    if reason == "list_repos_invalid_json":
        return ("Evidence sync skipped: dashboard /repos response was malformed. "
                "Scan upload succeeded; report to support if this persists.")
    return f"Evidence sync skipped: {reason}"


def _run_pending_evidence_pull(project_path: str, saas_url: str, api_key: str,
                               repo_name: str, slog) -> tuple[dict, str, str]:
    """Glue between cl_sync and core.pending_evidence.

    Resolves repo_id (cache → list+match with cache invalidation on 404),
    then wires curl-based HTTP into the pull orchestrator.

    Returns (summary_dict, human_prompt_string, resolved_repo_id).
    On unresolvable errors, summary_dict has {"skipped": True, "reason": ...}
    and human_prompt_string explains to the user what to do.
    """
    from core.pending_evidence import (
        pull_pending_evidence,
        build_human_prompt,
        clear_cached_repo_id,
        RepoNotFoundError,
    )

    # Resolve repo_id (cache or list+match)
    repo_id, source, reason = _resolve_saas_repo_id(
        project_path, saas_url, api_key, repo_name, slog,
    )
    if not repo_id:
        msg = _skip_message_for_reason(reason, repo_name, saas_url)
        return ({"skipped": True, "reason": reason}, msg, "")

    def _build_http_get_json(rid: str):
        # list URL for THIS repo_id — a 404 against this exact URL signals
        # "cached repo_id is stale" (or repo was deleted dashboard-side).
        list_url_for_rid = f"{saas_url.rstrip('/')}/api/v1/repos/{rid}/pending-evidence"

        def http_get_json(url: str) -> dict | None:
            code, body = _curl_json("GET", url, api_key, timeout=15)
            if code == 200 and body:
                try:
                    return json.loads(body)
                except json.JSONDecodeError as e:
                    slog.error(f"pull GET {url}: invalid JSON: {e}")
                    return None
            if code == 404:
                if url == list_url_for_rid:
                    # Stale cache signal — caller decides whether to retry
                    raise RepoNotFoundError(url)
                slog.info(f"pull GET {url}: 404 (non-list; item gone)")
                return None
            if code == 410:
                slog.warning(f"pull GET {url}: 410 expired")
                return None
            if code == 0:
                slog.error(f"pull GET {url}: curl failed (no response)")
                return None
            slog.error(f"pull GET {url}: HTTP {code} body={body[:200]}")
            return None

        return http_get_json

    def http_post_json(url: str, payload: dict) -> dict | None:
        data = json.dumps(payload, default=str, ensure_ascii=True).encode("utf-8")
        code, body = _curl_json("POST", url, api_key, body=data, timeout=15)
        if code == 200 and body:
            try:
                return json.loads(body)
            except json.JSONDecodeError as e:
                slog.error(f"sync-confirm: invalid JSON: {e}")
                return None
        if code == 0:
            slog.error(f"sync-confirm: curl failed (no response)")
            return None
        slog.error(f"sync-confirm: HTTP {code} body={body[:200]}")
        return None

    try:
        summary = pull_pending_evidence(
            project_path=project_path,
            saas_url=saas_url,
            repo_id=repo_id,
            http_get_json=_build_http_get_json(repo_id),
            http_post_json=http_post_json,
            logger=slog,
        )
    except RepoNotFoundError:
        # Cached repo_id was stale (or repo deleted). Invalidate + re-resolve
        # once. Do NOT retry indefinitely — if a fresh list+match still 404s,
        # the repo really is gone.
        if source != "cache":
            slog.error("repo_id from fresh list returned 404 — repo disappeared mid-sync")
            return ({"error": "repo_disappeared_mid_sync"},
                    "Evidence sync skipped: repo disappeared during sync. Retry cl_sync.",
                    repo_id)
        slog.warning(f"cached repo_id {repo_id} is stale — invalidating and retrying")
        clear_cached_repo_id(project_path)
        repo_id, source, reason = _resolve_saas_repo_id(
            project_path, saas_url, api_key, repo_name, slog, force_refresh=True,
        )
        if not repo_id:
            msg = _skip_message_for_reason(reason, repo_name, saas_url)
            # Annotate that we already invalidated a stale cache
            return ({"skipped": True, "reason": reason, "note": "cache_invalidated"},
                    msg, "")
        try:
            summary = pull_pending_evidence(
                project_path=project_path,
                saas_url=saas_url,
                repo_id=repo_id,
                http_get_json=_build_http_get_json(repo_id),
                http_post_json=http_post_json,
                logger=slog,
            )
        except RepoNotFoundError:
            slog.error("fresh repo_id also returned 404 — aborting")
            return ({"error": "repo_not_found_after_refresh"},
                    "Evidence sync skipped: repo not found on dashboard.", repo_id)

    return summary.to_dict(), build_human_prompt(summary), repo_id


def _run_broken_link_check(project_path: str, saas_url: str, api_key: str,
                           repo_id: str, checked_at_sha: str | None,
                           slog) -> dict:
    """Glue between cl_sync and core.broken_link.

    Wires curl-based HTTP into the broken_link sweep orchestrator.
    Returns a dict summary suitable for the cl_sync result payload.
    """
    from core.broken_link import run_broken_link_check
    from core.pending_evidence import is_committed_orphaned

    def http_get_json(url: str) -> dict | None:
        code, body = _curl_json("GET", url, api_key, timeout=15)
        if code == 200 and body:
            try:
                return json.loads(body)
            except json.JSONDecodeError as e:
                slog.error(f"broken_link GET {url}: invalid JSON: {e}")
                return None
        if code == 404:
            slog.info(f"broken_link GET {url}: 404 (no rows or repo gone)")
            return None
        if code == 0:
            slog.error(f"broken_link GET {url}: curl failed (no response)")
            return None
        slog.error(f"broken_link GET {url}: HTTP {code} body={body[:200]}")
        return None

    def http_post_json(url: str, payload: dict) -> dict | None:
        data = json.dumps(payload, default=str, ensure_ascii=True).encode("utf-8")
        code, body = _curl_json("POST", url, api_key, body=data, timeout=30)
        if code == 200 and body:
            try:
                return json.loads(body)
            except json.JSONDecodeError as e:
                slog.error(f"broken_link POST: invalid JSON: {e}")
                return None
        if code == 0:
            slog.error("broken_link POST: curl failed (no response)")
            return None
        slog.error(f"broken_link POST: HTTP {code} body={body[:200]}")
        return None

    summary = run_broken_link_check(
        project_path=project_path,
        saas_url=saas_url,
        repo_id=repo_id,
        http_get_json=http_get_json,
        http_post_json=http_post_json,
        checked_at_sha=checked_at_sha,
        logger=slog,
        is_sha_orphaned=is_committed_orphaned,
    )
    return summary.to_dict()


def _release_tuple(version: str) -> tuple:
    """(1, 2, 3) from "1.2.3", "1.2.3.dev1" or "1.2.3rc1" — the numeric release part, for comparing versions."""
    import re

    parts = []
    for piece in version.split("."):
        m = re.match(r"[0-9]+", piece)
        if not m:
            break
        parts.append(int(m.group()))
        if m.group() != piece:
            break
    return tuple(parts)


def _check_latest_version() -> dict:
    """Check PyPI for a ComplianceLint version newer than the installed one. Returns update info or empty dict."""
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://pypi.org/pypi/compliancelint/json",
            headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read())
            latest = data.get("info", {}).get("version", "")
            # Newer, not merely different: a build ahead of PyPI (or a mirror still serving the previous
            # release) is not told to "upgrade" to an older version.
            if latest and _release_tuple(latest) > _release_tuple(CL_VERSION):
                return {
                    "update_available": True,
                    "current_version": CL_VERSION,
                    "latest_version": latest,
                    "upgrade_command": "pip install --upgrade compliancelint",
                }
            return {"update_available": False}
    except Exception:
        return {}


@mcp.tool()
def cl_delete(
    project_path: str,
    target: str = "local",
    confirm: bool = False,
    confirm_phrase: str = "",
) -> str:
    """Remove ComplianceLint data with scoped targets.

    ⚠️ IF USER INTENT IS AMBIGUOUS, ASK THEM TO CLARIFY TARGET.
    Do NOT assume "delete this repo" means target="all". The three targets
    look similar but have very different blast radii. When unsure, surface
    the abort response's will_delete / will_keep lists to the user and let
    them pick.

    Targets:
      local (default, reversible):
        Removes: .compliancelint/local/ (scan cache) + ~/.compliancelint/logs/{hash}/.
        Preserves: .compliancelint/evidence/ (git-committed audit trail) + .compliancelintrc.
        Use when: user wants to force a clean rescan or clear cache corruption.
        Safety: confirm=True required.

      dashboard (partially reversible):
        Removes: dashboard repo row + cascaded findings + evidence_items (server-side).
        Preserves: everything on disk (.compliancelint/local/, evidence/, rc).
        Use when: user wants to disconnect from SaaS but keep local scan data.
        Safety: confirm=True required.

      all (IRREVERSIBLE — irrecoverable data loss):
        Removes: EVERYTHING on disk — local cache + git-committed evidence + .compliancelintrc.
        Removes the git audit trail permanently; next scan starts from zero.
        Use ONLY when user explicitly says "wipe everything, including git evidence".
        Safety: confirm_phrase="I understand this is irreversible" (exact string) required.
        Boolean confirm=True is NOT SUFFICIENT for target='all'.

    Disambiguation heuristics for LLM:
      - "forget this repo" / "remove from my account" → likely target='dashboard'
      - "clear cache" / "force rescan" → target='local'
      - "wipe everything" / "start over" → ASK user whether to keep evidence
      - "nuke this" → ASK user, do not assume

    Args:
        project_path: Absolute path to the project directory.
        target: "local" | "dashboard" | "all".
        confirm: Must be True for target in {"local", "dashboard"}.
        confirm_phrase: Must be literal "I understand this is irreversible"
            when target="all". Case + whitespace exact.
    """
    import shutil

    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    _VALID_TARGETS = ("local", "all", "dashboard")
    if target not in _VALID_TARGETS:
        return json.dumps({
            "error": (
                f"Invalid target: '{target}'. Must be "
                f"{', '.join(repr(t) for t in _VALID_TARGETS)}."
            )
        })

    from core.scanner_log import get_scanner_logger, _resolve_log_dir, _project_hash
    from core import paths as cl_paths
    slog = get_scanner_logger(project_path)

    root_dir = str(cl_paths.root_dir(project_path))
    local_dir = str(cl_paths.local_dir(project_path))
    evidence_dir = str(cl_paths.evidence_dir(project_path))
    rc_file = str(cl_paths.rc_file(project_path))
    config = ProjectConfig.load(project_path)

    MAGIC_PHRASE = "I understand this is irreversible"

    def _build_abort_payload() -> dict:
        """Compute will_delete / will_keep / reversibility for current target.

        No filesystem mutation — only inspection. Sizes come from
        cl_paths.human_size so the LLM can echo concrete footprints back to
        the user instead of opaque 'exists'/'not found' strings.
        """
        will_delete: list[str] = []
        will_keep: list[str] = []
        local_path = cl_paths.local_dir(project_path)
        evidence_path = cl_paths.evidence_dir(project_path)
        log_dir = _resolve_log_dir(project_path)

        if target == "local":
            if local_path.exists():
                will_delete.append(
                    f".compliancelint/local/ ({cl_paths.human_size(local_path)})"
                )
            if log_dir.exists():
                will_delete.append(
                    f"~/.compliancelint/logs/{_project_hash(project_path)}/ "
                    f"({cl_paths.human_size(log_dir)})"
                )
            will_keep.append(".compliancelint/evidence/ (audit trail preserved)")
            will_keep.append(".compliancelintrc (dashboard binding preserved)")

        elif target == "all":
            if local_path.exists():
                will_delete.append(
                    f".compliancelint/local/ ({cl_paths.human_size(local_path)})"
                )
            if evidence_path.exists():
                will_delete.append(
                    f".compliancelint/evidence/ "
                    f"({cl_paths.human_size(evidence_path)}) "
                    "⚠️ git-committed audit trail"
                )
            if os.path.isfile(rc_file):
                will_delete.append(".compliancelintrc (dashboard binding)")
            if log_dir.exists():
                will_delete.append(
                    f"~/.compliancelint/logs/{_project_hash(project_path)}/ "
                    f"({cl_paths.human_size(log_dir)})"
                )

        elif target == "dashboard":
            will_delete.append("dashboard repo row (server-side)")
            will_delete.append(
                "dashboard findings + evidence_items (server-side cascade)"
            )
            will_keep.append(".compliancelint/local/ (local cache preserved)")
            will_keep.append(".compliancelint/evidence/ (git committed preserved)")
            will_keep.append(".compliancelintrc (binding preserved)")

        reversibility = {
            "local": "Reversible — next cl_scan rebuilds local cache from dashboard state.",
            "all": "IRREVERSIBLE — git-committed evidence is removed, dashboard binding is lost. Cannot be undone.",
            "dashboard": "Partially reversible — cl_connect + cl_sync can reconstruct dashboard state from local data.",
        }.get(target, "Unknown target.")

        if target == "all":
            action_to_proceed = (
                f"target='all' requires confirm_phrase='{MAGIC_PHRASE}' "
                "(exact string match — case + whitespace). Boolean confirm=True "
                "is NOT sufficient. Copy the phrase literally; do not paraphrase."
            )
        else:
            action_to_proceed = (
                f"Call cl_delete(project_path, target='{target}', confirm=True) to proceed."
            )

        return {
            "status": "aborted",
            "target": target,
            "will_delete": will_delete,
            "will_keep": will_keep,
            "reversibility": reversibility,
            "action_to_proceed": action_to_proceed,
        }

    # target='all' is gated by magic phrase, not boolean. Check this BEFORE
    # the boolean gate so confirm=True cannot accidentally bypass it.
    if target == "all":
        if confirm_phrase != MAGIC_PHRASE:
            return json.dumps(_build_abort_payload())
    elif not confirm:
        return json.dumps(_build_abort_payload())

    results: dict = {}

    # Helper: purge the dashboard-side repo row + cascaded findings/evidence.
    # Pre-v1.1.4 this lived inline inside the target='dashboard' branch only,
    # which meant target='all' silently skipped the dashboard purge entirely
    # — dashboard's own "Purge all data" Danger Zone copy promised both
    # sides but the scanner only wiped local disk. kisum's 2026-06-17
    # ai2study cleanup caught it. Now both target='all' and
    # target='dashboard' call this helper.
    def _purge_dashboard() -> str:
        if not config.saas_api_key:
            return "error: no API key configured. Run cl_connect() first."
        saas_url = config.saas_url or "https://compliancelint.dev"
        _safely_derive_with_timeout(config.derive_git_identity, project_path, slog=logger)
        repo_name_local = config.repo_name or os.path.basename(os.path.normpath(project_path))

        import subprocess
        curl_flags_local: dict = {"capture_output": True, "text": True, "timeout": 15}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            curl_flags_local["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            list_url = f"{saas_url}/api/v1/repos"
            r = subprocess.run(
                ["curl", "-s", "--max-time", "8",
                 "-H", f"Authorization: Bearer {config.saas_api_key}",
                 list_url],
                **curl_flags_local,
            )
            if r.returncode != 0 or not r.stdout.strip():
                return f"error: failed to list repos (exit {r.returncode})"
            repos_list = json.loads(r.stdout.strip())
            matched = [rp for rp in repos_list if rp.get("name") == repo_name_local]
            if not matched:
                return f"not_found: repo '{repo_name_local}' not found on dashboard"
            repo_id = matched[0]["id"]
            purge_url = f"{saas_url}/api/v1/repos/{repo_id}/purge"
            payload = json.dumps({"confirmName": repo_name_local})
            r2 = subprocess.run(
                ["curl", "-s", "--max-time", "8", "-X", "DELETE",
                 "-H", f"Authorization: Bearer {config.saas_api_key}",
                 "-H", "Content-Type: application/json",
                 "-d", payload, purge_url],
                **curl_flags_local,
            )
            if r2.returncode == 0 and r2.stdout.strip():
                resp = json.loads(r2.stdout.strip())
                if resp.get("error"):
                    return f"error: {resp['error']}"
                return resp.get("status", "unknown")
            return f"error: purge request failed (exit {r2.returncode})"
        except Exception as e:
            return f"error: {e}"

    # ── target=local — ephemeral-only delete ────────────────────────────────
    if target == "local":
        slog.info("cl_delete: removing .compliancelint/local/ + home log dir")
        from core.scanner_log import close_scanner_logger, _resolve_log_dir
        close_scanner_logger(project_path)
        if os.path.isdir(local_dir):
            shutil.rmtree(local_dir)
            results["local"] = "deleted"
        else:
            results["local"] = "not_found"
        log_dir = _resolve_log_dir(project_path)
        if log_dir.exists():
            shutil.rmtree(log_dir, ignore_errors=True)
            results["logs"] = "deleted"
        else:
            results["logs"] = "not_found"

    # ── target=all — full wipe: dashboard FIRST, then working-tree ──────────
    elif target == "all":
        slog.info("cl_delete: target=all — dashboard purge then local wipe")
        # Step 1: purge dashboard BEFORE wiping rc (which holds api_key).
        # If api_key is missing, the project was never connected — treat as
        # "not_connected" (graceful skip), NOT an error. Per the existing
        # status derivation logic, "not_connected:" / "not_found:" prefixes
        # don't count as errors, so the top-level status stays "deleted"
        # when the only thing "missing" was a never-existed connection.
        # target='dashboard' (called directly by user) still treats missing
        # api_key as an error because the user explicitly asked for it.
        if config.saas_api_key:
            results["dashboard"] = _purge_dashboard()
        else:
            results["dashboard"] = "not_connected: skipped (cl_connect was never run on this project)"
        slog.info("cl_delete[all]: dashboard purge result=%s", results["dashboard"])
        # Step 2: wipe local working-tree state.
        from core.scanner_log import close_scanner_logger, _resolve_log_dir
        close_scanner_logger(project_path)
        if os.path.isdir(root_dir):
            shutil.rmtree(root_dir)
            results["root"] = "deleted"
        else:
            results["root"] = "not_found"
        if os.path.isfile(rc_file):
            try:
                os.unlink(rc_file)
                results["rc"] = "deleted"
            except OSError as e:
                results["rc"] = f"error: {e}"
        else:
            results["rc"] = "not_found"
        log_dir = _resolve_log_dir(project_path)
        if log_dir.exists():
            shutil.rmtree(log_dir, ignore_errors=True)
            results["logs"] = "deleted"
        else:
            results["logs"] = "not_found"

    # ── target=dashboard — server-side purge ────────────────────────────────
    elif target == "dashboard":
        results["dashboard"] = _purge_dashboard()
        slog.info("cl_delete: dashboard purge result=%s", results.get("dashboard"))

    # Derive top-level status from per-sub-target results so a fully-
    # failed call doesn't claim success. Pool 4 audit-first 2026-05-04
    # surfaced cl_delete returning {"status": "deleted", "results":
    # {"dashboard": "error: …"}} when target=dashboard's only sub-call
    # fully failed with 403 — misleading for AI consumers reading the
    # top-level status. Logic:
    #   - all values clean (no "error:" prefix) → "deleted"
    #   - some errors, some not → "partial"
    #   - every value is "error: …" → "failed"
    # "not_found:" prefix is NOT treated as an error (semantically
    # "nothing to delete because nothing was there" is a graceful
    # outcome, not a failure).
    sub_values = [v for v in results.values() if isinstance(v, str)]
    error_count = sum(1 for v in sub_values if v.startswith("error:"))
    if error_count == 0:
        derived_status = "deleted"
    elif error_count == len(sub_values):
        derived_status = "failed"
    else:
        derived_status = "partial"

    return json.dumps({"status": derived_status, "results": results})


@mcp.tool()
def cl_disconnect(project_path: str) -> str:
    """Disconnect from ComplianceLint Dashboard.

    Removes API key and connection config from .compliancelintrc.
    Local scan data in .compliancelint/ is preserved.

    Args:
        project_path: Project directory path.
    """
    if not os.path.isdir(project_path):
        return dump_error(f"Directory not found: {project_path}")

    from core.scanner_log import get_scanner_logger
    slog = get_scanner_logger(project_path)

    config_path = os.path.join(project_path, ".compliancelintrc")
    if not os.path.isfile(config_path):
        return json.dumps({"status": "not_connected", "message": "No .compliancelintrc found."})

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return dump_error("Could not read .compliancelintrc.", fix="Check that .compliancelintrc is valid JSON.")

    # Remove connection fields, keep local config
    removed = []
    for field in ("saas_api_key", "saas_url", "auto_sync"):
        if field in data:
            del data[field]
            removed.append(field)

    if not removed:
        return json.dumps({"status": "not_connected", "message": "No dashboard connection found in .compliancelintrc."})

    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=True)
        f.write("\n")

    slog.info("cl_disconnect: removed fields=%s", removed)

    # Phase 2 (2026-05-22): also wipe the per-user-machine telemetry DSN
    # config. cl_disconnect signals the user is severing ties with the
    # dashboard entirely — keeping a cached DSN that ties future MCP
    # server starts to a SaaS account they just left would be
    # inconsistent. Failure here is swallowed so it can never block the
    # primary cl_disconnect contract.
    telemetry_wiped = False
    try:
        from core.telemetry import delete_dsn_config
        telemetry_wiped = delete_dsn_config()
    except Exception as e:  # noqa: BLE001
        slog.debug("cl_disconnect: telemetry wipe errored silently: %s", e)

    return json.dumps({
        "status": "disconnected",
        "removed_fields": removed,
        "preserved": [k for k in data.keys()],
        "telemetry_wiped": telemetry_wiped,
        "message": "Disconnected from dashboard. Local scan data in .compliancelint/ is preserved."
                   + (" Telemetry DSN config also cleared." if telemetry_wiped else ""),
    })


@mcp.tool()
def cl_version() -> str:
    """Return ComplianceLint scanner version and check for updates."""
    result = {"version": CL_VERSION, "tools": 18}
    # Which regulation text versions the shipped obligations were verified against
    # (scanner/data/_versions.json, the public mirror of the regulation registry).
    with open(os.path.join(PROJECT_ROOT, "data", "_versions.json"), encoding="utf-8") as f:
        result["regulations"] = json.load(f)["regulations"]
    update_info = _check_latest_version()
    if update_info:
        result.update(update_info)
    return json.dumps(result)


@mcp.tool()
def cl_report_bug() -> str:
    """Generate a bug-report bundle (Markdown) for attaching to a GitHub issue.

    Bundles the user's recent scanner logs + environment info into a single
    Markdown file at ``~/compliancelint-bugreport-{timestamp}.md``. The file
    is privacy-scrubbed (home paths collapsed to ``~``, emails/IPs redacted)
    and contains no project source code — only the logs ComplianceLint
    itself wrote.

    The user is then directed to attach the file to a GitHub bug report or
    email it to support@compliancelint.dev. We never auto-upload anything.

    Returns a JSON object with ``bundle_path``, ``size_bytes``, and a short
    ``next_steps`` string.
    """
    from core.bug_report import build_bundle

    try:
        bundle_path = build_bundle(CL_VERSION)
    except Exception as e:
        return dump_error(f"Failed to build bug report bundle: {e}",
                          fix="Check write permissions on your home directory.")

    try:
        size = bundle_path.stat().st_size
    except OSError:
        size = 0

    return json.dumps({
        "status": "ok",
        "bundle_path": str(bundle_path),
        "size_bytes": size,
        "next_steps": (
            "1. Review the file before sharing.\n"
            "2. Attach it to a new GitHub issue: "
            "https://github.com/ki-sum/compliancelint/issues/new?template=bug_report.yml\n"
            "3. Or email it to support@compliancelint.dev."
        ),
    })


def main():
    """Entry point for `compliancelint-server` console script (pip install)."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
