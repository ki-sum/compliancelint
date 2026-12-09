"""Article 50(2): which outputs count, and what a "yes" to marking must say about detection (legal review o3 AA,
2026-10-26; conditions of review Z).

`is_generating_synthetic_content` had no description, so an assistant could count generated source code as synthetic
text and get the CRITICAL marking action. It now follows the Commission's non-binding Guidelines C(2026) 5054,
paragraph 68: source code, short labels, machine-to-machine and non-final closed-loop outputs do not count, while
substantive natural-language answers, documents and images do; the statutory exceptions apply. Since RDG A5 (engine
Q-035, founder 2026-12-09) the description quotes Art. 50(2) and point 68 of the adopted Guidelines C(2026) 7702
instead of our own summary of them.

`has_content_watermarking` keeps its meaning ("a marking mechanism was identified", evidence for review): requiring a
detector for "yes" would turn marks without a detector into "no" and the wrong "Mark ... outputs" action. Instead the
evidence names, per mechanism, how an exposed person can detect the mark, or says that no means was found; a flag,
field, manifest or log alone proves nothing. `marking_evidence` records gaps and negative findings too.
"""
import json
import os
import sys

SCANNER_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, SCANNER_ROOT)
sys.path.insert(0, os.path.dirname(__file__))

from test_art50_evidence_fields import _analyze  # noqa: E402

MARKING_DESCRIPTION = (
    'true if at least one in-scope synthetic audio, image, video or text output type or path has an identifiable '
    'implementation intended to apply or associate a machine-readable mark indicating artificial generation or '
    'manipulation, such as embedded metadata, watermarking, a provenance signature or another technical marking '
    'mechanism. Detection does not have to be independently verified for this evidence flag to be true: true '
    'indicates an identified marking mechanism requiring human review, not compliance with Article 50(2). false if '
    'no such marking mechanism is identified for any in-scope synthetic output; null if the available project '
    'evidence is insufficient to determine whether a mechanism exists. Do not treat a standalone watermark '
    'configuration flag, declared metadata field or manifest format, or server log as proof that an output is '
    'actually marked. In marking_evidence, identify each mechanism and its code or configuration location where '
    'available; state which delivered output types and paths it covers, and how a person potentially exposed to the'
    ' output can access a means of detection and obtain human-readable results (for example, an appropriate '
    'publicly available C2PA verifier, an accessible model-provider watermark detector, or an available provider or'
    ' third-party detection service). If no detection means or access path was identified, say so explicitly. Also '
    'identify in-scope output types and paths for which marking or detectability is missing or cannot be verified. '
    'A mark, field, manifest, log or configuration flag alone does not establish detectability or Article 50(2) '
    'compliance.'
)

MARKING_EVIDENCE_DESCRIPTION = (
    'List free-text items describing the marking and detection evidence, gaps and uncertainties for in-scope '
    'synthetic audio, image, video or text outputs under Article 50(2). For each relevant output type or path, '
    'identify the machine-readable marking mechanism, its code or configuration location where available, and the '
    'means by which a person potentially exposed to the delivered output can detect artificial generation or '
    'manipulation and obtain human-readable results. If no means of detection or access path was identified, state '
    'this explicitly rather than assuming that metadata, a C2PA manifest, a server log or a configuration flag '
    'proves detectability. Identify output paths that are unmarked or for which marking or detection cannot be '
    'verified, including where another path is marked. If an in-scope output is identified but no marking mechanism'
    ' is found, record that negative finding; use an empty list only when there is no relevant evidence or '
    'identifiable in-scope output path to report.'
)


def _descs(tmp_path):
    return _analyze(tmp_path)["compliance_answers_field_descriptions"]["art50"]


def _source(path):
    with open(os.path.join(SCANNER_ROOT, path), encoding="utf-8") as f:
        return json.load(f)


ART50_2_QUOTE = next(o["source_quote"] for o in _source("obligations/art50-transparency-obligations.json")["obligations"]
                     if o["id"] == "ART50-OBL-2")
POINT_68_ATOMS = [a["verbatim_text"] for a in
                  _source("interpretive-materials/C2026-5054-art50-guidelines-2026-07-20.json")["content"]["guidance_atoms"]
                  if a["paragraph_ref"] == 68]


def test_the_scope_question_quotes_article_50_2_and_point_68(tmp_path):
    # RDG A5 (engine Q-035, founder 2026-12-09): the description quotes the Act and the Guidelines instead of our own
    # reading of them.
    d = _descs(tmp_path)["is_generating_synthetic_content"]
    assert d.startswith(
        "true if the AI system generates or manipulates synthetic audio, image, video or text content within Article "
        "50(2); false if the evidence establishes that it produces no such output; null if the available project "
        "evidence is insufficient to determine this."
    )
    assert ART50_2_QUOTE in d
    assert "This obligation shall not apply to the extent the AI systems perform an assistive function for standard "            "editing or do not substantially alter the input data provided by the deployer or the semantics thereof, or "            "where authorised by law to detect, prevent, investigate or prosecute criminal offences." in d
    assert "non-binding Guidelines C(2026) 7702 (Official Journal of the European Union, C/2026/6005), point 68:" in d
    assert "In particular, the following content should be considered to fall outside the scope of Article 50(2) AI Act:" in d
    assert len(POINT_68_ATOMS) == 4
    for atom in POINT_68_ATOMS:
        assert atom in d
    assert "For true, name the in-scope output types and paths in marking_evidence." in d


def test_the_scope_question_carries_no_own_reading(tmp_path):
    d = _descs(tmp_path)["is_generating_synthetic_content"]
    for own in ("A coding assistant whose only output", "Do not automatically exclude", "Do not count:",
                "answers true", "as interpretative guidance"):
        assert own not in d, own


def test_the_marking_answer_asks_for_the_means_of_detection(tmp_path):
    d = _descs(tmp_path)["has_content_watermarking"]
    assert d == MARKING_DESCRIPTION
    assert "If no detection means or access path was identified, say so explicitly." in d


def test_the_evidence_list_records_gaps_and_negative_findings(tmp_path):
    d = _descs(tmp_path)["marking_evidence"]
    assert d == MARKING_EVIDENCE_DESCRIPTION
    assert "Empty list if no such evidence is found" not in d
