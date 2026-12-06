"""Walk a folder and find duplicate, empty, broken-link and junk files."""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

QUARANTINE_DIRNAME = ".archive-brain-quarantine"
JUNK_NAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".localized"})
JUNK_PREFIXES = ("._", "~$")  # macOS AppleDouble files, Office lock files
JUNK_SUFFIXES = (".tmp", ".part", ".crdownload", "~")
ARCHIVE_SUFFIXES = (
    ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2",
    ".tar.xz", ".txz", ".gz", ".bz2", ".xz", ".7z", ".rar",
)


def is_junk_name(name: str) -> bool:
    return (
        name in JUNK_NAMES
        or name.startswith(JUNK_PREFIXES)
        or name.lower().endswith(JUNK_SUFFIXES)
    )


def is_archive_name(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_SUFFIXES)


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class ScanResult:
    root: Path
    regular_files: int = 0
    total_bytes: int = 0
    archives: list[Path] = field(default_factory=list)
    empty: list[Path] = field(default_factory=list)
    broken_links: list[Path] = field(default_factory=list)
    junk: list[Path] = field(default_factory=list)
    # Each group holds identical files. The first path is the keeper.
    duplicate_groups: list[list[Path]] = field(default_factory=list)
    # Bytes freed if every non-keeper copy is removed.
    duplicate_bytes: int = 0
    errors: list[str] = field(default_factory=list)


def _walk(root: Path, errors: list[str]) -> tuple[list[Path], list[Path]]:
    """Return (regular files, symlinks) under root. Symlinks are never followed."""
    files: list[Path] = []
    links: list[Path] = []

    def on_error(exc: OSError) -> None:
        errors.append(str(exc))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_error):
        base = Path(dirpath)
        keep_dirs = []
        for name in dirnames:
            if name == QUARANTINE_DIRNAME:
                continue
            if (base / name).is_symlink():
                links.append(base / name)
            else:
                keep_dirs.append(name)
        dirnames[:] = keep_dirs
        for name in filenames:
            path = base / name
            if path.is_symlink():
                links.append(path)
            elif path.is_file():
                files.append(path)
    return files, links


def find_archives(root: Path) -> list[Path]:
    files, _ = _walk(Path(root), [])
    return sorted(p for p in files if is_archive_name(p.name))


def scan(root: Path) -> ScanResult:
    root = Path(root)
    result = ScanResult(root=root)
    files, links = _walk(root, result.errors)
    result.broken_links = sorted(p for p in links if not p.exists())

    candidates: list[tuple[Path, int]] = []
    for path in files:
        try:
            size = path.stat().st_size
        except OSError as exc:
            result.errors.append(f"{path}: {exc}")
            continue
        result.regular_files += 1
        result.total_bytes += size
        if is_archive_name(path.name):
            result.archives.append(path)
        if is_junk_name(path.name):
            result.junk.append(path)
        elif size == 0:
            result.empty.append(path)
        else:
            candidates.append((path, size))

    # Narrow by size first so that only files that could match get hashed.
    by_size: dict[int, list[Path]] = defaultdict(list)
    for path, size in candidates:
        by_size[size].append(path)

    by_digest: dict[tuple[int, str], list[Path]] = defaultdict(list)
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        for path in paths:
            try:
                by_digest[(size, sha256_file(path))].append(path)
            except OSError as exc:
                result.errors.append(f"{path}: {exc}")

    for (size, _digest), paths in by_digest.items():
        if len(paths) < 2:
            continue
        # One path per inode. Hard links share the same bytes on disk, so they are not duplicates to remove.
        by_inode: dict[tuple[int, int], Path] = {}
        for path in paths:
            try:
                st = path.stat()
            except OSError as exc:
                result.errors.append(f"{path}: {exc}")
                continue
            by_inode.setdefault((st.st_dev, st.st_ino), path)
        group = sorted(by_inode.values(), key=lambda p: (len(str(p)), str(p)))
        if len(group) > 1:
            result.duplicate_groups.append(group)
            result.duplicate_bytes += size * (len(group) - 1)

    result.duplicate_groups.sort(key=lambda g: str(g[0]))
    result.archives.sort()
    result.empty.sort()
    result.junk.sort()
    return result
