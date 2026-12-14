"""The regulation packs installed with the scanner (packs/<id>/pack.json).

A pack manifest names the pack and where its files are, relative to the manifest: `provisions` (directory of the
provisions' behaviour data, run by core/pack_module.py), `obligations` and `checklist` (path templates with {slug},
the provision's module directory name). The AI Act pack points at scanner/obligations and scanner/modules/<slug>,
where the dashboard tools read them; other packs keep everything under their own directory.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"
DEFAULT_PACK = "eu-ai-act"
SCHEMA = "compliancelint-scanner-pack-v1"
_REQUIRED = ("schema", "id", "title", "provisions", "obligations", "checklist")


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
