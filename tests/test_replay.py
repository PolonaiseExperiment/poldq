import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from nptdms import TdmsFile, TdmsWriter

from poldq import cli, replay, synth

T0 = synth.FIRST_START


@pytest.fixture
def source(tmp_path):
    """A run folder laid out like the real ones (files in TDMS/), with four
    files of 20 s and a file of a vibration sensor that is not replayed."""
    run_dir = tmp_path / "source" / "Run05_old"
    written = synth.write_archive(tmp_path / "flat", run="Run05_old", files=4, seconds=20.0, seed=3)
    (run_dir / "TDMS").mkdir(parents=True)
    for item in written:
        item.path.rename(run_dir / "TDMS" / item.path.name)
    (run_dir / "Seismometer").mkdir()
    (run_dir / "Seismometer" / "TDMS_20260101_000000.tdms").write_bytes(b"not read")
    return run_dir


def channel(path):
    (group,) = TdmsFile.read(str(path)).groups()
    (ch,) = group.channels()
    return ch


def test_files_are_written_with_their_time_moved_and_the_samples_unchanged(source, tmp_path):
    files, bad = replay.sources(source, T0, T0 + timedelta(hours=1))
    assert len(files) == 4 and bad == [] and [f.relative_dir.as_posix() for f in files] == ["TDMS"] * 4
    start = datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc)
    shift = start - T0
    # Now: the second file's moved end has passed, the third's not.
    now = files[1].t_end + shift + timedelta(seconds=1)
    out = tmp_path / "archive"
    written = replay.replay(source, out, "Replay_Run05", T0, 1.0, start, now=now)
    assert [p.name for p in written] == [synth.file_name(f.t_start + shift) for f in files[:2]]
    assert all(p.parent == out / "Replay_Run05" / "TDMS" for p in written)
    for path, old in zip(written, files):
        new_ch, old_ch = channel(path), channel(old.path)
        assert np.array_equal(new_ch[:], old_ch[:])
        assert replay._utc(new_ch.properties["wf_start_time"]) == old.t_start + shift
        assert new_ch.properties["wf_increment"] == old_ch.properties["wf_increment"]
        root = TdmsFile.read_metadata(str(path)).properties
        assert root["name"] == path.stem and root["poldq_replay_of"] == old.path.name
        # The modification time is the end of the data, as the DAQ leaves it.
        assert path.stat().st_mtime == pytest.approx((old.t_end + shift).timestamp(), abs=1e-3)
    assert not list(out.rglob(".*"))                         # no temporary file left behind

    # Again at the same time: nothing new. Later: the rest, each once.
    assert replay.replay(source, out, "Replay_Run05", T0, 1.0, start, now=now) == []
    later = files[-1].t_end + shift
    assert len(replay.replay(source, out, "Replay_Run05", T0, 1.0, start, now=later)) == 2
    assert len(list((out / "Replay_Run05" / "TDMS").glob("TDMS_*.tdms"))) == 4


def test_only_the_files_that_start_in_the_window_are_replayed(source, tmp_path):
    files, _ = replay.sources(source, T0, T0 + timedelta(hours=1))
    t_from = files[1].t_start
    hours = (files[3].t_start - t_from).total_seconds() / 3600    # files 1 and 2
    start = t_from - timedelta(days=1)                            # all of it in the past
    written = replay.replay(source, tmp_path / "a", "R", t_from, hours, start,
                            now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert len(written) == 2


def test_command_line(source, tmp_path, capsys):
    out = tmp_path / "archive"
    args = ["replay", str(source), str(out), "--run", "Replay", "--from", T0.isoformat(),
            "--hours", "1", "--start", "2020-01-01T00:00:00Z"]
    assert cli.main(args) == 0
    assert len(capsys.readouterr().out.splitlines()) == 4
    assert cli.main([*args[:-1], "2020-01-01T00:00:00"]) == 1        # no time zone
    assert cli.main([*args[:6], T0.isoformat(), "--hours", "0", *args[-2:]]) == 1


LATER = datetime(2030, 1, 1, tzinfo=timezone.utc)      # every file is due


def test_a_source_that_cannot_be_listed_or_has_nothing_in_the_window_is_an_error(source, tmp_path):
    out = tmp_path / "archive"
    with pytest.raises(FileNotFoundError):
        replay.replay(tmp_path / "missing", out, "R", T0, 1.0, T0, now=LATER)
    with pytest.raises(replay.ReplayError, match="no file"):
        replay.replay(source, out, "R", T0 + timedelta(days=30), 1.0, T0, now=LATER)
    if os.geteuid() != 0:                       # root reads it anyway
        (source / "TDMS").chmod(0)
        try:
            # A folder that cannot be listed must not look empty.
            with pytest.raises(PermissionError):
                replay.replay(source, out, "R", T0, 1.0, T0, now=LATER)
        finally:
            (source / "TDMS").chmod(0o755)
    assert not out.exists()


def test_a_damaged_file_is_named_and_does_not_hold_back_the_others(source, tmp_path, caplog):
    damaged = source / "TDMS" / synth.file_name(T0 + timedelta(seconds=30))
    damaged.write_bytes(b"not a TDMS file" * 10)
    # Three hours after the window: not even opened.
    (source / "TDMS" / synth.file_name(T0 + timedelta(hours=4))).write_bytes(b"not a TDMS file" * 10)
    out = tmp_path / "archive"
    with pytest.raises(replay.ReplayError, match="1 file") as error:
        replay.replay(source, out, "R", T0, 1.0, T0, now=LATER)
    assert len(error.value.written) == 4
    assert len(list((out / "R" / "TDMS").glob("TDMS_*.tdms"))) == 4
    assert f"{damaged.name}: ValueError" in caplog.text
    assert synth.file_name(T0 + timedelta(hours=4)) not in caplog.text


def test_a_damaged_index_is_passed_over_and_an_empty_file_is_named(source, tmp_path, caplog):
    first, second = sorted((source / "TDMS").glob("TDMS_*.tdms"))[:2]
    # An index of zeros next to good data, as the DAQ can leave it.
    first.with_name(first.name + "_index").write_bytes(bytes(300))
    # A file the DAQ left empty: nothing to replay, but said.
    empty = source / "TDMS" / synth.file_name(T0 + timedelta(seconds=30))
    empty.write_bytes(b"")
    written = replay.replay(source, tmp_path / "archive", "R", T0, 1.0, T0, now=LATER)
    assert len(written) == 4
    with open(first, "rb") as data:                          # the data alone, past the index
        (group,) = TdmsFile.read(data).groups()
    assert np.array_equal(channel(written[0])[:], group.channels()[0][:])
    assert f"not replayed: {empty} is empty" in caplog.text


def test_an_index_that_hides_samples_does_not_shorten_the_replayed_file(source, tmp_path):
    # An index copied before the file was complete: that of a shorter file.
    first = min((source / "TDMS").glob("TDMS_*.tdms"))
    (short,) = synth.write_archive(tmp_path / "short", run="R", files=1, seconds=10.0, seed=3)
    with TdmsWriter(str(tmp_path / "x.tdms"), index_file=True) as writer:
        writer.write_segment([channel(short.path)])
    (tmp_path / "x.tdms_index").rename(first.with_name(first.name + "_index"))
    with open(first, "rb") as data:
        (group,) = TdmsFile.read(data).groups()
    samples = group.channels()[0][:]
    written = replay.replay(source, tmp_path / "archive", "R", T0, 1.0, T0, now=LATER)
    assert np.array_equal(channel(written[0])[:], samples)


def test_a_file_never_closed_is_warned_about_once_when_it_is_written(source, tmp_path, caplog):
    """Each call lists every file again; a warning each time would fill the log."""
    first = min((source / "TDMS").glob("TDMS_*.tdms"))
    samples = channel(first)[:]
    raw = bytearray(first.read_bytes())
    raw[12:20] = b"\xff" * 8                   # the recorder fills this in when it closes the file
    first.write_bytes(raw)
    run = (source, tmp_path / "archive", "R", T0, 1.0, T0)
    written = replay.replay(*run, now=LATER)
    assert np.array_equal(channel(written[0])[:], samples)
    assert caplog.text.count("Last segment of file has less data than expected") == 1
    caplog.clear()
    assert replay.replay(*run, now=LATER) == [] and caplog.text == ""


def test_a_file_that_cannot_be_written_is_named_and_the_next_is_written(source, tmp_path, monkeypatch, caplog):
    calls = []
    original = TdmsWriter.write_segment

    def fail_second(self, objects):
        calls.append(1)
        if len(calls) == 2:
            raise MemoryError()
        return original(self, objects)

    monkeypatch.setattr(TdmsWriter, "write_segment", fail_second)
    out = tmp_path / "archive"
    with pytest.raises(replay.ReplayError, match="1 file") as error:
        replay.replay(source, out, "R", T0, 1.0, T0, now=LATER)
    assert len(error.value.written) == 3
    assert "MemoryError" in caplog.text
    assert not list(out.rglob(".*"))                         # no temporary file left behind


def test_command_line_errors(source, tmp_path, capsys):
    out = tmp_path / "archive"
    args = ["replay", str(source), str(out), "--run", "Replay", "--hours", "1", "--start", T0.isoformat()]
    assert cli.main([*args, "--from", (T0 + timedelta(days=30)).isoformat()]) == 1   # empty window
    (source / "TDMS" / synth.file_name(T0 + timedelta(seconds=30))).write_bytes(b"damaged" * 10)
    assert cli.main([*args, "--from", T0.isoformat()]) == 1
    assert len(capsys.readouterr().out.splitlines()) == 4                  # the good ones, printed
