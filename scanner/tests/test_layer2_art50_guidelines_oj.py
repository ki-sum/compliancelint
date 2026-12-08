"""Q-038 (2026-12-08): the Commission Guidelines on Article 50, C(2026) 5054 of 20 July 2026, were published in the
Official Journal on 12 November 2026 (OJ C, C/2026/6005, CELEX 52026XC06005). The 155 numbered points are the same;
the OJ text has editorial changes. The material now cites the OJ publication and quotes its wording.
"""
import json
import os

from core import layer2_loader

PATH = os.path.join(os.path.dirname(__file__), "..", "interpretive-materials", "C2026-5054-art50-guidelines-2026-07-20.json")

with open(PATH, encoding="utf-8") as f:
    DOC = json.load(f)
META = DOC["_meta"]
ATOMS = {a["id"]: a for a in DOC["content"]["guidance_atoms"]}

OJ_REFERENCE = "Official Journal of the European Union, C series, C/2026/6005, 12 November 2026"
ELI = "http://data.europa.eu/eli/C/2026/6005/oj"


def test_meta_cites_the_official_journal_publication():
    # The published text is Commission document C(2026) 7702 (o3 output AE, E1; Cellar immc:C(2026)7702/4960350).
    assert META["doc_id"] == "C(2026) 7702"
    assert META["lifecycle"]["supersedes"] == "C(2026) 5054 final"
    assert META["oj_reference"] == OJ_REFERENCE
    assert META["oj_publication_date"] == "2026-11-12"
    assert META["celex"] == "52026XC06005"
    assert META["source_url"] == ELI
    assert META["publication_date"] == "2026-11-12"


# (atom id, OJ wording, wording of the 20 July PDF that the OJ changed)
OJ_WORDING = [
    ("ART50-GL-OSS-COMPONENTS-EXCLUSION-01", "in a manner described in point 27 below", "paragraph 27 below"),
    ("ART50-GL-OBL2-OUTSCOPE-SOURCE-CODE", "JavaScript Object Notation (JSON), configuration schemas", "(JSON) configuration. schemas"),
    ("ART50-GL-OBL5-FIRST-INTERACTION-DEF", "the specific contexts mentioned in points 36 and 40 above", "mentioned in point above"),
    ("ART50-GL-OBL4-NOT-DEEPFAKE-EX-09", "- real product (e.g., a car) shown in an advertisement", "- A real product"),
]


def test_atoms_quote_the_official_journal_wording():
    for atom_id, oj, old in OJ_WORDING:
        text = ATOMS[atom_id]["verbatim_text"]
        assert oj in text, atom_id
        assert old not in text, atom_id


def test_loader_passes_the_oj_reference_to_every_view():
    full = [m for m in layer2_loader.get_interpretive_materials_for_article(50) if m["doc_id"] == "C(2026) 7702"]
    summary = [m for m in layer2_loader.get_materials_summary_for_article(50) if m["doc_id"] == "C(2026) 7702"]
    atoms = layer2_loader.get_atoms_for_obligation("ART50-OBL-1")
    assert full and full[0]["oj_reference"] == OJ_REFERENCE and full[0]["source_url"] == ELI
    assert summary and summary[0]["oj_reference"] == OJ_REFERENCE
    assert atoms and all(a["oj_reference"] == OJ_REFERENCE for a in atoms)
