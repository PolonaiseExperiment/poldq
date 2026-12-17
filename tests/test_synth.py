import re
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from conftest import ALL_BAD, snapshot
from poldq import synth


def read(codec, path):
    data, props, group, channel = codec.read_tdms(path)
    start = props["wf_start_time"].astype("datetime64[us]").item().replace(tzinfo=timezone.utc)
    return data, props, start


def test_same_arguments_give_the_same_bytes(tmp_path):
    for out in ("a", "b"):
        synth.write_archive(tmp_path / out, files=3, seconds=2.0, bad=("spiky",), seed=7)
    def files(out):  # name -> (content hash, size, mtime) of every file
        return {k: v for k, v in snapshot(tmp_path / out).items() if v[0] != "dir"}

    assert len(files("a")) == 3
    assert files("a") == files("b")
    synth.write_archive(tmp_path / "c", files=3, seconds=2.0, bad=("spiky",), seed=8)
    assert files("a").keys() == files("c").keys() and files("a") != files("c")


def test_files_look_like_the_real_ones(codec, synth_archive):
    root, by_kind, files = synth_archive
    assert [f.kind for f in files] == ["good", *ALL_BAD, "good"]
    assert all(f.path.parent == root / "Run99_synthetic" for f in files)
    assert all(re.fullmatch(r"TDMS_\d{8}_\d{6}\.tdms", f.path.name) for f in files)
    assert sorted(f.path.name for f in files) == [f.path.name for f in files]   # names sort by time

    data, props, start = read(codec, files[0].path)
    # what upstream read_tdms and encode need, in the types nptdms gives for real files
    assert data.dtype == np.float64 and data.size == 100_000
    assert isinstance(props["wf_start_time"], np.datetime64)
    assert props["wf_increment"] == pytest.approx(1 / 5000.0)
    assert start == synth.FIRST_START
    # the name is local time (CEST, UTC+2), as in the real archive
    assert files[0].path.name == "TDMS_20260401_100000.tdms"
    # modification time = end of the acquisition, so the files are not "recent"
    end = start + timedelta(seconds=20)
    assert files[0].path.stat().st_mtime == pytest.approx(end.timestamp(), abs=1e-3)


def test_samples_sit_on_an_adc_grid_with_the_three_lines(codec, synth_archive):
    _, by_kind, _ = synth_archive
    data, _, _ = read(codec, by_kind["good"])
    levels = np.unique(data)
    assert levels.size < 4000                                  # quantised, not free floats
    steps = np.diff(levels) / (synth.ADC_STEP_V * synth.ADC_GAIN)
    assert np.allclose(steps, np.round(steps), atol=1e-6)      # every gap is a whole number of steps
    assert abs(data).max() < 1.0
    # amplitude spectrum: a sine of amplitude A shows up as a peak of height A
    spectrum = 2 * np.abs(np.fft.rfft(data - data.mean())) / data.size
    freqs = np.fft.rfftfreq(data.size, 1 / 5000.0)
    assert [f for f, _ in synth.LINES] == [41.3125, 64.1875, 89.5625]
    for f0, amplitude in synth.LINES:
        near = np.abs(freqs - f0) <= 0.5
        peak = np.argmax(np.where(near, spectrum, 0.0))
        assert abs(freqs[peak] - f0) <= 0.05
        assert 0.6 * amplitude < spectrum[peak] <= 1.01 * amplitude   # lower if between two bins
    assert np.median(spectrum) < 1e-4                                 # the rest is noise


def test_consecutive_files_are_about_0_6_s_apart_and_pause_is_minutes(codec, synth_archive):
    _, _, files = synth_archive
    previous_end = None
    for f in files:
        data, props, start = read(codec, f.path)
        if previous_end is not None:
            gap = (start - previous_end).total_seconds()
            if f.kind == "pause":
                assert gap == pytest.approx(300.0, abs=0.1)
            else:
                assert gap == pytest.approx(0.6, abs=0.06)
        previous_end = start + timedelta(seconds=data.size * props["wf_increment"])


def test_each_bad_case_is_what_it_says(codec, synth_archive):
    _, by_kind, _ = synth_archive
    good, _, _ = read(codec, by_kind["good"])

    constant, _, _ = read(codec, by_kind["constant"])
    assert np.unique(constant).size == 1 and constant[0] != 0.0

    zeros, _, _ = read(codec, by_kind["trailing_zeros"])
    assert zeros.size == good.size
    assert not zeros[-25_000:].any() and zeros[:-25_000].any() and zeros[-25_001] != 0.0

    short, _, _ = read(codec, by_kind["short"])
    assert short.size == good.size // 2

    pause, _, _ = read(codec, by_kind["pause"])
    assert pause.size == good.size and abs(pause).max() < 1.0      # the file itself is normal

    spiky, _, _ = read(codec, by_kind["spiky"])
    assert np.count_nonzero(spiky > 8.0) == 10                      # one spike every 2 s
    assert abs(good).max() < 1.0


def test_fs_and_length_arguments(codec, tmp_path):
    (f,) = synth.write_archive(tmp_path, run="RunX", files=1, seconds=1.5, fs=50_000.0)
    data, props, _ = read(codec, f.path)
    assert f.path.parent.name == "RunX"
    assert data.size == 75_000 and props["wf_increment"] == pytest.approx(2e-5)


@pytest.mark.parametrize("kwargs, message", [
    ({"bad": ("melted",)}, "unknown bad case"),
    ({"files": 2, "bad": ("constant", "short")}, "need at least 3 files"),
    ({"seconds": 0.5}, "at least one second"),
])
def test_arguments_that_do_not_fit_are_rejected(tmp_path, kwargs, message):
    with pytest.raises(ValueError, match=message):
        synth.write_archive(tmp_path, **kwargs)
    assert not any(tmp_path.rglob("*.tdms"))


def test_first_start_is_utc():
    assert synth.FIRST_START.tzinfo is timezone.utc
    assert synth.FIRST_START == datetime(2026, 4, 1, 8, 0, 0, 250000, tzinfo=timezone.utc)


# -- names and the live mock -----------------------------------------------------------

@pytest.mark.parametrize("start, name", [
    (datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc), "TDMS_20260701_140000.tdms"),     # CEST, UTC+2
    (datetime(2026, 12, 15, 12, 5, 0, tzinfo=timezone.utc), "TDMS_20261215_130500.tdms"),   # CET, UTC+1
    (datetime(2026, 12, 31, 23, 30, 0, tzinfo=timezone.utc), "TDMS_20270101_003000.tdms"),  # next day there
])
def test_file_names_are_in_the_daq_time_zone(start, name):
    assert synth.DAQ_TIMEZONE == "Europe/Berlin"
    assert synth.file_name(start) == name


@pytest.mark.parametrize("now, name", [
    (datetime(2026, 7, 1, 12, 0, 3, 250000, tzinfo=timezone.utc), "TDMS_20260701_140000.tdms"),
    (datetime(2026, 12, 15, 12, 5, 3, 250000, tzinfo=timezone.utc), "TDMS_20261215_130500.tdms"),
])
def test_mock_file_ends_now_and_is_named_by_its_start_in_local_time(codec, tmp_path, now, name):
    f = synth.write_mock(tmp_path, minutes=0.05, fs=1000.0, now=now)           # 3 s of data
    assert (f.kind, f.path) == ("good", tmp_path / "RunMock" / name)
    data, props, start = read(codec, f.path)
    assert data.size == 3000 and props["wf_increment"] == pytest.approx(1e-3)
    assert start == now - timedelta(seconds=3)                 # wf_start_time is UTC
    end = start + timedelta(seconds=data.size * props["wf_increment"])
    assert abs(end - now) < timedelta(microseconds=2)
    assert f.path.stat().st_mtime == pytest.approx(now.timestamp(), abs=1e-3)
    assert [p.name for p in f.path.parent.iterdir()] == [name]          # nothing left behind


def test_mock_without_a_time_ends_at_the_present(codec, tmp_path):
    before = datetime.now(timezone.utc)
    f = synth.write_mock(tmp_path, run="RunX", minutes=0.02, fs=1000.0)
    after = datetime.now(timezone.utc)
    data, props, start = read(codec, f.path)
    end = start + timedelta(seconds=data.size * props["wf_increment"])
    assert before - timedelta(microseconds=2) <= end <= after
    assert f.path.parent == tmp_path / "RunX"


def test_mock_file_appears_only_when_complete(tmp_path, monkeypatch):
    seen = []
    write = synth._write_tdms

    def watching(path, *args):
        end = write(path, *args)
        # written in full, still under its hidden name, which the scan does not take
        seen.append((path.name, sorted(p.name for p in path.parent.glob("*.tdms"))))
        return end

    monkeypatch.setattr(synth, "_write_tdms", watching)
    f = synth.write_mock(tmp_path, minutes=0.02, fs=1000.0)
    ((hidden, visible),) = seen
    assert hidden == f".{f.path.name}.part" and visible == []
    assert f.path.is_file() and not (f.path.parent / hidden).exists()


def test_mock_bad_every_cycles_through_the_bad_kinds(codec, tmp_path):
    start = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    files = [synth.write_mock(tmp_path, minutes=0.05, fs=1000.0, bad_every=2,
                              now=start + timedelta(minutes=i)) for i in range(10)]
    assert [f.kind for f in files] == ["good", "constant", "good", "trailing_zeros", "good", "short",
                                       "good", "spiky", "good", "constant"]
    assert "pause" not in synth.MOCK_BAD_CASES and set(synth.MOCK_BAD_CASES) < set(synth.BAD_CASES)
    data = {f.kind: read(codec, f.path)[0] for f in files}
    assert np.unique(data["constant"]).size == 1
    assert data["short"].size == data["good"].size // 2
    assert not data["trailing_zeros"][-750:].any()
    assert np.count_nonzero(data["spiky"] > 8.0) == 1            # one spike every 2 s of 3 s
    never = [synth.write_mock(tmp_path / "b", minutes=0.05, fs=1000.0, now=start + timedelta(minutes=i))
             for i in range(3)]
    assert [f.kind for f in never] == ["good"] * 3


def test_mock_never_replaces_a_file(codec, tmp_path):
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    first = synth.write_mock(tmp_path, minutes=0.05, fs=1000.0, now=now)
    before = first.path.read_bytes()
    # Started again within the same second: the name of its start is taken,
    # so its data start a second later. They still end when it was started.
    later = now + timedelta(milliseconds=300)
    again = synth.write_mock(tmp_path, minutes=0.05, fs=1000.0, seed=1, now=later)
    assert first.path.read_bytes() == before
    assert (first.path.name, again.path.name) == ("TDMS_20261215_125957.tdms", "TDMS_20261215_125958.tdms")
    data, props, start = read(codec, again.path)
    assert data.size == 2000 and start == later - timedelta(seconds=2)
    # A file of one second has no second to give.
    one = synth.write_mock(tmp_path / "b", minutes=1 / 60, fs=1000.0, now=now)
    with pytest.raises(FileExistsError, match="exists already"):
        synth.write_mock(tmp_path / "b", minutes=1 / 60, fs=1000.0, now=later)
    assert [p.name for p in one.path.parent.iterdir()] == [one.path.name]


def test_mock_files_keep_apart_when_the_clocks_go_back(codec, tmp_path):
    # Every 10 minutes, as the NixOS timer runs it, through the night the
    # clocks go back: 25 October 2026, 03:00 CEST = 02:00 CET = 01:00 UTC.
    # Local 02:00-03:00 comes round twice, and each start in the second
    # round has the name of a file of the first.
    first = datetime(2026, 10, 25, 0, 10, 0, 500000, tzinfo=timezone.utc)
    ticks = [first + timedelta(minutes=10 * i) for i in range(13)]          # 00:10 to 02:10 UTC
    files = [synth.write_mock(tmp_path, minutes=10, fs=10.0, now=tick) for tick in ticks]
    names = [f.path.name[14:20] for f in files]                              # HHMMSS
    assert names == ["020000", "021000", "022000", "023000", "024000", "025000",       # CEST
                     "020001", "021001", "022001", "023001", "024001", "025001",       # CET
                     "030000"]
    for tick, f in zip(ticks, files):
        data, props, start = read(codec, f.path)
        assert data.size == (5990 if f.path.name.endswith("01.tdms") else 6000)     # a second less
        assert abs(start + timedelta(seconds=data.size * props["wf_increment"]) - tick) < timedelta(microseconds=2)


@pytest.mark.parametrize("kwargs, message", [
    ({"minutes": 0.01}, "at least one second"),
    ({"bad_every": -1}, "cannot be negative"),
])
def test_mock_arguments_that_do_not_fit_are_rejected(tmp_path, kwargs, message):
    with pytest.raises(ValueError, match=message):
        synth.write_mock(tmp_path, **kwargs)
    assert not any(tmp_path.rglob("*"))
