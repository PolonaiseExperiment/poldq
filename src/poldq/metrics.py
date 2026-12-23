"""Data-quality numbers for one file. Pure functions of the sample array.

Everything here is computed from (samples, fs, t_start, config) and returns
plain Python numbers, with None where a number does not exist (for example
the kurtosis of a constant chunk). Nothing here touches files or databases.

PSD convention, used everywhere: one-sided, in V^2/Hz, corrected for the
window, so that the integral of the PSD over frequency equals the variance
of the signal (Parseval). tests/test_metrics.py proves this.

A production file holds 30 million samples (240 MB), so the code works on one
chunk or one Welch segment at a time and avoids full-size temporaries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import NamedTuple

import numpy as np
import scipy.fft
from scipy.ndimage import median_filter
from scipy.signal import get_window

from .config import Metrics, Mode


@dataclass(frozen=True)
class FileMetrics:
    """All metrics of one file.

    The row lists use the column names of schema.sql (without `path`),
    so the worker can store them without translating names.
    """

    # whole-file statistics (columns of table `files`)
    n_samples: int
    mean: float | None
    std: float | None
    rms: float | None
    min: float | None
    max: float | None
    n_levels: int
    adc_step: float | None
    effective_bits: float | None
    n_nonfinite: int
    trailing_zeros: int
    # one entry per chunk
    chunks: list[dict]        # t, rms, p2p, kurtosis, the readout (readout()), pt_power_v2
    modes: list[dict]         # t, mode, freq_hz, psd_peak, snr_db, line_power_v2, noise_v2_hz,
                              # drive_v2_per_s, step_noise_v2_per_s
    spectrogram: list[dict]   # t, psd_db (one value per band, None = no data)
    # whole-file Welch PSD, reduced
    spectrum_freq_hz: list[float]
    spectrum_psd: list[float | None]
    # strongest narrow lines of the whole-file PSD; none if that averages
    # fewer than MIN_LINE_SEGMENTS segments
    lines: list[dict]         # rank, f_hz, snr_db
    # one entry per chunk and band of metrics.band_edges_hz
    bands: list[dict] = field(default_factory=list)   # t, f_lo, f_hi, power_v2
    # the mean chunk periodogram from 0 Hz to LOW_SPECTRUM_HZ, at every bin
    spectrum_low_df_hz: float | None = None
    spectrum_low_psd: list[float | None] = field(default_factory=list)
    # the spectrum at full resolution, one entry per hertz (fine_spectrum())
    fine: list[dict] = field(default_factory=list)    # hz, f_hz, df_hz, stretches, db


def _num(value) -> float | None:
    """A Python float, or None for NaN and infinity."""
    value = float(value)
    return value if math.isfinite(value) else None


# -- spectra -------------------------------------------------------------------

def periodogram(segment: np.ndarray, fs: float, window: np.ndarray) -> np.ndarray:
    """One-sided PSD in V^2/Hz of one segment, after removing its mean.

    The frequencies are np.fft.rfftfreq(segment.size, 1 / fs).
    """
    return _periodogram(segment, fs, window)[0]


def _periodogram(segment: np.ndarray, fs: float, window: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """periodogram(), and the complex spectrum it was made from."""
    if segment.min() == segment.max():
        # A constant segment has exactly zero power. Computing it would give
        # the rounding residue of the mean subtraction instead.
        return np.zeros(segment.size // 2 + 1), np.zeros(segment.size // 2 + 1, dtype=complex)
    spectrum = np.fft.rfft((segment - segment.mean()) * window)
    # Dividing by fs * sum(window^2) makes this a density and undoes the power
    # the window removed.
    psd = (spectrum.real ** 2 + spectrum.imag ** 2) / (fs * np.dot(window, window))
    # One-sided: the power of each negative frequency is added to its positive
    # partner. DC and (for an even length) the Nyquist bin have no partner.
    last = -1 if segment.size % 2 == 0 else None
    psd[1:last] *= 2.0
    return psd, spectrum


def welch(samples: np.ndarray, fs: float, segment_s: float) -> tuple[np.ndarray, np.ndarray, int]:
    """Whole-file Welch PSD: Hann window, half-overlapping segments, mean
    removed per segment. Returns the frequencies, the PSD and the number of
    segments averaged; segments containing NaN or infinity are left out.

    Same result as scipy.signal.welch(samples, fs, nperseg=...), but one
    segment at a time: scipy builds an array of all segments at once, which
    for a production file costs more than a gigabyte.
    """
    n = samples.size
    nperseg = min(n, max(1, round(segment_s * fs)))
    freqs = np.fft.rfftfreq(nperseg, 1.0 / fs) if nperseg else np.zeros(0)
    total = np.zeros(freqs.size)
    used = 0
    if nperseg:
        window = get_window("hann", nperseg)
        step = nperseg - nperseg // 2
        for start in range(0, n - nperseg + 1, step):
            segment = samples[start:start + nperseg]
            if np.isfinite(segment).all():
                total += periodogram(segment, fs, window)
                used += 1
    if used == 0:
        return np.zeros(0), np.zeros(0), 0
    return freqs, total / used, used


def band_means(freqs: np.ndarray, values: np.ndarray, edges: np.ndarray) -> np.ndarray:
    """Mean of `values` over the frequency bins inside each band.

    Band i is edges[i] <= f < edges[i + 1]. A band containing no bin gives NaN.
    """
    n_bands = len(edges) - 1
    band = np.searchsorted(edges, freqs, side="right") - 1
    inside = (band >= 0) & (band < n_bands)
    count = np.bincount(band[inside], minlength=n_bands)
    total = np.bincount(band[inside], weights=values[inside], minlength=n_bands)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(count > 0, total / count, np.nan)


def reduce_spectrum(freqs: np.ndarray, psd: np.ndarray,
                    points: int) -> tuple[list[float], list[float | None]]:
    """Thin a PSD to at most `points` log-spaced points.

    The bins falling into one log-spaced band are averaged (both frequency
    and PSD); bands with no bin are dropped. The DC bin is dropped because it
    has no place on a logarithmic axis.

    The frequencies returned depend only on `freqs` and `points`, never on
    the PSD: files with the same sampling rate and settings get the very
    same list, and dashboards join their spectra on it. A PSD value that is
    not a number (the samples were too large to square) is None.
    """
    freqs, psd = freqs[1:], psd[1:]
    if freqs.size == 0:
        return [], []
    edges = np.geomspace(freqs[0], freqs[-1], points + 1)
    edges[-1] = np.inf  # so that the last bin (Nyquist) is counted too
    mean_f = band_means(freqs, freqs, edges)
    mean_psd = band_means(freqs, psd, edges)
    keep = np.isfinite(mean_f)
    return mean_f[keep].tolist(), [_num(v) for v in mean_psd[keep]]


def band_edges(cfg: Metrics) -> np.ndarray:
    """Edges of the spectrogram bands: spectrogram_bands + 1 log-spaced values.

    The grid is fixed by the configuration and does not depend on a file's
    sampling rate. This function is the ONLY place the grid is defined:
    band_rows() fills table `spectrogram_bands` from it and the per-chunk
    spectrogram uses it, so the two cannot disagree.
    """
    return np.geomspace(cfg.spectrogram_f_min, cfg.spectrogram_f_max, cfg.spectrogram_bands + 1)


def band_rows(cfg: Metrics) -> list[dict]:
    """Rows for table `spectrogram_bands` (band is 1-based)."""
    edges = band_edges(cfg)
    return [{"band": i + 1, "f_lo": float(edges[i]), "f_hi": float(edges[i + 1])}
            for i in range(len(edges) - 1)]


# -- whole-file statistics -------------------------------------------------------

def count_trailing_zeros(samples: np.ndarray) -> int:
    """Number of exact zeros at the end of the array.

    An aborted acquisition leaves a zero-filled tail. Searching backwards in
    blocks avoids a full-size temporary.
    """
    block = 1 << 16
    stop = samples.size
    while stop > 0:
        start = max(0, stop - block)
        nonzero = np.flatnonzero(samples[start:stop])
        if nonzero.size:
            return samples.size - (start + int(nonzero[-1]) + 1)
        stop = start
    return samples.size


def file_stats(samples: np.ndarray) -> dict:
    """Whole-file statistics, keyed by the column names of table `files`."""
    n = samples.size
    # np.unique is the one expensive full pass we allow ourselves: the levels
    # give min, max, the ADC step and the number of levels in one go.
    levels = np.unique(samples)
    levels = levels[np.isfinite(levels)]
    stats = {
        "n_samples": int(n),
        "mean": None, "std": None, "rms": None, "min": None, "max": None,
        "n_levels": int(levels.size),
        "adc_step": None,
        "effective_bits": None,
        "n_nonfinite": int(n - np.count_nonzero(np.isfinite(samples))),
        "trailing_zeros": count_trailing_zeros(samples),
    }
    if n == 0:
        return stats
    # With NaN or infinity in the data these three are not numbers and are
    # stored as NULL; min and max below are over the finite values.
    with np.errstate(invalid="ignore", over="ignore"):
        stats["mean"] = _num(samples.mean())
        stats["std"] = _num(samples.std())
        stats["rms"] = _num(math.sqrt(np.dot(samples, samples) / n))
    if levels.size >= 1:
        stats["min"] = float(levels[0])
        stats["max"] = float(levels[-1])
        stats["effective_bits"] = 0.0  # a single level carries no information
    if levels.size >= 2:
        step = float(np.diff(levels).min())
        stats["adc_step"] = step
        stats["effective_bits"] = _num(math.log2((levels[-1] - levels[0]) / step + 1.0))
    return stats


# -- time-resolved metrics ---------------------------------------------------------

def chunk_bounds(n_samples: int, chunk_len: int) -> list[tuple[int, int]]:
    """(start, stop) sample indices of the chunks of a file.

    A final partial chunk is kept only if it is at least half a chunk long:
    a shorter one has too coarse a frequency resolution to compare with the
    others.
    """
    bounds = [(start, start + chunk_len) for start in range(0, n_samples - chunk_len + 1, chunk_len)]
    rest = n_samples % chunk_len
    if 2 * rest >= chunk_len:
        bounds.append((n_samples - rest, n_samples))
    return bounds


def hann_peak_offset(left: float, peak: float, right: float) -> float:
    """Where a line lies between FFT bins: its distance from the centre of
    the strongest bin, in bins (-0.5 to 0.5), from the PSD of that bin and of
    its two neighbours.

    Only for the Hann window. There the amplitudes of the strongest bin and
    of its larger neighbour have the ratio r = (1 + d) / (2 - d) for a steady
    line d bins off centre, so d = (2 r - 1) / (r + 1) exactly (Grandke 1983).
    A ratio below 1/2 cannot come from a line (it is noise) and gives 0.
    """
    ratio = math.sqrt(max(left, right) / peak)
    offset = min(0.5, max(0.0, (2.0 * ratio - 1.0) / (ratio + 1.0)))
    return offset if right >= left else -offset


# Half the width of the Hann window's main lobe, in bins. A steady line puts
# all but about 0.05 % of its power into the 5 bins around its strongest bin,
# wherever it falls between two bins.
LINE_HALF_BINS = 2


def line_power(psd: np.ndarray, k: int, df: float) -> float | None:
    """Mean square (V^2) of the line whose strongest bin is k: the PSD of
    bins k-2 .. k+2 times the bin width. For a sine of amplitude A that is
    A^2/2, wherever the sine falls between the bins (no scalloping loss). It
    includes the noise in those 5 bins, so it is not smaller than 5 df times
    the noise floor. None next to the DC or the Nyquist bin.

    `psd` must come from a Hann window and be one-sided, with its integral
    equal to the variance (periodogram()).
    """
    if k - LINE_HALF_BINS < 1 or k + LINE_HALF_BINS > psd.size - 2:
        return None
    return float(psd[k - LINE_HALF_BINS:k + LINE_HALF_BINS + 1].sum() * df)


# The detection noise of a mode is measured in a ring from 2 to 6 half widths
# of its window below and above f0. Nearer, the mode's own motion under the
# force noise (its PSD falls as 1/df^2 from the line) can be larger than the
# detection noise.
NOISE_RING = (2.0, 6.0)


def detection_noise(psd: np.ndarray, df: float, f0_hz: float, half_width_hz: float) -> float | None:
    """The mean PSD (V^2/Hz) of the noise in the ring NOISE_RING around f0.
    Each side gives the median of its bins over ln 2 (the median of one
    periodogram of noise is ln 2 of its mean, and a few other lines hardly
    move it); the smaller side counts, so that a side crowded with lines
    (mains, a cooler) does not. For noise alone that reads about 8 % low in
    power. A side of fewer than 10 bins (at DC or Nyquist) does not count;
    None if neither has them."""
    near, far = (h * half_width_hz for h in NOISE_RING)
    sides = (psd[max(1, _first_bin(f0_hz - far, df)):_first_bin(f0_hz - near, df)],
             psd[_first_bin(f0_hz + near, df):min(psd.size - 1, _first_bin(f0_hz + far, df))])
    medians = [float(np.median(side)) for side in sides if side.size >= 10]
    return min(medians) / math.log(2.0) if medians else None


def _mode_row(freqs: np.ndarray, psd: np.ndarray, f0_hz: float, half_width_hz: float) -> dict:
    """The line inside f0 +/- half_width: its frequency, the PSD of the
    strongest bin, how far that stands above the median of the window, the
    line's power (line_power()), and the detection noise near it
    (detection_noise()).

    `psd` must come from a Hann window. The frequency is read between the
    bins (see hann_peak_offset): the bins of a 60 s chunk are 17 mHz apart,
    and the lines move by less than that.
    """
    lo = np.searchsorted(freqs, f0_hz - half_width_hz, side="left")
    hi = np.searchsorted(freqs, f0_hz + half_width_hz, side="right")
    row = dict.fromkeys(("freq_hz", "psd_peak", "snr_db", "line_power_v2", "noise_v2_hz"))
    if hi <= lo:  # window above fs/2, or narrower than one bin
        return row
    window = psd[lo:hi]
    peak = int(np.argmax(window))
    floor = float(np.median(window))
    if floor > 0.0:
        k = lo + peak
        freq = float(freqs[k])
        # Not next to the DC or the Nyquist bin, which are scaled differently,
        # and only if the bin is a peak: at the edge of the window the
        # neighbour outside it can be the stronger one.
        if 1 < k < psd.size - 2 and psd[k - 1] <= psd[k] >= psd[k + 1]:
            offset = hann_peak_offset(float(psd[k - 1]), float(psd[k]), float(psd[k + 1]))
            freq += offset * float(freqs[1] - freqs[0])
        # The search window is the limit for the refined value too.
        row["freq_hz"] = float(min(max(freq, f0_hz - half_width_hz), f0_hz + half_width_hz))
        row["psd_peak"] = float(window[peak])
        row["snr_db"] = _num(10.0 * math.log10(window[peak] / floor))
        row["line_power_v2"] = line_power(psd, k, float(freqs[1] - freqs[0]))
        row["noise_v2_hz"] = detection_noise(psd, float(freqs[1] - freqs[0]), f0_hz, half_width_hz)
    return row


# Two neighbouring chunks, each weighted with a Hann window, see a random force
# for this fraction of the chunk length: the integral of the squared overlap,
# 2 (1/3 + 1/(2 pi^2) + 1/(8 pi^2)), for a line at the centre of a bin. For a
# line d bins off the centre it is longer by the factor 1 + d^2/3 (within
# 0.5 % up to |d| = 0.6; at 0.5 it is 8 %).
STEP_TIME = 2.0 * (1.0 / 3.0 + 5.0 / (8.0 * math.pi ** 2))
# The equivalent noise bandwidth of the Hann window, in bins.
HANN_ENBW = 1.5
# The steps of a thermal motion are spread like an exponential distribution:
# one in 500 is larger than this many times their median.
KICK = 9.0
# A chunk whose line stands less than this above the median of its window
# (snr_db) has no step: there the strongest bin can be noise, and a step to
# or from it reads about 8 times the detection noise's part of a step, for
# any force. From 15 dB on the steps were right in simulations (pure noise
# never reached 12 dB).
MIN_STEP_SNR_DB = 15.0


class Line(NamedTuple):
    """The line of a tracked mode in the windowed FFT of one chunk."""

    k: int                       # the strongest bin
    value: complex               # the spectrum there, divided by the sum of the window
    f_bins: float                # the line's frequency, in bins
    power_v2: float
    noise_v2_hz: float | None    # the detection noise (detection_noise())


class Step(NamedTuple):
    """The step of a mode's motion into one chunk, per second (V^2/s)."""

    drive_v2_per_s: float        # without the part of the detection noise; can be below zero
    noise_v2_per_s: float        # the part of the detection noise, taken off drive_v2_per_s


def drive_rates(lines: list[Line | None], chunk_s: float) -> list[Step | None]:
    """How fast a force pushes a mode about, for each chunk (V^2/s): the mean
    square of the sine that has to be added to the motion of the chunk before
    to give this one, per second, without what the detection noise adds to
    the two (Step.drive_v2_per_s), and that part of the noise on its own
    (Step.noise_v2_per_s): a median of the steps must be taken before the
    noise is taken off. None for the first chunk and next to a chunk without
    the line. Noise can leave a value below zero; averages need those too.

    Between two chunks a free oscillator only turns its phase by a fixed
    angle; what is left after taking that out is the work of the force on it.
    So this measures the force noise within minutes, while the amplitude
    remembers the past for a ring-down time, which is hours for Q ~ 1e6. View
    mode_temperature turns it into N^2/Hz. (The decay of the motion is in it
    too: it counts for a mode that rings down within minutes, or that swings
    far above its equilibrium.)

    `lines` has one entry per full-length chunk, in time order without a gap.
    A line is narrower than a bin, and one frequency (the mean, weighted with
    the power) serves the whole file. The mean turn of the phase per chunk is
    fitted, which takes one of the 2 n degrees of freedom of n steps. A kick
    turns the phase by itself, so the fit is made again without the steps
    above KICK times the median: else one kick would raise every step of the
    file.
    """
    rates: list[Step | None] = [None] * len(lines)
    found = [line for line in lines if line is not None]
    total = sum(line.power_v2 for line in found)
    if not total > 0.0:
        return rates
    centre = sum(line.f_bins * line.power_v2 for line in found) / total
    motion, noise, offset = [], [], []   # per chunk: complex amplitude (peak, V), noise power in it (V^2), d
    for line in lines:
        if line is None:
            motion.append(None)
            noise.append(None)
            offset.append(None)
            continue
        d = min(1.0, max(-1.0, centre - line.k))
        offset.append(d)
        # The Hann window's response d bins off centre, as a fraction of its sum.
        gain = np.sinc(d) / (1.0 - d * d) if abs(d) < 1.0 else 0.5
        motion.append(2.0 * line.value / gain * np.exp(-1j * np.pi * d))
        noise.append(None if line.noise_v2_hz is None else line.noise_v2_hz * HANN_ENBW / chunk_s / gain ** 2)
    pairs = [i for i in range(1, len(lines)) if lines[i] is not None and lines[i - 1] is not None]
    if len(pairs) < 2:
        return rates
    fitted = pairs
    for _ in range(3):
        turn = sum(motion[i] * np.conj(motion[i - 1]) for i in fitted)
        if turn == 0:
            return rates
        turn /= abs(turn)
        steps = {i: abs(motion[i] * np.conj(turn) - motion[i - 1]) ** 2 / 2.0 for i in pairs}
        usual = float(np.median(list(steps.values())))
        fitted = [i for i in pairs if steps[i] <= KICK * usual]
    unbiased = 2 * len(pairs) / (2 * len(pairs) - 1)
    for i in pairs:
        if noise[i] is not None and noise[i - 1] is not None:
            # Each chunk gives half of the step time, longer for a line off the centre of its bin.
            seconds = STEP_TIME * chunk_s * (1.0 + (offset[i] ** 2 + offset[i - 1] ** 2) / 6.0)
            net = _num((steps[i] * unbiased - noise[i] - noise[i - 1]) / seconds)
            part = _num((noise[i] + noise[i - 1]) / seconds)
            rates[i] = None if net is None or part is None else Step(net, part)
    return rates


# -- the readout ---------------------------------------------------------------------

# Jumps of the readout (a flux jump, or a reset of the flux-locked loop) are
# abrupt steps of its output. One flux quantum is a few tenths of a volt at
# the usual gains, and the readout's filters spread a step over a few tenths
# of a millisecond. The steps are looked for in the third difference of the
# signal at the lag L = JUMP_LAG_S (at least one sample),
#     td[i] = y[i+3L] - 3 y[i+2L] + 3 y[i+L] - y[i].
# An instant step of height h shows in td as the lobes h, -2h, h. A sine of
# frequency f passes only with the factor (2 sin(pi f L / fs))^3, so a strong
# mode line at some tens of hertz shrinks several hundred times and cannot
# hide a step, and a slow drift or a mode that grows smoothly leaves almost
# nothing. Not shorter: over 0.1 ms only a part of a smoothed step shows.
JUMP_LAG_S = 5e-4
# y is the running median of 3 neighbouring samples. A one-sample spike cannot
# be a step of the readout, which needs a few tenths of a millisecond to rise,
# and it would weigh three times its height in td. The median removes it and
# leaves a monotone rise as it is.
#
# A jump is |td| above JUMP_SIGMAS times the usual spread of td, so that the
# noise and what is left of the lines do not count. The spread is half the
# distance between the 16th and 84th percentiles of td: one standard deviation
# for Gaussian noise, and not inflated by the jumps themselves.
JUMP_SIGMAS = 30.0
# The threshold is at least 2 x metrics.jump_min_v: an instant step of more
# than jump_min_v counts, and a step smoothed over a few tenths of a
# millisecond needs to be a little higher. It is at most JUMP_CAP_V (volts):
# a readout that resets a hundred times a second raises the spread of its own
# td, and with a threshold from the spread alone it would count nothing. With
# the cap a step of more than about half a volt always counts, and such a
# readout reads as thousands of jumps a minute: it is not in lock.
JUMP_CAP_V = 1.0
# Samples above the threshold no farther apart than this form one run. One
# step keeps |td| above it for three lags (1.5 ms; a little more if the
# readout smooths it), and what follows within JUMP_MERGE_S belongs to it. A
# longer run holds more than one jump: it counts one for every three lags
# plus JUMP_MERGE_S (3.5 ms) it lasts. So steps less than about 2 ms apart
# are one jump, and a readout that resets or oscillates all the time, above
# the threshold the whole minute, counts about 17000: it is not in lock.
JUMP_MERGE_S = 2e-3
# The spread is taken from every JUMP_SPREAD_STRIDE-th value of td: nearly
# the same number, for a fraction of the work.
JUMP_SPREAD_STRIDE = 16


def readout(segment: np.ndarray, fs: float, jump_min_v: float) -> dict:
    """What the samples say about the readout itself (columns of table `chunks`).

    min and max (V); max_step_v, the largest change of the samples over
    JUMP_LAG_S (0.5 ms, at least one sample); n_jumps, the number of jumps
    (see JUMP_LAG_S to JUMP_MERGE_S); flat_s, the longest run of identical
    samples in seconds. A working readout always shows some noise, so a long
    flat run means the output is stuck, for example at a rail after the loop
    lost lock.

    The segment must be finite and not empty. max_step_v is None if it is not
    longer than the lag, n_jumps if it is not longer than three lags. A jump
    that falls exactly on the border between two chunks is not seen, and one
    less than a lag from either end of the segment shows only one lobe in td,
    so it counts only from twice the height.
    """
    n = segment.size
    row = {"min": float(segment.min()), "max": float(segment.max()),
           "max_step_v": None, "n_jumps": None, "flat_s": None}
    # Runs of identical samples end where the next sample differs.
    ends = np.flatnonzero(segment[1:] != segment[:-1])
    longest = int(np.diff(ends, prepend=-1, append=n - 1).max()) if ends.size else n
    row["flat_s"] = longest / fs
    lag = max(1, round(JUMP_LAG_S * fs))
    if n <= lag:
        return row
    work = segment[lag:] - segment[:-lag]
    row["max_step_v"] = float(max(work.max(), -work.min()))
    if n <= 3 * lag:
        return row
    # mode "nearest" keeps the first and the last sample as they are
    y = median_filter(segment, size=3, mode="nearest")
    # td in place, with `work` as the second buffer: a chunk has millions of samples
    td = np.multiply(y[2 * lag:-lag], 3.0)
    np.subtract(y[3 * lag:], td, out=td)
    td += np.multiply(y[lag:-2 * lag], 3.0, out=work[:td.size])
    td -= y[:-3 * lag]
    q16, q84 = np.percentile(td[::JUMP_SPREAD_STRIDE], [16.0, 84.0])
    threshold = min(max(JUMP_SIGMAS * float(q84 - q16) / 2.0, 2.0 * jump_min_v), JUMP_CAP_V)
    above = np.flatnonzero(np.abs(td, out=td) > threshold)
    # the first and the last sample of each run (none without samples above)
    gap = round(JUMP_MERGE_S * fs)
    cut = np.flatnonzero(np.diff(above) > gap)
    first, last = np.r_[above[:1], above[cut + 1]], np.r_[above[cut], above[-1:]]
    row["n_jumps"] = int(np.sum(1 + (last - first) // (3 * lag + gap)))
    return row


def band_powers(freqs: np.ndarray, psd: np.ndarray, cfg: Metrics,
                lines_hz: tuple[float, ...] | list[float] = ()) -> tuple[list[dict], float | None]:
    """Power (V^2) of one chunk in each band of metrics.band_edges_hz, and the
    power of the pulse-tube lines.

    `psd` is the chunk's Hann periodogram (periodogram()). A band's power is
    the PSD summed over its bins (f_lo <= f < f_hi) times the bin width,
    without the bins of known lines:
    - the pulse-tube lines, metrics.pulse_tube_hz and its harmonics below the
      top band edge. Each is measured as a mode is (line_power(), around the
      strongest of the bin nearest to the line and its two neighbours) and
      the powers are summed: the second value returned. None without
      metrics.pulse_tube_hz, or when no harmonic could be measured (next to
      the DC or the Nyquist bin).
    - the lines at `lines_hz`, the tracked modes of the sample: in a band
      they are the sample's motion, not the motion of the springs.
    Each line takes its strongest bin +/- 2 bins (LINE_HALF_BINS) out of the
    bands. A band that reaches above half the sample rate has no power (None).
    """
    df = float(freqs[1] - freqs[0])
    edges = cfg.band_edges_hz
    top = _first_bin(edges[-1], df)
    keep = np.ones(min(top + LINE_HALF_BINS + 1, psd.size), dtype=bool)

    def strongest(f_hz: float) -> int | None:
        """The strongest of the bin nearest to f_hz and its neighbours, if the
        line's 5 bins are clear of the DC and the Nyquist bin."""
        k = round(f_hz / df)
        if not 1 <= k < psd.size - 1:
            return None
        k = k - 1 + int(np.argmax(psd[k - 1:k + 2]))
        return k if LINE_HALF_BINS < k < psd.size - 1 - LINE_HALF_BINS else None

    pt_power = None
    if cfg.pulse_tube_hz > 0:
        powers = []
        harmonic = 1
        while harmonic * cfg.pulse_tube_hz < edges[-1]:
            k = strongest(harmonic * cfg.pulse_tube_hz)
            harmonic += 1
            if k is not None:
                powers.append(line_power(psd, k, df))
                keep[k - LINE_HALF_BINS:k + LINE_HALF_BINS + 1] = False
        pt_power = float(sum(powers)) if powers else None
    for f_hz in lines_hz:
        k = strongest(f_hz) if f_hz < edges[-1] else None
        if k is not None:
            keep[k - LINE_HALF_BINS:k + LINE_HALF_BINS + 1] = False
    rows = []
    for f_lo, f_hi in zip(edges, edges[1:]):
        row = {"f_lo": float(f_lo), "f_hi": float(f_hi), "power_v2": None}
        if f_hi <= freqs[-1] * (1 + 1e-9):
            lo, hi = _first_bin(f_lo, df), _first_bin(f_hi, df)
            row["power_v2"] = float(psd[lo:hi][keep[lo:hi]].sum() * df)
        rows.append(row)
    return rows, pt_power


def _first_bin(f_hz: float, df: float) -> int:
    """The first bin at or above f_hz. Counted, not looked up in rfftfreq():
    there 1/60 Hz x 60 can come out as 0.9999999999999998."""
    return math.ceil(f_hz / df - 1e-6)


def tracked(cfg: Metrics) -> list[Mode]:
    """The modes that are tracked: those with a frequency."""
    return [m for m in cfg.modes if m.f0_hz is not None]


# How far up the spectrum at the resolution of a chunk goes (table spectra_low):
# past the springs of a vibration isolation and the first lines of a cooler.
LOW_SPECTRUM_HZ = 20.0


class _Chunk(NamedTuple):
    """What _chunk() gives for one chunk; the rows are without t."""

    row: dict                       # table chunks
    modes: list[dict]               # table modes, one per tracked mode
    power: list[dict]               # table band_power
    spectrogram: list               # dB per band
    lines: list[Line | None]        # one per tracked mode
    low: np.ndarray | None = None   # the periodogram up to LOW_SPECTRUM_HZ


def _chunk(segment: np.ndarray, fs: float, cfg: Metrics, edges: np.ndarray) -> _Chunk:
    """Metrics of one chunk."""
    no_modes = [{"mode": m.name, **dict.fromkeys(("freq_hz", "psd_peak", "snr_db", "line_power_v2", "noise_v2_hz"))}
                for m in tracked(cfg)]
    no_lines = [None] * len(no_modes)
    no_bands = [None] * (len(edges) - 1)
    low = cfg.band_edges_hz
    no_power = [{"f_lo": float(lo), "f_hi": float(hi), "power_v2": None} for lo, hi in zip(low, low[1:])]
    mean = segment.mean() if segment.size else math.nan
    if not math.isfinite(mean):
        # NaN or infinity somewhere in the chunk: no number below is meaningful.
        return _Chunk({"rms": None, "p2p": None, "kurtosis": None, "min": None, "max": None,
                 "max_step_v": None, "n_jumps": None, "flat_s": None, "pt_power_v2": None},
                no_modes, no_power, no_bands, no_lines)
    if segment.min() == segment.max():
        # Constant chunk: no spread, so no kurtosis, no lines and no spectrum.
        # The readout is stuck for the whole chunk.
        return _Chunk({"rms": 0.0, "p2p": 0.0, "kurtosis": None, **readout(segment, fs, cfg.jump_min_v),
                 "pt_power_v2": None},
                no_modes, no_power, no_bands, no_lines)

    centred = segment - mean
    m2 = float(np.dot(centred, centred)) / centred.size
    squared = centred * centred
    m4 = float(np.dot(squared, squared)) / centred.size
    row = {
        "rms": math.sqrt(m2),
        "p2p": float(segment.max() - segment.min()),
        # Excess kurtosis: 0 for Gaussian noise, large when a few samples
        # stick far out (spikes).
        "kurtosis": _num(m4 / (m2 * m2) - 3.0) if m2 * m2 > 0.0 else None,
        **readout(segment, fs, cfg.jump_min_v),
    }

    # One windowed FFT per chunk, used for the modes, the low bands and the
    # spectrogram.
    freqs = np.fft.rfftfreq(segment.size, 1.0 / fs)
    window = get_window("hann", segment.size)
    psd, spectrum = _periodogram(segment, fs, window)
    modes = [{"mode": m.name, **_mode_row(freqs, psd, m.f0_hz, m.half_width_hz)} for m in tracked(cfg)]
    power, row["pt_power_v2"] = band_powers(freqs, psd, cfg,
                                            [r["freq_hz"] for r in modes if r["freq_hz"] is not None])
    lines = []
    for mode in modes:
        # Below MIN_STEP_SNR_DB the line may be lost in the noise: no step to or from it.
        if (mode["freq_hz"] is None or mode["line_power_v2"] is None or mode["snr_db"] is None
                or mode["snr_db"] < MIN_STEP_SNR_DB):
            lines.append(None)
            continue
        f_bins = mode["freq_hz"] / float(freqs[1])
        k = round(f_bins)
        lines.append(Line(k, complex(spectrum[k]) / float(window.sum()), f_bins, mode["line_power_v2"],
                          mode["noise_v2_hz"]))
    with np.errstate(divide="ignore", invalid="ignore"):
        psd_db = 10.0 * np.log10(band_means(freqs, psd, edges))
    # Empty bands are NaN and silent bands are -inf; both become None.
    bands = [_num(v) for v in psd_db]
    low = psd[:int(np.searchsorted(freqs, LOW_SPECTRUM_HZ, side="right"))]
    return _Chunk(row, modes, power, bands, lines, low)


# -- line detection ----------------------------------------------------------------

# Detected lines closer than this are one line: the weaker one is dropped.
MERGE_LINES_HZ = 1.0
# Lines are looked for only in a PSD averaged over at least this many Welch
# segments. The PSD of one segment scatters so much that about one bin in a
# thousand stands 10 dB above the median by chance: every file shorter than
# 1.5 segments would have several lines of pure noise, and an 'auto' mode
# would take one of them for good. Averaged over three segments (20 s with
# the default 10 s segments) that happens in about one file in a thousand.
MIN_LINE_SEGMENTS = 3


def detect_lines(freqs: np.ndarray, psd: np.ndarray, cfg: Metrics) -> list[dict]:
    """The strongest narrow lines of a whole-file Hann PSD (from welch).

    A line is a local maximum inside metrics.detect_band_hz that stands at
    least detect_min_snr_db above the running median of the PSD over
    detect_window_hz (the local noise floor). Its frequency is read between
    the bins (hann_peak_offset); a line whose frequency then lies outside the
    band is dropped. Of two lines closer than MERGE_LINES_HZ the weaker is
    dropped. Returns at most detect_lines rows, strongest (highest PSD at the
    peak) first, rank 1 to n.

    Strength is the PSD and not the SNR: the skirt of a strong line fills
    much of a short median window, which caps its SNR, so among strong
    lines the SNR says more about where a line falls between two bins than
    about how strong it is.
    """
    if freqs.size < 3:
        return []
    df = float(freqs[1] - freqs[0])
    lo_hz, hi_hz = cfg.detect_band_hz
    half = max(1, round(cfg.detect_window_hz / df / 2))
    # Bins first .. stop - 1 are looked at; each has both neighbours, and
    # none is next to the DC bin.
    first = max(2, int(np.searchsorted(freqs, lo_hz, side="left")))
    stop = min(psd.size - 1, int(np.searchsorted(freqs, hi_hz, side="right")))
    if stop <= first:
        return []
    # The running median needs half a window more on either side.
    start, end = max(0, first - half), min(psd.size, stop + half)
    floor = median_filter(psd[start:end], size=2 * half + 1, mode="nearest")[first - start:stop - start]
    k = np.arange(first, stop)
    peak = psd[k]
    with np.errstate(divide="ignore", invalid="ignore"):
        snr_db = 10.0 * np.log10(peak / floor)
    is_line = ((psd[k - 1] < peak) & (peak >= psd[k + 1]) & (floor > 0.0)
               & (snr_db >= cfg.detect_min_snr_db))
    found: list[tuple[float, float]] = []      # (snr_db, f_hz), strongest first
    for i in sorted(np.flatnonzero(is_line), key=lambda i: -peak[i]):
        b = int(k[i])
        f_hz = float(freqs[b]) + df * hann_peak_offset(float(psd[b - 1]), float(psd[b]), float(psd[b + 1]))
        if lo_hz <= f_hz <= hi_hz and all(abs(f_hz - other) >= MERGE_LINES_HZ for _, other in found):
            found.append((float(snr_db[i]), f_hz))
            if len(found) == cfg.detect_lines:
                break
    return [{"rank": rank, "f_hz": f_hz, "snr_db": snr}
            for rank, (snr, f_hz) in enumerate(found, start=1)]


# -- the spectrum at full resolution (table spectra_fine) ---------------------------

# Stored as hundredths of a decibel in 16-bit integers: 10 log10 of a PSD in
# V^2/Hz lies far inside +-327.67 dB, and a step of 0.01 dB is 0.23 % in power.
FINE_STEPS_PER_DB = 100
_INT16_MAX = 32767
# The Hann window is applied this many samples at a time: a window of the
# whole stretch would cost as much memory as the samples.
_WINDOW_BLOCK = 1 << 20
# The transforms of _fine_parts() are at most this many times as long as
# the bins wanted (2 for the stretches of 3 or 30 million samples of
# ordinary sample rates): an n that needs longer ones splits badly.
_FINE_PART_BINS = 4


def _fine_psd(segment: np.ndarray, fs: float, n: int, bins: int) -> np.ndarray:
    """The one-sided PSD (V^2/Hz) of one stretch through a Hann window, as
    periodogram() gives it, zero-padded to n samples: bins 0 .. bins - 1 of
    the n-point transform, from _fine_parts(), or from _fine_blocks() where
    n splits badly: where the transform of a part would exceed
    _FINE_PART_BINS x bins samples (n prime, or with a large prime factor,
    as an odd sample rate gives). So memory is bounded by the number of
    bins, whatever the sample rate."""
    parts = max(d for d in range(1, math.isqrt(n) + 1) if n % d == 0 and n // d >= 2 * (bins - 1))
    if n // parts > _FINE_PART_BINS * bins:
        spectrum, sum_w2 = _fine_blocks(segment, n, bins)
    else:
        spectrum, sum_w2 = _fine_parts(segment, n, bins, parts)
    psd = (spectrum.real ** 2 + spectrum.imag ** 2) / (fs * sum_w2)
    # One-sided, as in _periodogram(): DC and the Nyquist bin of an even n have no partner.
    psd[1:min(bins, (n + 1) // 2)] *= 2.0
    return psd


def _fine_parts(segment: np.ndarray, n: int, bins: int, parts: int) -> tuple[np.ndarray, float]:
    """The complex spectrum of _fine_psd() and the sum of the squares of the
    window. Only the first bins are wanted, so one step of Cooley-Tukey takes
    the transform in parts: with n = parts x size, bin k < size / 2 + 1 is
    the sum over p < parts of exp(-2 pi i k p / n) times bin k of the
    size-point transform of samples p, p + parts, p + 2 parts, ... parts is
    the largest divisor of n that keeps bins within size / 2 + 1 and is no
    larger than size (a short loop). Memory: a few arrays of size samples,
    up to five times more when size has a large prime factor (numpy then
    pads its transform)."""
    m = segment.size
    size = n // parts
    mean = segment.mean()
    spectrum = 0.0
    sum_w2 = 0.0
    for p in range(min(parts, m)):
        x = segment[p::parts] - mean
        for start in range(0, x.size, _WINDOW_BLOCK):
            i = p + parts * np.arange(start, min(x.size, start + _WINDOW_BLOCK))
            w = 0.5 - 0.5 * np.cos(2.0 * np.pi * i / m)
            x[start:start + w.size] *= w
            sum_w2 += float(np.dot(w, w))
        part = np.fft.rfft(x, size)[:bins]
        if p:
            part *= np.exp(-2j * np.pi * p / n * np.arange(bins))
        spectrum = spectrum + part
    return spectrum, sum_w2


def _fine_blocks(segment: np.ndarray, n: int, bins: int) -> tuple[np.ndarray, float]:
    """What _fine_parts() gives, for any n: by the chirp z-transform
    (Bluestein), one block of L = 2 x bins samples at a time. Bin k of the
    n-point transform of samples x_t, t < L, is c_k sum_t x_t c_t conj(c_(k-t)),
    c_j = exp(-i pi j^2 / n), a convolution taken by transforms of
    next_fast_len(L + bins - 1) points; a block that starts at sample s is
    multiplied by exp(-2 pi i k s / n). The phases are reduced in integers
    first, so that they stay exact for large j. Memory: a few arrays of
    3 x bins complex numbers."""
    m = segment.size
    block = min(m, 2 * bins)
    size = scipy.fft.next_fast_len(block + bins - 1)

    def chirp(j: np.ndarray) -> np.ndarray:
        return np.exp(-1j * np.pi * (j * j % (2 * n)) / n)

    k = np.arange(bins)
    kernel = np.zeros(size, dtype=complex)
    kernel[:bins] = np.conj(chirp(k))
    kernel[size - block + 1:] = np.conj(chirp(np.arange(block - 1, 0, -1)))
    kernel = scipy.fft.fft(kernel)
    c_t, c_k = chirp(np.arange(block)), chirp(k)
    mean = segment.mean()
    spectrum = np.zeros(bins, dtype=complex)
    sum_w2 = 0.0
    for start in range(0, m, block):
        x = segment[start:start + block] - mean
        w = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(start, start + x.size) / m)
        x *= w
        sum_w2 += float(np.dot(w, w))
        y = scipy.fft.ifft(scipy.fft.fft(x * c_t[:x.size], size) * kernel)[:bins]
        spectrum += y * c_k * np.exp(-2j * np.pi * (k * start % n) / n)
    return spectrum, sum_w2


def fine_spectrum(samples: np.ndarray, fs: float, cfg: Metrics) -> list[dict]:
    """The power spectrum of a file at full resolution: the rows of table
    spectra_fine (without path), from 0 Hz to metrics.fine_top_hz (at most
    half the sample rate), one row per hertz.

    The file is cut into whole stretches of metrics.fine_stretch_s, and each
    gives the PSD of periodogram() through a Hann window; the rows hold
    their mean, so the bins are 1 / fine_stretch_s apart. What follows the
    last whole stretch is not used. A file shorter than one stretch is
    padded with zeros to its length: the same bins, wider lines (stretches
    0). A stretch that holds NaN or infinity, or is constant, is left out;
    without any stretch, no rows.

    A value is round(100 x 10 log10(PSD)), hundredths of a decibel of
    V^2/Hz, and None where that does not fit a 16-bit integer (a PSD of 0).
    """
    n = max(2, round(cfg.fine_stretch_s * fs))
    df = fs / n
    rows_hz = math.ceil(min(cfg.fine_top_hz, fs / 2.0) - 1e-9)
    bins = min(_first_bin(rows_hz, df), n // 2 + 1)
    whole = samples.size // n
    stretches = [samples[i * n:(i + 1) * n] for i in range(whole)] or [samples]
    total = np.zeros(bins)
    used = 0
    for stretch in stretches:
        if stretch.size and math.isfinite(float(stretch.sum())) and stretch.min() < stretch.max():
            total += _fine_psd(stretch, fs, n, bins)
            used += 1
    if not used or bins < 1:
        return []
    with np.errstate(divide="ignore", invalid="ignore"):
        centi = np.round(FINE_STEPS_PER_DB * 10.0 * np.log10(total / used))
    fits = np.abs(centi) <= _INT16_MAX       # False for NaN and infinity
    values = np.where(fits, centi, 0).astype(np.int16).tolist()
    for i in np.flatnonzero(~fits):
        values[i] = None
    rows = []
    for hz in range(rows_hz):
        lo, hi = _first_bin(hz, df), min(bins, _first_bin(hz + 1, df))
        if lo < hi:
            rows.append({"hz": hz, "f_hz": lo * df, "df_hz": df, "stretches": used if whole else 0,
                         "db": values[lo:hi]})
    return rows


def compute(samples: np.ndarray, fs: float | None, t_start: datetime | None, cfg: Metrics) -> FileMetrics:
    """All metrics of one file.

    `fs` (Hz) and `t_start` come from the TDMS channel properties. If either
    is None (the file has no usable time base) only the whole-file statistics
    are computed.
    """
    stats = file_stats(samples)
    chunks: list[dict] = []
    modes: list[dict] = []
    power: list[dict] = []
    spectrogram: list[dict] = []
    spectrum_f: list[float] = []
    spectrum_psd: list[float | None] = []
    lines: list[dict] = []
    low_df: float | None = None
    low_psd: list[float | None] = []
    fine: list[dict] = []

    if fs is not None and t_start is not None and samples.size:
        edges = band_edges(cfg)
        chunk_len = max(1, round(cfg.chunk_s * fs))
        motion = []                      # per chunk: one entry per tracked mode
        low = []
        for start, stop in chunk_bounds(samples.size, chunk_len):
            t = t_start + timedelta(seconds=start / fs)
            chunk = _chunk(samples[start:stop], fs, cfg, edges)
            chunks.append({"t": t, **chunk.row})
            modes.extend({"t": t, **row} for row in chunk.modes)
            power.extend({"t": t, **row} for row in chunk.power)
            spectrogram.append({"t": t, "psd_db": chunk.spectrogram})
            # A last, shorter chunk has other bins and another distance in time.
            whole = stop - start == chunk_len
            motion.append(chunk.lines if whole else [None] * len(chunk.lines))
            if whole and chunk.low is not None:
                low.append(chunk.low)
        n_modes = len(tracked(cfg))
        for i in range(n_modes):
            for row, step in zip(modes[i::n_modes], drive_rates([found[i] for found in motion], chunk_len / fs)):
                row["drive_v2_per_s"] = None if step is None else step.drive_v2_per_s
                row["step_noise_v2_per_s"] = None if step is None else step.noise_v2_per_s
        if low:
            low_df, low_psd = fs / chunk_len, [_num(v) for v in np.mean(low, axis=0)]
        freqs, psd, segments = welch(samples, fs, cfg.welch_segment_s)
        spectrum_f, spectrum_psd = reduce_spectrum(freqs, psd, cfg.spectrum_points)
        if segments >= MIN_LINE_SEGMENTS:
            lines = detect_lines(freqs, psd, cfg)
        del freqs, psd
        fine = fine_spectrum(samples, fs, cfg)

    return FileMetrics(
        **stats,
        chunks=chunks, modes=modes, spectrogram=spectrogram,
        spectrum_freq_hz=spectrum_f, spectrum_psd=spectrum_psd, lines=lines, bands=power,
        spectrum_low_df_hz=low_df, spectrum_low_psd=low_psd, fine=fine,
    )
