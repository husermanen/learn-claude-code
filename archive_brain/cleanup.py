"""Plan cleanup and apply it by moving files to a quarantine folder.

Nothing is erased. Each run creates <folder>/.archive-brain-quarantine/<timestamp>/
with a manifest.json, so every move can be undone with restore().
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from archive_brain.scan import QUARANTINE_DIRNAME, ScanResult

MANIFEST_NAME = "manifest.json"


@dataclass(frozen=True)
class Action:
    path: Path
    reason: str
    size: int
    keep: Path | None = None


def _size(path: Path) -> int:
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


def plan_cleanup(result: ScanResult) -> list[Action]:
    """Turn a scan into a list of moves. Archives are never planned: a corrupt archive is reported, not removed."""
    actions: list[Action] = []
    for path in result.junk:
        actions.append(Action(path, "junk file", _size(path)))
    for path in result.empty:
        actions.append(Action(path, "empty file", 0))
    for path in result.broken_links:
        actions.append(Action(path, "broken symlink", 0))
    for group in result.duplicate_groups:
        keeper = group[0]
        for path in group[1:]:
            actions.append(Action(path, f"duplicate of {keeper.name}", _size(path), keeper))
    return actions


def apply_cleanup(root: Path, actions: list[Action]) -> Path:
    if not actions:
        raise ValueError("nothing to clean")
    root = Path(root)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    qdir = root / QUARANTINE_DIRNAME / stamp
    entries = []
    for action in actions:
        rel = action.path.relative_to(root)
        dest = qdir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(action.path), str(dest))
        entries.append({
            "original": str(action.path),
            "quarantined": str(dest),
            "reason": action.reason,
            "kept": str(action.keep) if action.keep else None,
        })
    (qdir / MANIFEST_NAME).write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return qdir


def restore(qdir: Path) -> tuple[int, list[str]]:
    """Move everything in a quarantine run back to where it came from. Never overwrites."""
    qdir = Path(qdir)
    entries = json.loads((qdir / MANIFEST_NAME).read_text(encoding="utf-8"))
    restored = 0
    errors: list[str] = []
    for entry in entries:
        src = Path(entry["quarantined"])
        dst = Path(entry["original"])
        if dst.exists() or dst.is_symlink():
            errors.append(f"not restored, path is taken: {dst}")
            continue
        if not (src.exists() or src.is_symlink()):
            errors.append(f"missing from quarantine: {src}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        restored += 1
    return restored, errors
