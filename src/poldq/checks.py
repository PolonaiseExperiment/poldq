"""Intrinsic checks: what can be said about a file from that file alone.

Each check gives a quality (good, warn or bad), the number that was tested
and a human-readable reason. The file's quality is the worst of its checks.

Checks that compare a file with its neighbours or with its run (gaps,
DUR!=, FS!=, RMS against the run median, ...) are NOT here. They are views in
schema.sql, so that they never depend on the order files were processed in.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np

from .config import Checks, Mode
from .metrics import FileMetrics

GOOD, WARN, BAD = "good", "warn", "bad"
_ORDER = {GOOD: 0, WARN: 1, BAD: 2}
# Quality of a file that no check could look at, because the reader does not
# take that kind of file (several channels, NI scaling). Never a check result.
UNKNOWN = "unknown"

# LabVIEW's zero time is 1904-01-01. A start time before this limit means the
# acquisition clock was never set, not that the data is old.
_EARLIEST_START = datetime(2000, 1, 1, tzinfo=timezone.utc)
# Data may end at most this long after the moment the file is processed.
# Later than that, a clock was wrong. Such a file must not get a place in
# time: it would be the newest data (max(t_end)) for as long as its date
# lies ahead, and the "no new file" alert would stay quiet all that while.
# The hour allows for two clocks that disagree a little.
FUTURE_TOLERANCE = timedelta(hours=1)
# Sampling rates outside this range are not a measurement but a broken header.
_FS_RANGE_HZ = (1e-3, 1e9)


@dataclass(frozen=True)
class Check:
    name: str
    quality: str            # good | warn | bad
    value: float | None     # the number that was tested, if any
    detail: str | None      # why it is not good; None when good


@dataclass(frozen=True)
class TimeBase:
    """Sampling rate and start time from the TDMS channel properties."""

    increment_s: float | None   # wf_increment
    fs_hz: float | None         # 1 / wf_increment, rounded to 6 decimals
    t_start: datetime | None    # wf_start_time, UTC
    problem: str | None         # why it is unusable; None when usable
    # True if the only problem is that the data end after the moment of
    # processing. That is judged against a clock, so it can come out
    # differently an hour later; every other problem is in the file for good.
    ahead_of_clock: bool = False

    @property
    def ok(self) -> bool:
        return self.problem is None


def end_time(t_start: datetime, increment_s: float, n_samples: int) -> datetime:
    """When the data of a file end: t_start + n_samples * wf_increment.

    Raises OverflowError if that lies beyond the year 9999.
    """
    return t_start + timedelta(seconds=n_samples * increment_s)


def read_time_base(props: dict, n_samples: int = 0, now: datetime | None = None) -> TimeBase:
    """Extract and sanity-check wf_increment and wf_start_time.

    `n_samples` and `now` (the moment of processing) are needed to see that
    the data do not end in the future. Without `now` that is not checked.
    """
    problems = []

    increment = props.get("wf_increment")
    fs = None
    if isinstance(increment, bool) or not isinstance(increment, (int, float, np.number)):
        problems.append(f"wf_increment missing or not a number ({increment!r})")
        increment = None
    else:
        increment = float(increment)
        if not (math.isfinite(increment) and increment > 0
                and _FS_RANGE_HZ[0] <= 1.0 / increment <= _FS_RANGE_HZ[1]):
            problems.append(f"wf_increment={increment!r} is not a sane sampling interval")
            increment = None
        else:
            # Rounded, because 1 / 2e-5 is 49999.99999999999 in floating
            # point and `fs_hz = 50000` must match in SQL. Six decimals keep
            # every rate that is genuinely odd.
            fs = round(1.0 / increment, 6)

    start = props.get("wf_start_time")
    t_start = None
    ahead = False
    if isinstance(start, np.datetime64):
        # NaT becomes None; a date outside Python's range becomes an int.
        start = start.astype("datetime64[us]").item()
    if isinstance(start, datetime):
        # TDMS times are UTC; nptdms returns them without a time zone.
        t_start = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start
        if t_start < _EARLIEST_START:
            problems.append(f"wf_start_time={t_start.isoformat()} is before 2000 (clock not set)")
            t_start = None
        elif now is not None:
            try:
                # Without a usable increment only the start can be judged.
                end = end_time(t_start, increment or 0.0, n_samples)
            except OverflowError:
                end = None
            if end is None or end > now + FUTURE_TOLERANCE:
                problems.append(
                    f"wf_start_time={t_start.isoformat()} puts the end of the data at "
                    f"{'a date after the year 9999' if end is None else end.isoformat()}, more than "
                    f"{FUTURE_TOLERANCE.total_seconds() / 3600:g} h after the file was processed "
                    f"({now.isoformat(timespec='seconds')}): a clock is wrong")
                t_start = None
                ahead = end is not None
    else:
        problems.append(f"wf_start_time missing or not a time ({props.get('wf_start_time')!r})")

    if problems:
        return TimeBase(increment, fs, t_start, "; ".join(problems),
                        ahead_of_clock=ahead and len(problems) == 1)
    return TimeBase(increment, fs, t_start, None)


def worst(checks: list[Check]) -> str:
    """The file quality: the worst quality among its checks."""
    return max((c.quality for c in checks), key=_ORDER.__getitem__, default=GOOD)


def run(time_base: TimeBase, metrics: FileMetrics, cfg: Checks, modes: tuple[Mode, ...],
        read_problem: str | None = None, read_note: str | None = None) -> list[Check]:
    """All intrinsic checks of a file that was read successfully.

    The same set of checks is returned for every file of the same mode
    settings, so a missing row in table `checks` means "file unreadable" or
    "mode not checked", never "not applicable".

    `read_problem` is what the reader warned about while it read the file
    (for example that the file ends early), None if nothing. The samples it
    returned are then not the whole file, or not to be trusted. `read_note`
    is what is worth knowing about a clean read: the detail of a good
    'readable' check (worker.process_file).
    """
    checks = [Check("readable", BAD if read_problem else GOOD, None, read_problem or read_note)]

    checks.append(Check("time_base", GOOD if time_base.ok else BAD, time_base.fs_hz, time_base.problem))

    n = metrics.n_nonfinite
    bad = n > cfg.max_nonfinite
    checks.append(Check("finite", BAD if bad else GOOD, float(n),
                        f"{n} NaN/Inf samples (limit {cfg.max_nonfinite})" if bad else None))

    n = metrics.n_levels
    bad = n < cfg.min_levels
    checks.append(Check("not_constant", BAD if bad else GOOD, float(n),
                        f"{n} distinct value(s) (need at least {cfg.min_levels})" if bad else None))

    n = metrics.trailing_zeros
    bad = n > cfg.max_trailing_zeros
    checks.append(Check("no_trailing_zeros", BAD if bad else GOOD, float(n),
                        f"{n} exact zeros at the end (limit {cfg.max_trailing_zeros})" if bad else None))

    kurtosis = [row["kurtosis"] for row in metrics.chunks if row["kurtosis"] is not None]
    if kurtosis:
        over = sum(k > cfg.max_chunk_kurtosis for k in kurtosis)
        checks.append(Check(
            "spikes", WARN if over else GOOD, max(kurtosis),
            f"kurtosis up to {max(kurtosis):.1f} in {over} of {len(kurtosis)} chunks "
            f"(limit {cfg.max_chunk_kurtosis})" if over else None))
    else:
        checks.append(Check("spikes", GOOD, None, None))

    for mode in modes:
        if not mode.check_snr or mode.f0_hz is None:     # a mode without f0 is not tracked
            continue
        snr = [row["snr_db"] for row in metrics.modes
               if row["mode"] == mode.name and row["snr_db"] is not None]
        name = f"mode_snr:{mode.name}"
        if not snr:
            # No evidence that the line is there counts as a warning.
            checks.append(Check(name, WARN, None,
                                "line could not be measured (no chunk, or window above fs/2)"))
            continue
        median = statistics.median(snr)
        weak = median < cfg.min_mode_snr_db
        checks.append(Check(name, WARN if weak else GOOD, median,
                            f"median SNR {median:.1f} dB at {mode.f0_hz} Hz "
                            f"(limit {cfg.min_mode_snr_db} dB)" if weak else None))
    return checks
