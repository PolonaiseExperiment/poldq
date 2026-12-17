"""Find candidate files in the archive.

This module only lists directories and reads file sizes and times. It never
opens a file for writing; the archive may be (and should be) mounted
read-only.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Archive, ConfigError

log = logging.getLogger(__name__)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Candidate:
    """One file the worker may process."""

    path: str        # relative to the archive root, '/' separators (files.path)
    run: str         # first component of `path` (files.run)
    size_bytes: int
    mtime: datetime  # UTC, whole microseconds


def _mtime(st_mtime_ns: int) -> datetime:
    # Whole microseconds, because that is what PostgreSQL's timestamptz keeps.
    # Rounding here makes "is this file unchanged?" an exact comparison.
    return _EPOCH + timedelta(microseconds=st_mtime_ns // 1000)


def read_ignore_file(path: str) -> set[str]:
    """Folder names to skip. Same format as upstream archive_ignore.txt:
    one top-level folder name per line; blank lines and # comments ignored."""
    if not path:
        return set()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"archive.ignore_file: cannot read {path}: {exc}") from exc
    lines = (line.strip() for line in text.splitlines())
    return {line for line in lines if line and not line.startswith("#")}


# What _warn_once has said already, so that it says it once and not at
# every scan.
_warned: set[tuple[str, str]] = set()


def _warn_once(what: str, message: str) -> None:
    """One warning per file or folder, not one per scan."""
    if (what, message) not in _warned:
        _warned.add((what, message))
        log.warning("%s", message)


def _warn_about_runs(runs, present: set[str], ignored: set[str]) -> None:
    """Say when archive.runs names a folder that will never be processed.

    A misspelt name, or a name that is also on the ignore list, otherwise
    looks exactly like a run without new data.
    """
    for name in runs:
        if name not in present:
            _warn_once(name, f"archive.runs: {name} is not a folder in archive.root")
        elif name in ignored:
            _warn_once(name, f"archive.runs: {name} is also named in archive.ignore_file, so it is skipped")


def scan(archive: Archive, now: float | None = None) -> list[Candidate]:
    """All candidate files under the archive root, sorted by path.

    `now` (seconds since the epoch) is only for tests.
    """
    root = Path(archive.root)
    if not root.is_dir():
        raise ConfigError(f"archive.root is not a directory: {root}")
    # Loose files in the archive root belong to no run and are ignored.
    run_dirs = sorted(entry for entry in root.iterdir() if entry.is_dir())
    if not run_dirs:
        # A share that is not mounted leaves an empty mount point behind.
        # "0 files, nothing to do" would make that look like a quiet day.
        raise ConfigError(f"archive.root contains no folder: {root} (is the archive mounted?)")
    ignored = read_ignore_file(archive.ignore_file)
    _warn_about_runs(archive.runs, {entry.name for entry in run_dirs}, ignored)
    now_ns = int((time.time() if now is None else now) * 1e9)
    newest_allowed_ns = now_ns - round(60 * archive.skip_recent_minutes * 1e9)

    found: dict[str, Candidate] = {}
    for run_dir in run_dirs:
        if run_dir.name in ignored:
            continue
        if archive.runs and run_dir.name not in archive.runs:
            continue
        try:
            # glob() passes over a folder it may not read. One entry is
            # enough to know; iterdir() would list them all.
            with os.scandir(run_dir) as entries:
                next(entries, None)
        except OSError as exc:
            _warn_once(run_dir.name, f"run folder {run_dir.name} cannot be read: {exc}")
            continue
        for pattern in archive.patterns:
            for file in run_dir.glob(pattern):
                if not file.is_file():
                    continue
                rel = file.relative_to(root).as_posix()
                try:
                    rel.encode()
                except UnicodeEncodeError:
                    # Neither the database nor a heartbeat could hold it.
                    _warn_once(rel, f"{rel!r} is skipped: its name is not valid UTF-8")
                    continue
                st = file.stat()
                # A file modified very recently may still be being written.
                if st.st_mtime_ns > newest_allowed_ns:
                    if st.st_mtime_ns > now_ns + 3600 * 10**9:
                        _warn_once(rel, f"{rel} waits until its modification time, which lies in the future")
                    continue
                found[rel] = Candidate(rel, run_dir.name, st.st_size, _mtime(st.st_mtime_ns))
    return [found[rel] for rel in sorted(found)]


def unchanged(archive_root: str | Path, candidate: Candidate) -> bool:
    """True if the file is still there with the size and mtime that were scanned."""
    try:
        st = (Path(archive_root) / candidate.path).stat()
    except OSError:
        return False
    return (st.st_size, _mtime(st.st_mtime_ns)) == (candidate.size_bytes, candidate.mtime)


def single_file(file: str | Path, archive_root: str) -> tuple[Candidate, Path]:
    """The candidate for one named file (`poldq file PATH`).

    Returns (candidate, root) where root / candidate.path is the file. If the
    file lies inside the configured archive, root is the archive root.
    Otherwise the folder holding the file is taken as its run.
    """
    file = Path(file).resolve()
    root = Path(archive_root).resolve()
    if root not in file.parents or file.parent == root:
        root = file.parent.parent
    st = file.stat()
    rel = file.relative_to(root).as_posix()
    return Candidate(rel, rel.split("/")[0], st.st_size, _mtime(st.st_mtime_ns)), root
