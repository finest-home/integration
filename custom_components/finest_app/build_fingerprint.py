"""What build is installed: the tree fingerprint and the manifest version.

Release matching compares both. ``manifest_version_at`` is the one reader of a
``manifest.json`` version; ``integration_version`` is this package's, read once
at import so nothing blocks the event loop on it.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

_SKIP_DIR_NAMES = {"__pycache__"}
_SKIP_SUFFIXES = (".pyc",)


def _should_skip(relative_path: str) -> bool:
    parts = relative_path.split("/")
    if any(part in _SKIP_DIR_NAMES for part in parts):
        return True
    return relative_path.endswith(_SKIP_SUFFIXES)


def compute_tree_sha256(integration_dir: Path) -> str:
    """Hash sorted relative file paths and contents under integration_dir."""
    root = integration_dir.resolve()
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if _should_skip(rel):
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def manifest_version_at(component_dir: Path) -> str:
    """The ``version`` in ``component_dir/manifest.json``, ``""`` if unreadable."""
    try:
        manifest = json.loads(
            (component_dir / "manifest.json").read_text(encoding="utf-8")
        )
        return str(manifest.get("version") or "").strip()
    except Exception:  # noqa: BLE001 - a missing or broken manifest reads as unknown
        return ""


_INTEGRATION_VERSION = manifest_version_at(Path(__file__).parent)


def integration_version() -> str:
    """The version of the package loaded in memory (until Home Assistant restarts)."""
    return _INTEGRATION_VERSION
