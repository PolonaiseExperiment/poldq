"""Replay of old data as if the DAQ were writing it now.

The files of a run folder whose data start in [from, from + hours) are
written again, one by one, into a run folder of the archive, with every
sample unchanged and the start time moved by (start - from): the data of
`from` get the time `start`. A file is written once the moved end of its data
has passed, as the DAQ writes a file when it is full, and its modification
time is set to that end. A start in the past writes the files of the past at
once; the rest follow in real time. Each call writes what is due and returns;
a timer calls it again (poldq-replay.timer).

The source is only read. A written file is never written again, so calling
this twice does nothing new, and a file that is being written has a hidden
temporary name that the worker's patterns do not match.

Nothing fails quietly: a source folder that cannot be listed, a window with
no file in it, and a file that cannot be read or written are errors (the
command exits 1, the unit fails), and a file that cannot be read does not
hold back the others. A file with no data (no channel with a start time) is
named in a warning and left out.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .synth import DAQ_TIMEZONE, file_name

log = logging.getLogger(__name__)

# The DAQ's files in a run folder. Other TDMS files there (vibration
# sensors, tests) are not replayed.
SOURCE_DIR = "TDMS"
SOURCE_PATTERN = "TDMS_*.tdms"
NAME_FORMAT = "TDMS_%Y%m%d_%H%M%S.tdms"     # start of the data, DAQ local time
# How far a file's name may be from the start of its data. The name is the
# DAQ's local time, within about a second of wf_start_time; in the hour that
# repeats when the clocks go back it can be an hour off.
NAME_MARGIN = timedelta(hours=2)


class ReplayError(Exception):
    """The replay cannot do (all of) what it was asked. `written` holds the
    files it did write."""

    def __init__(self, message: str, written: list[Path] | None = None):
        super().__init__(message)
        self.written = written or []


@dataclass(frozen=True)
class SourceFile:
    path: Path
    relative_dir: Path        # its folder inside the run folder, e.g. TDMS
    t_start: datetime         # UTC, from wf_start_time
    t_end: datetime           # t_start + samples * wf_increment


def _utc(value: np.datetime64) -> datetime:
    """A TDMS time stamp (UTC, without zone) as an aware datetime."""
    micros = int(value.astype("datetime64[us]").astype(np.int64))
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=micros)


def _near(name: str, t_from: datetime, t_to: datetime) -> bool:
    """Whether a file's name puts its start near [t_from, t_to) (within
    NAME_MARGIN). A name of another form is near: only its data can tell."""
    try:
        named = datetime.strptime(name, NAME_FORMAT).replace(tzinfo=ZoneInfo(DAQ_TIMEZONE))
    except ValueError:
        return True
    return t_from - NAME_MARGIN <= named < t_to + NAME_MARGIN


def _read_metadata(path: Path):
    """The structure of a TDMS file, from its .tdms_index, which is quick, or
    from the file itself if that fails or finds no channel: an index can be
    damaged (all zeros) when the data are not.

    Without nptdms's warnings: it has one for every file whose last segment
    was never closed, and each call of the replay opens every file. The
    warning comes once, when the data are read (_read)."""
    from nptdms import TdmsFile

    before = logging.root.manager.disable
    logging.disable(logging.WARNING)
    try:
        try:
            tdms = TdmsFile.read_metadata(str(path))
            if any(group.channels() for group in tdms.groups()):
                return tdms
        except Exception:
            pass
        with open(path, "rb") as data:
            return TdmsFile.read_metadata(data)
    finally:
        logging.disable(before)


def _read(path: Path):
    """The TDMS file with its samples, from the file alone. (nptdms looks for
    an index beside a path, not beside an open file; one that was copied
    before the file was complete would hide a part of the samples.)"""
    from nptdms import TdmsFile

    with open(path, "rb") as data:
        return TdmsFile.read(data)


def _problem(path: Path, exc: Exception) -> str:
    return f"{path}: {type(exc).__name__}: {exc}"


def sources(run_dir: Path, t_from: datetime, t_to: datetime) -> tuple[list[SourceFile], list[str]]:
    """The DAQ files of run_dir whose data start in [t_from, t_to), in time
    order, and a message for each file near the window that cannot be read.
    Only files near the window are opened. Files without a single channel
    with a start time and an increment are left out, with a warning. A
    folder that cannot be listed raises OSError."""
    folder = run_dir / SOURCE_DIR
    # Listed with iterdir, which raises when it cannot list; glob returns
    # nothing instead (a folder without read permission would look empty).
    names = sorted(p.name for p in folder.iterdir() if fnmatch(p.name, SOURCE_PATTERN))
    found, bad = [], []
    for name in names:
        if not _near(name, t_from, t_to):
            continue
        path = folder / name
        try:
            if path.stat().st_size == 0:
                log.warning("not replayed: %s is empty", path)
                continue
            channels = [c for g in _read_metadata(path).groups() for c in g.channels()]
            props = channels[0].properties if len(channels) == 1 else {}
            if "wf_start_time" not in props or not props.get("wf_increment"):
                log.warning("not replayed: %s has no channel with a start time and an increment "
                            "(%d channels)", path, len(channels))
                continue
            t_start = _utc(props["wf_start_time"])
            t_end = t_start + timedelta(seconds=len(channels[0]) * float(props["wf_increment"]))
        except Exception as exc:        # any damage to a file: name it, go on with the others
            bad.append(_problem(path, exc))
            continue
        if t_from <= t_start < t_to:
            found.append(SourceFile(path, Path(SOURCE_DIR), t_start, t_end))
    return sorted(found, key=lambda s: s.t_start), bad


def _write(source: SourceFile, target: Path, shift: timedelta) -> None:
    """Copy source to target with its start time moved by shift: same
    groups, channels, properties and samples, in one segment."""
    from nptdms import ChannelObject, GroupObject, RootObject, TdmsWriter

    tdms = _read(source.path)
    root = dict(tdms.properties)
    root["name"] = target.stem
    root["poldq_replay_of"] = source.path.name
    objects = [RootObject(properties=root)]
    for group in tdms.groups():
        objects.append(GroupObject(group.name, properties=dict(group.properties)))
        for channel in group.channels():
            props = dict(channel.properties)
            props["wf_start_time"] = np.datetime64(
                (source.t_start + shift).astimezone(timezone.utc).replace(tzinfo=None), "us")
            objects.append(ChannelObject(group.name, channel.name, channel[:], properties=props))
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.part")
    try:
        with open(partial, "wb") as out:
            with TdmsWriter(out) as writer:
                writer.write_segment(objects)
            out.flush()
            # On disk before it gets its name: a written file is never
            # written again, so it must not be left short by a power cut.
            os.fsync(out.fileno())
        end = (source.t_end + shift).timestamp()
        os.utime(partial, (end, end))
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def replay(source_dir: str | Path, archive_root: str | Path, run: str, t_from: datetime,
           hours: float, start: datetime, now: datetime | None = None) -> list[Path]:
    """Write the files that are due and not written yet; return their paths.
    Raises ReplayError, after writing what it can, if the window has no file
    or a file could not be read or written."""
    now = now or datetime.now(timezone.utc)
    shift = start - t_from
    t_to = t_from + timedelta(hours=hours)
    run_dir = Path(archive_root) / run
    found, bad = sources(Path(source_dir), t_from, t_to)
    if not found and not bad:
        raise ReplayError(f"no file of {Path(source_dir) / SOURCE_DIR} starts between "
                          f"{t_from.isoformat()} and {t_to.isoformat()}")
    written = []
    for source in found:
        if source.t_end + shift > now:
            break                       # in time order: the rest are not due either
        target = run_dir / source.relative_dir / file_name(source.t_start + shift)
        if target.exists():
            continue
        try:
            _write(source, target, shift)
        except Exception as exc:        # name it, go on with the next file
            bad.append(_problem(source.path, exc))
            continue
        written.append(target)
    for message in bad:
        log.error("cannot replay %s", message)
    if bad:
        raise ReplayError(f"{len(bad)} file(s) could not be replayed; the first: {bad[0]}", written)
    return written
