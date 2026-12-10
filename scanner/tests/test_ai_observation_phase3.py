"""Phase 3 (2026-05-21) — Python coverage for MCP AI Observation surface.

The TypeScript-side SaaS API tests verify the server-side contract
(validation, UPSERT, prior/changed semantics). This file pins the
PYTHON-side MCP surface:

  - cl_update_finding accepts the new ai_choose + ai_answer_why params
    WITHOUT breaking existing call signatures (backward compat).
  - cl_update_finding_batch handles per-item ai_choose + ai_answer_why.
  - _post_ai_observation gracefully degrades when SaaS unreachable,
    config missing, project_id absent, ai_choose invalid, or
    ai_answer_why under 20 chars (the anti-laziness invariant). NONE
    of these should fail the local state.json update — they should
    only skip the SaaS observation POST with a logged warning.
  - cl_get_ai_observation honestly returns null/empty when there's no
    prior context to fetch (cl_connect not run, cl_sync not run yet,
    SaaS unreachable) — these are "absence of prior", not errors.

Mocking strategy: monkeypatch `urllib.request.urlopen` at the
scanner.server module level so we don't issue real HTTP. Each test
asserts the EFFECT of calling the MCP tool: returned JSON shape,
warnings logged, local state.json mutations, etc.
"""
import io
import json
import os
import sys
import urllib.error

import pytest

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

import server  # noqa: E402


# ── Common fixtures ───────────────────────────────────────────────


def _seed_rc(project_path: str, with_saas: bool = False):
    rc = os.path.join(project_path, ".compliancelintrc")
    payload = {
        "attester_name": "Test User",
        "attester_email": "test@example.com",
        "attester_role": "Engineer",
    }
    if with_saas:
        payload["saas_url"] = "https://saas.test"
        payload["saas_api_key"] = "test_api_key_value"
    with open(rc, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _seed_finding(project_path: str, article_num: int, obligation_id: str):
    art_dir = os.path.join(project_path, ".compliancelint", "local", "articles")
    os.makedirs(art_dir, exist_ok=True)
    art_file = os.path.join(art_dir, f"art{article_num}.json")
    with open(art_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "article": article_num,
                "findings": {
                    obligation_id: {
                        "obligation_id": obligation_id,
                        "level": "non_compliant",
                        "description": "Seeded for Phase 3 test",
                        "source_quote": "verbatim stub",
                        "status": "open",
                        "history": [],
                        "evidence": [],
                    },
                },
                "regulation": "eu-ai-act",
            },
            f,
        )
    return art_file


def _seed_project_id(project_path: str, project_id: str):
    """The project id where the scanner keeps it: `project_id` in .compliancelintrc, written by
    `npx compliancelint init` (Q-064, 2026-12-10: the tests used to write a local/meta.json that no scanner code
    writes, so they passed while real projects never had an id)."""
    rc = os.path.join(project_path, ".compliancelintrc")
    with open(rc, "r", encoding="utf-8") as f:
        payload = json.load(f)
    payload["project_id"] = project_id
    with open(rc, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _seed_project_json(project_path: str, project_id: str):
    """The fallback cl_sync reads when .compliancelintrc has no project_id: .compliancelint/local/project.json."""
    local_dir = os.path.join(project_path, ".compliancelint", "local")
    os.makedirs(local_dir, exist_ok=True)
    with open(os.path.join(local_dir, "project.json"), "w", encoding="utf-8") as f:
        json.dump({"project_id": project_id}, f)


class _MockHttpResponse:
    """Stand-in for urllib.request.urlopen's context-manager response."""

    def __init__(self, status: int = 200, body: dict | None = None):
        self.status = status
        self._body = json.dumps(body or {}).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self) -> bytes:
        return self._body


# ── cl_update_finding backward-compat (ai_choose params optional) ──


def test_cl_update_finding_works_without_ai_choose_params(tmp_path):
    """Backward compat: pre-Phase-3 callers don't pass ai_choose. Must
    still succeed exactly as before — local state.json update happens,
    no SaaS POST attempted, no error."""
    _seed_rc(str(tmp_path))
    obligation_id = "ART12-OBL-1"
    _seed_finding(str(tmp_path), 12, obligation_id)

    raw = server.cl_update_finding(
        project_path=str(tmp_path),
        obligation_id=obligation_id,
        action="acknowledge",
    )
    parsed = json.loads(raw)
    assert parsed.get("status") == "updated", f"expected status=updated, got: {parsed}"
    assert "ai_observation" not in parsed, (
        "ai_observation key must be absent when ai_choose/ai_answer_why omitted"
    )


def test_cl_update_finding_with_only_ai_choose_does_not_post(tmp_path, caplog):
    """If only ai_choose passed (no ai_answer_why), the POST must NOT
    happen — _post_ai_observation requires BOTH or it skips entirely.
    Asymmetric input would otherwise write a broken row server-side."""
    _seed_rc(str(tmp_path))
    obligation_id = "ART12-OBL-1"
    _seed_finding(str(tmp_path), 12, obligation_id)

    raw = server.cl_update_finding(
        project_path=str(tmp_path),
        obligation_id=obligation_id,
        action="acknowledge",
        ai_choose="yes",
        ai_answer_why="",  # empty
    )
    parsed = json.loads(raw)
    assert "ai_observation" not in parsed
    # Local update still succeeded
    assert parsed.get("status") == "updated"


# ── _post_ai_observation graceful degradation ──────────────────────


def test_post_ai_observation_skips_when_ai_choose_invalid(tmp_path, caplog):
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="maybe",  # not in {yes, no, needs_review}
        ai_answer_why="long enough explanation here for validation purposes",
        source="mcp_update",
    )
    assert result is None
    # Warning should mention the invalid value
    assert any("invalid ai_choose" in r.message.lower() for r in caplog.records), (
        f"expected 'invalid ai_choose' warning, got: {[r.message for r in caplog.records]}"
    )


def test_post_ai_observation_skips_when_ai_answer_why_too_short(tmp_path, caplog):
    """20-char minimum is the anti-laziness invariant — must be enforced
    client-side as well (server-side enforces too; defense in depth)."""
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="too short",  # < 20 chars
        source="mcp_update",
    )
    assert result is None
    assert any("too short" in r.message.lower() for r in caplog.records), (
        f"expected 'too short' warning, got: {[r.message for r in caplog.records]}"
    )


def test_post_ai_observation_skips_when_ai_answer_why_only_whitespace(tmp_path, caplog):
    """30 spaces trim to 0 — must reject. Mirrors the server-side
    .trim().length check in src/app/api/v1/findings/.../ai-observation."""
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="   " * 10,  # 30 whitespace chars
        source="mcp_update",
    )
    assert result is None


def test_post_ai_observation_skips_when_saas_not_configured(tmp_path, caplog):
    """cl_connect not run → no saas_url / saas_api_key → graceful skip."""
    _seed_rc(str(tmp_path), with_saas=False)
    # No meta.json either, but the SaaS-check happens first
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result is None


def test_post_ai_observation_skips_when_project_id_missing(tmp_path, caplog):
    """saas_url configured but no project id (no `npx compliancelint init`, no project.json) → graceful skip."""
    _seed_rc(str(tmp_path), with_saas=True)
    # No project id written
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result is None


def test_post_ai_observation_gracefully_handles_http_error(tmp_path, monkeypatch, caplog):
    """SaaS POST returns 500 → log warning + return None. Local update
    is unaffected (caller-side already succeeded)."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-123")

    def _raise_500(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b""))

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _raise_500)

    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result is None


def test_post_ai_observation_gracefully_handles_network_timeout(tmp_path, monkeypatch, caplog):
    """SaaS unreachable → URLError → graceful skip (not raise)."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-123")

    def _raise_urlerror(req, timeout=None):
        raise urllib.error.URLError("connection timed out")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _raise_urlerror)

    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result is None


def test_post_ai_observation_returns_saas_response_on_success(tmp_path, monkeypatch):
    """200 OK → return the SaaS response dict (includes prior +
    changed for cross-verify bookkeeping)."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-123")

    mock_body = {
        "project_id": "proj-test-123",
        "finding_id": "f-abc",
        "obligation_id": "ART12-OBL-1",
        "observation": {"ai_choose": "yes", "ai_answer_why": "..."},
        "prior": {"ai_choose": "no", "ai_answer_why": "different prior reasoning"},
        "changed": True,
    }

    def _ok(req, timeout=None):
        # Verify the request body looks right (sanity check)
        body_str = req.data.decode("utf-8")
        body = json.loads(body_str)
        assert body["obligation_id"] == "ART12-OBL-1"
        assert body["ai_choose"] == "yes"
        assert body["source"] == "mcp_update"
        return _MockHttpResponse(status=200, body=mock_body)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result is not None
    assert result["changed"] is True
    assert result["prior"]["ai_choose"] == "no"


def test_post_ai_observation_strips_ai_answer_why_whitespace_in_body(tmp_path, monkeypatch):
    """The body sent to SaaS must be trimmed — server-side also trims
    but defense in depth keeps bytes-over-wire honest."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-123")

    captured = {}

    def _ok(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _MockHttpResponse(status=200, body={"changed": False})

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="   leading and trailing whitespace removed by trim   ",
        source="mcp_update",
    )
    assert result is not None
    assert captured["body"]["ai_answer_why"] == "leading and trailing whitespace removed by trim"


# ── cl_update_finding ↔ _post_ai_observation integration ──────────


def test_cl_update_finding_includes_ai_observation_in_response_on_success(
    tmp_path, monkeypatch
):
    """Full flow: update_finding with both ai_choose + ai_answer_why →
    local state updates + SaaS POST succeeds + ai_observation appears
    in the returned JSON."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-789")
    obligation_id = "ART12-OBL-1"
    _seed_finding(str(tmp_path), 12, obligation_id)

    mock_body = {
        "project_id": "proj-test-789",
        "finding_id": "f-abc",
        "obligation_id": obligation_id,
        "observation": {"ai_choose": "yes"},
        "prior": None,
        "changed": True,
    }

    def _ok(req, timeout=None):
        return _MockHttpResponse(status=200, body=mock_body)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    raw = server.cl_update_finding(
        project_path=str(tmp_path),
        obligation_id=obligation_id,
        action="acknowledge",
        ai_choose="yes",
        ai_answer_why="docs/risk.md Section 2 enumerates 7 risks with mitigations",
    )
    parsed = json.loads(raw)
    assert parsed.get("status") == "updated"
    assert "ai_observation" in parsed
    assert parsed["ai_observation"]["changed"] is True


def test_cl_update_finding_ai_observation_post_failure_does_not_fail_local_update(
    tmp_path, monkeypatch
):
    """Critical invariant: SaaS POST failure (network, 500, etc.) must
    NOT roll back the local state.json update. The audit-trail enrichment
    side-effect is best-effort; the source-of-truth state.json write is
    the contract."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-456")
    obligation_id = "ART12-OBL-1"
    art_file = _seed_finding(str(tmp_path), 12, obligation_id)

    def _explode(req, timeout=None):
        raise urllib.error.URLError("simulated network outage")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _explode)

    raw = server.cl_update_finding(
        project_path=str(tmp_path),
        obligation_id=obligation_id,
        action="acknowledge",
        ai_choose="yes",
        ai_answer_why="docs/risk.md Section 2 enumerates 7 risks with mitigations",
    )
    parsed = json.loads(raw)
    # Local update succeeded despite SaaS failure
    assert parsed.get("status") == "updated"
    assert "ai_observation" not in parsed  # graceful absence

    # The local state file IS mutated even though SaaS POST failed
    on_disk = json.loads(open(art_file, encoding="utf-8").read())
    assert on_disk["findings"][obligation_id]["status"] == "acknowledged"


# ── cl_get_ai_observation honest-absence behavior ──────────────────


def test_cl_get_ai_observation_returns_empty_when_saas_not_configured(tmp_path):
    _seed_rc(str(tmp_path), with_saas=False)
    raw = server.cl_get_ai_observation(project_path=str(tmp_path))
    parsed = json.loads(raw)
    assert parsed["observations"] == {}
    assert parsed["project_id"] is None
    assert "note" in parsed
    assert "cl_connect" in parsed["note"].lower()


def test_cl_get_ai_observation_returns_empty_when_project_id_missing(tmp_path):
    _seed_rc(str(tmp_path), with_saas=True)
    # No project id written
    raw = server.cl_get_ai_observation(project_path=str(tmp_path))
    parsed = json.loads(raw)
    assert parsed["observations"] == {}
    # The note names the step that writes the id, not cl_sync (which never wrote one).
    assert "npx compliancelint init" in parsed["note"]


def test_cl_get_ai_observation_returns_null_for_single_obligation_when_unconfigured(
    tmp_path,
):
    """Single-obligation form returns observation:None when unconfigured,
    NOT an empty observations map — different shape per docstring."""
    _seed_rc(str(tmp_path), with_saas=False)
    raw = server.cl_get_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
    )
    parsed = json.loads(raw)
    assert parsed["observation"] is None


def test_cl_get_ai_observation_rejects_invalid_obligation_id_format(tmp_path):
    raw = server.cl_get_ai_observation(
        project_path=str(tmp_path),
        obligation_id="not-a-valid-format",
    )
    parsed = json.loads(raw)
    assert "error" in parsed
    assert "format" in parsed["error"].lower()


def test_cl_get_ai_observation_returns_full_map_on_success(tmp_path, monkeypatch):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-map")

    mock_body = {
        "project_id": "proj-test-map",
        "scan_id": "scan-1",
        "observations": {
            "ART09-OBL-1": {
                "finding_id": "f-9-1",
                "ai_choose": "yes",
                "ai_answer_why": "risk register exists",
                "source": "mcp_scan",
                "updated_at": "2026-05-22T00:00:00Z",
            },
            "ART10-OBL-1": {
                "finding_id": "f-10-1",
                "ai_choose": "no",
                "ai_answer_why": "training data governance missing",
                "source": "mcp_scan",
                "updated_at": "2026-05-22T00:00:00Z",
            },
        },
    }

    def _ok(req, timeout=None):
        # Verify GET method + correct URL
        assert req.get_method() == "GET"
        assert "/api/v1/projects/proj-test-map/ai-observation" in req.full_url
        return _MockHttpResponse(status=200, body=mock_body)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    raw = server.cl_get_ai_observation(project_path=str(tmp_path))
    parsed = json.loads(raw)
    assert parsed["scan_id"] == "scan-1"
    assert "ART09-OBL-1" in parsed["observations"]
    assert parsed["observations"]["ART09-OBL-1"]["ai_choose"] == "yes"


def test_cl_get_ai_observation_returns_single_observation_when_obligation_id_given(
    tmp_path, monkeypatch,
):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-single")

    mock_body = {
        "project_id": "proj-test-single",
        "scan_id": "scan-1",
        "observations": {
            "ART09-OBL-1": {
                "finding_id": "f-9-1",
                "ai_choose": "yes",
                "ai_answer_why": "risk register exists",
                "source": "mcp_scan",
                "updated_at": "2026-05-22T00:00:00Z",
            },
            "ART10-OBL-1": {
                "finding_id": "f-10-1",
                "ai_choose": "no",
                "ai_answer_why": "missing",
                "source": "mcp_scan",
                "updated_at": "2026-05-22T00:00:00Z",
            },
        },
    }

    def _ok(req, timeout=None):
        return _MockHttpResponse(status=200, body=mock_body)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    raw = server.cl_get_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART09-OBL-1",
    )
    parsed = json.loads(raw)
    assert parsed["obligation_id"] == "ART09-OBL-1"
    assert parsed["observation"]["ai_choose"] == "yes"
    # Other obligation NOT in the response
    assert "ART10-OBL-1" not in str(parsed)


def test_cl_get_ai_observation_returns_null_when_obligation_not_in_response(
    tmp_path, monkeypatch,
):
    """obligation_id given but no observation for it → observation:None,
    NOT an error. Lets IDE AI proceed as 'no prior to cross-verify'."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-missing")

    def _ok(req, timeout=None):
        return _MockHttpResponse(
            status=200,
            body={"project_id": "proj-test-missing", "scan_id": "scan-1", "observations": {}},
        )

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)

    raw = server.cl_get_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART09-OBL-1",
    )
    parsed = json.loads(raw)
    assert parsed["observation"] is None


def test_cl_get_ai_observation_handles_saas_500_gracefully(tmp_path, monkeypatch):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "proj-test-err")

    def _raise(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b""))

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _raise)

    raw = server.cl_get_ai_observation(project_path=str(tmp_path))
    parsed = json.loads(raw)
    # Returns empty observations map (graceful) rather than raising
    assert parsed["observations"] == {}


# ── Docstring contract — Phase 4 AI-First fetch instructions present ──


def test_cl_update_finding_docstring_instructs_ai_first_url_fetch():
    """Pin: cl_update_finding's docstring must instruct the IDE AI to
    fetch URLs/files itself (Phase 4 AI-First). Catches a git revert
    that would silently re-introduce the wrong behaviour (AI forming
    yes-verdicts on unread URLs)."""
    doc = server.cl_update_finding.__doc__ or ""
    assert "AI-First" in doc, "docstring must mention AI-First principle"
    assert "WebFetch" in doc or "fetch" in doc.lower(), (
        "docstring must instruct AI to fetch URLs itself"
    )
    assert "needs_review" in doc, (
        "docstring must instruct AI to fall back to needs_review on unfetchable URLs"
    )


def test_cl_update_finding_docstring_documents_prior_fetch_flow():
    """Pin: docstring must accurately describe the AI-First prior-fetch
    read-back convention (use cl_get_ai_observation BEFORE forming
    judgment, then call cl_update_finding). Catches a regression where
    docstring drifts back to falsely claiming 'MCP fetches prior' (which
    it doesn't) or 'server enforces acknowledgement keywords' (which it
    no longer does — the cross_verify_warning helper was removed
    2026-05-22 as YAGNI; AI-vs-user red dot is the user-facing signal)."""
    doc = server.cl_update_finding.__doc__ or ""
    assert "cl_get_ai_observation" in doc, (
        "docstring must point IDE AI at cl_get_ai_observation for prior fetch"
    )
    assert "BEFORE" in doc.upper() or "before forming" in doc.lower(), (
        "docstring must instruct fetch BEFORE judgment forms (pre-write)"
    )


def test_cl_get_ai_observation_docstring_explains_graceful_degradation():
    doc = server.cl_get_ai_observation.__doc__ or ""
    assert "Graceful degradation" in doc or "graceful" in doc.lower(), (
        "docstring must document graceful-absence semantics so IDE AI"
        " doesn't treat absence-of-prior as an error"
    )


# ── _build_ai_classification_guidance (cl_scan_all guidance block) ──


def _mk_results(*per_article_findings: list[dict]) -> dict:
    """Build a results dict in the shape cl_scan_all produces internally.
    Each positional arg is the findings list for one article."""
    return {
        f"article_{idx}": {"overall": "non_compliant", "findings": findings}
        for idx, findings in enumerate(per_article_findings, start=1)
    }


def test_guidance_returns_none_when_saas_not_configured():
    """No cl_connect → no guidance (no place for ai_observations to land)."""
    results = _mk_results([{"obligation_id": "ART09-OBL-1", "level": "non_compliant"}])
    out = server._build_ai_classification_guidance(results=results, saas_configured=False)
    assert out is None


def test_guidance_returns_none_when_no_candidate_obligations():
    """SaaS configured but every finding is NA → nothing to classify → None."""
    results = _mk_results(
        [
            {"obligation_id": "ART51-OBL-1", "level": "not_applicable"},
            {"obligation_id": "ART52-OBL-1", "level": "not_applicable"},
        ],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out is None


def test_guidance_returns_none_when_results_empty():
    out = server._build_ai_classification_guidance(results={}, saas_configured=True)
    assert out is None


def test_guidance_includes_candidate_obligation_ids_for_non_na_findings():
    results = _mk_results(
        [
            {"obligation_id": "ART09-OBL-1", "level": "non_compliant"},
            {"obligation_id": "ART09-OBL-2", "level": "needs_review"},
        ],
        [{"obligation_id": "ART10-OBL-1", "level": "compliant"}],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out is not None
    assert "ART09-OBL-1" in out["candidate_obligation_ids"]
    assert "ART09-OBL-2" in out["candidate_obligation_ids"]
    assert "ART10-OBL-1" in out["candidate_obligation_ids"]
    assert len(out["candidate_obligation_ids"]) == 3


def test_guidance_skips_not_applicable_findings():
    """NA findings excluded — applicability engine already determined
    these don't apply, so classification is wasted work."""
    results = _mk_results(
        [
            {"obligation_id": "ART09-OBL-1", "level": "non_compliant"},  # included
            {"obligation_id": "ART51-OBL-1", "level": "not_applicable"},  # excluded
        ],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out is not None
    assert "ART09-OBL-1" in out["candidate_obligation_ids"]
    assert "ART51-OBL-1" not in out["candidate_obligation_ids"]


def test_guidance_handles_case_insensitive_not_applicable():
    """level field can be 'NOT_APPLICABLE' or 'not_applicable' depending
    on producer — both should be excluded."""
    results = _mk_results(
        [
            {"obligation_id": "ART51-OBL-1", "level": "NOT_APPLICABLE"},
            {"obligation_id": "ART52-OBL-1", "level": "not_applicable"},
            {"obligation_id": "ART09-OBL-1", "level": "non_compliant"},
        ],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out is not None
    assert out["candidate_obligation_ids"] == ["ART09-OBL-1"]


def test_guidance_includes_all_3_step_instructions():
    """The guidance block walks the IDE AI through 3 steps:
    (1) prior-observation read-back (cl_get_ai_observation) BEFORE forming
        judgment — renamed from `step_1_cross_verify_fetch` 2026-05-22
        after the server-side cross_verify_warning helper was removed
        (the key name was implying server enforcement that no longer
        exists; "read prior observation" is the honest description),
    (2) form judgment from source_quote + atoms + evidence,
    (3) batch write via cl_update_finding_batch.
    Pin all 3 so a refactor that drops a step fires loud."""
    results = _mk_results([{"obligation_id": "ART09-OBL-1", "level": "non_compliant"}])
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out is not None
    assert "step_1_read_prior_observation" in out
    assert "cl_get_ai_observation" in out["step_1_read_prior_observation"]
    assert "step_2_form_judgment" in out
    assert "source_quote" in out["step_2_form_judgment"]
    assert "step_3_batch_write" in out
    assert "cl_update_finding_batch" in out["step_3_batch_write"]


def test_guidance_provides_batch_call_template():
    """Template must include all 4 required fields per item so AI can
    construct a valid call without guessing the schema."""
    results = _mk_results([{"obligation_id": "ART09-OBL-1", "level": "non_compliant"}])
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert isinstance(out["batch_call_template"], list)
    assert len(out["batch_call_template"]) == 1
    template_item = out["batch_call_template"][0]
    for field in ("obligation_id", "action", "ai_choose", "ai_answer_why"):
        assert field in template_item, f"template missing required field: {field}"


def test_guidance_scope_note_mentions_count():
    """scope_note tells the AI how many obligations need classification
    so it can plan + show progress to the user."""
    results = _mk_results(
        [
            {"obligation_id": "ART09-OBL-1", "level": "non_compliant"},
            {"obligation_id": "ART09-OBL-2", "level": "needs_review"},
            {"obligation_id": "ART09-OBL-3", "level": "compliant"},
        ],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert "3 obligations" in out["scope_note"]
    # Must also call out the NA exclusion semantics so the AI doesn't
    # ask the user "what about the NA ones".
    assert "NA" in out["scope_note"] or "not apply" in out["scope_note"]


def test_guidance_defensive_on_malformed_results():
    """A non-dict article summary, a non-list findings field, or a non-
    dict finding should NOT crash the guidance build. Returns None
    (omits guidance) rather than raising."""
    malformed = {
        "article_1": "not a dict",  # bad shape
        "article_2": {"findings": "not a list"},
        "article_3": {"findings": [{"obligation_id": "ART09-OBL-1", "level": "non_compliant"}]},
        "article_4": {"findings": [None, "string finding", {"no_obl_id": True}]},
    }
    out = server._build_ai_classification_guidance(results=malformed, saas_configured=True)
    # The one well-formed finding in article_3 should still surface
    assert out is not None
    assert "ART09-OBL-1" in out["candidate_obligation_ids"]
    assert len(out["candidate_obligation_ids"]) == 1


def test_guidance_skips_findings_without_obligation_id():
    """A finding missing obligation_id is unusable — skip it silently
    rather than including an empty-string key in candidates."""
    results = _mk_results(
        [
            {"obligation_id": "", "level": "non_compliant"},  # no id
            {"level": "non_compliant"},  # no id at all
            {"obligation_id": "ART09-OBL-1", "level": "non_compliant"},
        ],
    )
    out = server._build_ai_classification_guidance(results=results, saas_configured=True)
    assert out["candidate_obligation_ids"] == ["ART09-OBL-1"]


# ── cl_scan_all ↔ _build_ai_classification_guidance wire-up ──
#
# Self-audit round 2 (2026-05-22) caught this missing seam: the
# previous 11 unit tests only exercised the pure helper in isolation,
# so a refactor that drops the cl_scan_all wire-up would leave all
# helper tests passing while the feature silently breaks in prod.
#
# Strategy: cl_scan_all has a complex inner pipeline (validation gate
# requiring per-article answers for all 44 applicable articles,
# per-module ctx_warnings/effective_ctx setup, scope coercion, etc.)
# that's expensive to fully stub for a true runtime integration test.
# The PRAGMATIC honest pin is a STATIC-SOURCE check: grep cl_scan_all's
# source for the exact call pattern + the attach pattern. A refactor
# that removes either fires this test loud.
#
# This is weaker than runtime integration (it doesn't verify the call
# order or that `results` flows correctly to the helper), but combined
# with the 11 pure-helper tests + dozens of route + UI tests on the
# SaaS side, the entire chain is reasonably covered. Future hardening:
# extract cl_scan_all's tail into a testable helper, then a real
# runtime test becomes feasible.


def test_cl_scan_all_source_calls_build_ai_classification_guidance_helper():
    """Source-grep pin: cl_scan_all must contain a CALL (not just a
    comment reference) to _build_ai_classification_guidance. If a
    refactor drops the actual call but leaves a comment behind,
    a substring-only test would falsely pass. Round 3 self-audit
    tightened this to require call syntax (function name followed by
    a paren), which a comment-only reference would not satisfy."""
    import re
    import inspect
    src = inspect.getsource(server.cl_scan_all)
    # Require literal call syntax: function name followed by `(`. Allows
    # whitespace/newline between (current code wraps args across lines).
    assert re.search(
        r"_build_ai_classification_guidance\s*\(", src,
    ), (
        "cl_scan_all must CALL the guidance helper (not just reference it "
        "in a comment). Pattern looked for: `_build_ai_classification_guidance(`."
    )


def test_cl_scan_all_source_attaches_guidance_to_report_dict():
    """Source-grep pin: cl_scan_all must attach the helper's return
    value to the report dict's `ai_classification_guidance` key. A
    refactor that calls the helper but forgets to attach the result
    would silently drop the guidance from the response JSON."""
    import inspect
    src = inspect.getsource(server.cl_scan_all)
    assert 'report["ai_classification_guidance"]' in src, (
        "cl_scan_all must attach helper result to report['ai_classification_guidance'] — "
        "refactor changed the key or dropped the attach?"
    )


def test_cl_scan_all_source_passes_both_results_and_saas_configured():
    """Source-grep pin: helper call must include both arguments
    (results dict + saas_configured flag). Missing either would
    change semantics (helper signature requires both)."""
    import inspect
    src = inspect.getsource(server.cl_scan_all)
    # The helper call should reference both `results=` and
    # `saas_configured=` (kwargs style — current code uses kwargs).
    assert "results=results" in src, (
        "helper call must pass results=results"
    )
    assert "saas_configured=" in src, (
        "helper call must pass saas_configured= flag"
    )


def test_cl_scan_all_source_attaches_guidance_conditionally():
    """Source-grep pin: the attach must be CONDITIONAL on the helper
    returning a non-None value (otherwise empty/None guidance pollutes
    the response). The pattern is `if guidance is not None:`."""
    import inspect
    src = inspect.getsource(server.cl_scan_all)
    assert "if guidance is not None:" in src, (
        "guidance attach must be conditional on helper returning non-None — "
        "otherwise None gets serialised as JSON `null` and clutters the response"
    )


def test_cl_scan_all_source_attach_before_json_dumps():
    """Source-grep pin: the guidance attach must happen BEFORE
    `output = json.dumps(report, ...)`. Otherwise the helper runs but
    the result never makes it into the serialised response. Verifies
    ordering by checking the attach pattern's position relative to
    the json.dumps line."""
    import inspect
    src = inspect.getsource(server.cl_scan_all)
    attach_pos = src.find('report["ai_classification_guidance"]')
    dumps_pos = src.find("output = json.dumps(report")
    assert attach_pos > 0, "attach pattern missing"
    assert dumps_pos > 0, "json.dumps(report) missing"
    assert attach_pos < dumps_pos, (
        f"guidance attach (pos {attach_pos}) must come BEFORE json.dumps "
        f"(pos {dumps_pos}); current order would serialise without guidance"
    )


# ── Q-064 (engine, 2026-12-10): the project id comes from where cl_sync reads it ──
#
# Both functions read `.compliancelint/local/meta.json`, which no scanner code writes: in real use the observation of
# cl_update_finding was skipped silently and cl_get_ai_observation always said "run cl_sync first". They now read the
# id cl_sync sends: `project_id` of .compliancelintrc, else .compliancelint/local/project.json.


def _capture_urls(monkeypatch, body: dict):
    urls: list[str] = []

    def _ok(req, timeout=None):
        urls.append(req.full_url)
        return _MockHttpResponse(status=200, body=body)

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _ok)
    return urls


def test_post_ai_observation_uses_project_id_of_compliancelintrc_without_meta_json(tmp_path, monkeypatch):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "git-0123456789abcdef")
    assert not os.path.exists(os.path.join(str(tmp_path), ".compliancelint", "local", "meta.json"))
    urls = _capture_urls(monkeypatch, {"changed": False})
    result = server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="yes",
        ai_answer_why="this evidence satisfies the obligation per Section 2",
        source="mcp_update",
    )
    assert result == {"changed": False}
    assert urls == ["https://saas.test/api/v1/projects/git-0123456789abcdef/ai-observation"]


def test_post_ai_observation_falls_back_to_project_json(tmp_path, monkeypatch):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_json(str(tmp_path), "uuid-from-project-json")
    urls = _capture_urls(monkeypatch, {"changed": False})
    server._post_ai_observation(
        project_path=str(tmp_path),
        obligation_id="ART12-OBL-1",
        ai_choose="no",
        ai_answer_why="no retention period is configured for the logs",
        source="mcp_update",
    )
    assert urls == ["https://saas.test/api/v1/projects/uuid-from-project-json/ai-observation"]


def test_project_id_of_compliancelintrc_wins_over_project_json(tmp_path, monkeypatch):
    """Same order as cl_sync: the rc id first."""
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "git-rc-id")
    _seed_project_json(str(tmp_path), "uuid-from-project-json")
    urls = _capture_urls(monkeypatch, {"project_id": "git-rc-id", "scan_id": "s", "observations": {}})
    server.cl_get_ai_observation(project_path=str(tmp_path))
    assert urls == ["https://saas.test/api/v1/projects/git-rc-id/ai-observation"]


def test_a_meta_json_alone_is_not_a_project_id(tmp_path, monkeypatch):
    """No scanner code writes meta.json; an id found only there is not the one cl_sync sent."""
    _seed_rc(str(tmp_path), with_saas=True)
    local_dir = os.path.join(str(tmp_path), ".compliancelint", "local")
    os.makedirs(local_dir, exist_ok=True)
    with open(os.path.join(local_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"project_id": "proj-from-meta"}, f)
    urls = _capture_urls(monkeypatch, {})
    raw = server.cl_get_ai_observation(project_path=str(tmp_path), obligation_id="ART12-OBL-1")
    assert urls == []
    assert json.loads(raw)["observation"] is None


def test_cl_get_ai_observation_uses_project_id_of_compliancelintrc(tmp_path, monkeypatch):
    _seed_rc(str(tmp_path), with_saas=True)
    _seed_project_id(str(tmp_path), "git-fedcba9876543210")
    urls = _capture_urls(
        monkeypatch,
        {"project_id": "git-fedcba9876543210", "obligation_id": "ART12-OBL-1", "observation": None},
    )
    raw = server.cl_get_ai_observation(project_path=str(tmp_path), obligation_id="ART12-OBL-1")
    assert urls == ["https://saas.test/api/v1/projects/git-fedcba9876543210/ai-observation"]
    assert json.loads(raw)["project_id"] == "git-fedcba9876543210"


def test_cl_sync_and_the_observation_tools_share_one_project_id_reader():
    """One reader for the id the SaaS knows (cl_sync, effective-status overlay, both observation tools), so they cannot
    drift apart again."""
    import inspect
    for fn in (server.cl_sync, server._fetch_effective_status_from_saas, server._post_ai_observation,
               server.cl_get_ai_observation):
        src = inspect.getsource(fn)
        assert "_saas_project_id(" in src, fn.__name__
        assert "meta.json" not in src and "project_file_str" not in src, fn.__name__

