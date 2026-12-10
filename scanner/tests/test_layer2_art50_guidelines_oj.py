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


def test_atoms_use_the_official_journal_quotation_marks():
    # 2026-12-09: 162 atoms still carried the quotation marks of the 20 July PDF extract (`professional', 'AI', "...");
    # the OJ text uses typographic quotation marks only. Atoms are taken from the OJ text with two changes: no-break
    # spaces as plain spaces and without the footnote markers.
    for atom_id, atom in ATOMS.items():
        text = atom["verbatim_text"]
        assert "`" not in text and "'" not in text and '"' not in text, atom_id
        assert " " not in text, atom_id


def test_oj_differences_name_every_editorial_change():
    # Independent point-by-point comparison of 2026-12-09 (draft PDF body/tables/footnotes by font size vs the OJ
    # extract): beyond the changes recorded on 2026-12-08, point 36 closes a parenthesis, point 152 writes '3 %',
    # list items are numbered (i)-(iv), quotation marks are single, footnote 23 cites p. 2.
    note = META["oj_differences"]
    for change in ("point 36", "point 152", "(i)", "footnote 23"):
        assert change in note, change


def test_the_obviousness_exception_quotes_article_50_1_and_point_45():
    # 2026-12-09: the exception put 'obvious from the circumstances and context of use' in quotation marks (not the
    # wording of Art. 50(1)) and its note said "most conversational AI interactions are NOT obviously AI-driven" (our
    # own reading; point 45 itself names code assistants for professional developers as obvious).
    with open(os.path.join(os.path.dirname(__file__), "..", "obligations", "art50-transparency-obligations.json"), encoding="utf-8") as f:
        obl = next(o for o in json.load(f)["obligations"] if o["id"] == "ART50-OBL-1")
    exc = next(x for x in obl["exceptions"] if x["condition"] == "obvious_from_circumstances")
    act = ("from the point of view of a natural person who is reasonably well-informed, observant and circumspect, "
           "taking into account the circumstances and the context of use")
    assert act in obl["source_quote"]
    assert f"'{act}'" in exc["description"]
    assert "obvious from the circumstances and context of use" not in exc["description"]
    restrictive = ATOMS["ART50-GL-OBL1-OBVIOUSNESS-RESTRICTIVE"]["verbatim_text"]
    sentence = next(s for s in restrictive.split(". ") if s.startswith("The exception should be interpreted restrictively"))
    assert sentence in exc["note"]
    assert "point 45" in exc["note"]
    assert "most conversational AI interactions" not in exc["note"]


def test_cl_explain_describes_where_the_quotes_come_from():
    # 2026-12-10 (readiness MCP flow): the disclaimer said "byte-for-byte from the issuing authority's source PDF
    # (SHA256 verified)"; the Art. 50 atoms are taken from the Official Journal text, no-break spaces as spaces and
    # footnote markers left out.
    import server
    out = server.cl_explain(obligation_id="ART50-OBL-1", limit=5, offset=0)
    text = out if isinstance(out, str) else json.dumps(out)
    assert "source PDF" not in text
    assert "word for word from the published text named by `source_url`" in text
    assert "no-break spaces are written as spaces and footnote markers are left out" in text
