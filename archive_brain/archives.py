"""Check archive files for corruption and read their text members, all in memory.

Nothing is extracted to disk. Members are streamed, checked, and only small text
members are kept, so a hostile archive cannot write files or fill the disk.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import tarfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Iterator

TEXT_SUFFIXES = (
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".html", ".htm", ".log", ".eml", ".sql", ".tex",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp",
    ".hpp", ".cs", ".rb", ".php", ".sh",
)
DEFAULT_MAX_MEMBER_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_MEMBERS = 10_000
_CHUNK = 64 * 1024

# Errors that mean "this data is damaged", not a bug in the app.
_DAMAGE = (
    zipfile.BadZipFile, tarfile.TarError, lzma.LZMAError, zlib.error,
    EOFError, OSError, ValueError,
)


@dataclass
class ArchiveResult:
    path: Path
    kind: str
    status: str = "ok"  # ok | corrupt | unsupported
    members: int = 0
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    texts: list[tuple[str, str]] = field(default_factory=list)  # (member name, text)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (member name, reason)


@dataclass
class _Member:
    name: str
    is_file: bool = True
    is_link: bool = False
    open: Callable[[], BinaryIO] | None = None


def archive_kind(name: str) -> str | None:
    lower = name.lower()
    if lower.endswith(".zip"):
        return "zip"
    if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        return "tar"
    if lower.endswith(".gz"):
        return "gz"
    if lower.endswith(".bz2"):
        return "bz2"
    if lower.endswith(".xz"):
        return "xz"
    if lower.endswith((".7z", ".rar")):
        return "unsupported"
    return None


def _members(path: Path, kind: str) -> Iterator[_Member]:
    if kind == "zip":
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                yield _Member(info.filename, open=lambda i=info: zf.open(i))
    elif kind == "tar":
        with tarfile.open(path, "r:*") as tf:
            for info in tf:
                if info.issym() or info.islnk():
                    yield _Member(info.name, is_file=False, is_link=True)
                elif info.isfile():
                    yield _Member(info.name, open=lambda i=info: tf.extractfile(i))
    else:  # single-file compressed stream: notes.txt.gz -> notes.txt
        opener = {"gz": gzip.open, "bz2": bz2.open, "xz": lzma.open}[kind]
        yield _Member(path.name[: -len(f".{kind}")], open=lambda: opener(path, "rb"))


def _read_all(fobj: BinaryIO, keep_limit: int) -> tuple[int, bytes | None]:
    """Stream the whole member (so CRC and decompression errors surface). Keep the bytes only if they fit."""
    total = 0
    kept = bytearray()
    keep = True
    while True:
        chunk = fobj.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if keep:
            if total <= keep_limit:
                kept += chunk
            else:
                keep = False
                kept = bytearray()
    return total, (bytes(kept) if keep else None)


def _is_text_name(name: str) -> bool:
    return name.lower().endswith(TEXT_SUFFIXES)


def _unsafe_name(name: str) -> bool:
    parts = PurePosixPath(name.replace("\\", "/")).parts
    return name.startswith(("/", "\\")) or ".." in parts


def inspect_archive(
    path: Path,
    *,
    max_member_bytes: int = DEFAULT_MAX_MEMBER_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> ArchiveResult:
    path = Path(path)
    kind = archive_kind(path.name) or "unsupported"
    result = ArchiveResult(path=path, kind=kind)
    if kind == "unsupported":
        result.status = "unsupported"
        result.notes.append("format not checked (only zip, tar, gz, bz2 and xz are supported)")
        return result

    text_total = 0
    link_members = 0
    try:
        for member in _members(path, kind):
            result.members += 1
            if result.members > MAX_MEMBERS:
                result.problems.append(f"more than {MAX_MEMBERS} members, stopped reading")
                break
            if member.is_link:
                link_members += 1
                continue
            if not member.is_file or member.open is None:
                continue
            if _unsafe_name(member.name):
                result.problems.append(f"unsafe member path: {member.name!r}")

            is_text = _is_text_name(member.name)
            try:
                with member.open() as fobj:
                    _, data = _read_all(fobj, max_member_bytes if is_text else 0)
            except RuntimeError as exc:  # zipfile raises RuntimeError for encrypted members
                if "encrypt" in str(exc).lower():
                    result.notes.append(f"{member.name}: encrypted, not checked")
                else:
                    result.problems.append(f"{member.name}: {exc}")
                continue
            except _DAMAGE as exc:
                result.problems.append(f"{member.name}: {type(exc).__name__}: {exc}")
                continue

            if not is_text:
                continue
            if data is None:
                result.skipped.append((member.name, f"text over {max_member_bytes} bytes"))
                continue
            if text_total + len(data) > max_total_bytes:
                result.skipped.append((member.name, "archive text budget used up"))
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                result.skipped.append((member.name, "not UTF-8 text"))
                continue
            if "\x00" in text:
                result.skipped.append((member.name, "binary content"))
                continue
            result.texts.append((member.name, text))
            text_total += len(data)
    except _DAMAGE as exc:
        result.problems.append(f"cannot read archive: {type(exc).__name__}: {exc}")
    except RuntimeError as exc:
        result.problems.append(f"cannot read archive: {exc}")

    if link_members:
        result.notes.append(f"{link_members} link member(s) not followed")
    result.status = "corrupt" if result.problems else "ok"
    return result
