import math
import tracemalloc
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
import scipy.signal
from scipy.signal import get_window

from conftest import SYNTH_MODES
from poldq import checks, metrics
from poldq.config import Metrics, Mode

T0 = datetime(2026, 4, 1, 8, 0, 0, 250000, tzinfo=timezone.utc)
CFG = Metrics(chunk_s=10.0, welch_segment_s=2.0, modes=SYNTH_MODES)


def hann(n):
    return scipy.signal.get_window("hann", n)


def integral(psd, fs, n):
    """Integral of a one-sided PSD over frequency (bin width fs / n)."""
    return float(psd.sum() * fs / n)


# -- PSD scaling -----------------------------------------------------------------

@pytest.mark.parametrize("n", [4096, 4097])  # even and odd lengths
def test_parseval_is_exact_without_a_window(n):
    # With a rectangular window Parseval's theorem is an identity: the
    # integral of the one-sided PSD is the variance, to rounding.
    x = np.random.default_rng(0).normal(0.3, 2.0, n)
    psd = metrics.periodogram(x, 5000.0, np.ones(n))
    assert integral(psd, 5000.0, n) == pytest.approx(x.var(), rel=1e-12)


def test_parseval_white_noise_with_hann_window():
    # The window correction: the integral still equals the variance, now
    # only on average (the window weights the samples unequally).
    n, fs = 1 << 17, 5000.0
    x = np.random.default_rng(1).normal(0.0, 0.02, n)
    psd = metrics.periodogram(x, fs, hann(n))
    assert integral(psd, fs, n) == pytest.approx(x.var(), rel=0.03)
    # and the density itself is flat at sigma^2 / (fs / 2)
    assert np.mean(psd[10:-10]) == pytest.approx(0.02 ** 2 / (fs / 2), rel=0.03)


def test_parseval_welch_white_noise():
    fs = 5000.0
    x = np.random.default_rng(2).normal(1.0, 0.02, 500_000)
    freqs, psd, _ = metrics.welch(x, fs, segment_s=2.0)
    assert freqs[1] - freqs[0] == pytest.approx(0.5)
    assert float(psd.sum() * 0.5) == pytest.approx(x.var(), rel=0.02)


def test_sine_of_known_amplitude_gives_the_right_line_power():
    fs, n, amplitude = 5000.0, 50_000, 0.3
    df = fs / n                       # 0.1 Hz
    f0 = 594 * df                     # exactly on a bin
    x = 1.7 + amplitude * np.sin(2 * np.pi * f0 * np.arange(n) / fs)
    psd = metrics.periodogram(x, fs, hann(n))
    # A sine of amplitude A carries power A^2 / 2 ...
    line_power = psd[594 - 3:594 + 4].sum() * df
    assert line_power == pytest.approx(amplitude ** 2 / 2, rel=1e-9)
    # ... which the Hann window spreads over 1.5 bins (its noise bandwidth).
    assert psd[594] == pytest.approx(amplitude ** 2 / 2 / (1.5 * df), rel=1e-9)
    assert int(np.argmax(psd)) == 594


@pytest.mark.parametrize("offset", [0.0, 0.17, 0.33, 0.5])
def test_line_power_does_not_depend_on_where_the_line_falls_between_bins(offset):
    # The peak bin alone loses up to 1.4 dB between two bins; the 5 bins of
    # line_power() keep all but about 0.05 % of the power.
    fs, n, amplitude = 5000.0, 50_000, 0.3
    df = fs / n
    f0 = (594 + offset) * df
    x = amplitude * np.sin(2 * np.pi * f0 * np.arange(n) / fs + 0.4)
    psd = metrics.periodogram(x, fs, hann(n))
    k = int(np.argmax(psd))
    assert metrics.line_power(psd, k, df) == pytest.approx(amplitude ** 2 / 2, rel=1e-3)
    assert metrics.line_power(psd, 1, df) is None              # next to DC
    assert metrics.line_power(psd, psd.size - 3, df) is None   # next to Nyquist


@pytest.mark.parametrize("segment_s", [2.0, 1.999])  # even and odd segment length
def test_welch_equals_scipy(segment_s):
    fs = 1000.0
    x = np.random.default_rng(3).normal(0.5, 1.0, 20_500)
    nperseg = round(segment_s * fs)
    f_ref, p_ref = scipy.signal.welch(x, fs=fs, window="hann", nperseg=nperseg,
                                      detrend="constant", scaling="density")
    freqs, psd, _ = metrics.welch(x, fs, segment_s)
    np.testing.assert_allclose(freqs, f_ref, rtol=1e-12)
    np.testing.assert_allclose(psd, p_ref, rtol=1e-9)


def test_welch_of_a_file_shorter_than_one_segment_uses_the_whole_file():
    x = np.random.default_rng(4).normal(0, 1, 300)
    freqs, psd, _ = metrics.welch(x, 100.0, segment_s=10.0)
    assert freqs.size == 151
    np.testing.assert_allclose(psd, metrics.periodogram(x, 100.0, hann(300)))


def test_periodogram_of_a_constant_is_exactly_zero():
    # 0.1 has no exact binary form; subtracting the mean would leave rounding dust.
    psd = metrics.periodogram(np.full(1000, 0.1), 1000.0, hann(1000))
    assert psd.shape == (501,) and not psd.any()


# -- the spectrum at full resolution -------------------------------------------------

FINE = Metrics(fine_top_hz=50.0, fine_stretch_s=10.0)     # bins 0.1 Hz apart at any rate


def fine_psd(rows: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    """The bins of the rows of fine_spectrum(), back in V^2/Hz."""
    f = np.concatenate([row["f_hz"] + row["df_hz"] * np.arange(len(row["db"])) for row in rows])
    db = np.array([np.nan if v is None else v for row in rows for v in row["db"]], dtype=float)
    return f, 10.0 ** (db / 1000.0)


def padded_periodogram(x: np.ndarray, fs: float, n: int) -> np.ndarray:
    """The one-sided PSD of x through a Hann window of its length, zero-padded to n samples."""
    padded = np.zeros(n)
    padded[:x.size] = (x - x.mean()) * hann(x.size)
    psd = np.abs(np.fft.rfft(padded)) ** 2 / (fs * (hann(x.size) ** 2).sum())
    psd[1:(n + 1) // 2] *= 2.0
    return psd


def test_the_fine_spectrum_is_the_periodogram_of_a_stretch_in_rows_of_one_hertz():
    fs = 1000.0
    x = np.random.default_rng(40).normal(0.2, 0.01, 10_000)
    rows = metrics.fine_spectrum(x, fs, FINE)
    assert [row["hz"] for row in rows] == list(range(50))
    assert {(len(row["db"]), row["df_hz"], row["stretches"]) for row in rows} == {(10, 0.1, 1)}
    assert [row["f_hz"] for row in rows] == pytest.approx(list(range(50)))
    assert all(isinstance(v, int) and abs(v) <= 32767 for row in rows for v in row["db"])
    f, psd = fine_psd(rows)
    # Hundredths of a decibel: within 0.005 dB of the periodogram, bin by bin.
    np.testing.assert_allclose(psd, metrics.periodogram(x, fs, hann(10_000))[:500], rtol=1.2e-3)
    np.testing.assert_allclose(f, np.arange(500) * 0.1, atol=1e-9)


def test_a_sine_keeps_its_power_in_the_fine_spectrum():
    fs, amplitude = 1000.0, 0.3
    f0 = 23.4                                        # on bin 234
    x = amplitude * np.sin(2 * np.pi * f0 * np.arange(30_000) / fs) + 1e-6 * np.random.default_rng(41).normal(
        size=30_000)
    rows = metrics.fine_spectrum(x, fs, FINE)
    f, psd = fine_psd(rows)
    k = int(np.argmax(psd))
    assert f[k] == pytest.approx(f0) and rows[23]["db"][4] == max(rows[23]["db"])
    assert psd[k - 2:k + 3].sum() * 0.1 == pytest.approx(amplitude ** 2 / 2, rel=2e-3)
    assert rows[0]["stretches"] == 3


def test_a_long_file_gives_the_mean_of_its_whole_stretches_and_a_short_one_is_padded():
    fs = 200.0
    rng = np.random.default_rng(42)
    x = rng.normal(0.0, 1.0, 5_500)                  # two stretches of 2000 and 1500 left over
    rows = metrics.fine_spectrum(x, fs, FINE)
    window = hann(2000)
    mean = (metrics.periodogram(x[:2000], fs, window) + metrics.periodogram(x[2000:4000], fs, window)) / 2
    np.testing.assert_allclose(fine_psd(rows)[1], mean[:500], rtol=1.2e-3)
    assert {row["stretches"] for row in rows} == {2}
    # Shorter than one stretch: the same bins, zero-padded, stretches 0.
    short = metrics.fine_spectrum(x[:700], fs, FINE)
    f, psd = fine_psd(short)
    np.testing.assert_allclose(f, np.arange(500) * 0.1, atol=1e-9)
    assert {row["stretches"] for row in short} == {0}
    np.testing.assert_allclose(psd, padded_periodogram(x[:700], fs, 2000)[:500], rtol=1.2e-3)
    # Up to half the sample rate, Parseval holds for the padded stretch too.
    whole = fine_psd(metrics.fine_spectrum(x[:700], fs, replace(FINE, fine_top_hz=fs / 2)))[1]
    assert whole.size == 1000 and whole.sum() * 0.1 == pytest.approx(x[:700].var(), rel=0.1)


def test_the_fine_spectrum_ends_at_half_the_sample_rate_and_leaves_out_what_is_not_finite_or_constant():
    fs = 60.0                                        # Nyquist 30 Hz, below fine_top_hz
    x = np.random.default_rng(43).normal(0.0, 1.0, 1_800)
    rows = metrics.fine_spectrum(x, fs, FINE)
    assert [row["hz"] for row in rows] == list(range(30)) and len(rows[-1]["db"]) == 10
    # The second of three stretches is left out when it holds NaN, and when it is constant.
    expected = (metrics.periodogram(x[:600], fs, hann(600)) + metrics.periodogram(x[1200:], fs, hann(600)))[:300] / 2
    x[700] = np.nan
    np.testing.assert_allclose(fine_psd(metrics.fine_spectrum(x, fs, FINE))[1], expected, rtol=1.2e-3)
    x[600:1200] = 0.1
    rows = metrics.fine_spectrum(x, fs, FINE)
    np.testing.assert_allclose(fine_psd(rows)[1], expected, rtol=1.2e-3)
    assert {row["stretches"] for row in rows} == {2}
    assert metrics.fine_spectrum(np.full(1_800, np.inf), fs, FINE) == []
    assert metrics.fine_spectrum(np.full(1_800, 0.1), fs, FINE) == []
    assert metrics.fine_spectrum(np.zeros(0), fs, FINE) == []
    # Below -327.67 dB a PSD does not fit 16 bits.
    assert {v for row in metrics.fine_spectrum(1e-20 * x[:600], fs, FINE) for v in row["db"]} == {None}


@pytest.mark.parametrize("m", [6000, 4321, 17])     # a whole stretch, a shorter file, fewer samples than parts
def test_the_fine_spectrum_of_few_bins_is_computed_in_parts(m):
    # A stretch of 6000 samples, in 25 parts of 240 whose transforms give
    # bins 0 to 120: enough for the 120 bins below 20 Hz.
    fs = 1000.0
    x = np.random.default_rng(45).normal(0.3, 1.0, m)
    rows = metrics.fine_spectrum(x, fs, Metrics(fine_top_hz=20.0, fine_stretch_s=6.0))
    np.testing.assert_allclose(fine_psd(rows)[1], padded_periodogram(x, fs, 6000)[:120], rtol=1.2e-3)



def fine_psd_0_5_0(segment: np.ndarray, fs: float, n: int, bins: int) -> np.ndarray:
    """metrics._fine_psd() as worker 0.5.0 computes it, frozen."""
    m = segment.size
    parts = max(d for d in range(1, math.isqrt(n) + 1) if n % d == 0 and n // d >= 2 * (bins - 1))
    mean = segment.mean()
    spectrum = 0.0
    sum_w2 = 0.0
    for p in range(min(parts, m)):
        x = segment[p::parts] - mean
        for start in range(0, x.size, 1 << 20):
            i = p + parts * np.arange(start, min(x.size, start + (1 << 20)))
            w = 0.5 - 0.5 * np.cos(2.0 * np.pi * i / m)
            x[start:start + w.size] *= w
            sum_w2 += float(np.dot(w, w))
        part = np.fft.rfft(x, n // parts)[:bins]
        if p:
            part *= np.exp(-2j * np.pi * p / n * np.arange(bins))
        spectrum = spectrum + part
    psd = (spectrum.real ** 2 + spectrum.imag ** 2) / (fs * sum_w2)
    psd[1:min(bins, (n + 1) // 2)] *= 2.0
    return psd


@pytest.mark.parametrize(("fs", "m"), [(50_000.0, 1_000_000), (51_200.0, 1_000_000), (5_000.0, 3_000_000),
                                       (1_000.0, 600_000), (400.0, 240_000)])
def test_at_ordinary_sample_rates_the_fine_spectrum_is_that_of_worker_0_5_0_bit_for_bit(fs, m):
    # Stretches of 600 s: 30 and 30.72 million samples (in a file shorter
    # than one), 3 million, 600000 and 240000, the last up to half the
    # sample rate. Another value for a file already processed would need a
    # new version, and the whole archive would be computed again.
    n = round(600.0 * fs)
    bins = min(metrics._first_bin(math.ceil(min(250.0, fs / 2) - 1e-9), fs / n), n // 2 + 1)
    x = np.random.default_rng(46).normal(0.3, 1.0, m)
    assert np.array_equal(metrics._fine_psd(x, fs, n, bins), fine_psd_0_5_0(x, fs, n, bins))


@pytest.mark.parametrize("m", [1_000_003, 4_321])   # a whole stretch, a shorter file
def test_a_stretch_of_a_prime_number_of_samples_takes_memory_for_its_bins_not_its_samples(m):
    # In one part, the transform of 1000003 samples would take some 20
    # copies of the stretch; in blocks, a few arrays of 3 x 1001 bins.
    fs, n = 1000.0, 1_000_003
    x = np.random.default_rng(47).normal(0.3, 1.0, m)
    tracemalloc.start()
    rows = metrics.fine_spectrum(x, fs, Metrics(fine_top_hz=1.0, fine_stretch_s=n / fs))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 8 * n / 10                        # a tenth of the stretch
    f, psd = fine_psd(rows)
    assert psd.size == 1001 and f[-1] == pytest.approx(1000 * fs / n)
    np.testing.assert_allclose(psd, padded_periodogram(x, fs, n)[:1001], rtol=1.2e-3)

def test_compute_gives_the_fine_spectrum():
    x = np.random.default_rng(44).normal(0.0, 1.0, 12_000)
    m = metrics.compute(x, 1000.0, T0, replace(CFG, fine_top_hz=20.0, fine_stretch_s=10.0))
    assert m.fine == metrics.fine_spectrum(x, 1000.0, replace(CFG, fine_top_hz=20.0, fine_stretch_s=10.0))
    assert len(m.fine) == 20
    assert metrics.compute(x, None, None, CFG).fine == []


# -- reduction helpers --------------------------------------------------------------

def test_band_means():
    freqs = np.arange(10.0)            # 0, 1, ..., 9
    values = freqs * 10
    edges = np.array([1.0, 3.0, 3.5, 3.9, 8.0])
    means = metrics.band_means(freqs, values, edges)
    assert means[0] == 15.0            # bins 1 and 2
    assert means[1] == 30.0            # bin 3: the lower edge belongs to the band
    assert math.isnan(means[2])        # no bin in [3.5, 3.9)
    assert means[3] == 55.0            # bins 4 to 7; bins 0, 8 and 9 lie outside


def test_reduce_spectrum_flat():
    freqs = np.fft.rfftfreq(50_000, 1 / 5000.0)   # 25001 bins, 0.1 Hz apart
    f, p = metrics.reduce_spectrum(freqs, np.ones(freqs.size), 2000)
    assert 500 < len(f) <= 2000 and len(f) == len(p)
    assert f == sorted(f) and len(set(f)) == len(f)
    assert f[0] == pytest.approx(0.1)             # DC dropped, first bin kept as is
    assert f[-1] <= 2500.0
    assert p == pytest.approx(np.ones(len(p)))
    assert len(metrics.reduce_spectrum(freqs, np.ones(freqs.size), 10)[0]) <= 10


def test_reduce_spectrum_follows_the_shape():
    freqs = np.fft.rfftfreq(50_000, 1 / 5000.0)
    psd = np.zeros(freqs.size)
    psd[1:] = 1.0 / freqs[1:]
    f, p = metrics.reduce_spectrum(freqs, psd, 200)
    np.testing.assert_allclose(p, 1.0 / np.array(f), rtol=0.02)


def test_reduce_spectrum_counts_the_first_and_the_last_bin():
    freqs = np.fft.rfftfreq(50_000, 1 / 5000.0)
    psd = np.zeros(freqs.size)
    psd[1] = psd[-1] = 1.0                         # first bin after DC, and Nyquist
    f, p = metrics.reduce_spectrum(freqs, psd, 200)
    assert p[0] == 1.0 and p[-1] > 0.0
    assert not any(p[1:-1])


def test_reduce_spectrum_empty():
    assert metrics.reduce_spectrum(np.zeros(0), np.zeros(0), 100) == ([], [])
    assert metrics.reduce_spectrum(np.zeros(1), np.zeros(1), 100) == ([], [])


def test_band_rows_come_from_band_edges():
    cfg = Metrics()
    rows = metrics.band_rows(cfg)
    edges = metrics.band_edges(cfg)
    assert len(rows) == cfg.spectrogram_bands == len(edges) - 1
    assert [r["band"] for r in rows] == list(range(1, cfg.spectrogram_bands + 1))
    assert rows[0]["f_lo"] == cfg.spectrogram_f_min
    assert rows[-1]["f_hi"] == cfg.spectrogram_f_max
    for row, lo, hi in zip(rows, edges[:-1], edges[1:]):
        assert (row["f_lo"], row["f_hi"]) == (lo, hi)
    ratios = edges[1:] / edges[:-1]
    assert ratios == pytest.approx(np.full(ratios.size, ratios[0]))  # log-spaced


# -- whole-file statistics -------------------------------------------------------------

def test_file_stats_on_a_full_adc_grid():
    step, offset = 20 / 65536, -0.31
    codes = np.random.default_rng(5).permutation(np.repeat(np.arange(4096), 5))
    x = offset + codes * step
    s = metrics.file_stats(x)
    assert s["n_samples"] == 4096 * 5
    assert s["n_levels"] == 4096
    assert s["adc_step"] == pytest.approx(step, rel=1e-9)
    # 4096 levels, all present: exactly 12 bits
    assert s["effective_bits"] == pytest.approx(12.0, abs=1e-6)
    assert s["min"] == x.min() and s["max"] == x.max()
    assert s["mean"] == pytest.approx(x.mean())
    assert s["std"] == pytest.approx(x.std())
    assert s["rms"] == pytest.approx(math.sqrt(np.mean(x ** 2)))
    assert s["n_nonfinite"] == 0 and s["trailing_zeros"] == 0


def test_effective_bits_counts_the_span_not_the_levels_seen():
    # Only 3 levels seen, but they span 1024 steps: about 10 bits of range.
    x = np.array([0.0, 1.0, 1024.0] * 10)
    s = metrics.file_stats(x)
    assert s["n_levels"] == 3 and s["adc_step"] == 1.0
    assert s["effective_bits"] == pytest.approx(math.log2(1025))


@pytest.mark.parametrize("zeros", [0, 1, 100, 65535, 65536, 65537, 200_000, 300_000])
def test_trailing_zeros(zeros):
    x = np.ones(300_000)
    x[1000:2000] = 0.0                 # zeros in the middle do not count
    x[300_000 - zeros:] = 0.0
    assert metrics.count_trailing_zeros(x) == zeros


def test_trailing_zeros_edge_cases():
    assert metrics.count_trailing_zeros(np.zeros(0)) == 0
    assert metrics.count_trailing_zeros(np.array([1.0, -0.0, 0.0])) == 2
    assert metrics.count_trailing_zeros(np.array([0.0, 0.0, np.nan])) == 0


def test_constant_file():
    m = metrics.compute(np.full(100_000, 0.1), 5000.0, T0, CFG)
    assert m.n_levels == 1
    assert m.adc_step is None
    assert m.effective_bits == 0.0
    assert m.min == m.max == 0.1
    assert len(m.chunks) == 2
    for row in m.chunks:
        assert (row["rms"], row["p2p"], row["kurtosis"]) == (0.0, 0.0, None)
    assert all(row["snr_db"] is None and row["freq_hz"] is None for row in m.modes)
    assert all(v is None for row in m.spectrogram for v in row["psd_db"])
    assert m.spectrum_psd and not any(m.spectrum_psd)


def test_nonfinite_samples():
    x = np.random.default_rng(6).normal(0, 1, 40_000)
    x[5] = np.nan
    x[25_000] = np.inf
    m = metrics.compute(x, 1000.0, T0, CFG)       # chunks of 10000 samples
    assert m.n_nonfinite == 2
    assert m.mean is None and m.std is None and m.rms is None
    assert m.min == np.nanmin(x[np.isfinite(x)]) and m.max == x[np.isfinite(x)].max()
    assert [row["rms"] is None for row in m.chunks] == [True, False, True, False]
    assert all(v is None for v in m.spectrogram[0]["psd_db"])
    assert any(v is not None for v in m.spectrogram[1]["psd_db"])
    assert m.spectrum_psd and all(math.isfinite(v) for v in m.spectrum_psd)


def test_empty_file():
    m = metrics.compute(np.zeros(0), 5000.0, T0, CFG)
    assert m.n_samples == 0 and m.n_levels == 0 and m.mean is None and m.effective_bits is None
    assert m.chunks == [] and m.modes == [] and m.spectrogram == [] and m.spectrum_psd == []


def test_without_a_time_base_only_statistics_are_computed():
    x = np.random.default_rng(7).normal(0, 1, 30_000)
    for fs, t in ((None, T0), (5000.0, None)):
        m = metrics.compute(x, fs, t, CFG)
        assert m.n_samples == 30_000 and m.std == pytest.approx(x.std())
        assert m.chunks == [] and m.modes == [] and m.spectrogram == [] and m.spectrum_freq_hz == []


# -- chunks ------------------------------------------------------------------------

@pytest.mark.parametrize("n, expected", [
    (30, [(0, 10), (10, 20), (20, 30)]),
    (25, [(0, 10), (10, 20), (20, 25)]),   # half a chunk left: kept
    (24, [(0, 10), (10, 20)]),             # less than half: dropped
    (5, [(0, 5)]),
    (4, []),
    (0, []),
])
def test_chunk_bounds(n, expected):
    assert metrics.chunk_bounds(n, 10) == expected


def test_chunk_rows_and_times():
    fs = 1000.0
    rng = np.random.default_rng(8)
    x = rng.normal(0.5, 0.02, 36_000)               # 3 full chunks + 6 s
    m = metrics.compute(x, fs, T0, CFG)
    assert [row["t"] for row in m.chunks] == [T0 + timedelta(seconds=10 * i) for i in range(4)]
    first = x[:10_000]
    assert m.chunks[0]["rms"] == pytest.approx(first.std())          # after mean removal
    assert m.chunks[0]["p2p"] == pytest.approx(first.max() - first.min())
    assert abs(m.chunks[0]["kurtosis"]) < 0.2                         # Gaussian: about 0
    assert len(m.modes) == 4 * len(metrics.tracked(CFG))
    assert [row["t"] for row in m.spectrogram] == [row["t"] for row in m.chunks]


def test_kurtosis():
    rng = np.random.default_rng(9)
    cfg = replace(CFG, modes=())
    uniform = metrics.compute(rng.uniform(-1, 1, 200_000), 5000.0, T0, cfg)
    assert uniform.chunks[0]["kurtosis"] == pytest.approx(-1.2, abs=0.05)
    spiky = rng.normal(0, 0.01, 200_000)
    spiky[::10_000] = 5.0
    assert metrics.compute(spiky, 5000.0, T0, cfg).chunks[0]["kurtosis"] > 1000


# -- the readout -----------------------------------------------------------------------

ADC = 1.6e-4     # V, about one step of a 16-bit converter over +/- 5 V


def readout_signal(n=500_000, fs=50_000.0, seed=30):
    """Noise of a few ADC steps plus a slow sine, on the levels of an ADC."""
    rng = np.random.default_rng(seed)
    t = np.arange(n) / fs
    x = 6e-4 * rng.standard_normal(n) + 0.1 * np.sin(2 * np.pi * 1.2 * t)
    return np.round(x / ADC) * ADC


def test_readout_of_a_working_readout():
    x = readout_signal()
    r = metrics.readout(x, 50_000.0, 0.1)
    assert (r["min"], r["max"]) == (x.min(), x.max())
    assert r["n_jumps"] == 0
    # the largest change over 0.5 ms (25 samples): a few millivolts of noise
    assert 1e-3 < r["max_step_v"] < 1e-2
    # a run of identical samples lasts a few samples at most
    assert r["flat_s"] < 1e-3


def test_readout_counts_jumps_of_one_flux_quantum():
    x = readout_signal()
    x[100_000:] += 0.3                   # a jump of 0.3 V, as one flux quantum
    x[300_000:] -= 0.3                   # and back, 4 s later
    x[300_050:] -= 0.3                   # a second step 1 ms later: the same jump
    r = metrics.readout(x, 50_000.0, 0.1)
    assert r["n_jumps"] == 2
    # 1 ms apart, the two steps never fall into one window of 0.5 ms
    assert r["max_step_v"] == pytest.approx(0.3, abs=0.01)


def test_a_reset_smoothed_by_a_filter_is_one_jump():
    # A reset of 0.3 V seen through a first-order filter of 0.4 ms: over
    # 0.1 ms it changes by less than 0.1 V, over 0.5 ms by more.
    fs = 50_000.0
    x = readout_signal()
    t = np.arange(x.size - 200_000) / fs
    x[200_000:] -= 0.3 * (1.0 - np.exp(-t / 4e-4))
    r = metrics.readout(x, fs, 0.1)
    assert r["n_jumps"] == 1
    assert 0.2 < r["max_step_v"] < 0.3


def test_jumps_below_the_floor_or_in_noise_are_not_counted():
    x = readout_signal()
    x[100_000:] += 0.05                  # 50 mV: below jump_min_v
    assert metrics.readout(x, 50_000.0, 0.1)["n_jumps"] == 0
    assert metrics.readout(x, 50_000.0, 0.01)["n_jumps"] == 1
    # An instant step peaks at twice its height in the third difference, so
    # it counts when it is more than jump_min_v.
    for volts, jumps in ((0.08, 0), (0.12, 1)):
        x = readout_signal()
        x[100_000:] += volts
        assert metrics.readout(x, 50_000.0, 0.1)["n_jumps"] == jumps
    x = np.zeros(10_000)                 # no noise, and numbers exact in binary
    x[5_000:] = 0.125
    assert metrics.readout(x, 50_000.0, 0.125)["n_jumps"] == 0
    assert metrics.readout(x, 50_000.0, 0.12)["n_jumps"] == 1
    # Noise so strong that 30 times the spread of its third differences,
    # about 0.9 V, is the threshold, not the floor: a step of 0.3 V in it
    # does not count either.
    noisy = np.random.default_rng(31).normal(0.0, 0.01, 500_000)
    assert metrics.readout(noisy, 50_000.0, 0.1)["n_jumps"] == 0
    noisy[250_000:] += 0.3
    assert metrics.readout(noisy, 50_000.0, 0.1)["n_jumps"] == 0


def strong_line(n=500_000, fs=50_000.0, volts=2.0, hz=43.0):
    """A mode line of `volts` amplitude: its change over 0.5 ms reaches a few tenths of a volt."""
    return volts * np.sin(2 * np.pi * hz * np.arange(n) / fs + 0.3)


def test_steps_under_a_strong_line_are_jumps():
    fs = 50_000.0
    x = readout_signal() + strong_line()
    x[200_000:] += 0.15
    assert metrics.readout(x, fs, 0.1)["n_jumps"] == 1
    # the readout smooths a step over a few tenths of a millisecond: from 0.3 V it counts
    x = readout_signal() + strong_line()
    x[200_000:] += 0.3 * (1.0 - np.exp(-np.arange(300_000) / fs / 4e-4))
    assert metrics.readout(x, fs, 0.1)["n_jumps"] == 1
    x = readout_signal() + strong_line()
    x[200_000:] += 0.05
    assert metrics.readout(x, fs, 0.1)["n_jumps"] == 0


def test_lines_drifts_and_smooth_growth_are_no_jumps():
    fs = 50_000.0
    t = np.arange(500_000) / fs
    several = sum(strong_line(volts=v, hz=f) for v, f in ((1.0, 23.0), (1.5, 43.0), (0.5, 61.0), (0.2, 137.0)))
    growing = 0.02 * 100.0 ** np.clip(t - 4.0, 0.0, 1.0) * np.sin(2 * np.pi * 43.0 * t)   # x100 within 1 s
    for x in (0.0, strong_line(), several, growing, 0.5 * t):
        assert metrics.readout(readout_signal() + x, fs, 0.1)["n_jumps"] == 0


def test_a_one_sample_spike_is_no_jump():
    # A real step needs a few tenths of a millisecond to rise; one sample is
    # no step of the readout. max_step_v still shows it.
    x = readout_signal()
    x[250_000] += 0.5
    r = metrics.readout(x, 50_000.0, 0.1)
    assert r["n_jumps"] == 0 and r["max_step_v"] == pytest.approx(0.5, abs=0.01)


def test_a_readout_that_resets_often_has_thousands_of_jumps():
    # A sawtooth that resets by 1.2 V, 200 times a second. The resets set the
    # spread of the third differences: without the cap on the threshold
    # (about 18 V then) it would count nothing.
    fs = 50_000.0
    t = np.arange(3_000_000) / fs
    x = 1.2 * (t * 200 % 1.0) - 0.6 + 6e-4 * np.random.default_rng(33).standard_normal(t.size)
    assert abs(metrics.readout(x, fs, 0.1)["n_jumps"] - 60 * 200) <= 1
    # 500 times a second the third difference never falls below the threshold
    # for 2 ms: one run over the 10 s, one jump per 3.5 ms of it (see JUMP_MERGE_S)
    x = 1.2 * (np.arange(500_000) % 100 / 100) - 0.6 + 6e-4 * np.random.default_rng(34).standard_normal(500_000)
    assert metrics.readout(x, fs, 0.1)["n_jumps"] == 2857


def test_a_fast_line_above_the_cap_counts_as_jumps():
    # The third difference passes a line of 1 kHz eight times larger: 0.2 V
    # gives 1.6 V, above the cap of the threshold, and 0.1 V gives 0.8 V. It
    # stays above the cap less than 2 ms apart: one run over the 10 s, one
    # jump per 3.5 ms of it.
    t = np.arange(500_000) / 50_000.0
    for volts, jumps in ((0.1, 0), (0.2, 2857)):
        x = readout_signal() + volts * np.sin(2 * np.pi * 1000.0 * t)
        assert metrics.readout(x, 50_000.0, 0.1)["n_jumps"] == jumps


@pytest.mark.parametrize(("volts", "rise_s"), [(0.3, 0.0), (0.3, 4e-4), (1.2, 0.0), (1.2, 4e-4), (1.2, 1e-3)])
def test_one_step_instant_or_smoothed_is_one_jump(volts, rise_s):
    # A smoothed step keeps the third difference above the threshold a little
    # longer than three lags, still less than 3.5 ms.
    x = readout_signal()
    x[200_000:] += volts * np.clip((np.arange(300_000) + 1) / max(rise_s * 50_000, 1), 0.0, 1.0)
    assert metrics.readout(x, 50_000.0, 0.1)["n_jumps"] == 1


# One step of 0.3 V keeps the third difference above the threshold for three
# lags (1.5 ms) before it, and a run longer than three lags plus 2 ms holds two
# jumps: two such steps up to 2 ms (100 samples) apart are one jump, from
# 2.02 ms on two. A step of 0.15 V passes the threshold of 0.2 V only in the
# middle lag: two of them are two runs from 2.5 ms on, apart by more than 2 ms.
@pytest.mark.parametrize(("volts", "apart_s", "jumps"), [
    (0.3, 1e-3, 1), (0.3, 1.5e-3, 1), (0.3, 2e-3, 1), (0.3, 2.02e-3, 2), (0.3, 2.5e-3, 2), (0.3, 3e-3, 2),
    (0.3, 5e-3, 2), (0.15, 2.48e-3, 1), (0.15, 2.5e-3, 2)])
def test_steps_close_together_are_one_jump(volts, apart_s, jumps):
    x = readout_signal()
    x[200_000:] += volts
    x[200_000 + round(apart_s * 50_000):] += volts
    assert metrics.readout(x, 50_000.0, 0.1)["n_jumps"] == jumps


@pytest.mark.parametrize("extra", [0, 1, 2])
def test_readout_of_segments_of_about_three_lags(extra):
    # The third difference needs more than three lags (75 samples at
    # 50 kSa/s); one change needs more than one.
    x = np.zeros(75 + extra)
    x[40:] = 1.0
    r = metrics.readout(x, 50_000.0, 0.1)
    assert r["max_step_v"] == 1.0
    assert r["n_jumps"] == (None if extra == 0 else 1)
    assert metrics.readout(x[:25], 50_000.0, 0.1)["max_step_v"] is None


def test_readout_of_a_constant_segment():
    r = metrics.readout(np.full(1000, 0.25), 1000.0, 0.1)
    assert (r["max_step_v"], r["n_jumps"], r["flat_s"]) == (0.0, 0, 1.0)


def test_readout_stuck_at_a_rail():
    fs = 50_000.0
    x = readout_signal()
    x[200_000:220_000] = -5.0           # 0.4 s at one value
    r = metrics.readout(x, fs, 0.1)
    assert r["flat_s"] == pytest.approx(0.4)
    assert r["min"] == -5.0
    # entering and leaving the rail are two jumps
    assert r["n_jumps"] == 2


def test_readout_at_a_low_sample_rate_uses_one_sample():
    # At 1 kHz, 0.5 ms is half a sample: the change is over one sample.
    x = np.zeros(10_000)
    x[::2] = ADC
    x[5_000:] += 1.0
    r = metrics.readout(x, 1000.0, 0.1)
    assert r["n_jumps"] == 1 and r["max_step_v"] == pytest.approx(1.0 + ADC)
    assert r["flat_s"] == pytest.approx(1e-3)


def test_readout_columns_of_constant_and_nonfinite_chunks():
    rng = np.random.default_rng(32)
    x = np.concatenate([rng.normal(0, 1e-3, 10_000), np.full(10_000, 0.25), rng.normal(0, 1e-3, 10_000)])
    x[25_000] = np.nan
    noise, constant, broken = metrics.compute(x, 1000.0, T0, CFG).chunks
    assert noise["n_jumps"] == 0 and noise["flat_s"] < 0.01
    assert {k: constant[k] for k in ("min", "max", "max_step_v", "n_jumps", "flat_s")} == {
        "min": 0.25, "max": 0.25, "max_step_v": 0.0, "n_jumps": 0, "flat_s": 10.0}
    assert all(broken[k] is None for k in ("min", "max", "max_step_v", "n_jumps", "flat_s", "pt_power_v2"))


# -- the low bands and the pulse tube ----------------------------------------------------

def test_band_powers_of_sines_in_the_bands():
    fs, n = 1000.0, 60_000                # one minute: bins 1/60 Hz apart
    t = np.arange(n) / fs
    x = 0.02 * math.sqrt(2) * np.sin(2 * np.pi * 0.7 * t) + 0.03 * math.sqrt(2) * np.sin(2 * np.pi * 3.3 * t)
    freqs = np.fft.rfftfreq(n, 1 / fs)
    rows, pt = metrics.band_powers(freqs, metrics.periodogram(x, fs, hann(n)), Metrics())
    assert [(r["f_lo"], r["f_hi"]) for r in rows] == [(0.5, 1.0), (1.0, 2.0), (2.0, 4.0), (4.0, 8.0), (8.0, 15.0)]
    power = [r["power_v2"] for r in rows]
    # a sine of rms a puts a^2 into its band
    assert power[0] == pytest.approx(0.02 ** 2, rel=1e-3)
    assert power[2] == pytest.approx(0.03 ** 2, rel=1e-3)
    assert max(power[1], power[3], power[4]) < 1e-9
    assert pt is None                     # no pulse tube configured


@pytest.mark.parametrize("fs", [200.0, 5000.0, 50_000.0])
def test_a_bin_on_an_edge_belongs_to_the_band_above(fs):
    """rfftfreq() gives 0.9999999999999998 for 1 Hz at some sample rates."""
    n = round(60.0 * fs)
    freqs, psd = np.fft.rfftfreq(n, 1 / fs), np.zeros(n // 2 + 1)
    for f_hz in (0.5, 1.0, 2.0, 4.0, 8.0):
        psd[round(f_hz * 60)] = 1.0
    cfg = Metrics()
    powers = [row["power_v2"] for row in metrics.band_powers(freqs, psd, cfg, [])[0]]
    assert powers == pytest.approx([1 / 60] * 5)


def test_kurtosis_of_tiny_values_is_no_number_and_no_error():
    tiny = np.zeros(1000)
    tiny[3] = 1e-80
    m = metrics.compute(tiny, 100.0, datetime(2026, 1, 1, tzinfo=timezone.utc), replace(Metrics(), chunk_s=5.0))
    assert all(chunk["kurtosis"] is None for chunk in m.chunks)


def test_pulse_tube_lines_are_measured_and_left_out_of_the_bands():
    fs, n = 1000.0, 60_000
    t = np.arange(n) / fs
    rng = np.random.default_rng(33)
    pulse_tube = sum(a * math.sqrt(2) * np.sin(2 * np.pi * k * 1.3 * t + k)
                     for k, a in ((1, 0.075), (2, 0.012), (10, 0.002)))
    x = pulse_tube + 0.03 * math.sqrt(2) * np.sin(2 * np.pi * 1.7 * t) + rng.normal(0, 1e-4, n)
    freqs = np.fft.rfftfreq(n, 1 / fs)
    psd = metrics.periodogram(x, fs, hann(n))
    cfg = replace(Metrics(), pulse_tube_hz=1.3)
    rows, pt = metrics.band_powers(freqs, psd, cfg)
    # all lines below 15 Hz, harmonics 1 to 11, each measured as a mode
    assert pt == pytest.approx(0.075 ** 2 + 0.012 ** 2 + 0.002 ** 2, rel=2e-3)
    # The 1-2 Hz band keeps the 1.7 Hz line and loses the pulse tube, but
    # for the 0.05 % of its power that the window spreads beyond its 5 bins.
    assert rows[1]["power_v2"] == pytest.approx(0.03 ** 2, rel=5e-3)
    assert rows[2]["power_v2"] < 1e-6      # 2.6 Hz is gone too
    # without the setting the bands keep every line
    plain, _ = metrics.band_powers(freqs, psd, Metrics())
    assert plain[1]["power_v2"] == pytest.approx(0.075 ** 2 + 0.03 ** 2, rel=2e-3)


def test_tracked_modes_are_left_out_of_the_bands():
    fs, n = 1000.0, 60_000
    t = np.arange(n) / fs
    rng = np.random.default_rng(36)
    mode = 0.3 * math.sqrt(2) * np.sin(2 * np.pi * 12.5 * t)             # the sample, ringing
    springs = 0.02 * math.sqrt(2) * np.sin(2 * np.pi * 9.5 * t)
    x = mode + springs + rng.normal(0, 1e-4, n)
    freqs = np.fft.rfftfreq(n, 1 / fs)
    psd = metrics.periodogram(x, fs, hann(n))
    rows, pt = metrics.band_powers(freqs, psd, Metrics(), [12.5])
    assert rows[4]["power_v2"] == pytest.approx(0.02 ** 2, rel=5e-2)    # 8-15 Hz: the springs only
    assert pt is None
    # chunk by chunk, compute() leaves out the modes it tracks
    cfg = replace(CFG, chunk_s=60.0, modes=(Mode("m", 12.5, 0.5, False),))
    m = metrics.compute(x, fs, T0, cfg)
    assert m.bands[4]["power_v2"] == pytest.approx(0.02 ** 2, rel=5e-2)
    plain = metrics.compute(x, fs, T0, replace(cfg, modes=()))
    assert plain.bands[4]["power_v2"] == pytest.approx(0.3 ** 2 + 0.02 ** 2, rel=5e-3)


def test_pulse_tube_power_is_none_when_no_harmonic_can_be_measured():
    fs, n = 1000.0, 60_000
    x = np.random.default_rng(37).normal(0, 1, n)
    freqs = np.fft.rfftfreq(n, 1 / fs)
    psd = metrics.periodogram(x, fs, hann(n))
    # a pulse tube above the top band edge has no harmonic in the bands
    assert metrics.band_powers(freqs, psd, replace(Metrics(), pulse_tube_hz=20.0))[1] is None


def test_bands_above_half_the_sample_rate_have_no_power():
    fs, n = 20.0, 1200                    # Nyquist 10 Hz: the 8-15 Hz band is cut
    x = np.random.default_rng(34).normal(0, 1, n)
    rows, _ = metrics.band_powers(np.fft.rfftfreq(n, 1 / fs), metrics.periodogram(x, fs, hann(n)), Metrics())
    assert [r["power_v2"] is None for r in rows] == [False, False, False, False, True]


def test_compute_gives_one_band_row_per_chunk_and_band():
    fs = 1000.0
    x = np.random.default_rng(35).normal(0, 1, 36_000)        # 4 chunks of 10 s
    cfg = replace(CFG, pulse_tube_hz=1.3)
    m = metrics.compute(x, fs, T0, cfg)
    assert len(m.bands) == 4 * 5
    assert [row["t"] for row in m.bands[::5]] == [row["t"] for row in m.chunks]
    assert all(type(row["power_v2"]) is float for row in m.bands)
    assert all(type(row["pt_power_v2"]) is float for row in m.chunks)
    # white noise: the bands share the variance in proportion to their width
    # (the 11 lines of the pulse tube take 5 bins of 0.1 Hz each, and are
    # counted in pt_power_v2)
    total = sum(row["power_v2"] for row in m.bands[:5]) + m.chunks[0]["pt_power_v2"]
    assert total == pytest.approx(x[:10_000].var() * 14.5 / 500.0, rel=0.25)


# -- modes ---------------------------------------------------------------------------

def test_mode_frequency_is_recovered_within_the_fft_resolution():
    fs, seconds = 5000.0, 40
    lines = {"mode1": (41.3125, 0.10), "mode2": (64.1875, 0.20), "mode3": (89.5625, 0.05)}
    t = np.arange(int(fs * seconds)) / fs
    x = np.random.default_rng(10).normal(0, 0.005, t.size)
    for f0, amplitude in lines.values():
        x += amplitude * np.sin(2 * np.pi * f0 * t)
    cfg = replace(CFG, modes=CFG.modes + (Mode("placeholder", 120.0), Mode("above_nyquist", 4000.0)))
    m = metrics.compute(x, fs, T0, cfg)

    df = 1.0 / cfg.chunk_s                          # FFT resolution of one chunk
    # mode4-6 have no frequency: no rows
    assert len(m.chunks) == 4 and len(m.modes) == 4 * 5
    assert {row["mode"] for row in m.modes} == {*lines, "placeholder", "above_nyquist"}
    for row in m.modes:
        if row["mode"] in lines:
            f0, amplitude = lines[row["mode"]]
            assert abs(row["freq_hz"] - f0) <= df
            # Peak density of a line: A^2/2 over 1.5 bins, less up to 1.4 dB
            # when the line falls between two bins.
            assert 0.7 < row["psd_peak"] / (amplitude ** 2 / 2 / (1.5 * df)) < 1.01
            assert row["line_power_v2"] == pytest.approx(amplitude ** 2 / 2, rel=0.01)
            # With only 11 bins in the window the median sits on the line's
            # own skirt, which caps the number at about 30 dB.
            assert row["snr_db"] > 25
        elif row["mode"] == "above_nyquist":
            assert (row["freq_hz"], row["psd_peak"], row["snr_db"], row["line_power_v2"]) == (None,) * 4
        else:
            # A placeholder mode with no line: the "peak" is just the highest
            # noise bin of the window.
            assert 0 < row["snr_db"] < 20
            assert abs(row["freq_hz"] - next(mo.f0_hz for mo in cfg.modes if mo.name == row["mode"])) <= 0.5


def test_mode_frequency_is_read_between_the_fft_bins():
    # The lines drift by millihertz; the bins of a 60 s chunk are 16.7 mHz
    # apart. Taken as the centre of the strongest bin, these four frequencies
    # all come out as 64.1833 Hz (bin 3851).
    fs, cfg = 5000.0, replace(Metrics(), modes=(Mode("mode2", 64.1875, 0.5),))
    t = np.arange(int(fs * 90)) / fs                 # one whole chunk, and a last one of half the length
    found = []
    for f0 in (64.1795, 64.1835, 64.1855, 64.1875):
        x = 0.2 * np.sin(2 * np.pi * f0 * t + 1.0) + np.random.default_rng(13).normal(0, 0.005, t.size)
        whole, half = metrics.compute(x, fs, T0, cfg).modes
        assert abs(whole["freq_hz"] - f0) < 5e-5, f0             # 0.05 mHz
        assert abs(half["freq_hz"] - f0) < 1e-4, f0              # bins twice as wide
        found.append(whole["freq_hz"])
    assert np.all(np.diff(found) > 1.9e-3)                       # 2 mHz and 4 mHz steps are seen as such
    assert all(type(f) is float for f in found)


def test_hann_peak_offset():
    # A steady line d bins from the centre of the strongest bin, as the Hann
    # window shows it (no noise): d is recovered exactly, at any amplitude.
    n, k = 4096, 400
    window = hann(n)
    for d in (-0.5, -0.37, -0.01, 0.0, 0.2, 0.499):
        x = 3.0 * np.sin(2 * np.pi * (k + d) * np.arange(n) / n + 0.4)
        psd = metrics.periodogram(x, 1.0, window)
        peak = int(np.argmax(psd))
        assert peak + metrics.hann_peak_offset(psd[peak - 1], psd[peak], psd[peak + 1]) == pytest.approx(
            k + d, abs=1e-4)
    # Never further than half a bin, whatever noise puts into the neighbours.
    assert metrics.hann_peak_offset(1.0, 1.0, 1.0) == 0.5        # as strong as the peak: half-way
    assert metrics.hann_peak_offset(1.0, 1.0, 0.0) == -0.5
    assert metrics.hann_peak_offset(0.0, 1.0, 0.0) == 0.0        # weaker than a line on the bin gives: noise
    assert metrics.hann_peak_offset(0.2, 1.0, 0.1) == 0.0
    assert metrics.hann_peak_offset(0.25, 1.0, 0.25) == 0.0      # a line exactly on the bin


def test_mode_frequency_stays_inside_the_search_window():
    # A line just outside the window: its skirt makes the last bin inside
    # the strongest, and reading between the bins would point out of the window.
    fs, n = 1000.0, 10_000                           # bins 0.1 Hz apart
    freqs = np.fft.rfftfreq(n, 1 / fs)
    x = np.sin(2 * np.pi * 100.52 * np.arange(n) / fs) + np.random.default_rng(14).normal(0, 0.01, n)
    psd = metrics.periodogram(x, fs, hann(n))
    row = metrics._mode_row(freqs, psd, 100.0, 0.5)              # the window ends at 100.5 Hz
    assert 100.4 <= row["freq_hz"] <= 100.5
    inside = metrics._mode_row(freqs, psd, 100.5, 0.5)
    assert inside["freq_hz"] == pytest.approx(100.52, abs=1e-3)


# -- spectrogram ----------------------------------------------------------------------

def test_spectrogram_levels_and_missing_bands():
    fs, sigma = 1000.0, 0.01
    x = np.random.default_rng(11).normal(0, sigma, 20_000)
    m = metrics.compute(x, fs, T0, CFG)
    edges = metrics.band_edges(CFG)
    expected_db = 10 * math.log10(sigma ** 2 / (fs / 2))    # white noise level
    for row in m.spectrogram:
        assert len(row["psd_db"]) == CFG.spectrogram_bands
        for lo, hi, value in zip(edges[:-1], edges[1:], row["psd_db"]):
            if lo >= fs / 2:
                assert value is None                          # band above fs/2
            elif hi - lo > 20.0 and hi <= fs / 2:
                assert value == pytest.approx(expected_db, abs=1.5)   # >= 200 bins averaged


def test_spectrogram_band_without_an_fft_bin_is_none():
    # 1 s chunks: bins every 1 Hz. Band 1 [1.0, 1.085) holds the 1 Hz bin,
    # band 2 [1.085, 1.177) holds none.
    x = np.random.default_rng(12).normal(0, 1, 5000)
    m = metrics.compute(x, 1000.0, T0, replace(CFG, chunk_s=1.0))
    assert len(m.spectrogram) == 5
    assert m.spectrogram[0]["psd_db"][0] is not None
    assert m.spectrogram[0]["psd_db"][1] is None


def test_undefined_numbers_are_none():
    # 1 kHz, three 10 s chunks: ordinary noise, a constant, and a signal so
    # small that every square underflows to zero (no power in any band).
    rng = np.random.default_rng(14)
    x = np.concatenate([rng.normal(0, 1, 10_000), np.full(10_000, 0.25),
                        rng.choice([-1e-200, 1e-200], 10_000)])
    m = metrics.compute(x, 1000.0, T0, CFG)
    noise, constant, silent = m.chunks
    assert noise["rms"] > 0 and math.isfinite(noise["kurtosis"])
    assert (constant["rms"], constant["p2p"], constant["kurtosis"]) == (0.0, 0.0, None)
    assert (silent["rms"], silent["p2p"], silent["kurtosis"]) == (0.0, 2e-200, None)

    by_chunk = [[row for row in m.modes if row["t"] == chunk["t"]] for chunk in m.chunks]
    assert all(len(rows) == len(metrics.tracked(CFG)) for rows in by_chunk)
    assert all(type(row[key]) is float for row in by_chunk[0] for key in ("freq_hz", "psd_peak", "snr_db"))
    assert all(row[key] is None for rows in by_chunk[1:] for row in rows
               for key in ("freq_hz", "psd_peak", "snr_db"))

    edges = metrics.band_edges(CFG)
    above_nyquist = [lo >= 500.0 for lo in edges[:-1]]
    assert 0 < sum(above_nyquist) < CFG.spectrogram_bands
    first, second, third = (row["psd_db"] for row in m.spectrogram)
    assert all((value is None) == above for value, above in zip(first, above_nyquist))
    assert second == third == [None] * CFG.spectrogram_bands           # no power is not -infinity dB

    # the low bands: power in every chunk, None for none; zero for silence
    power = [[row["power_v2"] for row in m.bands if row["t"] == chunk["t"]] for chunk in m.chunks]
    assert all(type(v) is float and v > 0 for v in power[0])
    assert power[1] == [None] * 5                                        # constant: no spectrum
    assert power[2] == [0.0] * 5                                         # every square underflows

    # ... and nothing anywhere is NaN or infinity.
    numbers = [v for row in m.chunks + m.modes + m.bands for v in row.values() if isinstance(v, float)]
    numbers += [v for row in m.spectrogram for v in row["psd_db"] if v is not None]
    numbers += m.spectrum_freq_hz + m.spectrum_psd
    assert len(numbers) > 500 and all(type(v) is float and math.isfinite(v) for v in numbers)


def test_reduced_spectrum_has_the_same_frequencies_whatever_the_psd():
    freqs = np.fft.rfftfreq(10_000, 1 / 5000.0)
    reference, _ = metrics.reduce_spectrum(freqs, np.ones(freqs.size), 2000)
    rng = np.random.default_rng(15)
    spoilt = rng.uniform(0, 1, freqs.size)
    spoilt[100:200] = np.inf
    spoilt[1000:1010] = np.nan
    for psd in (rng.uniform(0, 1, freqs.size), np.zeros(freqs.size), spoilt):
        f, p = metrics.reduce_spectrum(freqs, psd, 2000)
        assert f == reference and len(p) == len(f)
    # What is not a number is None; its frequency stays in the list.
    assert 0 < p.count(None) < len(p) and all(v is None or math.isfinite(v) for v in p)


@pytest.mark.filterwarnings("ignore:overflow encountered:RuntimeWarning",
                            "ignore:invalid value encountered:RuntimeWarning")
def test_files_with_the_same_rate_and_settings_share_one_frequency_grid():
    # Dashboards join the spectra of different files on freq_hz, so the
    # lists must be equal to the last bit, whatever the files contain and
    # however long they are.
    rng = np.random.default_rng(16)
    with_nan = rng.normal(0, 1, 100_000)
    with_nan[5] = np.nan
    signals = {
        "20 s of noise": rng.normal(0, 0.01, 100_000),
        "33.3 s, other level": rng.normal(3.0, 2.0, 166_500),
        "exactly one Welch segment": rng.normal(0, 1, 10_000),
        "constant": np.full(100_000, 1.25),
        "with a NaN": with_nan,
        "too large to square": rng.choice([-1e200, 1e200], 100_000),
    }
    computed = {name: metrics.compute(x, 5000.0, T0, CFG) for name, x in signals.items()}
    reference = computed["20 s of noise"].spectrum_freq_hz
    assert len(reference) > 100
    for name, m in computed.items():
        assert np.array(m.spectrum_freq_hz).tobytes() == np.array(reference).tobytes(), name
        assert len(m.spectrum_psd) == len(reference), name
    assert computed["too large to square"].spectrum_psd == [None] * len(reference)

    # Another rate or other settings: another grid.
    x = signals["20 s of noise"]
    assert metrics.compute(x, 50000.0, T0, CFG).spectrum_freq_hz != reference
    assert metrics.compute(x, 5000.0, T0, replace(CFG, welch_segment_s=1.0)).spectrum_freq_hz != reference
    assert metrics.compute(x, 5000.0, T0, replace(CFG, spectrum_points=1999)).spectrum_freq_hz != reference
    # The one exception: a file shorter than one Welch segment (2 s here).
    # Its spectrum is that of the whole file, on a coarser grid of its own.
    short = metrics.compute(x[:9_999], 5000.0, T0, CFG).spectrum_freq_hz
    assert short and short != reference


def test_results_are_plain_python_numbers():
    x = np.random.default_rng(13).normal(0, 1, 20_000)
    m = metrics.compute(x, 1000.0, T0, CFG)
    plain = (int, float, type(None))
    for name in ("n_samples", "mean", "std", "rms", "min", "max", "n_levels", "adc_step",
                 "effective_bits", "n_nonfinite", "trailing_zeros"):
        assert type(getattr(m, name)) in plain, name
    for row in m.chunks + m.modes + m.bands:
        assert all(type(v) in plain + (str, datetime) for v in row.values())
    assert all(type(v) in plain for row in m.spectrogram for v in row["psd_db"])
    assert all(type(v) is float for v in m.spectrum_freq_hz + m.spectrum_psd)


# -- known answers at the production settings --------------------------------------------

@pytest.mark.parametrize("fs_nominal, wf_increment", [(5000.0, 2e-4), (50000.0, 2e-5)])
def test_known_answers_at_production_settings(fs_nominal, wf_increment):
    # The sampling rate exactly as the worker derives it from the file.
    fs = checks.read_time_base({"wf_increment": wf_increment,
                                "wf_start_time": np.datetime64("2026-04-01T08:00:00.250000")}).fs_hz
    cfg = replace(Metrics(), modes=SYNTH_MODES)        # 60 s chunks, 10 s Welch segments, 96 bands
    rng = np.random.default_rng(42)
    n = round(150.0 * fs_nominal)          # two chunks and exactly half a chunk
    sigma = 0.0123
    noise = rng.normal(0.4, sigma, n)

    # White noise: the integral of the whole-file PSD is the variance, and
    # the level is sigma^2 spread over 0 .. fs/2.
    freqs, psd, _ = metrics.welch(noise, fs, cfg.welch_segment_s)
    assert float(psd.sum() * (freqs[1] - freqs[0])) == pytest.approx(noise.var(), rel=0.01)
    assert float(psd[5:-5].mean()) == pytest.approx(sigma ** 2 / (fs / 2), rel=0.01)

    m = metrics.compute(noise, fs, T0, cfg)

    # The stored (reduced) spectrum keeps that level and still integrates to the variance.
    reduced_f, reduced_psd = np.array(m.spectrum_freq_hz), np.array(m.spectrum_psd)
    assert len(reduced_f) <= cfg.spectrum_points and np.all(np.diff(reduced_f) > 0)
    # (trapezoid rule written out: its numpy name differs between numpy 1 and 2)
    area = float(np.sum((reduced_psd[1:] + reduced_psd[:-1]) / 2 * np.diff(reduced_f)))
    assert area == pytest.approx(noise.var(), rel=0.03)

    # Chunk rule and time stamps.
    times = [row["t"] for row in m.chunks]
    assert times == [T0, T0 + timedelta(seconds=60), T0 + timedelta(seconds=120)]
    assert all(t.utcoffset() == timedelta(0) for t in times)
    assert [row["t"] for row in m.spectrogram] == times
    assert sorted({row["t"] for row in m.modes}) == times
    assert len(metrics.compute(noise[:-1], fs, T0, cfg).chunks) == 2     # one sample short of half a chunk
    assert m.chunks[0]["rms"] == pytest.approx(noise[:round(60 * fs_nominal)].std(), rel=1e-12)

    # Spectrogram bands in dB agree with the whole-file PSD (stationary noise).
    edges = metrics.band_edges(cfg)
    differences = []
    for row in m.spectrogram[:2]:
        assert None not in row["psd_db"]                                  # no empty band at 60 s chunks
        for i, (lo, hi) in enumerate(zip(edges[:-1], edges[1:])):
            if (hi - lo) * cfg.chunk_s >= 100:                            # at least 100 FFT bins averaged
                inside = (freqs >= lo) & (freqs < hi)
                differences.append(row["psd_db"][i] - 10 * math.log10(psd[inside].mean()))
    assert abs(np.mean(differences)) < 0.2 and np.max(np.abs(differences)) < 1.5

    # A sine of amplitude A between two FFT bins, in a little noise.
    amplitude, f0, noise_rms = 0.137, 64.1875, 0.002
    t = np.arange(n) / fs_nominal
    signal_ = rng.normal(0.0, noise_rms, n) + amplitude * np.sin(2 * np.pi * f0 * t + 0.3)
    line_freqs, line_psd, _ = metrics.welch(signal_, fs, cfg.welch_segment_s)
    near = (line_freqs > f0 - 1) & (line_freqs < f0 + 1)
    assert float(line_psd[near].sum() * (line_freqs[1] - line_freqs[0])) == pytest.approx(amplitude ** 2 / 2, rel=0.02)

    one_mode = replace(cfg, modes=(Mode("line", f0, 0.5, True),))
    rows = metrics.compute(signal_, fs, T0, one_mode).modes
    assert len(rows) == 3
    resolution = 1.0 / cfg.chunk_s
    floor = noise_rms ** 2 / (fs / 2)
    for row in rows[:2]:                                                  # the two full chunks
        assert abs(row["freq_hz"] - f0) <= resolution
        # Peak density: A^2/2 over the Hann noise bandwidth (1.5 bins), less
        # up to 1.4 dB when the line sits between bins.
        assert 0.7 < row["psd_peak"] / (amplitude ** 2 / 2 / (1.5 * resolution)) < 1.01
        true_snr_db = 10 * math.log10(row["psd_peak"] / floor)
        assert 20 < row["snr_db"] < true_snr_db + 3


# -- line detection ---------------------------------------------------------------------

DETECT = Metrics(welch_segment_s=10.0)          # bins 0.1 Hz apart
NOISE_PSD = 0.005 ** 2 / 2500.0                  # white noise of 5 mV RMS at 5 kHz, V^2/Hz


def with_lines(lines, seconds=60, fs=5000.0, seed=21):
    """White noise of 5 mV RMS plus sines {f_hz: amplitude}; (freqs, psd) of welch."""
    t = np.arange(int(fs * seconds)) / fs
    x = np.random.default_rng(seed).normal(0, 0.005, t.size)
    for f_hz, amplitude in lines.items():
        x += amplitude * np.sin(2 * np.pi * f_hz * t + f_hz)
    return metrics.welch(x, fs, DETECT.welch_segment_s)[:2]


def test_lines_are_found_strongest_first_and_read_between_the_bins():
    inside = {64.1875: 0.2, 41.3125: 0.1, 89.5625: 0.05, 200.0: 0.03, 150.03: 0.01}
    outside = {5.0: 0.3, 700.0: 0.3}                 # strong, but not in detect_band_hz
    weak = {300.0: 0.0001}                           # about 5 dB above the noise
    lines = metrics.detect_lines(*with_lines({**inside, **outside, **weak}), DETECT)
    assert [row["rank"] for row in lines] == [1, 2, 3, 4, 5]
    assert [row["f_hz"] for row in lines] == pytest.approx(list(inside), abs=0.01)   # a tenth of a bin
    for row, amplitude in zip(lines, inside.values()):
        # A^2/2 spread over the 1.5 bins of a Hann window, less up to 1.4 dB
        # between two bins, over the noise. The skirt of a line 70 dB strong
        # lifts the running median by a few dB more.
        expected = 10 * math.log10(amplitude ** 2 / 2 / (1.5 * 0.1) / NOISE_PSD)
        assert expected - (4.0 if expected > 60 else 2.0) < row["snr_db"] < expected + 1.0


def test_strength_is_the_power_of_a_line_and_not_its_snr():
    # Short segments (bins 0.5 Hz apart): the 5 Hz median window lies on the
    # skirts of strong lines, and their SNR is about the same whatever their
    # power. The order still follows the amplitudes.
    short = replace(DETECT, welch_segment_s=2.0)
    t = np.arange(5000 * 20) / 5000.0
    x = np.random.default_rng(5).normal(0, 0.005, t.size)
    for f_hz, amplitude in ((89.5625, 0.05), (41.3125, 0.1), (64.1875, 0.2)):
        x += amplitude * np.sin(2 * np.pi * f_hz * t)
    lines = metrics.detect_lines(*metrics.welch(x, 5000.0, 2.0)[:2], short)
    assert [row["f_hz"] for row in lines] == pytest.approx([64.1875, 41.3125, 89.5625], abs=0.02)


def test_lines_closer_than_one_hz_are_one_line_and_the_count_is_limited():
    lines = metrics.detect_lines(*with_lines({200.0: 0.05, 200.6: 0.02, 201.2: 0.04, 120.0: 0.01}), DETECT)
    # 200.6 is within 1 Hz of the stronger 200.0; 201.2 is not, so it stays
    assert [row["f_hz"] for row in lines] == pytest.approx([200.0, 201.2, 120.0], abs=0.01)
    few = metrics.detect_lines(*with_lines({200.0: 0.05, 120.0: 0.01, 80.0: 0.03}),
                               replace(DETECT, detect_lines=2))
    assert [row["f_hz"] for row in few] == pytest.approx([200.0, 80.0], abs=0.01)


def test_detection_band_and_threshold_come_from_the_configuration():
    spectrum = with_lines({41.3125: 0.1, 89.5625: 0.05, 150.0: 0.0005})
    band = replace(DETECT, detect_band_hz=(60.0, 140.0))
    assert [row["f_hz"] for row in metrics.detect_lines(*spectrum, band)] == pytest.approx([89.5625], abs=0.01)
    # the 150 Hz line stands about 19 dB above the noise
    assert len(metrics.detect_lines(*spectrum, replace(DETECT, detect_min_snr_db=15.0))) == 3
    assert len(metrics.detect_lines(*spectrum, replace(DETECT, detect_min_snr_db=25.0))) == 2


def test_a_line_read_outside_the_band_is_dropped():
    # The strongest bin of each line is 10.0 or 500.0 Hz, the edges of the
    # band; read between the bins, two of the lines lie outside it.
    assert DETECT.detect_band_hz == (10.0, 500.0)
    assert metrics.detect_lines(*with_lines({9.97: 0.05, 500.04: 0.02}), DETECT) == []
    inside = metrics.detect_lines(*with_lines({10.03: 0.05, 499.97: 0.02}), DETECT)
    assert [row["f_hz"] for row in inside] == pytest.approx([10.03, 499.97], abs=0.005)


def test_no_lines_in_noise_in_silence_or_without_a_spectrum():
    assert metrics.detect_lines(*with_lines({}), DETECT) == []
    freqs = np.fft.rfftfreq(50_000, 1 / 5000.0)
    assert metrics.detect_lines(freqs, np.zeros(freqs.size), DETECT) == []
    assert metrics.detect_lines(np.zeros(0), np.zeros(0), DETECT) == []
    # a band above the Nyquist frequency
    assert metrics.detect_lines(*with_lines({}, fs=500.0), DETECT) == []


def test_compute_gives_the_detected_lines():
    fs = 5000.0
    t = np.arange(int(fs * 40)) / fs
    x = np.random.default_rng(3).normal(0, 0.005, t.size) + 0.2 * np.sin(2 * np.pi * 64.1875 * t)
    m = metrics.compute(x, fs, T0, DETECT)
    (line,) = m.lines
    assert line["rank"] == 1 and line["f_hz"] == pytest.approx(64.1875, abs=0.01) and line["snr_db"] > 50
    assert all(type(line[key]) is float for key in ("f_hz", "snr_db"))
    assert metrics.compute(x, None, None, DETECT).lines == []


def test_lines_are_looked_for_only_in_a_spectrum_averaged_over_three_segments():
    # Of one 10 s segment the PSD of noise alone has several bins 10 dB
    # above the median; over two it still has some now and then.
    fs = 5000.0
    assert metrics.MIN_LINE_SEGMENTS == 3
    for seconds, segments in ((10, 1), (14.9, 1), (15, 2), (19.9, 2), (20, 3)):
        noise = np.random.default_rng(int(seconds * 10)).normal(0, 0.005, int(fs * seconds))
        assert metrics.welch(noise, fs, DETECT.welch_segment_s)[2] == segments
    single = metrics.welch(np.random.default_rng(7).normal(0, 0.005, int(fs * 10)), fs, 10.0)[:2]
    assert len(metrics.detect_lines(*single, DETECT)) >= 3                   # what the rule is for
    for seed in range(20):
        for seconds in (10, 15):
            noise = np.random.default_rng([seed, seconds]).normal(0, 0.005, int(fs * seconds))
            assert metrics.compute(noise, fs, T0, DETECT).lines == []
    # So a real line in such a file is not found either; from 20 s on it is.
    t = np.arange(int(fs * 20)) / fs
    x = np.random.default_rng(8).normal(0, 0.005, t.size) + 0.2 * np.sin(2 * np.pi * 64.1875 * t)
    assert metrics.compute(x[:int(fs * 15)], fs, T0, DETECT).lines == []
    assert [line["f_hz"] for line in metrics.compute(x, fs, T0, DETECT).lines] == pytest.approx([64.1875], abs=0.01)
    # Segments with NaN in them do not count.
    x[:int(fs * 5)] = np.nan
    assert metrics.welch(x, fs, DETECT.welch_segment_s)[2] == 2
    assert metrics.compute(x, fs, T0, DETECT).lines == []


# -- the force on a mode -----------------------------------------------------------------------

def driven_oscillator(force_psd, *, f0, tau, mass, fs, seconds, rng, start=0.0, kick_at=None, kick=0.0):
    """The motion (m) of an oscillator under white force noise of one-sided
    density force_psd (N^2/Hz), integrated exactly in the frame that turns
    with f0, where the force near f0 is complex white noise: the same `rng`
    gives the same motion relative to the line at any f0. `start` is the
    complex amplitude (m) at t = 0. At `kick_at` seconds the amplitude jumps
    by `kick` (m)."""
    n = round(seconds * fs)
    t = np.arange(n) / fs
    w = 2 * np.pi * f0
    pushes = (rng.normal(size=n) + 1j * rng.normal(size=n)) * np.sqrt(force_psd / (4 * fs))  # N s per sample
    if kick_at is not None:
        pushes[round(kick_at * fs)] += kick * mass * w
    growth = np.exp(t / tau)
    amplitude = (start + np.cumsum(growth * -1j * pushes / (mass * w))) / growth
    return (amplitude * np.exp(1j * w * t)).real


MASS, CONV = 1e-6, 1e-7     # kg, m/V


def at_rest(force_psd, f0, tau, rng):
    """A complex amplitude (m) drawn from the equilibrium of that oscillator:
    <|a|^2> = S_F tau / (4 M^2 w^2)."""
    return complex(*rng.normal(size=2)) * math.sqrt(force_psd * tau / (8 * (MASS * 2 * np.pi * f0) ** 2))


def mode_rows(x_v, fs, f0):
    m = metrics.compute(x_v, fs, datetime(2026, 1, 1, tzinfo=timezone.utc),
                        replace(Metrics(), modes=(Mode("m", f0 + 0.1),)))
    return m.modes


def drive_rows(x_v, fs, f0):
    return [row["drive_v2_per_s"] for row in mode_rows(x_v, fs, f0)]


def force_of(rate, f0):
    """Force noise (N^2/Hz) from a mean rate, as view mode_temperature does."""
    return 4 * MASS * MASS * (2 * np.pi * f0) ** 2 * CONV ** 2 * rate


def steps_at_rest(f0, seed, files, true=(100e-18) ** 2, fs=200.0):
    """The net steps and their noise parts (V^2/s) of files of 600 s of a
    mode at rest (ring-down time 20000 s) under the force noise `true`."""
    rng, net, part = np.random.default_rng(seed), [], []
    for _ in range(files):
        x = driven_oscillator(true, f0=f0, tau=20000.0, mass=MASS, fs=fs, seconds=600, rng=rng,
                              start=at_rest(true, f0, 20000.0, rng))
        rows = mode_rows(x / CONV + rng.normal(size=x.size) * 1e-5, fs, f0)
        assert rows[0]["drive_v2_per_s"] is None and None not in [row["drive_v2_per_s"] for row in rows[1:]]
        net += [row["drive_v2_per_s"] for row in rows[1:]]
        part += [row["step_noise_v2_per_s"] for row in rows[1:]]
    return np.array(net), np.array(part)


@pytest.mark.parametrize("f0", [41.25, 41.2437, 89.8712])       # on a bin, 0.38 and 0.27 bins off
def test_the_step_of_a_mode_gives_back_the_force_noise(f0):
    """The steps from chunk to chunk of a mode at rest give the force noise,
    both as their mean and as the median before the noise is taken off,
    over ln 2, less the mean noise part (as the panels do). Compared as
    ratios: the values are near 1e-32."""
    true = (100e-18) ** 2
    net, part = steps_at_rest(f0, round(f0 * 1e4), 80)
    assert force_of(np.mean(net), f0) / true == pytest.approx(1.0, abs=0.12)                       # 720 steps: 4 %
    median = np.median(net + part) / math.log(2) - np.mean(part)
    assert force_of(median, f0) / true == pytest.approx(1.0, abs=0.16)                             # 5 %


def test_a_line_off_the_centre_of_a_bin_gives_the_same_steps():
    """The same motion half a bin off the centre: a step then covers 8 %
    more time (1 + d^2/3), and the steps per second come out the same."""
    on, _ = steps_at_rest(41.25, 3, 40)
    off, _ = steps_at_rest(41.25 + 0.5 / 60.0, 3, 40)
    assert force_of(np.mean(off), 41.25 + 0.5 / 60.0) / force_of(np.mean(on), 41.25) == pytest.approx(1.0, abs=0.04)


def test_detection_noise_alone_is_no_force():
    """A steady line in noise: what the noise adds to the steps is taken off,
    so the mean net step is near zero. The scatter of the mean is 0.05 of
    the noise part; it is 0.14 of it high on average, because the ring reads
    the detection noise 8 % low and the step of noise alone loses less than
    the fit of the phase is corrected for."""
    rng, fs, f0 = np.random.default_rng(8), 200.0, 41.2437
    t = np.arange(int(600 * fs)) / fs
    rows = [row for _ in range(80) for row in mode_rows(
        2e-3 * np.cos(2 * np.pi * f0 * t + 0.3) + rng.normal(size=t.size) * 1e-3, fs, f0)[1:]]
    net = np.mean([row["drive_v2_per_s"] for row in rows])
    part = np.mean([row["step_noise_v2_per_s"] for row in rows])
    # The noise part itself: 2 chunks x 1.5 bins x the PSD / gain^2 over the step time, for d = 0.38.
    d = f0 * 60 - round(f0 * 60)
    one_step = 2 * metrics.HANN_ENBW * (2e-6 / fs) / 60.0 / (np.sinc(d) / (1 - d * d)) ** 2
    assert part / (one_step / (metrics.STEP_TIME * 60.0 * (1 + d * d / 3))) == pytest.approx(0.92, abs=0.03)
    assert -0.05 < net / part < 0.3


def test_without_a_line_there_is_no_step():
    """Noise alone: the strongest bin of the window jumps from chunk to
    chunk, and a step to it would read about 8 times the noise part. No
    chunk reaches MIN_STEP_SNR_DB, so there is no step."""
    rng = np.random.default_rng(12)
    for _ in range(5):
        rows = mode_rows(rng.normal(size=120000) * 1e-5, 200.0, 41.2437)
        assert all(row["snr_db"] < metrics.MIN_STEP_SNR_DB for row in rows)
        assert {(row["drive_v2_per_s"], row["step_noise_v2_per_s"]) for row in rows} == {(None, None)}


def test_the_detection_noise_of_a_hot_driven_mode_is_the_floor():
    """A mode 80 dB above the noise and pushed hard: its own motion and the
    skirt of its line raise the PSD right beside it many times; 2 to 6 half
    widths away the floor is read within 10 % (8 % low for noise alone)."""
    rng, fs, f0 = np.random.default_rng(13), 200.0, 41.2437
    floor = 2 * 1e-5 ** 2 / fs
    noise = []
    for _ in range(4):
        x = driven_oscillator((100e-18) ** 2, f0=f0, tau=20000.0, mass=MASS, fs=fs, seconds=600, rng=rng,
                              start=2e-9)                       # 7000 times its energy at rest
        rows = mode_rows(x / CONV + rng.normal(size=x.size) * 1e-5, fs, f0)
        assert min(row["snr_db"] for row in rows) > 70
        noise += [row["noise_v2_hz"] / floor for row in rows]
    assert 0.85 < np.median(noise) < 1.1


def test_a_kick_stands_out_in_one_chunk():
    rng, fs, f0 = np.random.default_rng(9), 500.0, 41.2437
    x = driven_oscillator((100e-18) ** 2, f0=f0, tau=20000.0, mass=MASS, fs=fs, seconds=600, rng=rng,
                          start=2e-11, kick_at=330.0, kick=2e-10)
    got = drive_rows(x / CONV + rng.normal(size=x.size) * 1e-5, fs, f0)
    usual = np.median(got[1:])
    assert {i for i, rate in enumerate(got) if rate is not None and rate > 20 * usual} <= {5, 6}
    assert max(got[5], got[6]) > 100 * usual


def test_chunks_without_the_line_have_no_step():
    assert metrics.drive_rates([], 60.0) == [] and metrics.drive_rates([None, None], 60.0) == [None, None]
    line = metrics.Line(10, 1e-3 + 0j, 10.2, 1e-6, 0.0)
    rates = metrics.drive_rates([line, line, None, line, line], 60.0)
    assert rates[0] is None and rates[2] is None and rates[3] is None
    # The same line twice, without noise: no step, to rounding (compared with the line's power per second).
    for step in rates[1], rates[4]:
        assert abs(step.drive_v2_per_s) < 1e-12 * line.power_v2 / 60.0 and step.noise_v2_per_s == 0.0
    # Without the detection noise there is nothing to take off.
    assert metrics.drive_rates([line, line, line._replace(noise_v2_hz=None)], 60.0)[2] is None


def test_the_low_spectrum_is_the_mean_chunk_periodogram():
    rng, fs = np.random.default_rng(10), 200.0
    t = np.arange(int(130 * fs)) / fs                # two chunks of 60 s and a rest too short for a third
    x = rng.normal(size=t.size) * 0.01 + 0.1 * np.sin(2 * np.pi * 5.0 * t) + 0.1 * np.sin(2 * np.pi * 5.1 * t)
    m = metrics.compute(x, fs, datetime(2026, 1, 1, tzinfo=timezone.utc), Metrics())
    assert m.spectrum_low_df_hz == pytest.approx(1 / 60)
    assert len(m.spectrum_low_psd) == round(metrics.LOW_SPECTRUM_HZ * 60) + 1
    n = round(60 * fs)
    window = get_window("hann", n)
    both = [metrics.periodogram(x[k * n:(k + 1) * n], fs, window) for k in range(2)]
    np.testing.assert_allclose(m.spectrum_low_psd, np.mean(both, axis=0)[:len(m.spectrum_low_psd)])
    low = np.array(m.spectrum_low_psd)
    assert low[300] > 100 * low[303] and low[306] > 100 * low[303]         # 0.1 Hz apart: two lines
