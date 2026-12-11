"""
Unified protocol for all EU AI Act article modules.

Every article module must implement ArticleModule to be auto-discovered
and registered by the MCP server.

Includes shared scanning utilities in BaseArticleModule to eliminate
code duplication across modules and ensure consistent behavior.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol, Optional, runtime_checkable

from core.answers import describe_conflicts, resolve_answers


# ── Shared Enums ──

class ComplianceLevel(str, Enum):
    COMPLIANT = "compliant"
    PARTIAL = "partial"
    NON_COMPLIANT = "non_compliant"
    NOT_APPLICABLE = "not_applicable"
    UNABLE_TO_DETERMINE = "unable_to_determine"


class Confidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class AutomationLevel(str, Enum):
    FULL = "full"
    PARTIAL = "partial"
    MANUAL = "manual"


# ── Canonical Constants ──

# ── FALLBACK Constants ──
# These are DEFAULTS used when no AI context is available.
# When AI context IS available (via ProjectContext), modules should
# prefer context-provided values over these hardcoded lists.
#
# These lists will NOT be expanded. If a new language/framework is needed,
# the AI context provides it. Adding to these lists is an anti-pattern.

SKIP_DIRS = frozenset({
    "node_modules", ".git", "__pycache__", "venv", ".venv",
    "target", "build", "dist", ".tox", ".mypy_cache",
    ".pytest_cache", ".next", ".nuxt", "vendor",
    "site-packages", ".eggs",
})

# FALLBACK: skip only noise dirs for AST analysis. AI context overrides.
SKIP_DIRS_COMPLIANCE = frozenset({
    "benchmarks", "benchmark", "perf",
    "fixtures", "testdata", "test_data",
    "stubs", "typestubs",
})

# FALLBACK: file type classification. AI context overrides.
SOURCE_EXTS = frozenset({
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".go", ".rs", ".mjs", ".cjs", ".cs",
})

DOC_EXTS = frozenset({
    ".md", ".txt", ".rst", ".pdf", ".docx", ".xlsx", ".csv",
})

CONFIG_EXTS = frozenset({
    ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".env",
})

TEMPLATE_EXTS = frozenset({
    ".html", ".htm", ".hbs", ".ejs", ".jinja", ".jinja2",
    ".njk", ".pug", ".jade", ".mustache", ".twig", ".vue", ".svelte",
})

ALL_SCANNABLE_EXTS = SOURCE_EXTS | DOC_EXTS | CONFIG_EXTS | TEMPLATE_EXTS

# Comment line prefixes per language (for skip-comments feature)
_COMMENT_PREFIXES = ("#", "//", "*", "/*", "<!--", "---")


# ── Shared Data Structures ──

class GapType(str, Enum):
    """Whether a finding is about code or organizational process."""
    CODE = "code"          # Must be in the codebase (logging, error handling, etc.)
    PROCESS = "process"    # May be managed externally (risk docs, data governance, etc.)
    TECHNICAL = "technical"  # Technical implementation (accuracy metrics, security, etc.)


@dataclass
class Finding:
    """A single compliance finding from a scan."""
    obligation_id: str
    file_path: str
    line_number: Optional[int]
    level: ComplianceLevel
    confidence: Confidence
    description: str
    remediation: Optional[str] = None
    source_quote: Optional[str] = None  # Verbatim legal text from obligation engine
    gap_type: GapType = GapType.CODE  # default: code-level finding
    is_informational: bool = False  # True for coverage gaps, meta warnings — excluded from overall level
    human_gate_hint: Optional[str] = None  # Hint for Human Gate — directs user to SaaS dashboard

    def to_dict(self):
        d = asdict(self)
        d["level"] = self.level.value
        d["confidence"] = self.confidence.value
        # gap_type may be a GapType enum or a plain string (from detector.Finding interop)
        gt = self.gap_type
        d["gap_type"] = gt.value if hasattr(gt, "value") else (gt or GapType.CODE.value)
        return d


@dataclass
class ActionItem:
    """A single item in a compliance action plan."""
    priority: str  # CRITICAL, HIGH, MEDIUM, LOW
    article: str
    action: str
    details: str
    effort: str = ""
    action_type: str = "automated"  # automated | human_judgment_required
    # The one obligation the action is about, when its article reference would name more (Art. 50(4): deep fakes and
    # public-interest text), and the route a legal review gave it (where: "project" / "human_gates"), which
    # cl_action_plan keeps instead of deriving it from the obligation (o3 Z, 2026-10-26). Left out of the dict when empty.
    obligation_id: str = ""
    where: str = ""

    def to_dict(self):
        d = asdict(self)
        for key in ("obligation_id", "where"):
            if not d[key]:
                del d[key]
        return d


@dataclass
class ScanResult:
    """Unified scan result returned by all article modules."""
    article_number: int
    article_title: str
    project_path: str
    scan_date: str
    files_scanned: int
    language_detected: str
    overall_level: ComplianceLevel
    overall_confidence: Confidence
    findings: list[Finding] = field(default_factory=list)
    details: dict = field(default_factory=dict)
    # AI attribution — which model assessed this project (set once, not per-finding)
    assessed_by: str = ""

    def to_dict(self):
        d = {
            "article_number": self.article_number,
            "article_title": self.article_title,
            "project_path": self.project_path,
            "scan_date": self.scan_date,
            "files_scanned": self.files_scanned,
            "language_detected": self.language_detected,
            "overall_level": self.overall_level.value,
            "overall_confidence": self.overall_confidence.value,
            "findings": [f.to_dict() for f in self.findings],
            "details": self.details,
        }
        if self.assessed_by:
            d["assessed_by"] = self.assessed_by
        return d

    def to_json(self, indent=2):
        return json.dumps(self.to_dict(), indent=indent, default=str)


@dataclass
class Explanation:
    """Unified explanation returned by all article modules."""
    article_number: int
    article_title: str
    one_sentence: str
    official_summary: str
    related_articles: dict[str, str]
    recital: str
    automation_summary: dict[str, list[str]]
    compliance_checklist_summary: str
    enforcement_date: str
    waiting_for: str

    def to_dict(self):
        return asdict(self)

    def to_json(self, indent=2):
        return json.dumps(self.to_dict(), indent=indent, default=str, ensure_ascii=False)


@dataclass
class ActionPlan:
    """Unified action plan returned by all article modules."""
    article_number: int
    article_title: str
    project_path: str
    actions: list[ActionItem] = field(default_factory=list)
    disclaimer: str = ""

    def to_dict(self):
        return {
            "article_number": self.article_number,
            "article_title": self.article_title,
            "project_path": self.project_path,
            "total_actions": len(self.actions),
            "critical": sum(1 for a in self.actions if a.priority == "CRITICAL"),
            "high": sum(1 for a in self.actions if a.priority == "HIGH"),
            "medium": sum(1 for a in self.actions if a.priority == "MEDIUM"),
            "low": sum(1 for a in self.actions if a.priority == "LOW"),
            "actions": [a.to_dict() for a in self.actions],
            "disclaimer": self.disclaimer,
        }

    def to_json(self, indent=2):
        return json.dumps(self.to_dict(), indent=indent, default=str, ensure_ascii=False)


# ── Module Protocol ──

@runtime_checkable
class ArticleModule(Protocol):
    """Interface that every article module must implement."""

    @property
    def article_number(self) -> int: ...
    @property
    def article_title(self) -> str: ...
    @property
    def module_dir(self) -> str: ...

    def scan(self, project_path: str, context=None) -> ScanResult: ...
    def explain(self) -> Explanation: ...
    def action_plan(self, scan_result: ScanResult) -> ActionPlan: ...
    def compliance_checklist(self) -> dict: ...


# ── Cached File Index ──

@dataclass
class FileEntry:
    """A single file in the project index."""
    abs_path: str
    rel_path: str
    name_lower: str
    ext: str
    content: Optional[str] = None  # lazy-loaded
    _content_lower: Optional[str] = None
    _lines: Optional[list[str]] = None

    MAX_FILE_SIZE = 512 * 1024  # 512KB — truncate, never skip

    def read(self) -> str:
        """Read and cache file content.

        Large files (>512KB) are truncated to first 512KB, never skipped.
        A 600KB Python file could contain facial recognition code.
        Imports and key patterns are almost always in the first 512KB.

        No hardcoded skip lists — AI context decides what to skip.
        """
        if self.content is None:
            try:
                size = os.path.getsize(self.abs_path)
                with open(self.abs_path, "r", encoding="utf-8", errors="ignore") as f:
                    if size > self.MAX_FILE_SIZE:
                        self.content = f.read(self.MAX_FILE_SIZE)
                    else:
                        self.content = f.read()
            except (OSError, PermissionError):
                self.content = ""
        return self.content

    def read_lower(self) -> str:
        """Return lowercased content (cached)."""
        if self._content_lower is None:
            self._content_lower = self.read().lower()
        return self._content_lower

    def lines(self) -> list[str]:
        """Return splitlines (cached)."""
        if self._lines is None:
            self._lines = self.read().splitlines()
        return self._lines


class ProjectIndex:
    """Indexes a project's files once for efficient repeated scanning.

    Walk the filesystem once, then all modules query the index.
    Excludes the compliancelint modules directory to prevent self-matching.
    """

    def __init__(self, project_path: str, exclude_dirs: set[str] | None = None):
        self.project_path = os.path.abspath(project_path)
        self._files: list[FileEntry] = []
        self._by_ext: dict[str, list[FileEntry]] = {}

        # Always exclude compliancelint modules from scanning
        _this_file = os.path.abspath(__file__)
        _core_dir = os.path.dirname(_this_file)
        _scanner_root = os.path.dirname(_core_dir)
        scanner_modules_dir = os.path.normcase(os.path.join(_scanner_root, "modules"))

        # AI context can override skip dirs via exclude_dirs parameter.
        # SKIP_DIRS is the FALLBACK — used when no AI context is available.
        skip = SKIP_DIRS | (exclude_dirs or set())

        for root, dirs, files in os.walk(self.project_path):
            dirs[:] = [d for d in dirs if d not in skip]

            # Skip our own modules directory (normcase for Windows case-insensitivity)
            abs_root = os.path.normcase(os.path.abspath(root))
            if abs_root == scanner_modules_dir or abs_root.startswith(scanner_modules_dir + os.sep):
                dirs.clear()
                continue

            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                abs_path = os.path.join(root, fname)
                rel_path = os.path.relpath(abs_path, self.project_path)
                entry = FileEntry(
                    abs_path=abs_path,
                    rel_path=rel_path,
                    name_lower=fname.lower(),
                    ext=ext,
                )
                self._files.append(entry)
                self._by_ext.setdefault(ext, []).append(entry)

    def files(self, extensions: frozenset | set | None = None) -> list[FileEntry]:
        """Get files filtered by extension set."""
        if extensions is None:
            return self._files
        result = []
        for ext in extensions:
            result.extend(self._by_ext.get(ext, []))
        return result

    def source_files_for_compliance(self, extensions: frozenset | set | None = None) -> list[FileEntry]:
        """Get source files excluding only noise directories (benchmarks, fixtures, stubs).

        Compliance scanning needs to see production code, tests, docs, and examples —
        depth and accuracy take priority over speed. Only truly irrelevant directories
        (benchmarks, test fixtures, type stubs) are excluded.
        """
        candidates = self.files(extensions or SOURCE_EXTS)
        result = []
        for entry in candidates:
            parts = set(entry.rel_path.replace("\\", "/").lower().split("/"))
            if parts & SKIP_DIRS_COMPLIANCE:
                continue
            result.append(entry)
        return result

    def find_by_name(self, patterns: list[str],
                     extensions: frozenset | set | None = None) -> list[FileEntry]:
        """Find files whose names contain any of the patterns."""
        candidates = self.files(extensions)
        found = []
        for entry in candidates:
            for pattern in patterns:
                if pattern in entry.name_lower:
                    found.append(entry)
                    break
        return found

    def search_content(self, patterns: list[str],
                       extensions: frozenset | set | None = None,
                       use_regex: bool = False,
                       skip_comments: bool = True,
                       max_matches: int = 200) -> list[tuple[FileEntry, str, set[str]]]:
        """Search file content for patterns.

        Args:
            patterns: List of patterns to search for.
            extensions: File extensions to search (None = all).
            use_regex: If True, treat patterns as regex. If False, plain string match.
            skip_comments: If True, skip lines starting with comment prefixes.
            max_matches: Maximum number of file matches to return.

        Returns:
            List of (FileEntry, first_match_text, matched_patterns_set) tuples.
        """
        candidates = self.files(extensions)

        if use_regex:
            compiled = [(p, re.compile(p, re.IGNORECASE)) for p in patterns]
        else:
            patterns_lower = [p.lower() for p in patterns]

        results = []
        for entry in candidates:
            content = entry.read()
            if not content:
                continue

            matched = set()
            first_match_line = ""

            if use_regex:
                for p_str, p_re in compiled:
                    for line in entry.lines():
                        stripped = line.strip()
                        if skip_comments and stripped and any(
                            stripped.startswith(cp) for cp in _COMMENT_PREFIXES
                        ):
                            continue
                        m = p_re.search(line)
                        if m:
                            matched.add(p_str)
                            if not first_match_line:
                                first_match_line = stripped[:150]
                            break
            else:
                # Quick pre-check using cached lowercase content
                content_lower = entry.read_lower()
                if not any(p in content_lower for p in patterns_lower):
                    continue

                for line in entry.lines():
                    stripped = line.strip()
                    if skip_comments and stripped and any(
                        stripped.startswith(cp) for cp in _COMMENT_PREFIXES
                    ):
                        continue
                    line_lower = stripped.lower()
                    for p in patterns_lower:
                        if p in line_lower:
                            matched.add(p)
                            if not first_match_line:
                                first_match_line = stripped[:150]

            if matched:
                results.append((entry, first_match_line, matched))
                if len(results) >= max_matches:
                    break

        return results

    def search_regex(self, pattern: re.Pattern,
                     extensions: frozenset | set | None = None,
                     skip_comments: bool = True,
                     max_matches: int = 100) -> list[tuple[FileEntry, int, str]]:
        """Search file content with a compiled regex.

        Returns:
            List of (FileEntry, line_number, matched_text) tuples.
        """
        candidates = self.files(extensions)
        results = []
        for entry in candidates:
            content = entry.read()
            if not content:
                continue
            for line_num, line in enumerate(entry.lines(), 1):
                stripped = line.strip()
                if skip_comments and stripped and any(
                    stripped.startswith(cp) for cp in _COMMENT_PREFIXES
                ):
                    continue
                m = pattern.search(line)
                if m:
                    results.append((entry, line_num, m.group(0).strip()))
                    if len(results) >= max_matches:
                        return results
        return results

    @property
    def source_file_count(self) -> int:
        """Count of source code files."""
        return len(self.files(SOURCE_EXTS))


# ── Base class with common functionality ──

class BaseArticleModule:
    """Base class providing common utilities for article modules."""

    def __init__(self, module_dir: str, article_number: int, article_title: str):
        self._module_dir = module_dir
        self._article_number = article_number
        self._article_title = article_title

    @property
    def article_number(self) -> int:
        return self._article_number

    @property
    def article_title(self) -> str:
        return self._article_title

    @property
    def module_dir(self) -> str:
        return self._module_dir

    # ── JSON loaders ──

    def _load_json(self, filename: str) -> dict:
        """Load a JSON file from this module's directory."""
        filepath = os.path.join(self._module_dir, filename)
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def _load_obligations(self) -> dict:
        """Load the obligations JSON for this article."""
        obligations_dir = os.path.join(
            os.path.dirname(os.path.dirname(self._module_dir)),
            "obligations",
        )
        slug = os.path.basename(self._module_dir)
        filepath = os.path.join(obligations_dir, f"{slug}.json")
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def _load_source(self, regulation: str = "eu-ai-act") -> dict:
        """Load the official source text for this article."""
        sources_dir = os.path.join(
            os.path.dirname(os.path.dirname(self._module_dir)),
            "sources", regulation,
        )
        filepath = os.path.join(sources_dir, f"article-{self._article_number}.json")
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def compliance_checklist(self) -> dict:
        """Load compliance checklist from JSON file."""
        return self._load_json("interim-standard.json")

    # ── Project scanning utilities ──

    # Class-level cache: build ProjectIndex once per project_path, share across all modules
    _index_cache: dict[str, "ProjectIndex"] = {}

    @classmethod
    def clear_index_cache(cls):
        """Clear the shared ProjectIndex cache."""
        cls._index_cache.clear()

    # ── AI-provided context ──
    _current_context = None  # Set before scan() is called

    @classmethod
    def set_context(cls, context):
        """Set AI-provided project context for the next scan."""
        cls._current_context = context

    @classmethod
    def get_context(cls):
        """Get the current AI-provided context, or None."""
        return cls._current_context

    # ── Config-aware context resolution ──
    _current_config = None  # Set before scan() is called

    @classmethod
    def set_config(cls, config):
        """Set user project config for the next scan."""
        cls._current_config = config

    @classmethod
    def get_config(cls):
        """Get the current project config, or None."""
        return cls._current_config

    def _effective_ctx(self, project_path: str = ""):
        """Return context with user config overrides applied.

        Priority: config overrides > AI context.
        When AI returns low confidence or "unclear", user config takes precedence.
        All article modules should call this instead of get_context() directly.
        """
        ctx = self.get_context()
        cfg = self.get_config()

        if ctx is None:
            raise RuntimeError(
                "AI context is required. Call cl_analyze_project() first, "
                "then pass your enriched context to the scan function."
            )

        if cfg is None:
            return ctx

        # Apply overrides — config values take precedence over AI values
        import copy
        ctx = copy.copy(ctx)

        if cfg.risk_classification_override:
            ctx.risk_classification = cfg.risk_classification_override
            ctx.risk_classification_confidence = "high"  # User-confirmed = high confidence
            if cfg.risk_classification_reasoning:
                ctx.risk_reasoning = f"[User override] {cfg.risk_classification_reasoning}"

        if cfg.primary_language_override:
            ctx.primary_language = cfg.primary_language_override

        if cfg.logging_framework_override:
            ctx.logging_framework = cfg.logging_framework_override
            ctx.logging_framework_confidence = "high"

        if cfg.monitoring_tools_override:
            ctx.monitoring_tools = cfg.monitoring_tools_override
            ctx.monitoring_tools_confidence = "high"

        return ctx

    # Articles that apply only to HIGH-RISK AI systems (Chapter III, Section 2)
    # Art. 82 added by the engine's R2 review (R2-4 C3, founder D-026, 2026-12-08): Art. 82(1) "although a high-risk
    # AI system complies with this Regulation, it nevertheless presents a risk".
    _HIGH_RISK_ONLY_ARTICLES = frozenset({8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 25, 26, 27, 41, 43, 47, 48, 49, 60, 61, 71, 72, 73, 82, 86})

    # Records of a high-risk-only article that the not-high-risk class does not remove (R2-4 C5, C6; D-026): Art. 49(2)
    # binds the provider that "has concluded that it is not high-risk according to Article 6(3)"; Art. 25(1)(c) covers
    # an AI system "which has not been classified as high-risk" whose intended purpose is modified so that it becomes
    # high-risk. Such an article is scanned and only its other records become not applicable.
    _HIGH_RISK_GATE_KEEPS = {
        25: frozenset({"ART25-CLS-1"}),
        # Art. 41(5) also binds providers of general-purpose AI models (R2-4 XD-017); _record_exclusions decides it.
        41: frozenset({"ART41-OBL-5"}),
        49: frozenset({"ART49-OBL-2"}),
    }

    # Records of an article that is otherwise not high-risk-only and that concern high-risk AI systems only (R2-4 C3):
    # Art. 111(2) "this Regulation shall apply to operators of high-risk AI systems ...".
    _HIGH_RISK_ONLY_OBLIGATIONS = frozenset({"ART111-OBL-2"})

    # Art. 2(12): a free and open-source AI system that is not placed on the market or put into service as a high-risk
    # AI system and does not fall under Art. 5 or 50 is outside the Regulation. Chapter V (Art. 51-55) concerns
    # general-purpose AI MODELS and is assessed by its own gates, not kept by Art. 2(12). The previous set also kept
    # Art. 4, 5 and 50, which Art. 2(12) does not preserve (o3 Prompt D R10, 2026-10-08).
    _OPEN_SOURCE_APPLICABLE = frozenset({51, 52, 53, 54, 55})

    # The ten Art. 5(1) practices of the answers template (art5).
    _ART5_PRACTICE_FIELDS = (
        "has_subliminal_manipulation", "has_exploitation_of_vulnerabilities", "has_ncii_generation",
        "has_csam_generation", "has_social_scoring", "has_predictive_policing", "has_facial_recognition_scraping",
        "has_emotion_recognition_workplace", "has_biometric_categorization", "has_real_time_biometric_id",
    )

    _OPEN_SOURCE_REASON = (
        "this AI system is released under a free and open-source licence and, according to the profile, is not "
        "placed on the market or put into service as a high-risk AI system and does not fall under Article 5 or 50; "
        "Article 2(12) therefore excludes the AI system from the Regulation"
    )

    # Risk classification strings that clearly mean "not high-risk"
    # (i.e. AI Act articles 9-15 do NOT apply, scan can be skipped).
    #
    # Includes BOTH canonical dashboard values (hyphenated: "minimal-risk", "limited-risk")
    # AND legacy/free-text variants ("not high-risk", "minimal risk" with space, etc.)
    # for backward-compat with older .compliancelintrc files and AI outputs that
    # didn't follow the canonical schema. New AI prompts (post 2026-04-17) emit
    # canonical hyphenated values; legacy strings are kept here so users with
    # older configs don't see behaviour change.
    _NOT_HIGH_RISK_VALUES = frozenset({
        # Canonical (matches dashboard RISK_OPTIONS — what the new prompts emit)
        "minimal-risk", "limited-risk",
        # Legacy variants (older AI outputs, older .compliancelintrc files)
        "not high-risk", "not_high_risk", "not high risk",
        "no", "not applicable", "n/a", "low-risk", "low risk",
        "minimal risk", "limited risk",
    })

    def _scope_gate(self, ctx, project_path: str) -> Optional["ScanResult"]:
        """Check universal scope exemptions from the AI-provided _scope answers.

        Returns NOT_APPLICABLE ScanResult (with legal citation) if the project
        is out of scope for this article. Returns None to proceed with scanning.

        Covers: Art. 2(1) territorial scope, Art. 2(3) military/defense,
        Art. 2(6) research-only, Art. 2(12) open-source exemption,
        Art. 3(1) AI system definition.
        """
        scope = ctx.get_article_answers("_scope") if ctx.compliance_answers else {}
        if not scope:
            return None  # No scope info — proceed with scan

        obl_prefix = f"ART{self._article_number:02d}"
        lang = ctx.primary_language or "unknown"

        # ── General-purpose AI model track (Art. 51-55) ──
        # Same rule as the dashboard (applicability-triggers.ts deriveAutoNaReasons; o3 output I, I3 and J, J4): the
        # AI-system exits below remove the AI-system provisions only; the model provisions follow the model's own scope
        # answers (o3 output K, K4 — verbatim reasons). An exit removes the model provisions only when the answers say
        # there is no model (engine R2-4 XD-002, XD-021, founder D-026, 2026-12-08).
        model, provider = self._model_answers(ctx)
        n = self._article_number
        model_article = 51 <= n <= 55
        if model_article and (model is True or provider is True):
            if scope.get("gpai_territorial_scope_applies") is False:
                return self._not_applicable_result(
                    project_path, lang, obl_prefix,
                    legal_basis="Art. 2(1)(a) and (f)",
                    reason=(
                        "The profile states that this organisation is neither a provider placing the general-purpose "
                        "AI model on the market in the Union nor the authorised representative of a provider of that "
                        "model which is not established in the Union (Article 2(1)(a) and (f))."
                    ),
                )
            if scope.get("gpai_research_only") is True:
                return self._not_applicable_result(
                    project_path, lang, obl_prefix,
                    legal_basis="Art. 2(6) and (8)",
                    reason=(
                        "The profile states that the AI model is specifically developed and put into service for the "
                        "sole purpose of scientific research and development, or that the relevant activity regarding "
                        "the model is limited to research, testing or development before the model is placed on the "
                        "market or put into service (Article 2(6) and (8))."
                    ),
                )

        # ── AI-system exits: Art. 3(1), 2(1), 2(3), 2(6); Art. 2(12) outside Chapter V ──
        exit_ = self._ai_system_exit(ctx, scope, include_open_source=not model_article)
        if exit_ is not None:
            no_model = model is False and provider is False
            if no_model or not (model_article or n in self._MODEL_RECORDS):
                legal_basis, reason = exit_
                return self._not_applicable_result(project_path, lang, obl_prefix, legal_basis=legal_basis, reason=reason)
            # Otherwise the article is scanned for its model records; _apply_record_gates removes the others.

        # ── Chapter V (Art. 51-55): general-purpose AI models ──
        # Acceptance run A2 (2026-10-07): a project whose answers say it is not a GPAI model got Art. 51-53
        # NON_COMPLIANT findings. o3 Prompt D R26 (2026-10-08): "not a GPAI model" gates Art. 51-53 / 55;
        # "not a GPAI provider" gates the provider duties only.
        # Art. 54 binds the provider of the model (54(1), (2), (4), (6)) and the authorised representative for ANOTHER
        # (third-country) provider's model (54(3), (5)). The article goes as a whole only when the answers exclude both;
        # otherwise _apply_record_gates removes the side they exclude, and an unanswered side stays to check (engine
        # R2-4 XD-005, XD-006, XD-019, founder D-026, 2026-12-08, replacing the founder rule of 2026-10-09).
        if model_article:
            not_gpai_model = model is False
            not_gpai_provider = provider is False
            if n == 54:
                if (not_gpai_model or not_gpai_provider) and scope.get("is_authorised_representative") is False:
                    return self._not_applicable_result(
                        project_path, lang, obl_prefix,
                        legal_basis="Art. 54",
                        reason=(
                            "The scope answers state that this organisation is not a provider within Article 3(3) of "
                            "a general-purpose AI model within Article 3(63) and is not the authorised representative "
                            "of a provider established in a third country for such a model under Article 54."
                        ),
                    )
            elif not_gpai_model:
                return self._not_applicable_result(
                    project_path, lang, obl_prefix,
                    legal_basis="Art. 3(63)",
                    reason="The scope answers state that this project is not a general-purpose AI model within Article 3(63).",
                )
            # Art. 51 classifies the model and Art. 52(6) lists it, for its authorised representative too; those
            # articles go only when the answers also say this organisation is not an authorised representative
            # (engine R2-4 C8, founder D-026, 2026-12-08); _apply_record_gates removes the provider's duties.
            elif not_gpai_provider and (n not in (51, 52) or scope.get("is_authorised_representative") is False):
                return self._not_applicable_result(
                    project_path, lang, obl_prefix,
                    legal_basis="Art. 3(63)",
                    reason=(
                        "The scope answers state that this organisation is not a provider within Article 3(3) of a "
                        "general-purpose AI model within Article 3(63); this article sets out classification or "
                        "procedural rules for such models, or obligations for their providers."
                    ),
                )

        return None  # All scope checks passed — proceed with scan

    def _ai_system_exit(self, ctx, scope: dict, include_open_source: bool = True) -> Optional[tuple]:
        """(legal basis, reason) of the first answer that takes the AI system out of the Regulation — Art. 3(1),
        2(1), 2(3), 2(6) and, with include_open_source, Art. 2(12) — or None."""
        if scope.get("is_ai_system") is False:
            reasoning = scope.get("is_ai_system_reasoning", "")
            return "Art. 3(1)", (
                f"This project is not an AI system as defined by Art. 3(1) of the "
                f"EU AI Act ('a machine-based system that is designed to operate with "
                f"varying levels of autonomy and that may exhibit adaptiveness after "
                f"deployment and that, for explicit or implicit objectives, infers, "
                f"from the input it receives, how to generate outputs'). "
                f"Reasoning: {reasoning or 'AI determined this is not an AI system'}."
            )
        if scope.get("territorial_scope_applies") is False:
            reasoning = scope.get("territorial_scope_reasoning", "")
            return "Art. 2(1)", (
                f"The EU AI Act does not apply to this system. Art. 2(1) requires "
                f"the provider to place the system on the market or put it into "
                f"service in the EU, or the deployer to be in the EU, or the output "
                f"to be used in the EU. "
                f"Reasoning: {reasoning or 'none provided'}."
            )
        if scope.get("is_military_defense") is True:
            return "Art. 2(3)", (
                "This AI system is developed or used exclusively for military or "
                "defense purposes. Art. 2(3) excludes AI systems placed on the market, "
                "put into service, or used exclusively for military purposes from "
                "the scope of the EU AI Act."
            )
        if scope.get("is_research_only") is True:
            return "Art. 2(6)", (
                "This AI system is used exclusively for scientific research and "
                "development and has not been placed on the market or put into "
                "service. Art. 2(6) excludes AI systems used solely for R&D "
                "purposes before market placement."
            )
        if include_open_source and self._open_source_carve_out_applies(ctx, scope):
            license_name = (scope.get("open_source_license") or "").strip()
            # The licence only when the answers name it (it used to read "Licence: unknown").
            licence = f"Licence: {license_name}. " if license_name else ""
            return "Art. 2(12)", f"{licence}The scope answers state that {self._OPEN_SOURCE_REASON}."
        return None

    def _open_source_carve_out_applies(self, ctx, scope: dict) -> bool:
        """Art. 2(12): "This Regulation does not apply to AI systems released under free and open-source licences,
        unless they are placed on the market or put into service as high-risk AI systems or as an AI system that falls
        under Article 5 or 50." The exclusion is established only when every one of those is answered no: a class that
        is neither high-risk nor limited-risk together with art6.is_high_risk false, every Art. 5 practice and every
        Art. 50 case answered false. An unanswered blocker keeps the obligations to check (engine
        R2-4 A2 / XD-010, founder D-026, 2026-12-08; before, an unanswered blocker counted as "no")."""
        if scope.get("is_open_source") is not True:
            return False
        risk = (ctx.risk_classification or scope.get("risk_classification") or "").lower().strip()
        if risk not in self._NOT_HIGH_RISK_VALUES or "limited" in risk:  # limited-risk = Art. 50
            return False
        if (ctx.get_article_answers("art6") or {}).get("is_high_risk") is not False:
            return False
        art5 = ctx.get_article_answers("art5") or {}
        if any(art5.get(k) is not False for k in self._ART5_PRACTICE_FIELDS):
            return False
        art50 = ctx.get_article_answers("art50") or {}
        if any(art50.get(k) is not False for k in (
            "publishes_public_interest_text",
            "is_chatbot_or_interactive_ai", "is_generating_synthetic_content", "is_emotion_recognition_system",
            "is_biometric_categorization_system", "is_deep_fake_system",
        )):
            return False
        return True

    def _not_applicable_result(
        self, project_path: str, language: str, obl_prefix: str,
        legal_basis: str, reason: str,
    ) -> "ScanResult":
        """Create a NOT_APPLICABLE ScanResult with legal citation."""
        return ScanResult(
            article_number=self._article_number,
            article_title=self._article_title,
            project_path=project_path,
            scan_date=datetime.now(timezone.utc).isoformat(),
            files_scanned=0,
            language_detected=language,
            overall_level=ComplianceLevel.NOT_APPLICABLE,
            overall_confidence=Confidence.HIGH,
            findings=[Finding(
                obligation_id=f"{obl_prefix}-NOT-APPLICABLE",
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.NOT_APPLICABLE,
                confidence=Confidence.HIGH,
                description=(
                    f"[{legal_basis}] Art. {self._article_number} "
                    f"({self._article_title}) does not apply. {reason}"
                ),
                remediation=(
                    "If this scope determination is incorrect, override in "
                    "the _scope section of compliance_answers."
                ),
            )],
            details={
                "skip_reason": "scope_exemption",
                "legal_basis": legal_basis,
            },
        )

    def _high_risk_only_check(self, ctx, project_path: str) -> Optional["ScanResult"]:
        """Return NOT_APPLICABLE ScanResult if project is confirmed not-high-risk.

        Call at the start of scan() for Art. 9-15 only. These articles apply
        exclusively to high-risk AI systems. If the AI has classified this
        project as not-high-risk with medium/high confidence, skip the scan.

        Returns:
            ScanResult with NOT_APPLICABLE if skipping, else None (continue scanning).
        """
        if self._article_number not in self._HIGH_RISK_ONLY_ARTICLES:
            return None  # This article applies to all systems
        if self._article_number in self._HIGH_RISK_GATE_KEEPS:
            return None  # Mixed article: _apply_record_gates() removes the other records

        if not self._confirmed_not_high_risk(ctx):
            return None  # Unknown, high-risk or low-confidence classification — proceed with scan

        # Confirmed not-high-risk with medium/high confidence → NOT_APPLICABLE
        obl_prefix = f"ART{self._article_number:02d}"
        return ScanResult(
            article_number=self._article_number,
            article_title=self._article_title,
            project_path=project_path,
            scan_date=datetime.now(timezone.utc).isoformat(),
            files_scanned=0,
            language_detected=ctx.primary_language or "unknown",
            overall_level=ComplianceLevel.NOT_APPLICABLE,
            overall_confidence=Confidence.HIGH,
            findings=[Finding(
                obligation_id=f"{obl_prefix}-NOT-APPLICABLE",
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.NOT_APPLICABLE,
                confidence=Confidence.HIGH,
                description=(
                    f"Art. {self._article_number} ({self._article_title}) applies only to "
                    f"high-risk AI systems (EU AI Act Chapter III, Section 2). "
                    f"AI classification: '{ctx.risk_classification}' "
                    f"(confidence: {ctx.risk_classification_confidence}). "
                    f"Reasoning: {ctx.risk_reasoning or 'none provided'}. "
                    "This article scan is skipped."
                ),
                remediation=(
                    "If this classification is incorrect, add to .compliancelintrc: "
                    '{"risk_classification_override": "likely high-risk", '
                    '"risk_classification_reasoning": "explain why"}'
                ),
            )],
            details={
                "skip_reason": "not_high_risk_system",
                "risk_classification": ctx.risk_classification,
                "risk_classification_confidence": ctx.risk_classification_confidence,
                "risk_reasoning": ctx.risk_reasoning or "",
            },
        )

    def _confirmed_not_high_risk(self, ctx) -> bool:
        """True when the classification says not high-risk with medium or high confidence."""
        risk = (ctx.risk_classification or "").lower().strip()
        conf = (ctx.risk_classification_confidence or "").lower().strip()
        return risk in self._NOT_HIGH_RISK_VALUES and conf in ("high", "medium")

    # ── Record-level scope conditions (engine M-Core R2 review, founder decision D-026, 2026-12-08) ──
    # Each module applies them to its findings before capping (_apply_record_gates). An answered condition makes the
    # record not applicable with the reason given; an unanswered one leaves it as the module reported it (to check).

    # Records on general-purpose AI models outside Arts. 51-55: Art. 4a(2), 41(5), 91(5), 92(5), 111(3). An exit of
    # the AI system (Art. 2(1), 2(3), 2(6), 3(1)) or Art. 2(12) does not remove them while the profile does not say
    # there is no model (R2-4 XD-002, XD-003, XD-021, C1).
    _MODEL_RECORDS = {
        4: frozenset({"ART04a-PERM-2"}),
        41: frozenset({"ART41-OBL-5"}),
        91: frozenset({"ART91-OBL-5"}),
        92: frozenset({"ART92-OBL-5"}),
        111: frozenset({"ART111-OBL-3"}),
    }
    # Duties of the model's provider among them (R2-4 XD-004): Art. 91(5) "The provider of the general-purpose AI model
    # concerned ...", Art. 92(5), Art. 111(3) "Providers of general-purpose AI models ...".
    _MODEL_PROVIDER_RECORDS = frozenset({"ART91-OBL-5", "ART92-OBL-5", "ART111-OBL-3"})
    # Art. 91(5) / 92(5) also bind the provider's representative: "The provider of the general-purpose AI model
    # concerned, or its representative shall supply the information requested" (o3 output AF, C3).
    _MODEL_PROVIDER_OR_REPRESENTATIVE_RECORDS = frozenset({"ART91-OBL-5", "ART92-OBL-5"})
    # Art. 54: the provider's duties 54(1), (2), (4), (6) and the authorised representative's own 54(3), (5)
    # (R2-4 XD-005, XD-006, XD-019).
    _ART54_PROVIDER_RECORDS = frozenset({"ART54-OBL-1", "ART54-OBL-2", "ART54-OBL-4", "ART54-EXC-6"})
    _ART54_REPRESENTATIVE_RECORDS = frozenset({"ART54-OBL-3", "ART54-OBL-5"})
    # Art. 52(1), (2), (5): the provider's notification and its requests; 52(1) / (2) need Art. 51(1)(a), 52(5) a
    # designation under 52(4) — none of them without systemic risk (R2-4 C8, Q-059).
    _ART52_PROVIDER_RECORDS = frozenset({"ART52-OBL-1", "ART52-PERM-2", "ART52-OBL-5", "ART52-PERM-5"})
    # Art. 27(1)-(3), 49(1), 49(3), 71(3), 86: high-risk AI systems listed in Annex III other than point 2 (R2-4 C15,
    # (d) D2).
    _ANNEX_III_NOT_POINT_2_RECORDS = frozenset({
        "ART27-OBL-1", "ART27-OBL-2", "ART27-OBL-3", "ART49-OBL-1", "ART49-OBL-3", "ART71-OBL-3",
        "ART86-OBL-1", "ART86-EXC-1", "ART86-EXC-2",
    })

    @staticmethod
    def _model_answers(ctx) -> tuple:
        """(is_gpai_model, is_gpai_provider) as answered: art51.is_gpai_model and _scope.is_gpai_provider."""
        scope = ctx.get_article_answers("_scope") or {}
        art51 = ctx.get_article_answers("art51") or {}
        return art51.get("is_gpai_model"), scope.get("is_gpai_provider")

    def _model_provider_excluded(self, ctx) -> bool:
        """The answers say this organisation is not the provider of a general-purpose AI model: not a model, or not
        its provider."""
        model, provider = self._model_answers(ctx)
        return model is False or provider is False

    def _model_out_of_scope(self, ctx) -> bool:
        """The model's own Art. 2 scope answers take it out (Art. 2(1)(a), (f); 2(6), (8)) — for a model answered yes."""
        scope = ctx.get_article_answers("_scope") or {}
        model, provider = self._model_answers(ctx)
        if not (model is True or provider is True):
            return False
        return scope.get("gpai_territorial_scope_applies") is False or scope.get("gpai_research_only") is True

    @staticmethod
    def _annex_iii_points(ctx) -> Optional[list]:
        """The Annex III points of art6.annex_iii_categories as (point, letter) pairs ("5(b)" -> (5, "b"), "2" ->
        (2, None)); None when the list is empty (the answers template pre-fills []) or holds an item that is not such a
        point — then nothing is concluded from it (R2-4 XD-304)."""
        values = (ctx.get_article_answers("art6") or {}).get("annex_iii_categories") or []
        if not isinstance(values, list) or not values:
            return None
        out = []
        for item in values:
            m = re.match(r"^\s*([1-8])(?!\d)\s*(?:\(\s*([a-z])\s*\))?", str(item))
            if not m:
                return None
            out.append((int(m.group(1)), m.group(2)))
        return out

    def _record_exclusions(self, ctx) -> list:
        """[(obligation ids, reason)] the answers settle as not applicable, in order (the first reason wins)."""
        rules: list = []
        flat = self._answers_flat(ctx)
        scope = ctx.get_article_answers("_scope") or {}

        # Records about high-risk AI systems when the system is confirmed not high-risk (R2-4 C3, C5, C6).
        if self._confirmed_not_high_risk(ctx):
            keeps = self._HIGH_RISK_GATE_KEEPS.get(self._article_number)
            gated = set(self._HIGH_RISK_ONLY_OBLIGATIONS)
            if keeps is not None:
                gated |= {oid for oid in self._article_obligation_ids() if oid not in keeps}
            rules.append((gated, (
                f"[NOT APPLICABLE] This obligation concerns high-risk AI systems only. AI classification: "
                f"'{ctx.risk_classification}' (confidence: {ctx.risk_classification_confidence}), i.e. not "
                f"high-risk. Reasoning: {ctx.risk_reasoning or 'none provided'}."
            )))

        # An exit of the AI system, or Art. 2(12), for an article that also holds model records: the article was
        # scanned for those (_scope_gate); every other record goes with the exit's reason.
        model_records = self._MODEL_RECORDS.get(self._article_number)
        exit_ = self._ai_system_exit(ctx, scope)
        if model_records is not None and exit_ is not None:
            legal_basis, reason = exit_
            rules.append((
                {oid for oid in self._article_obligation_ids() if oid not in model_records},
                f"[{legal_basis}] {reason}",
            ))

        # Duties of the model's provider (R2-4 XD-004); Art. 91(5) / 92(5) also of its representative (AF C3).
        if self._model_out_of_scope(ctx):
            rules.append((set(self._MODEL_PROVIDER_RECORDS), (
                "Not applicable: the answers state that the general-purpose AI model is outside the scope of the "
                "Regulation (Article 2)."
            )))
        if self._model_provider_excluded(ctx):
            rules.append((set(self._MODEL_PROVIDER_RECORDS - self._MODEL_PROVIDER_OR_REPRESENTATIVE_RECORDS), (
                "Not applicable: the answers state that this organisation is not the provider of a general-purpose AI "
                "model within Article 3(63); Article 111(3) addresses providers of general-purpose AI models."
            )))
            if scope.get("is_authorised_representative") is False:
                rules.append((set(self._MODEL_PROVIDER_OR_REPRESENTATIVE_RECORDS), (
                    "Not applicable: the answers state that this organisation is neither the provider of a "
                    "general-purpose AI model within Article 3(63) nor a representative of such a provider; Articles "
                    "91(5) and 92(5) address the provider or its representative."
                )))
            elif self._model_answers(ctx)[0] is False:
                # Engine XD-602 (2026-12-09): no general-purpose AI model, so no "model concerned" about which
                # information can be requested (as review F4 for the Art. 51 records).
                rules.append((set(self._MODEL_PROVIDER_OR_REPRESENTATIVE_RECORDS), (
                    "Not applicable: the answers state that there is no general-purpose AI model within Article 3(63); "
                    "Articles 91(5) and 92(5) concern the information about the general-purpose AI model concerned."
                )))
        if self._model_provider_excluded(ctx):
            rules.append((set(self._ART52_PROVIDER_RECORDS), (
                "Not applicable: the answers state that this organisation is not the provider of a general-purpose AI "
                "model within Article 3(63); Article 52(1), (2) and (5) address the provider."
            )))

        # Art. 52(1) / (2) need the Art. 51(1)(a) condition, Art. 52(5) a designation under Art. 52(4) — decided from
        # the Art. 51(1) grounds; a general "not systemic risk" answer does not exclude 52(1), as a model meeting
        # 51(1)(a) may be argued not to present systemic risk under 52(2) (Q-059; o3 output AF, C2).
        grounds = (ctx.get_article_answers("art52") or {}).get("systemic_risk_grounds")
        if isinstance(grounds, list):
            if "high_impact_capabilities" not in grounds:
                rules.append(({"ART52-OBL-1", "ART52-PERM-2"}, (
                    "Not applicable: the answers establish that the model does not meet the high-impact-capability "
                    "condition in Article 51(1), point (a), which triggers the provider's notification under Article "
                    "52(1) and the opportunity for substantiated arguments under Article 52(2)."
                )))
            if "commission_designation" not in grounds:
                rules.append(({"ART52-OBL-5", "ART52-PERM-5"}, (
                    "Not applicable: the answers establish that the model has not been designated by the Commission "
                    "under Article 52(4); the reassessment request of Article 52(5) therefore does not arise."
                )))

        # Art. 41(5): "Where providers of high-risk AI systems or general-purpose AI models do not comply with the
        # common specifications ..." — goes only when both addressees are excluded (R2-4 XD-017).
        high_risk_side_out = exit_ is not None or self._confirmed_not_high_risk(ctx)
        model, provider = self._model_answers(ctx)
        model_side_out = (
            self._model_provider_excluded(ctx) or self._model_out_of_scope(ctx)
            or (model is False and provider is False and exit_ is not None)
        )
        if high_risk_side_out and model_side_out:
            rules.append(({"ART41-OBL-5"}, (
                "Not applicable: Article 41(5) addresses providers of high-risk AI systems and providers of "
                "general-purpose AI models; the answers establish that this organisation is neither."
            )))

        # Art. 54: the provider's duties and the authorised representative's own (R2-4 XD-005, XD-006, XD-019).
        if self._model_provider_excluded(ctx):
            rules.append((set(self._ART54_PROVIDER_RECORDS), (
                "Not applicable: the answers state that this organisation is not the provider of a general-purpose AI "
                "model within Article 3(63); Article 54(1), (2), (4) and (6) address the provider."
            )))
        if scope.get("is_authorised_representative") is False:
            rules.append((set(self._ART54_REPRESENTATIVE_RECORDS) | {"ART22-OBL-3"}, (
                "Not applicable: the answers state that this organisation is not an authorised representative "
                "(Article 3(5)); Articles 22(3), 54(3) and 54(5) address the authorised representative."
            )))

        # Art. 53(2) / 54(6): "This exception shall not apply to general-purpose AI models with systemic risks." (C21)
        if (ctx.get_article_answers("art53") or {}).get("has_systemic_risk") is True:
            rules.append(({"ART53-EXC-2"}, (
                "Not applicable: the exception in Article 53(2) does not apply to general-purpose AI models with "
                "systemic risks; the answers state that the model has systemic risk."
            )))
        if (ctx.get_article_answers("art54") or {}).get("has_systemic_risk") is True:
            rules.append(({"ART54-EXC-6"}, (
                "Not applicable: the exception in Article 54(6) does not apply where the general-purpose AI model "
                "presents systemic risks; the answers state that the model has systemic risk."
            )))

        # Annex III points (art6.annex_iii_categories; nothing concluded from an empty or unreadable list).
        points = self._annex_iii_points(ctx)
        if points is not None:
            numbers = {p for p, _ in points}
            if 1 not in numbers:
                rules.append(({"ART43-OBL-1"}, (
                    "Not applicable: Article 43(1) concerns high-risk AI systems listed in point 1 of Annex III; the "
                    f"answers place the system in Annex III point(s) {self._points_text(points)}, not point 1."
                )))
            if not numbers & {2, 3, 4, 5, 6, 7, 8}:
                rules.append(({"ART43-OBL-2"}, (
                    "Not applicable: Article 43(2) concerns high-risk AI systems referred to in points 2 to 8 of "
                    f"Annex III; the answers place the system in Annex III point(s) {self._points_text(points)}, none "
                    "of which is in points 2 to 8."
                )))
            # A bare "1" may be point 1(a): nothing is concluded from it.
            if (1, "a") not in points and (1, None) not in points:
                rules.append(({"ART12-OBL-3a", "ART12-OBL-3b", "ART12-OBL-3c", "ART12-OBL-3d", "ART14-OBL-5",
                               "ART14-EXC-5b"}, (
                    "Not applicable: Articles 12(3) and 14(5) concern high-risk AI systems referred to in point 1(a) "
                    f"of Annex III; the answers place the system in Annex III point(s) {self._points_text(points)}."
                )))
            if numbers == {2}:
                rules.append((set(self._ANNEX_III_NOT_POINT_2_RECORDS), (
                    "Not applicable: Articles 27(1), 49(1), 49(3) and 86(1) except high-risk AI systems listed in point "
                    "2 of Annex III (Article 71(3) refers to Article 49(3)); the answers place the system only in that "
                    "point."
                )))
            # Art. 49(5): "High-risk AI systems referred to in point 2 of Annex III shall be registered at national
            # level." (R2-4 (d) D2)
            if 2 not in numbers:
                rules.append(({"ART49-OBL-5"}, (
                    "Not applicable: Article 49(5) concerns high-risk AI systems referred to in point 2 of Annex III; "
                    f"the answers place the system in Annex III point(s) {self._points_text(points)}, not point 2."
                )))
        if flat.get("is_annex_iii_excluding_point_2") is False:
            rules.append((set(self._ANNEX_III_NOT_POINT_2_RECORDS), (
                "Not applicable: Articles 27(1), 49(1), 49(3) and 86(1) concern high-risk AI systems listed in Annex "
                "III, with the exception of point 2 (Article 71(3) refers to Article 49(3)); the answers state that "
                "the system is not such a system."
            )))
        # Art. 111(1) (Q-059).
        if flat.get("is_annex_x_legacy_system") is False:
            rules.append(({"ART111-OBL-1"}, (
                "Not applicable: Article 111(1) concerns AI systems which are components of the large-scale IT systems "
                "established by the legal acts listed in Annex X that have been placed on the market or put into "
                "service before 2 August 2027; the answers state that the system is not such a component."
            )))

        # Answered conditions of records a module reports in any case (R2-4 XD-152, C10, C16).
        if (ctx.get_article_answers("art10") or {}).get("uses_model_training") is False:
            rules.append(({"ART10-OBL-1"}, (
                "Not applicable: Article 10(1) concerns high-risk AI systems which make use of techniques involving "
                "the training of AI models with data; the answers state that the system is developed without such "
                "techniques (Article 10(6) covers it)."
            )))
        if flat.get("is_public_law_or_annex_iii_5bc") is False:
            rules.append(({"ART27-OBL-1", "ART27-OBL-2"}, (
                "Not applicable: Article 27(1) applies to deployers that are bodies governed by public law, private "
                "entities providing public services, and deployers of the high-risk AI systems referred to in points "
                "5(b) and (c) of Annex III; the answers state that this deployer is none of them."
            )))
        if flat.get("conducts_real_world_testing") is False:
            rules.append(({"ART60-OBL-4", "ART60-OBL-7", "ART60-OBL-8", "ART60-OBL-9", "ART61-OBL-1",
                           "ART61-OBL-2"}, (
                "Not applicable: Articles 60 and 61 concern the testing of high-risk AI systems in real world "
                "conditions outside AI regulatory sandboxes; the answers state that no such testing is conducted."
            )))
        return rules

    @staticmethod
    def _points_text(points: list) -> str:
        return ", ".join(f"{p}({letter})" if letter else str(p) for p, letter in points)

    def _article_obligation_ids(self) -> list:
        """Ids of this article's records (obligation JSON)."""
        data = self._load_obligations() or {}
        return [o.get("id") for o in data.get("obligations", []) if o.get("id")]

    def _apply_record_gates(self, ctx, findings: list) -> list:
        """Replace the findings of records the answers settle as not applicable (_record_exclusions) with a
        NOT_APPLICABLE finding and the reason. Every module calls it before capping its findings."""
        if ctx is None:
            return findings
        reasons: dict = {}
        for oids, reason in self._record_exclusions(ctx):
            for oid in oids:
                reasons.setdefault(oid, reason)
        out = []
        for f in findings:
            reason = reasons.get(f.obligation_id or "")
            if reason is None or f.level == ComplianceLevel.NOT_APPLICABLE:
                out.append(f)
                continue
            out.append(Finding(
                obligation_id=f.obligation_id,
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.NOT_APPLICABLE,
                confidence=Confidence.HIGH,
                description=reason,
                source_quote=f.source_quote,
                gap_type=f.gap_type,
                # As the replaced finding: an article whose findings all end up not applicable is not applicable.
                is_informational=f.is_informational,
            ))
        return out

    def _ctx_warnings(self, ctx) -> list:
        """Return warning findings for low-confidence or unclear AI classifications.

        Call this in each module's scan() and prepend warnings to findings.
        Applies to ALL articles — this is the universal confidence layer.
        """
        warnings = []

        risk = (ctx.risk_classification or "").lower()
        conf = (ctx.risk_classification_confidence or "").lower()

        if risk == "unclear":
            warnings.append(Finding(
                obligation_id="META-WARN-1",
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.UNABLE_TO_DETERMINE,
                confidence=Confidence.LOW,
                description=(
                    "⚠️ Risk classification is UNCLEAR. AI could not determine whether "
                    "this project is a high-risk AI system under EU AI Act Annex III. "
                    f"Reasoning: {ctx.risk_reasoning or 'none provided'}. "
                    "Scanner assumed non-high-risk behavior for biometric obligations — "
                    "results may be incomplete."
                ),
                remediation=(
                    "Add 'risk_classification_override' to .compliancelintrc with value "
                    "'likely high-risk' or 'not high-risk', and explain your reasoning in "
                    "'risk_classification_reasoning'. Example: "
                    '{"risk_classification_override": "not high-risk", '
                    '"risk_classification_reasoning": "CRUD app, no AI decision-making"}'
                ),
                is_informational=True,
            ))
        elif conf == "low":
            warnings.append(Finding(
                obligation_id="META-WARN-2",
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.UNABLE_TO_DETERMINE,
                confidence=Confidence.LOW,
                description=(
                    f"⚠️ Risk classification confidence is LOW: '{ctx.risk_classification}'. "
                    f"Reasoning: {ctx.risk_reasoning or 'none provided'}."
                ),
                remediation=(
                    "Confirm or override in .compliancelintrc: "
                    '{"risk_classification_override": "not high-risk"}'
                ),
                is_informational=True,
            ))

        # Engine Q-065 (2026-12-11): sections that disagree on a shared fact are not settled silently.
        conflicts = resolve_answers(ctx.compliance_answers).conflicts
        if conflicts:
            warnings.append(Finding(
                obligation_id="META-WARN-3",
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.UNABLE_TO_DETERMINE,
                confidence=Confidence.LOW,
                description=(
                    f"⚠️ The answers disagree: {describe_conflicts(conflicts)}. The _scope answer is used where "
                    "there is one; otherwise the fact counts as unanswered."
                ),
                remediation="Give the same answer in each section of compliance_answers that asks it.",
                is_informational=True,
            ))

        return warnings

    def _build_index(self, project_path: str) -> ProjectIndex:
        """Build a file index for the project (walk once, query many times).

        Uses a class-level cache so that when multiple modules scan the same
        project, the filesystem is only walked once.
        """
        abs_path = os.path.abspath(project_path)
        if abs_path not in BaseArticleModule._index_cache:
            BaseArticleModule._index_cache[abs_path] = ProjectIndex(abs_path)
        return BaseArticleModule._index_cache[abs_path]

    def _detect_language(self, project_path: str) -> str:
        """Detect the primary language of a project.

        Priority: AI context > user config override > file-count heuristic.
        The heuristic is a last resort — use AI context whenever available.
        """
        ctx = self.get_context()
        cfg = self.get_config()

        # 1. User config override (highest priority)
        if cfg and cfg.primary_language_override:
            return cfg.primary_language_override.lower()

        # 2. AI context (high confidence preferred)
        if ctx and ctx.primary_language:
            conf = (ctx.language_confidence if hasattr(ctx, "language_confidence") else "")
            if conf != "low":
                return ctx.primary_language.lower()

        # 3. File-count heuristic (fallback — least accurate)
        index = self._build_index(project_path)
        counts = {"python": 0, "javascript": 0, "typescript": 0,
                  "java": 0, "go": 0, "rust": 0, "csharp": 0}
        lang_map = {
            ".py": "python", ".js": "javascript", ".jsx": "javascript",
            ".mjs": "javascript", ".cjs": "javascript",
            ".ts": "typescript", ".tsx": "typescript",
            ".java": "java", ".go": "go", ".rs": "rust",
            ".cs": "csharp",
        }
        for entry in index.files(SOURCE_EXTS):
            lang = lang_map.get(entry.ext)
            if lang:
                counts[lang] += 1
        if not any(counts.values()):
            return "unknown"
        return max(counts, key=counts.get)

    def _detect_languages(self, project_path: str) -> list[str]:
        """Detect ALL languages in a project, ordered by file count.

        Returns list of language names, e.g. ["go", "javascript", "typescript"].
        For monorepo support -- scan all languages, not just the primary one.
        """
        index = self._build_index(project_path)
        counts = {"python": 0, "javascript": 0, "typescript": 0,
                  "java": 0, "go": 0, "rust": 0, "csharp": 0}
        lang_map = {
            ".py": "python", ".js": "javascript", ".jsx": "javascript",
            ".mjs": "javascript", ".cjs": "javascript",
            ".ts": "typescript", ".tsx": "typescript",
            ".java": "java", ".go": "go", ".rs": "rust",
            ".cs": "csharp",
        }
        for entry in index.files(SOURCE_EXTS):
            lang = lang_map.get(entry.ext)
            if lang:
                counts[lang] += 1
        # Return languages with > 0 files, sorted by count descending
        return [lang for lang, count in sorted(counts.items(), key=lambda x: -x[1]) if count > 0]

    def _count_source_files(self, project_path: str) -> int:
        """Count source code files in a project."""
        return ProjectIndex(project_path).source_file_count

    # ── Pattern matching utilities ──

    def _search_patterns(self, index: ProjectIndex, patterns: list[str],
                         extensions: frozenset | set | None = None,
                         use_regex: bool = False,
                         skip_comments: bool = True,
                         ) -> tuple[bool, str, set[str]]:
        """Search project for patterns using the index.

        Returns:
            (found: bool, first_match_relpath: str, matched_patterns: set)
        """
        if extensions is None:
            extensions = SOURCE_EXTS | CONFIG_EXTS

        results = index.search_content(
            patterns, extensions=extensions,
            use_regex=use_regex, skip_comments=skip_comments,
            max_matches=1,
        )

        if results:
            all_matched = set()
            first_file = "project-wide"
            for entry, _, matched in results:
                all_matched |= matched
                if first_file == "project-wide":
                    first_file = entry.rel_path

            # Re-search to get ALL matched patterns (first search stopped at 1 file)
            all_results = index.search_content(
                patterns, extensions=extensions,
                use_regex=use_regex, skip_comments=skip_comments,
            )
            all_matched = set()
            for _, _, matched in all_results:
                all_matched |= matched

            return True, first_file, all_matched

        return False, "project-wide", set()

    def _find_files(self, index: ProjectIndex, name_patterns: list[str],
                    extensions: frozenset | set | None = None) -> list[str]:
        """Find files by name pattern using the index.

        Returns list of relative paths.
        """
        entries = index.find_by_name(
            [p.lower() for p in name_patterns],
            extensions=extensions,
        )
        return [e.rel_path for e in entries]

    # ── Finding management ──

    MAX_FINDINGS_PER_OBLIGATION = 10  # Cap per obligation_id to prevent noise

    _PROCESS_DISCLAIMER = (
        " [PROCESS FINDING: This finding is based on file/document detection, "
        "not code analysis. Document existence does not equal obligation fulfillment — "
        "a human reviewer must verify content adequacy.]"
    )

    def _apply_process_disclaimers(self, findings: list[Finding]) -> list[Finding]:
        """Append standardized disclaimer to all PROCESS-type findings.

        PROCESS findings detect file existence, not content adequacy.
        Without a disclaimer, users may mistake a README for a valid risk assessment.
        """
        for f in findings:
            if f.gap_type == GapType.PROCESS and self._PROCESS_DISCLAIMER not in f.description:
                f.description = f.description + self._PROCESS_DISCLAIMER
        return findings

    def _cap_findings(self, findings: list[Finding]) -> list[Finding]:
        """Cap findings per obligation_id to prevent output explosion.

        When a module generates 500+ "endpoint has no logging" findings,
        keep only the first N per obligation_id and add a summary finding.
        """
        from collections import defaultdict, Counter

        cap = self.MAX_FINDINGS_PER_OBLIGATION
        counts = Counter(f.obligation_id for f in findings)

        # If no obligation exceeds the cap, return as-is
        if all(c <= cap for c in counts.values()):
            return findings

        # Group by obligation_id, keep first N, add summary for rest
        groups = defaultdict(list)
        for f in findings:
            groups[f.obligation_id].append(f)

        result = []
        for obl_id, group in groups.items():
            if len(group) <= cap:
                result.extend(group)
            else:
                result.extend(group[:cap])
                # Add a summary finding for the rest
                extra = len(group) - cap
                # Use the level of the majority
                levels = [f.level for f in group]
                majority_level = max(set(levels), key=levels.count)
                result.append(Finding(
                    obligation_id=obl_id,
                    file_path="project-wide",
                    line_number=None,
                    level=majority_level,
                    confidence=Confidence.MEDIUM,
                    description=(
                        f"... and {extra} more similar findings for this obligation "
                        f"(total: {len(group)})."
                    ),
                ))

        return result

    # ── AI-answer → Finding mapping helper ──

    @staticmethod
    def _answers_flat(ctx) -> dict:
        """Every section's answers in one dict, resolved as the obligation engine reads context fields
        (core/answers.resolve_answers: no key-order dependence, a null never overrides a definite answer)."""
        return resolve_answers(ctx.compliance_answers if ctx else None).flat

    @classmethod
    def _shared_answer(cls, ctx, name: str):
        """A fact asked in several sections (core/answers.SHARED_ANSWER_FIELDS), resolved the same way everywhere."""
        return cls._answers_flat(ctx).get(name)

    @staticmethod
    def _set_not_applicable(findings: list, obligation_ids, reason: str) -> list:
        """Replace (or add) the findings of these obligations with NOT_APPLICABLE + reason — for scope conditions the
        answers settle (acceptance round 2, 2026-10-09). Call before the obligation engine so it adds no gap finding."""
        ids = set(obligation_ids)
        kept = [f for f in findings if getattr(f, "obligation_id", None) not in ids]
        for oid in sorted(ids):
            kept.append(Finding(
                obligation_id=oid,
                file_path="project-wide",
                line_number=None,
                level=ComplianceLevel.NOT_APPLICABLE,
                confidence=Confidence.MEDIUM,
                description=reason,
                gap_type=GapType.PROCESS,
                is_informational=True,
            ))
        return kept

    def _finding_from_answer(
        self,
        obligation_id: str,
        answer,                        # bool | None — from compliance_answers
        true_description: str,
        false_description: str,
        none_description: str = "AI could not determine this from the available project information.",
        true_level: "ComplianceLevel" = None,
        evidence: list = None,
        gap_type: "GapType" = None,
        file_path: str = "project-wide",
    ) -> "Finding":
        """Map a boolean AI answer to a Finding.

        answer=True  → true_level (default PARTIAL) with true_description
        answer=False → NON_COMPLIANT with false_description
        answer=None  → UNABLE_TO_DETERMINE with none_description

        PARTIAL is used instead of COMPLIANT because AI-detected evidence
        always requires human verification before final sign-off.

        AI model attribution is stored once in ScanResult.assessed_by,
        not repeated in every finding description.
        """
        if true_level is None:
            true_level = ComplianceLevel.PARTIAL

        # Every evidence item of the answer, for a "no" as well (series-2 recording, 2026-10-25, QA #37 / #36): only the
        # first three were kept, which cut an open point and its review date from the dashboard and the Pack, and a "no"
        # dropped what the assistant had recorded.
        recorded = f" Evidence: {'; '.join(str(e) for e in evidence)}" if evidence else ""
        if answer is True:
            level = true_level
            desc = true_description + recorded
            confidence = Confidence.MEDIUM
        elif answer is False:
            level = ComplianceLevel.NON_COMPLIANT
            desc = false_description + recorded
            confidence = Confidence.MEDIUM
        else:
            level = ComplianceLevel.UNABLE_TO_DETERMINE
            desc = none_description
            confidence = Confidence.LOW

        return Finding(
            obligation_id=obligation_id,
            file_path=file_path,
            line_number=None,
            level=level,
            confidence=confidence,
            description=desc,
            gap_type=gap_type or GapType.PROCESS,
        )

    # ── Compliance computation ──

    def _compute_overall_level(self, findings: list[Finding]) -> ComplianceLevel:
        """Compute overall compliance from individual findings.

        Excludes informational findings (coverage gaps, META-WARN) from the
        overall level calculation. These are informational — they indicate
        obligations not yet checked, not compliance failures.
        """
        # Filter out informational findings (coverage gaps, warnings)
        substantive = [f for f in findings if not f.is_informational]
        levels = [f.level for f in substantive]
        if not levels:
            return ComplianceLevel.UNABLE_TO_DETERMINE
        # Exclude NOT_APPLICABLE from the judgment (they don't affect compliance)
        active = [l for l in levels if l != ComplianceLevel.NOT_APPLICABLE]
        if not active:
            # All substantive findings are NOT_APPLICABLE
            return ComplianceLevel.NOT_APPLICABLE
        if all(l == ComplianceLevel.COMPLIANT for l in active):
            return ComplianceLevel.COMPLIANT
        if any(l == ComplianceLevel.NON_COMPLIANT for l in active):
            return ComplianceLevel.NON_COMPLIANT
        if any(l == ComplianceLevel.PARTIAL for l in active):
            return ComplianceLevel.PARTIAL
        return ComplianceLevel.UNABLE_TO_DETERMINE
