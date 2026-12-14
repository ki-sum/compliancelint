"""The regulation packs installed with the scanner (packs/<id>/pack.json).

A pack manifest names the pack and where its files are, relative to the manifest: `provisions` (directory of the
provisions' behaviour data, run by core/pack_module.py), `obligations` and `checklist` (path templates with {slug},
the provision's module directory name); and its id formats: `obligation_id` and `provision_key`, regular expressions
with the groups number and letter (obligation ids also tag and seq), read by parse_obligation_id / parse_provision_key
in place of per-tool patterns. The AI Act pack points at scanner/obligations and scanner/modules/<slug>,
where the dashboard tools read them; other packs keep everything under their own directory.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"
DEFAULT_PACK = "eu-ai-act"
SCHEMA = "compliancelint-scanner-pack-v1"
_REQUIRED = ("schema", "id", "title", "provisions", "obligations", "checklist", "obligation_id", "provision_key",
             "finding_marker")


class PackError(ValueError):
    pass


def manifest(pack: str, packs_dir: Path | None = None) -> dict:
    """The manifest of an installed pack, with `dir` (its directory). PackError if not installed or malformed."""
    return _manifest(pack, Path(packs_dir or PACKS_DIR))


@lru_cache(maxsize=None)
def _manifest(pack: str, packs_dir: Path) -> dict:
    path = packs_dir / pack / "pack.json"
    if not path.is_file():
        raise PackError(f"pack {pack!r} is not installed (installed: {', '.join(installed_packs(packs_dir)) or 'none'})")
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in _REQUIRED if k not in data]
    if missing or data["schema"] != SCHEMA or data["id"] != pack:
        raise PackError(f"pack {pack!r}: malformed manifest (missing {missing}, schema {data.get('schema')!r}, "
                        f"id {data.get('id')!r})")
    return dict(data, dir=path.parent)


def installed_packs(packs_dir: Path | None = None) -> list[str]:
    """Ids of the installed packs, sorted."""
    return sorted(p.parent.name for p in Path(packs_dir or PACKS_DIR).glob("*/pack.json"))


def provisions_dir(pack: str, packs_dir: Path | None = None) -> Path:
    m = manifest(pack, packs_dir)
    return (m["dir"] / m["provisions"]).resolve()


def pack_file(pack: str, kind: str, slug: str, packs_dir: Path | None = None) -> Path:
    """The `obligations` or `checklist` file of a provision (by its module directory name)."""
    m = manifest(pack, packs_dir)
    return (m["dir"] / m[kind].format(slug=slug)).resolve()


@lru_cache(maxsize=None)
def _pattern(pack: str, packs_dir: Path, kind: str, ignore_case: bool) -> re.Pattern:
    return re.compile(_manifest(pack, packs_dir)[kind], re.IGNORECASE if ignore_case else 0)


def parse_obligation_id(oid, pack: str = DEFAULT_PACK, ignore_case: bool = False, packs_dir: Path | None = None):
    """{"number", "letter", "tag", "seq", "article"} of an obligation id of the pack ("ART04a-PERM-1" -> 4, "a",
    "PERM", "1", "4a"), or None when it is not one (META-WARN-1, a marker, malformed input, a value that is not text)."""
    if not isinstance(oid, str):
        return None
    m = _pattern(pack, Path(packs_dir or PACKS_DIR), "obligation_id", ignore_case).match(oid)
    if not m:
        return None
    number, letter = int(m["number"]), (m["letter"] or "").lower()
    return {"number": number, "letter": letter, "tag": m["tag"], "seq": m["seq"], "article": f"{number}{letter}"}


def parse_finding_id(fid, pack: str = DEFAULT_PACK, ignore_case: bool = False, packs_dir: Path | None = None):
    """An obligation id (parse_obligation_id) or the pack's whole-article marker ("ART16-NOT-APPLICABLE": the finding
    a gate returns for an article; tag and seq None): the ids a scan's findings carry, except META-WARN-*."""
    parsed = parse_obligation_id(fid, pack, ignore_case, packs_dir)
    if parsed or not isinstance(fid, str):
        return parsed
    m = _pattern(pack, Path(packs_dir or PACKS_DIR), "finding_marker", ignore_case).match(fid)
    if not m:
        return None
    number, letter = int(m["number"]), (m["letter"] or "").lower()
    return {"number": number, "letter": letter, "tag": None, "seq": None, "article": f"{number}{letter}"}


def parse_provision_key(key, pack: str = DEFAULT_PACK, packs_dir: Path | None = None):
    """{"number", "letter"} of a provision key of the pack ("art4a" -> 4, "a"), or None (also for a value that is not
    text)."""
    if not isinstance(key, str):
        return None
    m = _pattern(pack, Path(packs_dir or PACKS_DIR), "provision_key", False).match(key)
    return {"number": int(m["number"]), "letter": m["letter"] or ""} if m else None


def provision_keys(pack: str = DEFAULT_PACK, packs_dir: Path | None = None) -> set:
    """The provision keys of a pack (its provision file names, e.g. "art4"): the articles it has."""
    return {p.stem for p in provisions_dir(pack, packs_dir).glob("*.json")}
