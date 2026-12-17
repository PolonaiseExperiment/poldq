from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from poldq import checks
from poldq.checks import BAD, GOOD, WARN, Check
from poldq.config import Checks, Mode
from poldq.metrics import FileMetrics

CFG = Checks()
MODES = (Mode("mode1", 41.3125, 0.5, True), Mode("placeholder", 120.0, 0.5, False))
T0 = datetime(2026, 4, 1, 8, 0, 0, tzinfo=timezone.utc)
GOOD_PROPS = {"wf_increment": 2e-4, "wf_start_time": np.datetime64("2026-04-01T08:00:00.250000")}
GOOD_TIME_BASE = checks.read_time_base(GOOD_PROPS)


def file_metrics(**changes) -> FileMetrics:
    """Metrics of a healthy file, with the given fields replaced."""
    values = dict(
        n_samples=300_000, mean=0.0, std=0.16, rms=0.16, min=-0.4, max=0.4,
        n_levels=2300, adc_step=3.05e-4, effective_bits=11.2, n_nonfinite=0, trailing_zeros=0,
        chunks=[{"t": T0, "rms": 0.16, "p2p": 0.8, "kurtosis": -0.9}],
        modes=[{"t": T0, "mode": "mode1", "freq_hz": 41.3125, "psd_peak": 0.2, "snr_db": 70.0},
               {"t": T0, "mode": "placeholder", "freq_hz": 120.1, "psd_peak": 1e-8, "snr_db": 6.0}],
        spectrogram=[], spectrum_freq_hz=[], spectrum_psd=[], lines=[],
    )
    values.update(changes)
    return FileMetrics(**values)


def run(metrics=None, time_base=GOOD_TIME_BASE, cfg=CFG, modes=MODES) -> dict[str, Check]:
    results = checks.run(time_base, metrics or file_metrics(), cfg, modes)
    assert len({c.name for c in results}) == len(results)
    return {c.name: c for c in results}


def test_healthy_file_passes_every_check():
    results = run()
    assert list(results) == ["readable", "time_base", "finite", "not_constant",
                             "no_trailing_zeros", "spikes", "mode_snr:mode1"]
    assert all(c.quality == GOOD and c.detail is None for c in results.values())
    assert all(c.value is None or type(c.value) is float for c in results.values())
    assert checks.worst(list(results.values())) == GOOD
    assert results["time_base"].value == pytest.approx(5000.0)


def test_what_the_reader_warned_about_makes_the_file_bad():
    # nptdms reads a file that ends early as far as it goes and only warns.
    warning = "the reader warned: Last segment of file has less data than expected"
    results = checks.run(GOOD_TIME_BASE, file_metrics(), CFG, MODES, warning)
    assert [(c.name, c.quality, c.detail) for c in results if c.quality != GOOD] == [("readable", BAD, warning)]
    assert checks.worst(results) == BAD
    assert [c.name for c in results] == list(run())              # the same set of checks as ever


def test_a_note_on_a_clean_read_is_the_detail_of_a_good_check():
    # A last segment that was never closed but holds whole chunks (worker._unclosed_and_whole).
    note = "the last segment was never closed; all 300000 samples up to the end of the file were read"
    results = checks.run(GOOD_TIME_BASE, file_metrics(), CFG, MODES, None, note)
    assert [(c.name, c.quality, c.detail) for c in results if c.detail] == [("readable", GOOD, note)]
    assert checks.worst(results) == GOOD
    warning = "the reader warned: something else"
    results = checks.run(GOOD_TIME_BASE, file_metrics(), CFG, MODES, warning, note)
    assert [(c.name, c.quality, c.detail) for c in results if c.detail] == [("readable", BAD, warning)]


def test_unknown_is_a_file_quality_and_never_a_check_result():
    assert checks.UNKNOWN == "unknown"
    with pytest.raises(KeyError):
        checks.worst([Check("x", checks.UNKNOWN, None, None)])


def test_worst():
    def c(q):
        return Check("x", q, None, None)

    assert checks.worst([]) == GOOD
    assert checks.worst([c(GOOD), c(WARN), c(GOOD)]) == WARN
    assert checks.worst([c(WARN), c(BAD), c(GOOD)]) == BAD


# -- time base ---------------------------------------------------------------------

def test_time_base_good():
    tb = checks.read_time_base(GOOD_PROPS)
    assert tb.ok and tb.problem is None
    assert tb.fs_hz == pytest.approx(5000.0) and tb.increment_s == 2e-4
    assert tb.t_start == datetime(2026, 4, 1, 8, 0, 0, 250000, tzinfo=timezone.utc)


@pytest.mark.parametrize("props, message", [
    ({"wf_start_time": GOOD_PROPS["wf_start_time"]}, "wf_increment missing"),
    ({**GOOD_PROPS, "wf_increment": 0.0}, "not a sane sampling interval"),
    ({**GOOD_PROPS, "wf_increment": -2e-4}, "not a sane sampling interval"),
    ({**GOOD_PROPS, "wf_increment": float("nan")}, "not a sane sampling interval"),
    ({**GOOD_PROPS, "wf_increment": 1e9}, "not a sane sampling interval"),
    ({**GOOD_PROPS, "wf_increment": "0.0002"}, "wf_increment missing or not a number"),
    ({"wf_increment": 2e-4}, "wf_start_time missing"),
    ({**GOOD_PROPS, "wf_start_time": np.datetime64("NaT", "us")}, "wf_start_time missing"),
    ({**GOOD_PROPS, "wf_start_time": "yesterday"}, "wf_start_time missing"),
    # LabVIEW's zero: the clock was never set
    ({**GOOD_PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")}, "before 2000"),
    ({}, "wf_increment missing.*wf_start_time missing"),
])
def test_time_base_bad(props, message):
    tb = checks.read_time_base(props)
    assert not tb.ok
    check = run(time_base=tb)["time_base"]
    assert check.quality == BAD
    import re
    assert re.search(message, check.detail)


# -- data that end in the future (a clock was wrong) -----------------------------------
# `now` is always given here, so nothing depends on the clock of this machine.

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
N = 300_000                                   # one minute at 5 kHz


def ending(after_now: timedelta, increment=2e-4, now=NOW) -> checks.TimeBase:
    """The time base of a one-minute file whose data end `after_now` after `now`."""
    start = now + after_now - timedelta(minutes=1)
    props = {"wf_increment": increment, "wf_start_time": np.datetime64(start.replace(tzinfo=None), "us")}
    return checks.read_time_base(props, N, now)


def test_data_may_end_up_to_one_hour_after_processing():
    assert checks.FUTURE_TOLERANCE == timedelta(hours=1)
    for after_now in (timedelta(days=-3650), timedelta(0), timedelta(minutes=59),
                      checks.FUTURE_TOLERANCE):                       # just inside: exactly one hour
        tb = ending(after_now)
        assert tb.ok and tb.t_start == NOW + after_now - timedelta(minutes=1), after_now
        assert checks.end_time(tb.t_start, tb.increment_s, N) == NOW + after_now


def test_data_that_end_later_than_that_have_no_usable_time_base():
    one_tick = timedelta(microseconds=1)                              # just outside
    for after_now in (checks.FUTURE_TOLERANCE + one_tick, timedelta(hours=2), timedelta(days=4000)):
        tb = ending(after_now)
        assert not tb.ok and tb.t_start is None, after_now
        assert tb.fs_hz == 5000.0 and tb.increment_s == 2e-4          # the usable half is kept
        check = run(time_base=tb)["time_base"]
        assert check.quality == BAD
        assert "more than 1 h after the file was processed (2026-11-26T12:00:00+00:00)" in check.detail
        assert (NOW + after_now).isoformat() in check.detail          # where the data would end
    # It is the END that counts: a start in the past does not save a file
    # whose samples reach into the future (a wrong wf_increment does that).
    started_earlier = {"wf_increment": 1.0, "wf_start_time": np.datetime64("2026-11-26T11:00:00")}
    assert checks.read_time_base(started_earlier, 3600, NOW).ok       # ends now + 0
    assert checks.read_time_base(started_earlier, 2 * 3600, NOW).ok   # ends now + 1 h
    assert not checks.read_time_base(started_earlier, 2 * 3600 + 1, NOW).ok


def test_only_being_ahead_of_the_clock_is_marked_as_something_that_may_pass():
    # The worker stores such a file as an error and looks again an hour later.
    assert checks.read_time_base(GOOD_PROPS, N, NOW).ahead_of_clock is False
    assert ending(timedelta(minutes=59)).ahead_of_clock is False
    for after_now in (checks.FUTURE_TOLERANCE + timedelta(microseconds=1), timedelta(hours=2), timedelta(days=4000)):
        assert ending(after_now).ahead_of_clock is True, after_now
        # ... and the same file is fine once its time has come.
        start = NOW + after_now - timedelta(minutes=1)
        props = {"wf_increment": 2e-4, "wf_start_time": np.datetime64(start.replace(tzinfo=None), "us")}
        assert not checks.read_time_base(props, N, NOW).ok
        assert checks.read_time_base(props, N, NOW + after_now).ok
    # In the file for good, so nothing to come back for:
    never_set = {**GOOD_PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")}
    no_rate_either = {"wf_start_time": np.datetime64("2026-11-27T12:00:00")}
    no_such_date = {"wf_increment": 1.0, "wf_start_time": np.datetime64("9999-12-31T23:59:59")}
    for props in (never_set, no_rate_either, no_such_date, {}):
        tb = checks.read_time_base(props, N, NOW)
        assert not tb.ok and tb.ahead_of_clock is False, props


def test_a_start_in_the_future_is_caught_without_an_increment_and_at_the_end_of_time():
    tomorrow = np.datetime64("2026-11-27T12:00:00")
    tb = checks.read_time_base({"wf_start_time": tomorrow}, N, NOW)
    assert tb.t_start is None and "wf_increment missing" in tb.problem and "a clock is wrong" in tb.problem
    # Python cannot add to the last year it knows; that must not raise.
    last = {"wf_increment": 1.0, "wf_start_time": np.datetime64("9999-12-31T23:59:59")}
    tb = checks.read_time_base(last, N, NOW)
    assert not tb.ok and "a date after the year 9999" in tb.problem


def test_old_data_are_never_in_the_future_and_no_clock_means_no_check():
    # The synthetic files of the other tests are dated 2026-04-01.
    for now in (datetime(2026, 4, 1, 8, 47, 45, tzinfo=timezone.utc), NOW, NOW + timedelta(days=3650)):
        assert checks.read_time_base(GOOD_PROPS, N, now).ok
    assert checks.read_time_base(GOOD_PROPS, N, datetime(2026, 4, 1, 7, 0, tzinfo=timezone.utc)).ok is False
    # Without `now` the question is not asked (callers that only want the rate).
    start = np.datetime64("2099-01-01T00:00:00")
    assert checks.read_time_base({"wf_increment": 2e-4, "wf_start_time": start}, N).ok


def test_time_base_keeps_the_usable_half():
    tb = checks.read_time_base({"wf_increment": 2e-4})
    assert tb.fs_hz == pytest.approx(5000.0) and tb.t_start is None and not tb.ok


def test_time_base_accepts_numpy_and_python_types():
    tb = checks.read_time_base({"wf_increment": np.float64(2e-5),
                                "wf_start_time": datetime(2026, 1, 1, tzinfo=timezone.utc)})
    assert tb.ok and tb.fs_hz == pytest.approx(50_000.0)


def test_sampling_rate_is_stored_as_the_round_number_it_is():
    # 1 / 2e-5 is 49999.99999999999 in floating point; `fs_hz = 50000` in a
    # dashboard query must still match.
    assert 1.0 / 2e-5 != 50000.0
    for increment, fs in [(2e-5, 50000.0), (2e-4, 5000.0), (1e-3, 1000.0)]:
        tb = checks.read_time_base({**GOOD_PROPS, "wf_increment": increment})
        assert tb.fs_hz == fs and tb.increment_s == increment        # exactly
        assert run(time_base=tb)["time_base"].value == fs
    # a rate that really is odd is kept
    assert checks.read_time_base({**GOOD_PROPS, "wf_increment": 2.0001e-4}).fs_hz == pytest.approx(
        4999.750012, abs=1e-6)


# -- one good and one bad case per check ------------------------------------------------

def test_finite():
    assert run(file_metrics(n_nonfinite=0))["finite"].quality == GOOD
    check = run(file_metrics(n_nonfinite=3))["finite"]
    assert (check.quality, check.value) == (BAD, 3) and "3 NaN/Inf" in check.detail
    # the limit is configurable
    assert run(file_metrics(n_nonfinite=3), cfg=Checks(max_nonfinite=3))["finite"].quality == GOOD


def test_not_constant():
    assert run(file_metrics(n_levels=2))["not_constant"].quality == GOOD
    check = run(file_metrics(n_levels=1))["not_constant"]
    assert (check.quality, check.value) == (BAD, 1) and "1 distinct value" in check.detail
    assert run(file_metrics(n_levels=0))["not_constant"].quality == BAD


def test_no_trailing_zeros():
    assert run(file_metrics(trailing_zeros=100))["no_trailing_zeros"].quality == GOOD
    check = run(file_metrics(trailing_zeros=101))["no_trailing_zeros"]
    assert (check.quality, check.value) == (BAD, 101) and "101 exact zeros" in check.detail


def test_spikes():
    def chunks(*kurtosis):
        return [{"t": T0, "rms": 0.1, "p2p": 1.0, "kurtosis": k} for k in kurtosis]

    assert run(file_metrics(chunks=chunks(0.1, 49.9)))["spikes"].quality == GOOD
    check = run(file_metrics(chunks=chunks(0.1, 80.0, None, 50.1)))["spikes"]
    assert (check.quality, check.value) == (WARN, 80.0)
    assert "2 of 3 chunks" in check.detail
    # nothing to test is not a warning
    assert run(file_metrics(chunks=[]))["spikes"].quality == GOOD
    assert run(file_metrics(chunks=chunks(None)))["spikes"].value is None


def test_mode_snr():
    def modes(*snr):
        return [{"t": T0, "mode": "mode1", "freq_hz": 41.3125, "psd_peak": 1.0, "snr_db": s} for s in snr]

    assert run(file_metrics(modes=modes(9.0, 30.0, 40.0)))["mode_snr:mode1"].quality == GOOD
    check = run(file_metrics(modes=modes(9.0, 9.5, 40.0)))["mode_snr:mode1"]   # median 9.5
    assert (check.quality, check.value) == (WARN, 9.5) and "median SNR 9.5 dB" in check.detail
    # a line that could not be measured at all is a warning too
    for unmeasured in (modes(None, None), []):
        check = run(file_metrics(modes=unmeasured))["mode_snr:mode1"]
        assert (check.quality, check.value) == (WARN, None)


def test_mode_without_check_snr_is_tracked_but_never_checked():
    weak = [{"t": T0, "mode": "placeholder", "freq_hz": 120.0, "psd_peak": 1e-9, "snr_db": 1.0},
            {"t": T0, "mode": "mode1", "freq_hz": 41.3125, "psd_peak": 1.0, "snr_db": 60.0}]
    results = run(file_metrics(modes=weak))
    assert "mode_snr:placeholder" not in results
    assert checks.worst(list(results.values())) == GOOD


def test_file_quality_is_the_worst_check():
    results = run(file_metrics(trailing_zeros=5000,
                               chunks=[{"t": T0, "rms": 0.1, "p2p": 1.0, "kurtosis": 500.0}]))
    assert results["spikes"].quality == WARN and results["no_trailing_zeros"].quality == BAD
    assert checks.worst(list(results.values())) == BAD


def test_mode_without_a_frequency_is_not_checked_even_with_check_snr():
    modes = MODES + (Mode("unknown_yet", None, 0.5, True),)
    results = run(modes=modes)
    assert "mode_snr:unknown_yet" not in results and "mode_snr:mode1" in results
    assert checks.worst(list(results.values())) == GOOD
