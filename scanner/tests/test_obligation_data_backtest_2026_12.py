"""AI Act obligation data corrected after the 2026-12 back-test (independent re-decomposition of the consolidated text
02024R1689-20260727, each finding checked by a second verifier; 49 of the 51 confirmed findings fixed here).

Each test names the provision and what the record lacked or got wrong. Not fixed here (they need new obligation IDs or
a change in how non-duty clauses are counted; scheduled with the pack migration): Art. 49(5) national registration of
Annex III point 2 systems, and Art. 9(3) recorded as an obligation although it only limits the risks in scope.
"""
import glob
import json
import os

import pytest

OBLIGATIONS = os.path.join(os.path.dirname(__file__), "..", "obligations")


def _records(oid: str) -> list[dict]:
    found = []
    for path in glob.glob(os.path.join(OBLIGATIONS, "*.json")):
        with open(path, encoding="utf-8") as f:
            found += [o for o in json.load(f)["obligations"] if o["id"] == oid]
    assert found, oid
    return found


def _record(oid: str) -> dict:
    return _records(oid)[0]


def _atoms(oid: str) -> str:
    return " ".join(a["requirement"] for a in _record(oid)["decomposed_atoms"])


def _text(oid: str) -> str:
    o = _record(oid)
    exceptions = " ".join(f"{e.get('description', '')} {e.get('note', '')}" for e in o.get("exceptions", []))
    return f"{o['source_quote']} {_atoms(oid)} {exceptions}"


# ── Quotes must contain the sentences their atoms rely on ─────────────────────────────────────────────────────────

QUOTE_COVERS = [
    ("ART06-EXC-3", "is not meant to replace or influence the previously completed human assessment, without proper human review"),
    ("ART06-EXC-3", "a preparatory task to an assessment relevant for the purposes of the use cases listed in Annex III"),
    ("ART22-OBL-3", "It shall provide a copy of the mandate to the market surveillance authorities upon request"),
    ("ART22-OBL-3", "The authorised representative shall terminate the mandate if it considers or has reason to consider"),
    ("ART22-OBL-3", "it shall immediately inform the relevant market surveillance authority, as well as, where applicable"),
    ("ART22-OBL-4", "For the purposes of this Regulation, the mandate shall empower the authorised representative to carry out the following tasks:"),
    ("ART26-OBL-5", "they shall, without undue delay, inform the provider or distributor and the relevant market surveillance authority"),
    ("ART26-OBL-5", "they shall also immediately inform first the provider, and then the importer or distributor"),
    ("ART26-OBL-5", "If the deployer is not able to reach the provider, Article 73 shall apply mutatis mutandis."),
    ("ART26-OBL-6", "Deployers that are financial institutions subject to requirements regarding their internal governance"),
    ("ART26-OBL-8", "they shall not use that system and shall inform the provider or the distributor"),
    ("ART26-OBL-10", "Each use shall be limited to what is strictly necessary for the investigation of a specific criminal offence."),
    ("ART26-OBL-10", "shall be stopped with immediate effect"),
    ("ART26-OBL-10", "for which the authorisation was requested shall be deleted"),
    ("ART26-OBL-10", "be used for law enforcement purposes in an untargeted way"),
    ("ART26-OBL-10", "based solely on the output of such post-remote biometric identification systems"),
    ("ART26-OBL-10", "each use of such high-risk AI systems shall be documented in the relevant police file"),
    ("ART26-OBL-10", "the national data protection authority upon request, excluding the disclosure of sensitive operational data"),
    ("ART26-OBL-10", "Deployers shall submit annual reports to the relevant market surveillance and national data protection authorities"),
    ("ART43-OBL-1", "the provider shall follow the conformity assessment procedure set out in Annex VII where:"),
    ("ART43-OBL-3", "that manufacturer may use that option only if it has also applied harmonised standards"),
    ("ART50-OBL-2", "Providers shall ensure their technical solutions are effective, interoperable, robust and reliable as far as this is technically feasible"),
    ("ART50-OBL-4", "This obligation shall not apply where the use is authorised by law to detect, prevent, investigate or prosecute criminal offence."),
    ("ART50-OBL-4", "the transparency obligations set out in this paragraph are limited to disclosure of the existence of such generated or manipulated content"),
    ("ART53-OBL-1b", "Without prejudice to the need to observe and protect intellectual property rights"),
    ("ART53-OBL-1b", "and to comply with their obligations pursuant to this Regulation"),
    ("ART54-OBL-3", "keep a copy of the technical documentation specified in Annex XI at the disposal of the AI Office and national competent authorities"),
    ("ART54-OBL-4", "For the purposes of this Regulation, the mandate shall empower the authorised representative to carry out the following tasks:"),
    ("ART72-PER-1", "The first subparagraph of this paragraph shall also apply to high-risk AI systems referred to in point 5 of Annex III"),
    ("ART73-OBL-2", "The period for the reporting referred to in the first subparagraph shall take account of the severity of the serious incident."),
    ("ART73-OBL-5", "The provider shall cooperate with the competent authorities, and where relevant with the notified body concerned"),
    ("ART73-OBL-5", "shall not perform any investigation which involves altering the AI system concerned"),
    ("ART92-OBL-5", "shall provide the access requested on behalf of the provider of the general-purpose AI model concerned."),
]


@pytest.mark.parametrize("oid, sentence", QUOTE_COVERS)
def test_quote_covers_the_sentence(oid, sentence):
    for o in _records(oid):
        assert sentence in " ".join(o["source_quote"].split()), oid


def test_duplicated_record_copies_keep_one_quote():
    quotes = {o["source_quote"] for o in _records("ART26-OBL-6")}
    assert len(quotes) == 1


# ── Atoms must carry the missing element ──────────────────────────────────────────────────────────────────────────

ATOM_HAS = [
    ("ART06-EXC-3", "or influence"),
    ("ART06-EXC-3", "without proper human review"),
    ("ART06-EXC-3", "use cases listed in Annex III"),
    ("ART10-OBL-2", "original purpose of the data collection"),
    ("ART13-OBL-3", "limitations of performance"),
    ("ART13-OBL-3", "known and foreseeable circumstances that may have an impact on that expected level"),
    ("ART13-OBL-3", "if any"),
    ("ART13-OBL-3", "where relevant, a description of the mechanisms"),
    ("ART14-OBL-4", "not to use the high-risk AI system"),
    ("ART14-OBL-4", "halt in a safe state"),
    ("ART22-OBL-3", "market surveillance authorities upon request"),
    ("ART22-OBL-3", "as indicated by the competent authority"),
    ("ART22-OBL-3", "Article 74(10)"),
    ("ART22-OBL-4", "carry out the tasks in points (a) to (e)"),
    ("ART26-OBL-5", "market surveillance authority"),
    ("ART26-OBL-5", "serious incident"),
    ("ART26-OBL-5", "Article 73"),
    ("ART26-OBL-6", "financial institutions"),
    ("ART26-OBL-8", "SHALL NOT use"),
    ("ART26-OBL-8", "inform the provider or the distributor"),
    ("ART26-OBL-10", "strictly necessary"),
    ("ART26-OBL-10", "stopped with immediate effect"),
    ("ART26-OBL-10", "deleted"),
    ("ART26-OBL-10", "untargeted"),
    ("ART26-OBL-10", "based solely on the output"),
    ("ART26-OBL-10", "police file"),
    ("ART26-OBL-10", "national data protection authority upon request"),
    ("ART26-OBL-10", "annual reports"),
    ("ART43-OBL-1", "Annex VII"),
    ("ART43-OBL-1", "harmonised standards referred to in Article 40 do not exist"),
    ("ART43-OBL-3", "only if it has also applied harmonised standards"),
    ("ART50-OBL-2", "effective"),
    ("ART50-OBL-2", "as far as this is technically feasible"),
    ("ART50-OBL-4", "limited to disclosure of the existence"),
    ("ART53-OBL-1b", "comply with their obligations"),
    ("ART53-OBL-1b", "intellectual property rights"),
    ("ART53-OBL-1d", "template provided by the AI Office"),
    ("ART54-OBL-3", "contact details of the provider"),
    ("ART54-OBL-3", "AI Office and national competent authorities"),
    ("ART54-OBL-4", "carry out the tasks in points (a) to (d)"),
    ("ART60-OBL-4", "Article 49(5)"),
    ("ART60-OBL-4", "agreement specifying their roles and responsibilities"),
    ("ART60-OBL-4", "personal data SHALL be deleted after the test"),
    ("ART72-PER-1", "point 5 of Annex III"),
    ("ART73-OBL-1", "Article 3, point (49)(c)"),
    ("ART73-OBL-1", "national competent authority chosen for that purpose"),
    ("ART73-OBL-2", "severity of the serious incident"),
    ("ART92-OBL-5", "provide the access requested"),
]


@pytest.mark.parametrize("oid, phrase", ATOM_HAS)
def test_record_carries_the_element(oid, phrase):
    for o in _records(oid):
        text = " ".join(a["requirement"] for a in o["decomposed_atoms"])
        text += " " + " ".join(e.get("description", "") for e in o.get("exceptions", []))
        assert phrase in text, f"{oid}: {phrase}"


# ── Wrong content removed ─────────────────────────────────────────────────────────────────────────────────────────

def test_art22_mandate_copy_goes_to_market_surveillance_not_the_ai_office():
    assert "AI Office" not in _atoms("ART22-OBL-3")


def test_art22_termination_is_cited_as_paragraph_4():
    # Multi-paragraph sources follow the data's convention "Art. 6(1), (1a)-(1c)".
    source = _record("ART22-OBL-3")["source"]
    assert source.startswith("Art. 22(") and "(4)" in source, source


def test_art50_1_names_no_deployer_burden_of_proof():
    # The superseded text stays in the "_history" audit fields by design; the live fields must not name it.
    for e in _record("ART50-OBL-1").get("exceptions", []):
        live = {k: v for k, v in e.items() if not k.startswith("_")}
        assert "deployer" not in json.dumps(live).lower(), live


def test_art50_4_law_enforcement_exception_follows_the_text():
    text = json.dumps(_record("ART50-OBL-4").get("exceptions", []))
    assert "authorised by law" in text
    assert "would undermine the purpose" not in text
    assert "50(6)" not in text


def test_art50_4_artistic_works_are_a_reduced_duty_not_an_exemption():
    conditions = [e.get("condition") for e in _record("ART50-OBL-4").get("exceptions", [])]
    assert "artistic_satirical_fictional" not in conditions


def test_art54_provider_side_mandate_content_is_not_an_authorised_representative_atom():
    assert "Mandate SHALL empower" not in _atoms("ART54-OBL-3")


def test_art08_integration_is_an_option_not_a_duty():
    atom = [a for a in _record("ART08-OBL-2")["decomposed_atoms"] if a["atom"] == "integration_choice_for_documentation"][0]
    assert "SHALL" not in atom["requirement"]
    assert "MAY" in atom["requirement"]


def test_art60_registration_is_not_union_wide_for_annex_iii_point_2():
    atom = [a for a in _record("ART60-OBL-4")["decomposed_atoms"] if a["atom"] == "testing_registered"][0]
    assert "point 2 of Annex III" in atom["requirement"]
