"""Synthetic archive for tests and demos, and a live mock of the DAQ.

Writes TDMS files that look like the real ones to the worker: one float64
channel "Group/Channel", samples on a 16-bit ADC grid, properties
wf_increment and wf_start_time (UTC) as nptdms returns them for real files,
upstream file names, and a rollover gap of about 0.6 s between files.

write_archive: the same arguments always give the same files, byte for byte.
write_mock: one new file whose data end now, as the DAQ would write it.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

# ADC: 16 bit over +/-10 V, read out through a calibration (gain and offset)
# as an NI card does. Because of the calibration the volts are close to, but
# not exactly on, multiples of a round number.
ADC_BITS = 16
ADC_STEP_V = 20.0 / 2 ** ADC_BITS
ADC_GAIN = 1.000213
ADC_OFFSET_V = 1.7e-5

NOISE_V = 0.005  # broadband noise, RMS
# Three lines: their frequencies (Hz) with an amplitude each (V).
LINES = ((41.3125, 0.10), (64.1875, 0.20), (89.5625, 0.05))

ROLLOVER_GAP_S = 0.6   # normal gap between consecutive files
PAUSE_GAP_S = 300.0    # gap before a "pause" file: starts a new segment
FIRST_START = datetime(2026, 4, 1, 8, 0, 0, 250000, tzinfo=timezone.utc)
# Real file names carry the lab's local time at the start of the data, not
# UTC (TDMS_20260401_100000 starts at 08:00:00 UTC). Keeping that here stops
# anyone trusting the name.
DAQ_TIMEZONE = "Europe/Berlin"

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

BAD_CASES = ("constant", "trailing_zeros", "short", "pause", "spiky")
# A pause is a gap before a file. A file whose data end now cannot make one
# (stop the mock for a while instead), so the mock leaves it out.
MOCK_BAD_CASES = tuple(kind for kind in BAD_CASES if kind != "pause")


@dataclass(frozen=True)
class SynthFile:
    path: Path
    kind: str  # "good" or one of BAD_CASES


def _to_adc(volts: np.ndarray) -> np.ndarray:
    """What the ADC and its calibration make of an analogue voltage."""
    codes = np.clip(np.round(volts / ADC_STEP_V), -2 ** (ADC_BITS - 1), 2 ** (ADC_BITS - 1) - 1)
    return codes * (ADC_STEP_V * ADC_GAIN) + ADC_OFFSET_V


def _signal(rng: np.random.Generator, n: int, fs: float, t0_s: float) -> np.ndarray:
    """Noise plus the mode lines; t0_s keeps the lines in phase across files."""
    out = np.empty(n)
    block = 1 << 20  # work in blocks: a production-size file has 30 million samples
    for start in range(0, n, block):
        stop = min(n, start + block)
        t = t0_s + np.arange(start, stop) / fs
        x = rng.normal(0.0, NOISE_V, stop - start)
        for f_hz, amplitude in LINES:
            if f_hz < fs / 2:
                x += amplitude * np.sin(2 * np.pi * f_hz * t)
        out[start:stop] = _to_adc(x)
    return out


def file_name(t_start: datetime) -> str:
    """The DAQ's name of a file whose data start at t_start."""
    return t_start.astimezone(ZoneInfo(DAQ_TIMEZONE)).strftime("TDMS_%Y%m%d_%H%M%S.tdms")


def _samples(kind: str, rng: np.random.Generator, n: int, fs: float, t_start: datetime) -> np.ndarray:
    """The samples of one file of this kind ("short" and "pause" are made by
    the caller, through n and t_start)."""
    data = _signal(rng, n, fs, (t_start - FIRST_START).total_seconds())
    if kind == "constant":
        data[:] = _to_adc(np.array([1.25]))[0]
    elif kind == "trailing_zeros":
        data[n - n // 4:] = 0.0
    elif kind == "spiky":
        every = round(2 * fs)
        data[every // 2::every] = _to_adc(np.array([9.0]))[0]
    return data


def _n_samples(seconds: float, fs: float) -> int:
    """The number of samples of a file this long."""
    n = round(seconds * fs)
    if seconds < 1 or n < 2:
        raise ValueError("files must be at least one second long (the name has one-second resolution)")
    return n


def _write_tdms(path: Path, data: np.ndarray, fs: float, t_start: datetime) -> datetime:
    """Write one file and return the end of its data, which is also its
    modification time: a real file was last written when its acquisition
    ended. (So the worker's skip_recent_minutes does not hide old files.)"""
    from nptdms import ChannelObject, TdmsWriter

    properties = {
        "wf_start_time": np.datetime64(t_start.astimezone(timezone.utc).replace(tzinfo=None), "us"),
        "wf_start_offset": 0.0,
        "wf_increment": 1.0 / fs,
        "wf_samples": data.size,
        "NI_ChannelName": "Dev1/ai0",
        "unit_string": "Volts",
    }
    with TdmsWriter(str(path)) as writer:
        writer.write_segment([ChannelObject("Group", "Channel", data, properties=properties)])
    t_end = t_start + timedelta(seconds=data.size / fs)
    mtime_ns = (t_end - _EPOCH) // timedelta(microseconds=1) * 1000
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return t_end


def write_archive(outdir: str | Path, run: str = "Run99_synthetic", files: int = 6,
                  seconds: float = 60.0, fs: float = 5000.0,
                  bad: tuple[str, ...] = (), seed: int = 0) -> list[SynthFile]:
    """Write `files` TDMS files to outdir/run and return them in time order.

    The first file is always good. The bad cases are applied, in the order
    given, to the files after it (one case per file):

      constant        every sample has the same value
      trailing_zeros  the last quarter of the file is exactly 0.0
      short           half as many samples as the others
      pause           starts 5 minutes after the previous file ended
      spiky           one sample every 2 seconds is replaced by a 9 V spike
    """
    unknown = set(bad) - set(BAD_CASES)
    if unknown:
        raise ValueError(f"unknown bad case(s) {sorted(unknown)}; choose from {', '.join(BAD_CASES)}")
    if files <= len(bad):
        raise ValueError(f"{len(bad)} bad cases need at least {len(bad) + 1} files")
    n_normal = _n_samples(seconds, fs)

    run_dir = Path(outdir) / run
    run_dir.mkdir(parents=True, exist_ok=True)
    kinds = ["good"] + list(bad) + ["good"] * (files - 1 - len(bad))

    written = []
    t_start = FIRST_START
    for index, kind in enumerate(kinds):
        rng = np.random.default_rng([seed, index])
        if kind == "pause":
            t_start += timedelta(seconds=PAUSE_GAP_S - ROLLOVER_GAP_S)
        n = n_normal // 2 if kind == "short" else n_normal
        path = run_dir / file_name(t_start)
        t_end = _write_tdms(path, _samples(kind, rng, n, fs, t_start), fs, t_start)
        written.append(SynthFile(path, kind))

        jitter = float(rng.uniform(-0.05, 0.05))
        t_start = t_end + timedelta(seconds=ROLLOVER_GAP_S + jitter)
    return written


def write_mock(outdir: str | Path, run: str = "RunMock", minutes: float = 10.0, fs: float = 5000.0,
               bad_every: int = 0, seed: int = 0, now: datetime | None = None) -> SynthFile:
    """Write one new file to outdir/run whose data end `now` (default: the
    present moment), as the DAQ does at the end of each file.

    With bad_every = N > 0 every Nth file of the run folder is bad, of the
    kinds in MOCK_BAD_CASES in turn. The file appears at once and whole: it
    is written under a hidden name that the worker does not look at, then
    renamed.

    The name of the start can be taken: when the clocks go back, the local
    times of one hour come round again, and so do the names of the files
    that start in it. The data then start one second later, or as many as
    it takes, and the file is that much shorter. A file is never replaced.
    """
    n = _n_samples(minutes * 60, fs)
    if bad_every < 0:
        raise ValueError("bad_every cannot be negative")
    run_dir = Path(outdir) / run
    run_dir.mkdir(parents=True, exist_ok=True)
    number = sum(1 for _ in run_dir.glob("*.tdms")) + 1        # of this file in the run, from 1
    kind = "good"
    if bad_every and number % bad_every == 0:
        kind = MOCK_BAD_CASES[(number // bad_every - 1) % len(MOCK_BAD_CASES)]
    if kind == "short":
        n //= 2
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    second = math.ceil(fs)      # samples: leaving them out moves the start by a second or more
    t_start = end - timedelta(seconds=n / fs)
    path = run_dir / file_name(t_start)
    while path.exists() and n - second >= second:      # at least a second of data is left
        n -= second
        t_start = end - timedelta(seconds=n / fs)
        path = run_dir / file_name(t_start)
    if path.exists():
        raise FileExistsError(f"{path} exists already: a file a second is the most the names allow")
    hidden = run_dir / f".{path.name}.part"
    try:
        _write_tdms(hidden, _samples(kind, np.random.default_rng([seed, number]), n, fs, t_start),
                    fs, t_start)
        hidden.rename(path)        # keeps the modification time
    finally:
        hidden.unlink(missing_ok=True)
    return SynthFile(path, kind)
