"""Learn from the user's reversals.

When you `restore` a file that `clean` moved, that is a signal the suggestion was wrong.
The original path is recorded in learned.json inside the quarantine folder, and later
cleanup plans leave that path alone. Nothing else is inferred, and the file is only
ever changed by an explicit restore.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from archive_brain.scan import QUARANTINE_DIRNAME

LEARNED_NAME = "learned.json"


def _learned_path(root: Path) -> Path:
    return Path(root) / QUARANTINE_DIRNAME / LEARNED_NAME


def load_rejected(root: Path) -> set[str]:
    path = _learned_path(root)
    if not path.exists():
        return set()
    return set(json.loads(path.read_text(encoding="utf-8")).get("rejected", []))


def record_rejected(root: Path, rel_paths: Iterable[str]) -> int:
    rejected = load_rejected(root)
    before = len(rejected)
    rejected.update(rel_paths)
    path = _learned_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rejected": sorted(rejected)}, indent=2), encoding="utf-8")
    return len(rejected) - before


def filter_actions(root: Path, actions: list) -> tuple[list, int]:
    """Drop planned actions for paths the user already restored. Return (kept actions, number skipped)."""
    rejected = load_rejected(root)
    kept = []
    skipped = 0
    for action in actions:
        try:
            rel = action.path.relative_to(root).as_posix()
        except ValueError:
            kept.append(action)
            continue
        if rel in rejected:
            skipped += 1
        else:
            kept.append(action)
    return kept, skipped
