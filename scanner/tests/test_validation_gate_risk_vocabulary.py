"""The validation gate and the article modules read one "not high-risk" vocabulary (engine REVIEW-QUEUE Q-008 item 4,
Phase 0 S-B6, 2026-10-06; still open on 2026-12-07).

validation_gate kept its own copy of the set, and the copy lacked "minimal-risk" — the canonical dashboard value — while
its comment said it must match BaseArticleModule._NOT_HIGH_RISK_VALUES in protocol.py. With SaaS-confirmed settings
(the only case in which the local gate narrows by risk), a minimal-risk project therefore kept the high-risk-only
articles at the gate while a limited-risk project did not.
"""
import os
import sys

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)

from core import validation_gate  # noqa: E402
from core.protocol import BaseArticleModule  # noqa: E402


def _scope(risk: str) -> dict:
    return {"is_ai_system": True, "risk_classification": risk, "risk_classification_confidence": "high",
            "_saas_settings_active": True}


def test_the_gate_uses_the_modules_vocabulary():
    assert validation_gate._NOT_HIGH_RISK_VALUES == BaseArticleModule._NOT_HIGH_RISK_VALUES


def test_minimal_risk_skips_the_high_risk_articles_like_limited_risk():
    minimal, _ = validation_gate.compute_applicable_articles(_scope("minimal-risk"))
    limited, _ = validation_gate.compute_applicable_articles(_scope("limited-risk"))
    assert "art9" not in minimal
    assert minimal == limited
