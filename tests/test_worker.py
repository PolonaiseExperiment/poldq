import errno
import gc
import hashlib
import io
import json
import math
import multiprocessing
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from psycopg.types.json import Jsonb

from conftest import snapshot
from poldq import __version__, checks, metrics, scan, store, synth, worker
from poldq.config import BEGINNING, DEFAULT_LEVITATION, ConfigError, Levitation
from poldq.store import JsonlStore, Known, PostgresStore

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")


def tables(records) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for table, row in records:
        out.setdefault(table, []).append(row)
    return out


def candidate_for(root, path):
    c, found_root = scan.single_file(path, str(root))
    assert found_root == root.resolve()
    return c


def process(make_cfg, root, path, **sections):
    cfg = make_cfg(archive={"root": str(root), "skip_recent_minutes": 0}, **sections)
    return worker.process_file(cfg, candidate_for(root, path))


def test_the_index_beside_a_file_is_not_believed(make_cfg, tmp_path):
    """An index copied before the file was complete describes a part of the
    data, and nptdms believes it before the file."""
    from nptdms import ChannelObject, TdmsFile, TdmsWriter

    root = tmp_path / "archive"
    path = root / "Run1" / "TDMS_a.tdms"
    path.parent.mkdir(parents=True)
    samples = np.random.default_rng(0).integers(-2000, 2000, size=30_000) * 1.25e-4
    with TdmsWriter(str(path)) as out:
        for part in np.split(samples, [5_000]):
            out.write_segment([ChannelObject("Group", "Channel", part, properties=GOOD_PROPS)])
    index = path.with_suffix(".tdms_index")
    data, whole = path.read_bytes(), b""
    first = 28 + int.from_bytes(data[20:28], "little")       # the first segment's header and metadata
    cfg_ = {"chunk_s": 2.0}
    for content in (b"TDSh" + data[4:first], b"\0" * first, whole):
        index.write_bytes(content)
        (f,) = tables(process(make_cfg, root, path, metrics=cfg_))["files"]
        assert (f["n_samples"], f["error"]) == (samples.size, None)
    # What nptdms makes of the short index by itself.
    index.write_bytes(b"TDSh" + data[4:first])
    with TdmsFile.open(path) as tdms:
        assert len(tdms["Group"]["Channel"]) == 5_000


# -- process_file ----------------------------------------------------------------------

def test_good_file_end_to_end(make_cfg, synth_archive, schema, codec, tmp_path):
    root, by_kind, _ = synth_archive
    before = snapshot(root)
    records = process(make_cfg, root, by_kind["good"])
    t = tables(records)

    assert records[0][0] == "files"                         # the files row comes first
    assert {k: len(v) for k, v in t.items()} == {
        "files": 1, "checks": 9, "chunks": 2, "modes": 6, "band_power": 10, "spectra": 1, "spectra_low": 1,
        "spectra_fine": 250, "spectrogram": 2,
        "compression": 1, "detected_lines": 3}
    (f,) = t["files"]
    assert f["path"] == "Run99_synthetic/TDMS_20260401_100000.tdms"
    assert (f["run"], f["name"]) == ("Run99_synthetic", "TDMS_20260401_100000.tdms")
    assert f["size_bytes"] == by_kind["good"].stat().st_size
    assert f["t_start"] == synth.FIRST_START
    assert f["t_end"] == synth.FIRST_START + timedelta(seconds=20)
    assert f["fs_hz"] == pytest.approx(5000.0) and f["n_samples"] == 100_000
    assert f["duration_s"] == pytest.approx(20.0)
    assert (f["quality"], f["error"], f["worker_version"]) == ("good", None, __version__)
    assert f["n_levels"] > 1000 and f["adc_step"] == pytest.approx(synth.ADC_STEP_V * synth.ADC_GAIN, rel=1e-6)
    assert f["props"]["wf_start_time"] == "2026-04-01T08:00:00.250000Z"
    assert f["props"]["wf_increment"] == pytest.approx(2e-4)
    json.dumps(f["props"])                                   # JSON-safe

    assert [c["name"] for c in t["checks"]] == [
        "readable", "time_base", "finite", "not_constant", "no_trailing_zeros", "spikes",
        "mode_snr:mode1", "mode_snr:mode2", "mode_snr:mode3"]
    assert all(c["quality"] == "good" for c in t["checks"])
    assert [c["t"] for c in t["chunks"]] == [f["t_start"], f["t_start"] + timedelta(seconds=10)]
    # mode4-6 have no frequency yet: not tracked
    assert {m["mode"] for m in t["modes"]} == {"mode1", "mode2", "mode3"}
    # the three lines of the synthetic signal, strongest first
    assert [line["rank"] for line in t["detected_lines"]] == [1, 2, 3]
    assert [line["f_hz"] for line in t["detected_lines"]] == pytest.approx([64.1875, 41.3125, 89.5625], abs=0.01)
    assert len(t["spectra"][0]["freq_hz"]) == len(t["spectra"][0]["psd"]) > 100
    assert all(len(s["psd_db"]) == 96 for s in t["spectrogram"])

    (c,) = t["compression"]
    assert (c["status"], c["exact"]) == ("done", True)
    assert (tmp_path / "compressed" / c["flac_path"]).is_file()
    assert c["flac_path"] == "Run99_synthetic/TDMS_20260401_100000.flac"
    # The numbers are of the samples of this copy, read back from the disk.
    assert (c["verified"], c["codec"]) == (True, worker.compress.codec_id(codec)) and c["decode_s"] >= 0
    assert f["data_xxh64"] == c["data_xxh64"] == codec.data_xxh64(codec.read_tdms(by_kind["good"])[0])
    assert records[-1][0] == "compression"                  # and its row comes last

    # every record has the same path, and every NOT NULL column has a value
    assert store.file_path(records) == f["path"]
    for table, row in records:
        prepared = store.prepare(table, row)
        for name, column in schema.tables[table].items():
            if column.not_null:
                assert prepared[name] is not None, (table, name)

    out = io.StringIO()
    JsonlStore(out).write_file(records)                      # and all of it can be written
    assert len(out.getvalue().splitlines()) == len(records)
    assert snapshot(root) == before                          # the archive was only read


@pytest.mark.parametrize("kind, quality, failing", [
    ("constant", "bad", {"not_constant": "bad", "mode_snr:mode1": "warn",
                         "mode_snr:mode2": "warn", "mode_snr:mode3": "warn"}),
    ("trailing_zeros", "bad", {"no_trailing_zeros": "bad"}),
    ("short", "good", {}),                # short is only wrong relative to its run (a view)
    ("pause", "good", {}),                # so is a gap
    ("spiky", "warn", {"spikes": "warn"}),
])
def test_bad_synthetic_files(make_cfg, synth_archive, kind, quality, failing):
    root, by_kind, _ = synth_archive
    t = tables(process(make_cfg, root, by_kind[kind], compression={"enabled": False}))
    assert t["files"][0]["quality"] == quality
    assert {c["name"]: c["quality"] for c in t["checks"] if c["quality"] != "good"} == failing
    assert all(c["detail"] for c in t["checks"] if c["quality"] != "good")
    # No copy is kept, but the numbers come from one, made and read back in a scratch directory.
    (c,) = t["compression"]
    assert (c["status"], c["reason"], c["flac_path"], c["exact"], c["verified"]) == (
        "skipped", worker.COPIES_OFF, None, True, True)
    assert worker.COPIES_OFF == "compression.enabled is false"
    assert c["data_xxh64"] == t["files"][0]["data_xxh64"] is not None
    if kind == "short":
        assert t["files"][0]["n_samples"] == 50_000 and len(t["chunks"]) == 1
    if kind == "trailing_zeros":
        assert t["files"][0]["trailing_zeros"] == 25_000


def write_tdms(path, channels, properties, data=None):
    from nptdms import ChannelObject, TdmsWriter

    data = np.arange(1000.0) if data is None else data
    path.parent.mkdir(parents=True, exist_ok=True)
    with TdmsWriter(str(path)) as writer:
        writer.write_segment([ChannelObject("Group", name, data, properties=properties)
                              for name in channels])
    return path


GOOD_PROPS = {"wf_increment": 2e-4, "wf_start_time": np.datetime64("2026-04-01T08:00:00.250000")}


def start_time(t: datetime) -> np.datetime64:
    """A UTC time as nptdms hands out wf_start_time."""
    return np.datetime64(t.astimezone(timezone.utc).replace(tzinfo=None), "us")


def write_odd_file(path, case):
    """A file the reader gives no samples of. The last three are refused by
    design (upstream: CodecUnsupported); so are the two cut ones, in which
    upstream finds no channel at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    whole = write_tdms(path.with_name("whole"), ["Channel"], GOOD_PROPS).read_bytes()
    path.with_name("whole").unlink()
    if case == "garbage":
        path.write_bytes(b"this is not a TDMS file" * 100)
    elif case == "empty":
        path.write_bytes(b"")
    elif case == "cut in the lead-in":
        path.write_bytes(whole[:20])
    elif case == "cut in the metadata":
        path.write_bytes(whole[:150])
    elif case == "two channels":
        write_tdms(path, ["A", "B"], GOOD_PROPS)
    elif case == "two groups":
        from nptdms import ChannelObject, TdmsWriter

        with TdmsWriter(str(path)) as writer:
            writer.write_segment([ChannelObject(group, "Channel", np.arange(1000.0), properties=GOOD_PROPS)
                                  for group in ("One", "Two")])
    else:
        assert case == "NI scaling"
        write_tdms(path, ["Channel"], {**GOOD_PROPS, "NI_Scaling_Status": "unscaled"})
    return path


UNREADABLE = ["garbage", "empty", "cut in the lead-in", "cut in the metadata"]
NOT_TAKEN = ["two channels", "two groups", "NI scaling"]


@pytest.mark.parametrize("case", UNREADABLE + NOT_TAKEN)
def test_file_without_samples_still_gives_a_files_row(make_cfg, tmp_path, schema, case):
    root = tmp_path / "archive"
    path = write_odd_file(root / "Run1" / "TDMS_20260101_000000.tdms", case)

    records = process(make_cfg, root, path)
    assert [table for table, _ in records] == ["files", "checks"]
    f, check = records[0][1], records[1][1]
    assert (f["path"], f["run"], f["size_bytes"]) == ("Run1/TDMS_20260101_000000.tdms", "Run1", path.stat().st_size)
    assert f.get("t_start") is None and f.get("t_end") is None
    assert (check["name"], check["quality"]) == ("readable", "bad") and check["detail"]
    if case in UNREADABLE:
        # May be the share and not the file: the error brings the hourly retry.
        assert f["quality"] == "bad" and f["error"] == check["detail"]
    else:
        # That is how the file is. No error, so no retry; and no verdict on data nobody read.
        assert f["quality"] == "unknown" and f["error"] is None
        assert check["detail"].startswith("CodecUnsupported: ")
    for table, row in records:              # still a complete, storable set of rows
        prepared = store.prepare(table, row)
        assert all(prepared[n] is not None for n, c in schema.tables[table].items()
                   if c.not_null and not c.has_default)
    known = JsonlStore(io.StringIO())
    known.write_file(records)
    assert known.known()[f["path"]].failed is (case in UNREADABLE)
    assert not (tmp_path / "compressed").exists()


def test_missing_file_gives_an_error_row(make_cfg, tmp_path):
    cfg = make_cfg()
    gone = scan.Candidate("Run1/gone.tdms", "Run1", 10, datetime(2026, 1, 1, tzinfo=timezone.utc))
    records = worker.process_file(cfg, gone)
    assert records[0][1]["quality"] == "bad" and "gone.tdms" in records[0][1]["error"]


def test_file_without_a_time_base(make_cfg, tmp_path, schema):
    # Without a sample rate there is no FLAC file, and every number comes
    # from a FLAC copy: so there are none.
    root = tmp_path / "archive"
    path = write_tdms(root / "Run1" / "TDMS_20260101_000000.tdms", ["Channel"], {"unit_string": "Volts"})
    records = process(make_cfg, root, path)
    assert [table for table, _ in records] == ["files", "checks", "checks", "compression"]
    t = tables(records)
    (f,) = t["files"]
    # Nothing is known about the data; there is nothing to come back for.
    assert (f["quality"], f["error"], store.prepare("files", f)["data_xxh64"]) == ("unknown", None, None)
    assert {"t_start", "t_end", "fs_hz", "n_samples", "duration_s", "n_levels", "props"}.isdisjoint(f)
    reason = ("no usable time base: wf_increment missing or not a number (None); "
              "wf_start_time missing or not a time (None)")
    assert [(c["name"], c["quality"], c["detail"]) for c in t["checks"]] == [
        ("readable", "good", None), ("flac_copy", "bad", reason)]
    (c,) = t["compression"]
    assert (c["status"], c["reason"], c["exact"], c["verified"], c["data_xxh64"]) == (
        "skipped", reason, None, False, None)
    assert not (tmp_path / "compressed").exists()
    known = JsonlStore(io.StringIO())
    known.write_file(records)                                # a complete, storable set of rows
    assert known.known()[f["path"]].failed is False          # and final
    for table, row in records:
        prepared = store.prepare(table, row)
        assert all(prepared[n] is not None for n, column in schema.tables[table].items() if column.not_null)


# -- time stamps in the future -----------------------------------------------------------

def test_file_from_the_future_is_not_placed_in_time(make_cfg, tmp_path):
    # max(files.t_end) is "the newest data" for an alert and a dashboard
    # tile. One file dated next year would keep both content for a year.
    # (A day ahead and half an hour ahead: far enough from the limit of one
    # hour that the clock of this machine does not matter.)
    root = tmp_path / "archive"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ahead = write_tdms(root / "Run1" / "TDMS_ahead.tdms", ["Channel"],
                       {**GOOD_PROPS, "wf_start_time": start_time(now + timedelta(days=1))})
    t = tables(process(make_cfg, root, ahead))
    (f,) = t["files"]
    # An error, unlike a clock that was never set: the verdict depends on
    # the clock of this machine and on the day, so the file is tried again.
    assert f["quality"] == "bad"
    assert f["error"].startswith("time_base: wf_start_time=") and f["error"].endswith(": a clock is wrong")
    assert f["t_start"] is None and f["t_end"] is None
    assert f["fs_hz"] == 5000.0 and f["duration_s"] == pytest.approx(0.2) and f["n_samples"] == 1000
    (time_base,) = [c for c in t["checks"] if c["name"] == "time_base"]
    assert time_base["quality"] == "bad" and "after the file was processed" in time_base["detail"]
    assert "chunks" not in t and "modes" not in t and "spectra" not in t and "spectrogram" not in t
    assert t["compression"][0]["status"] == "skipped" and "a clock is wrong" in t["compression"][0]["reason"]

    # Two clocks that disagree by half an hour are not a reason to drop a file.
    skewed = write_tdms(root / "Run1" / "TDMS_skewed.tdms", ["Channel"],
                        {**GOOD_PROPS, "wf_start_time": start_time(now + timedelta(minutes=30))})
    (f,) = tables(process(make_cfg, root, skewed))["files"]
    assert f["t_start"] == now + timedelta(minutes=30)
    assert f["t_end"] == f["t_start"] + timedelta(seconds=0.2)


def analyse(make_cfg, props, samples, processed_at) -> dict[str, list[dict]]:
    """worker._analyse for data that were "read" at a moment of our choosing."""
    cfg = make_cfg(compression={"enabled": False})
    candidate = scan.Candidate("Run1/f.tdms", "Run1", samples.nbytes, processed_at)
    base = {**worker._base_row(candidate), "processed_at": processed_at}
    return tables(worker._analyse(cfg, base, samples, props))


PROCESSED_AT = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
TEN_SECONDS = np.random.default_rng(20).normal(0.0, 0.01, 50_000)      # at 5 kHz


@pytest.mark.parametrize("beyond_the_tolerance, placed", [
    (timedelta(0), True),                       # ends exactly one hour after processing: just inside
    (timedelta(microseconds=1), False),         # just outside
])
def test_data_may_end_one_hour_after_processing_and_no_later(make_cfg, beyond_the_tolerance, placed):
    end = PROCESSED_AT + checks.FUTURE_TOLERANCE + beyond_the_tolerance
    start = end - timedelta(seconds=10)
    t = analyse(make_cfg, {"wf_increment": 2e-4, "wf_start_time": start_time(start)}, TEN_SECONDS, PROCESSED_AT)
    (f,) = t["files"]
    time_base = {c["name"]: c for c in t["checks"]}["time_base"]
    if placed:
        assert (f["t_start"], f["t_end"], time_base["quality"]) == (start, end, "good")
        assert len(t["chunks"]) == 1 and f["quality"] != "bad"
    else:
        assert (f["t_start"], f["t_end"], time_base["quality"]) == (None, None, "bad")
        assert f["quality"] == "bad" and "chunks" not in t
        assert "more than 1 h after the file was processed" in time_base["detail"]
        assert f["error"] == "time_base: " + time_base["detail"]
    assert f["processed_at"] == PROCESSED_AT and f["duration_s"] == pytest.approx(10.0)


def test_a_file_ahead_of_the_clock_is_an_error_until_its_time_has_come(make_cfg):
    # The same file, looked at again later (or by a worker whose clock has
    # been put right): now it has its place in time and no error.
    start = PROCESSED_AT + timedelta(hours=2)
    props = {"wf_increment": 2e-4, "wf_start_time": start_time(start)}
    (early,) = analyse(make_cfg, props, TEN_SECONDS, PROCESSED_AT)["files"]
    assert early["error"] and early["t_start"] is None
    t = analyse(make_cfg, props, TEN_SECONDS, PROCESSED_AT + timedelta(hours=1, seconds=10))
    (later,) = t["files"]
    assert (later["error"], later["t_start"]) == (None, start) and later["quality"] != "bad"
    assert len(t["chunks"]) == 1

    # What no later look can cure is no error: the worker does not come back for it.
    for wrong in ({"wf_increment": 2e-4, "wf_start_time": np.datetime64("1904-01-01T00:00:00")},   # never set
                  {"wf_start_time": start_time(start)},                                            # no rate either
                  {"wf_increment": 2e-4, "wf_start_time": np.datetime64("9999-12-31T23:59:59")}):   # no such date
        (f,) = analyse(make_cfg, wrong, TEN_SECONDS, PROCESSED_AT)["files"]
        assert (f["error"], f["t_start"], f["quality"]) == (None, None, "bad"), wrong


# -- files that end early ------------------------------------------------------------------

@pytest.mark.parametrize("kept", ["90 %", "all but one byte"])
def test_a_file_that_ends_early_is_bad_and_gets_no_flac_copy(make_cfg, synth_archive, tmp_path, kept):
    # nptdms returns the samples that are there and only logs a warning.
    # Without it such a file looked like a short good one, copy marked exact.
    # (Its numbers come from a copy of the samples read, made in a scratch
    # directory and deleted: a copy that is kept would be taken for one of
    # the whole file.)
    _, by_kind, _ = synth_archive
    raw = by_kind["good"].read_bytes()
    root = tmp_path / "archive"
    path = root / "Run1" / by_kind["good"].name
    path.parent.mkdir(parents=True)
    path.write_bytes(raw[:len(raw) * 9 // 10] if kept == "90 %" else raw[:-1])

    t = tables(process(make_cfg, root, path))
    (f,) = t["files"]
    assert f["quality"] == "bad" and f["error"] is None        # in the file for good: no retry
    assert 80_000 < f["n_samples"] < 100_000 and f["t_start"] == synth.FIRST_START     # what is there is described
    failing = {c["name"]: c for c in t["checks"] if c["quality"] != "good"}
    assert list(failing) == ["readable"] and failing["readable"]["quality"] == "bad"
    assert failing["readable"]["detail"].startswith("the reader warned: Last segment of file has less data")
    (c,) = t["compression"]
    assert (c["status"], c["flac_path"], c["exact"], c["verified"]) == ("skipped", None, True, True)
    assert (c["flac_bytes"], c["sidecar_bytes"], c["ratio"], c["bits_on_disk"]) == (None,) * 4
    assert c["reason"] == "the file was not read cleanly: " + failing["readable"]["detail"]
    assert c["data_xxh64"] == f["data_xxh64"] is not None
    assert not (tmp_path / "compressed").exists()

    # The whole file, read by the same process afterwards, is not blamed for it.
    path.write_bytes(raw)
    t = tables(process(make_cfg, root, path))
    assert t["files"][0]["quality"] == "good" and t["compression"][0]["status"] == "done"


CHUNK = 5_000       # samples


def write_as_the_recorder(path: Path, source: Path, ending: str, cut: int = 0) -> np.ndarray:
    """The samples and properties of the TDMS file `source`, written to
    `path` as a recorder lays out a file: a first segment of one chunk of
    CHUNK samples with the properties, then one segment of all the other
    chunks. The lead-in of that last segment gives its length ('closed'), or
    nothing (UNCLOSED: 'unclosed'), or a length one chunk longer than what
    follows ('short'). The last `cut` bytes are then left out. Returns the
    samples."""
    from nptdms import ChannelObject, TdmsFile, TdmsWriter

    channel = TdmsFile.read(source)["Group"]["Channel"]
    samples = channel[:]
    assert samples.size % CHUNK == 0 and samples.size > 2 * CHUNK
    path.parent.mkdir(parents=True, exist_ok=True)
    with TdmsWriter(str(path)) as out:
        out.write_segment([ChannelObject("Group", "Channel", samples[:CHUNK], properties=channel.properties)])
        out.write_segment([ChannelObject("Group", "Channel", samples[CHUNK:2 * CHUNK])])
    raw = bytearray(path.read_bytes() + samples[2 * CHUNK:].tobytes())
    last = worker.LEAD_IN_BYTES + int.from_bytes(raw[12:20], "little")      # where the second segment begins
    length = len(raw) - last - worker.LEAD_IN_BYTES
    offset = {"closed": length, "unclosed": worker.UNCLOSED, "short": length + 8 * CHUNK}[ending]
    raw[last + 12:last + 20] = offset.to_bytes(8, "little")
    path.write_bytes(raw[:len(raw) - cut])
    return samples


@pytest.mark.parametrize("ending, cut, n_read, readable", [
    ("closed", 0, 100_000, "good"),
    ("unclosed", 0, 100_000, "good"),
    # One whole chunk less: nothing is cut. (Whether a file is too short is
    # judged against its run: flag DUR!= in view file_timeline.)
    ("unclosed", 8 * CHUNK, 95_000, "good"),
    ("unclosed", 8 * 1_000, 99_000, "bad"),         # ends within a chunk
    ("unclosed", 3, 99_999, "bad"),                 # ends within a sample
    ("short", 0, 100_000, "bad"),                   # a chunk is missing for certain
    ("short", 8 * 1_000, 99_000, "bad"),
], ids=["closed", "unclosed", "unclosed, a chunk less", "unclosed, cut in a chunk", "unclosed, cut in a sample",
        "short", "short, cut in a chunk"])
def test_a_last_segment_that_was_never_closed_is_clean_if_it_holds_whole_chunks(
        make_cfg, synth_archive, codec, tmp_path, ending, cut, n_read, readable):
    # The recorder writes the length of the last segment into its lead-in
    # when it closes the file. Without it nptdms reads to the end of the file
    # and warns that the segment has less data than expected, also when
    # nothing is missing.
    _, by_kind, _ = synth_archive
    root = tmp_path / "archive"
    path = root / "Run1" / by_kind["good"].name
    samples = write_as_the_recorder(path, by_kind["good"], ending, cut)

    t = tables(process(make_cfg, root, path))
    (f,), (c,) = t["files"], t["compression"]
    check = next(k for k in t["checks"] if k["name"] == "readable")
    assert f["n_samples"] == n_read and f["error"] is None
    assert check["quality"] == readable
    assert f["quality"] == ("good" if readable == "good" else "bad")
    if readable == "bad":
        assert check["detail"].startswith("the reader warned: Last segment of file has less data")
        assert (c["status"], c["flac_path"]) == ("skipped", None)
        assert c["reason"] == "the file was not read cleanly: " + check["detail"]
        assert not (tmp_path / "compressed").exists()
        return
    assert check["detail"] == (None if ending == "closed" else
                               f"the last segment was never closed; all {n_read} samples up to the end of "
                               "the file were read")
    # Kept as the copy of any other file, and it holds what nptdms reads.
    assert (c["status"], c["reason"], c["exact"], c["verified"]) == ("done", None, True, True)
    decoded, _ = codec.decode_flac(tmp_path / "compressed" / c["flac_path"])
    assert decoded.tobytes() == samples[:n_read].tobytes() == codec.read_tdms(path)[0].tobytes()


def test_a_file_that_is_closed_later_is_read_again_and_its_copy_kept(make_cfg, synth_archive, codec, tmp_path,
                                                                   monkeypatch):
    # Closing writes 8 bytes into a lead-in: the size stays, the samples too.
    _, by_kind, _ = synth_archive
    root = tmp_path / "archive"
    path = root / "Run1" / by_kind["good"].name
    write_as_the_recorder(path, by_kind["good"], "unclosed")
    cfg = make_cfg(archive={"root": str(root), "skip_recent_minutes": 0})
    before = worker.process_file(cfg, candidate_for(root, path))
    size, mtime = path.stat().st_size, path.stat().st_mtime_ns

    write_as_the_recorder(path, by_kind["good"], "closed")
    os.utime(path, ns=(mtime + 60 * 10**9, mtime + 60 * 10**9))
    candidate = candidate_for(root, path)
    assert candidate.size_bytes == size
    assert worker.choose_pending([candidate], {candidate.path: known_after(before)}, datetime.now(timezone.utc)) \
        == [candidate]
    monkeypatch.setattr(codec, "encode_array_to_flac", lambda *args, **kwargs: pytest.fail("encoded again"))
    after = tables(worker.process_file(cfg, candidate))
    before = tables(before)
    assert [k["detail"] for k in after["checks"] if k["name"] == "readable"] == [None]
    assert after["files"][0]["data_xxh64"] == before["files"][0]["data_xxh64"]
    (c,) = after["compression"]
    assert (c["status"], c["encode_s"], c["flac_path"]) == ("done", None, before["compression"][0]["flac_path"])


@pytest.mark.parametrize("props, placed", [
    (GOOD_PROPS, True),
    ({**GOOD_PROPS, "wf_start_time": start_time(PROCESSED_AT + timedelta(minutes=59))}, True),
    ({}, False),
    ({"wf_increment": 2e-4}, False),
    ({"wf_start_time": GOOD_PROPS["wf_start_time"]}, False),
    ({**GOOD_PROPS, "wf_increment": 0.0}, False),
    ({**GOOD_PROPS, "wf_start_time": np.datetime64("NaT", "us")}, False),
    ({**GOOD_PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")}, False),         # clock never set
    ({**GOOD_PROPS, "wf_start_time": start_time(PROCESSED_AT + timedelta(days=30))}, False),  # clock wrong
    ({**GOOD_PROPS, "wf_start_time": np.datetime64("9999-12-31T23:59:59")}, False),
], ids=["good", "59 minutes ahead", "no properties", "no start", "no increment", "increment 0", "NaT",
        "1904", "30 days ahead", "year 9999"])
def test_a_file_has_both_a_start_and_an_end_or_neither(make_cfg, props, placed):
    t = analyse(make_cfg, props, TEN_SECONDS, PROCESSED_AT)
    f = store.prepare("files", t["files"][0])
    assert (f["t_start"] is not None) == (f["t_end"] is not None) == placed
    assert ("chunks" in t) == placed                         # and only then anything with a time
    if placed:
        assert f["t_end"] == f["t_start"] + timedelta(seconds=10)
        assert f["t_end"] <= f["processed_at"] + checks.FUTURE_TOLERANCE
    else:
        assert {c["name"]: c["quality"] for c in t["checks"]}["time_base"] == "bad"


# -- what is not a number is stored as NULL ------------------------------------------------

def sent(records) -> dict[str, list[dict]]:
    """The rows as PostgresStore hands them to psycopg, by table."""
    out: dict[str, list[dict]] = {}
    for table, row in records:
        out.setdefault(table, []).append(dict(zip(store.TABLES[table], PostgresStore._params(table, row))))
    return out


def not_numbers(value) -> list:
    """Every NaN and infinity in a value, however deep inside it."""
    if isinstance(value, float):
        return [] if math.isfinite(value) else [value]
    if isinstance(value, Jsonb):
        return not_numbers(value.obj)
    if isinstance(value, dict):
        return [found for item in value.values() for found in not_numbers(item)]
    if isinstance(value, (list, tuple)):
        return [found for item in value for found in not_numbers(item)]
    return []


def assert_nothing_but_numbers_and_null(records) -> None:
    for table, rows in sent(records).items():
        for row in rows:
            assert not_numbers(list(row.values())) == [], (table, row)

    def reject(token):
        raise AssertionError(f"{token} in the JSON lines")

    out = io.StringIO()
    JsonlStore(out).write_file(records)
    for line in out.getvalue().splitlines():
        json.loads(line, parse_constant=reject)              # called for NaN, Infinity, -Infinity


@pytest.mark.filterwarnings("ignore:overflow encountered:RuntimeWarning",
                            "ignore:invalid value encountered:RuntimeWarning")
def test_undefined_numbers_reach_the_database_as_null(make_cfg, tmp_path):
    root = tmp_path / "archive"
    props = {"wf_increment": 1e-3, "wf_start_time": GOOD_PROPS["wf_start_time"]}     # 1 kHz: 10 s chunks of 10000
    rng = np.random.default_rng(21)
    chunks = [rng.normal(0.0, 1.0, 10_000) for _ in range(5)]
    chunks[1][:] = 0.25                                      # constant
    chunks[2] = rng.choice([-1e-200, 1e-200], 10_000)        # every square underflows: no power in any band
    chunks[3][17] = np.nan
    chunks[4][17] = -np.inf
    path = write_tdms(root / "Run1" / "TDMS_20260401_100000.tdms", ["Channel"], props, np.concatenate(chunks))
    records = process(make_cfg, root, path, compression={"enabled": False})
    assert_nothing_but_numbers_and_null(records)
    t = sent(records)

    (f,) = t["files"]
    assert (f["mean"], f["std"], f["rms"], f["n_nonfinite"]) == (None, None, None, 2)
    assert f["min"] < -3 and f["max"] > 3 and f["error"] is None

    def numbers(row, *columns):
        return [row[c] for c in columns]

    stats = [numbers(row, "rms", "p2p", "kurtosis") for row in t["chunks"]]
    assert all(type(v) is float for v in stats[0])
    assert stats[1:] == [[0.0, 0.0, None], [0.0, 2e-200, None], [None, None, None], [None, None, None]]
    readout = [numbers(row, "n_jumps", "flat_s", "max_step_v") for row in t["chunks"]]
    assert readout[1] == [0, 10.0, 0.0]                                 # constant: stuck all along
    assert readout[3:] == [[None, None, None]] * 2                      # NaN, infinity
    power = [[row["power_v2"] for row in t["band_power"] if row["t"] == chunk["t"]] for chunk in t["chunks"]]
    assert all(type(v) is float for v in power[0])
    assert power[1:] == [[None] * 5, [0.0] * 5, [None] * 5, [None] * 5]  # constant, silent, NaN, infinity

    lines_of = [[numbers(row, "freq_hz", "psd_peak", "snr_db") for row in t["modes"] if row["t"] == chunk["t"]]
                for chunk in t["chunks"]]
    assert [len(rows) for rows in lines_of] == [3] * 5                  # mode1-3; mode4-6 have no frequency
    assert all(type(v) is float for row in lines_of[0] for v in row)
    assert all(row == [None, None, None] for rows in lines_of[1:] for row in rows)

    above_nyquist = [row["f_lo"] >= 500.0 for row in metrics.band_rows(make_cfg().metrics)]
    assert 0 < sum(above_nyquist) < 96
    bands = [row["psd_db"] for row in t["spectrogram"]]
    assert [value is None for value in bands[0]] == above_nyquist        # a band above half the sample rate
    assert bands[1:] == [[None] * 96] * 4                                # constant, silent, NaN, infinity

    (spectrum,) = t["spectra"]
    assert len(spectrum["freq_hz"]) == len(spectrum["psd"]) > 100
    assert all(type(v) is float for v in spectrum["freq_hz"] + spectrum["psd"])

    # Samples too large to square: what overflows is NULL as well, and the
    # frequencies are still those of every other 1 kHz file.
    huge = write_tdms(root / "Run1" / "TDMS_20260401_110000.tdms", ["Channel"], props,
                      rng.choice([-1e200, 1e200], 30_000))
    records = process(make_cfg, root, huge, compression={"enabled": False})
    assert_nothing_but_numbers_and_null(records)
    t = sent(records)
    assert (t["files"][0]["std"], t["files"][0]["rms"]) == (None, None) and type(t["files"][0]["mean"]) is float
    assert [numbers(row, "rms", "p2p", "kurtosis") for row in t["chunks"]] == [[None, 2e200, None]] * 3
    assert [row["power_v2"] for row in t["band_power"]] == [None] * 15
    assert all(row["psd_peak"] is None and row["snr_db"] is None for row in t["modes"])
    assert "detected_lines" not in t                                     # no line in a spectrum of overflows
    assert [row["psd_db"] for row in t["spectrogram"]] == [[None] * 96] * 3
    assert t["spectra"][0]["psd"] == [None] * len(spectrum["psd"])
    assert t["spectra"][0]["freq_hz"] == spectrum["freq_hz"]


def test_spectra_of_files_with_one_sample_rate_have_the_same_frequencies_bit_for_bit(make_cfg, synth_archive):
    # Dashboards join spectra of different files on freq_hz (a `real`).
    root, by_kind, _ = synth_archive
    assert set(by_kind) == {"good", *synth.BAD_CASES}        # other lengths and contents, all at 5 kHz
    grids = {}
    for kind, path in by_kind.items():
        (spectrum,) = sent(process(make_cfg, root, path, compression={"enabled": False}))["spectra"]
        assert len(spectrum["freq_hz"]) == len(spectrum["psd"]) > 100
        grids[kind] = np.array(spectrum["freq_hz"], dtype=np.float32).tobytes()
    assert len(set(grids.values())) == 1, sorted(grids)


def test_only_real_lines_are_detected_and_none_in_a_file_of_one_welch_segment(make_cfg, synth_archive):
    # With the default 10 s Welch segments: a 20 s file averages three, the
    # 10 s "short" file one, whose noise alone would give several lines (see
    # metrics.MIN_LINE_SEGMENTS) for an 'auto' mode to take for good.
    root, by_kind, _ = synth_archive
    real = [f_hz for f_hz, _ in sorted(synth.LINES, key=lambda line: -line[1])]     # strongest first
    for kind, path in by_kind.items():
        t = tables(process(make_cfg, root, path, metrics={"welch_segment_s": 10.0},
                           compression={"enabled": False}))
        found = [line["f_hz"] for line in t.get("detected_lines", [])]
        assert found == pytest.approx([] if kind in ("short", "constant") else real, abs=0.01), kind


# -- the props column (jsonb) ------------------------------------------------------------------

def test_props_reach_the_database_without_nan_infinity_or_nul(make_cfg, tmp_path):
    from psycopg.adapt import PyFormat, Transformer

    # jsonb rejects the tokens NaN and Infinity, and \\u0000 in a string or a
    # key. One such property would keep the whole file from being stored.
    awkward = {**GOOD_PROPS, "gain": float("nan"), "range_high": float("inf"), "range_low": np.float64("-inf"),
               "single": np.float32("nan"), "com\x00ment": "cut\x00here", "count": 2 ** 40, "flag": True,
               "unit_string": "Volts"}
    root = tmp_path / "archive"
    path = write_tdms(root / "Run1" / "TDMS_20260401_100000.tdms", ["Channel"], awkward)
    records = process(make_cfg, root, path, compression={"enabled": False})
    (f,) = sent(records)["files"]
    assert f["error"] is None and isinstance(f["props"], Jsonb)
    assert f["props"].obj == {
        "wf_increment": 2e-4, "wf_start_time": "2026-04-01T08:00:00.250000Z",
        "gain": None, "range_high": None, "range_low": None, "single": None,
        "comment": "cuthere", "count": 2 ** 40, "flag": True, "unit_string": "Volts"}

    # The bytes psycopg would send for that column.
    (wire,) = Transformer().dump_sequence([f["props"]], [PyFormat.AUTO])

    def reject(token):
        raise AssertionError(f"{token} in the JSON sent for props")

    assert json.loads(bytes(wire), parse_constant=reject) == f["props"].obj
    assert b"\\u0000" not in bytes(wire) and b"\x00" not in bytes(wire)
    assert_nothing_but_numbers_and_null(records)


def test_json_props_of_values_json_does_not_have():
    props = worker._json_props({
        "t": np.datetime64("2026-04-01T08:00:00.250000123"), "never": np.datetime64("NaT", "us"),
        "i": np.int16(-3), "f": np.float32(0.5), "b": np.bool_(True), "s": np.str_("x"),
        "list": [1, 2], "bytes": b"\x00\x01", "span": np.timedelta64(5, "s"), 7: "numbered"})
    assert props == {"t": "2026-04-01T08:00:00.250000Z", "never": None, "i": -3, "f": 0.5, "b": True,
                     "s": "x", "list": "[1, 2]", "bytes": "b'\\x00\\x01'", "span": "0:00:05", "7": "numbered"}
    assert all(type(v) in (bool, int, float, str, type(None)) for v in props.values())
    json.dumps(store.clean(props), allow_nan=False)


def test_failure_after_reading_is_recorded_on_the_file(make_cfg, synth_archive, monkeypatch):
    root, by_kind, _ = synth_archive

    def broken(*args, **kwargs):
        raise ZeroDivisionError("bug in the metrics")

    monkeypatch.setattr(worker.metrics, "compute", broken)
    records = process(make_cfg, root, by_kind["good"])
    # The copy was made and read back before: its row stays, so that it is known.
    assert [table for table, _ in records] == ["files", "checks", "compression"]
    assert records[0][1]["error"] == "analysis failed: ZeroDivisionError: bug in the metrics"
    assert records[0][1]["quality"] == "bad"
    assert records[0][1].get("data_xxh64") is None                     # no number, no samples they are of
    assert (records[2][1]["status"], records[2][1]["verified"]) == ("done", True)


def test_out_of_memory_is_not_blamed_on_the_file(make_cfg, synth_archive, monkeypatch):
    root, by_kind, _ = synth_archive

    def no_memory(*args, **kwargs):
        raise MemoryError()

    monkeypatch.setattr(worker.metrics, "compute", no_memory)
    with pytest.raises(MemoryError):
        process(make_cfg, root, by_kind["good"])


@pytest.mark.parametrize("where", ["encode_array_to_flac", "decode_flac"])
@pytest.mark.parametrize("kept", [True, False])
def test_out_of_memory_in_the_copy_is_not_blamed_on_the_file(make_cfg, synth_archive, codec, monkeypatch,
                                                            tmp_path, where, kept):
    root, by_kind, _ = synth_archive

    def no_memory(*args, **kwargs):
        raise MemoryError()

    scratch_root = tmp_path / "tmp"
    scratch_root.mkdir()
    monkeypatch.setattr(worker.compress.tempfile, "tempdir", str(scratch_root))
    monkeypatch.setattr(codec, where, no_memory)
    with pytest.raises(MemoryError):
        process(make_cfg, root, by_kind["good"], compression={"enabled": kept})
    # No temporary file, no scratch directory. (A complete bundle that could
    # not be read back stays: the next attempt reads it back before use.)
    assert [name for name in files_under(tmp_path / "compressed") if ".tmp-" in name] == []
    assert list(scratch_root.iterdir()) == []


def test_missing_codec_is_not_blamed_on_the_file(make_cfg, synth_archive, tmp_path):
    root, by_kind, _ = synth_archive
    with pytest.raises(ConfigError, match="pipeline_repo"):
        process(make_cfg, root, by_kind["good"], compression={"pipeline_repo": str(tmp_path / "nowhere")})


# -- the FLAC copy every number comes from ---------------------------------------------

def files_under(path: Path) -> list[str]:
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()) if path.exists() else []


def known_after(records) -> Known:
    """What the store knows of the file after these records."""
    known = JsonlStore(io.StringIO())
    known.write_file(records)
    return known.known()[store.file_path(records)]


def root_array(array: np.ndarray) -> np.ndarray:
    while isinstance(array.base, np.ndarray):
        array = array.base
    return array


def test_the_numbers_are_of_the_copy_and_the_samples_read_are_freed_before(
        make_cfg, synth_archive, codec, tmp_path, monkeypatch):
    # A raw file may hold tens of millions of samples, and memory is tight:
    # the array read from it must be gone (by reference counting, not by a
    # later collection) when the analysis of the decoded one begins.
    root, by_kind, _ = synth_archive
    read_tdms, compute = codec.read_tdms, worker.metrics.compute
    raw, seen = [], {}

    def read(path):
        samples, *rest = read_tdms(path)
        raw.extend([weakref.ref(samples), weakref.ref(root_array(samples))])
        return (samples, *rest)

    def analyse(samples, *args, **kwargs):
        seen["raw arrays alive"] = [ref() is not None for ref in raw]
        seen["samples"] = samples.copy()
        return compute(samples, *args, **kwargs)

    monkeypatch.setattr(codec, "read_tdms", read)
    monkeypatch.setattr(worker.metrics, "compute", analyse)
    gc.disable()
    try:
        t = tables(process(make_cfg, root, by_kind["good"]))
    finally:
        gc.enable()
    assert seen["raw arrays alive"] == [False, False]
    (c,) = t["compression"]
    decoded, _ = codec.decode_flac(tmp_path / "compressed" / c["flac_path"])
    assert seen["samples"].tobytes() == decoded.tobytes()
    assert codec.data_xxh64(seen["samples"]) == c["data_xxh64"] == t["files"][0]["data_xxh64"]


def decode_one_bit_wrong(codec, monkeypatch, below: Path | None = None):
    """Make every copy (or every copy below `below`) read back with one bit
    of its first sample flipped. Not the encoder's own check of its
    temporary file: that one passes."""
    decode_flac = codec.decode_flac

    def decode(path):
        samples, meta = decode_flac(path)
        path = Path(path)
        if not path.name.startswith(".tmp-") and (below is None or path.is_relative_to(below)):
            samples.view("<u8")[0] ^= 1
        return samples, meta

    monkeypatch.setattr(codec, "decode_flac", decode)


MISMATCH = ("read back, the copy does not match the file: 1 of 100000 samples differ from the samples read, "
            "the first at index 0")


def test_a_kept_copy_that_reads_back_wrong_is_removed_and_a_scratch_copy_gives_the_numbers(
        make_cfg, synth_archive, codec, tmp_path, monkeypatch):
    root, by_kind, _ = synth_archive
    decode_one_bit_wrong(codec, monkeypatch, below=tmp_path / "compressed")
    records = process(make_cfg, root, by_kind["good"])
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    assert (c["status"], c["reason"]) == ("failed", f"{MISMATCH}; it was removed")
    assert (c["flac_path"], c["flac_bytes"], c["sidecar_bytes"], c["ratio"], c["bits_on_disk"]) == (None,) * 5
    assert (c["exact"], c["verified"]) == (True, True) and c["decode_s"] >= 0
    assert (f["quality"], f["n_samples"], len(t["chunks"])) == ("good", 100_000, 2)
    assert f["data_xxh64"] == c["data_xxh64"]
    assert files_under(tmp_path / "compressed") == []         # nothing that cannot be trusted stays
    assert known_after(records).only_copy_failed               # the worker comes back for the copy


def test_a_copy_that_never_reads_back_right_gives_no_numbers(make_cfg, synth_archive, codec, tmp_path,
                                                             monkeypatch):
    root, by_kind, _ = synth_archive
    decode_one_bit_wrong(codec, monkeypatch)
    records = process(make_cfg, root, by_kind["good"])
    assert [table for table, _ in records] == ["files", "checks", "checks", "compression"]
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    assert c["reason"] == f"{MISMATCH}; it was removed{worker.SCRATCH_FAILED}{MISMATCH}"
    assert (c["status"], c["verified"], c["decode_s"], c["flac_path"]) == ("failed", False, None, None)
    assert (f["quality"], f["error"], f.get("n_samples"), f.get("data_xxh64")) == ("unknown", None, None, None)
    assert [(x["name"], x["quality"], x["detail"]) for x in t["checks"]] == [
        ("readable", "good", None), ("flac_copy", "bad", c["reason"])]
    assert files_under(tmp_path / "compressed") == []
    # Without numbers it is read again, also while no copy can be kept.
    assert known_after(records).failed and not known_after(records).only_copy_failed


@pytest.mark.parametrize("change, reason", [
    (lambda meta: {**meta, "group_name": "Other"}, "its sidecar names group 'Other' and channel "),
    (lambda meta: {**meta, "channel_properties": {**meta["channel_properties"],
                                                  "wf_increment": {"t": "py", "v": 1e-4}}},
     "the channel properties in its sidecar differ from the file's"),
], ids=["group", "properties"])
def test_a_copy_whose_sidecar_describes_another_channel_gives_no_numbers(
        make_cfg, synth_archive, codec, tmp_path, monkeypatch, change, reason):
    # The numbers are computed with the time base and properties of the
    # sidecar: they must be those of the file.
    decode_flac = codec.decode_flac

    def decode(path):
        samples, meta = decode_flac(path)
        return samples, meta if Path(path).name.startswith(".tmp-") else change(meta)

    monkeypatch.setattr(codec, "decode_flac", decode)
    root, by_kind, _ = synth_archive
    records = process(make_cfg, root, by_kind["good"])
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    assert c["status"] == "failed" and c["reason"].startswith(f"read back, the copy does not match the file: {reason}")
    assert f["quality"] == "unknown" and "n_samples" not in f
    assert files_under(tmp_path / "compressed") == []


def test_a_codec_that_fails_everywhere_gives_no_numbers_and_the_file_is_tried_again(
        make_cfg, synth_archive, codec, tmp_path, monkeypatch):
    def fail(data, flac_path, **kwargs):
        flac_path.write_bytes(b"partial")
        raise RuntimeError("codec on fire")

    root, by_kind, _ = synth_archive
    monkeypatch.setattr(codec, "encode_array_to_flac", fail)
    records = process(make_cfg, root, by_kind["good"])
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    # The same reason twice is said once.
    assert (c["status"], c["reason"], c["verified"]) == ("failed", "RuntimeError: codec on fire", False)
    assert (f["quality"], f["error"]) == ("unknown", None) and "chunks" not in t
    assert files_under(tmp_path / "compressed") == []
    # Without numbers it is read again, also while no copy can be kept.
    assert known_after(records).failed and not known_after(records).only_copy_failed


NOT_EXACT = "encode is not bit-exact (encoding "


@pytest.mark.parametrize("props, data, kept, reason", [
    ({**GOOD_PROPS, "wf_increment": 1e-7}, None, True, "sample rate 10000000.0 Hz is outside FLAC's range"),
    ({**GOOD_PROPS, "wf_increment": 1e-7}, None, False, "sample rate 10000000.0 Hz is outside FLAC's range"),
    # upstream cannot tell -0.0 from +0.0
    (GOOD_PROPS, np.array([0.0, -0.0, 1.0, -1.0] * 250), True, NOT_EXACT),
    (GOOD_PROPS, np.array([0.0, -0.0, 1.0, -1.0] * 250), False,
     f"compression.enabled is false; the copy in a scratch directory: {NOT_EXACT}"),
], ids=["sample_rate", "sample_rate_copies_off", "signed_zeros", "signed_zeros_copies_off"])
def test_samples_flac_cannot_hold_get_no_numbers_and_are_not_tried_again(make_cfg, tmp_path, props, data,
                                                                         kept, reason):
    root = tmp_path / "archive"
    path = write_tdms(root / "Run1" / "TDMS_20260101_000000.tdms", ["Channel"], props, data)
    records = process(make_cfg, root, path, compression={"enabled": kept})
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    assert (f["quality"], f["error"], c["status"], c["verified"]) == ("unknown", None, "skipped", False)
    assert c["reason"].startswith(reason)
    assert t["checks"][-1] == {"path": f["path"], "name": "flac_copy", "quality": "bad", "value": None,
                               "detail": c["reason"]}
    assert files_under(tmp_path / "compressed") == []
    assert not known_after(records).failed


def test_a_copy_that_is_there_already_is_read_back_and_not_encoded_again(make_cfg, synth_archive, codec,
                                                                        monkeypatch):
    root, by_kind, _ = synth_archive
    first = tables(process(make_cfg, root, by_kind["good"]))
    monkeypatch.setattr(codec, "encode_array_to_flac", lambda *args, **kwargs: pytest.fail("encoded again"))
    second = tables(process(make_cfg, root, by_kind["good"]))
    (c,) = second["compression"]
    assert (c["status"], c["encode_s"], c["verified"], c["exact"]) == ("done", None, True, True)
    assert c["flac_path"] == first["compression"][0]["flac_path"]
    assert second["files"][0]["data_xxh64"] == first["files"][0]["data_xxh64"]
    assert second["files"][0]["rms"] == first["files"][0]["rms"]


def test_without_room_for_the_copy_the_file_still_gets_its_numbers(make_cfg, synth_archive, tmp_path):
    root, by_kind, _ = synth_archive
    records = process(make_cfg, root, by_kind["good"], compression={"min_free_bytes": 2**62})
    t = tables(records)
    (f,), (c,) = t["files"], t["compression"]
    # The same row as before, and numbers from a copy in a scratch directory.
    assert c["status"] == "failed" and c["reason"].startswith("output disk nearly full: ")
    assert c["reason"].endswith(f" bytes free, compression.min_free_bytes is {2**62}")
    assert (c["flac_path"], c["exact"], c["verified"]) == (None, True, True)
    assert (f["quality"], len(t["chunks"])) == ("good", 2) and f["data_xxh64"] == c["data_xxh64"]
    assert not (tmp_path / "compressed").exists()
    assert known_after(records).only_copy_failed


def test_with_copies_off_the_copy_is_made_in_a_scratch_directory_and_removed(make_cfg, synth_archive,
                                                                            tmp_path, monkeypatch):
    root, by_kind, _ = synth_archive
    scratch_root = tmp_path / "tmp"
    scratch_root.mkdir()
    monkeypatch.setattr(worker.compress.tempfile, "tempdir", str(scratch_root))
    write_bundle, written = worker.compress.write_bundle, []

    def write(*args, dest_dir, **kwargs):
        out = write_bundle(*args, dest_dir=dest_dir, **kwargs)
        written.append((dest_dir.parent, files_under(dest_dir)))
        return out

    monkeypatch.setattr(worker.compress, "write_bundle", write)
    records = process(make_cfg, root, by_kind["good"], compression={"enabled": False})
    stem = by_kind["good"].stem
    assert written == [(scratch_root, [f"{stem}.flac", f"{stem}.json"])]
    assert list(scratch_root.iterdir()) == [] and not (tmp_path / "compressed").exists()
    t = tables(records)
    assert t["files"][0]["quality"] == "good" and t["compression"][0]["verified"] is True
    assert not known_after(records).failed


def test_a_fault_in_the_copy_itself_is_an_error_of_the_file(make_cfg, synth_archive, monkeypatch):
    def broken(*args, **kwargs):
        raise ZeroDivisionError("bug in the round trip")

    root, by_kind, _ = synth_archive
    monkeypatch.setattr(worker, "_round_trip", broken)
    records = process(make_cfg, root, by_kind["good"])
    assert [table for table, _ in records] == ["files", "checks"]
    assert records[0][1]["error"] == "FLAC copy failed: ZeroDivisionError: bug in the round trip"


# -- a file processed again, from its kept FLAC copy ------------------------------------

def same_numbers(records) -> list:
    """The records as stored, without what every pass writes anew
    (files.processed_at and files.from_copy) and without the compression row."""
    out = []
    for table, row in records:
        row = store.prepare(table, row)
        if table == "files":
            out.append((table, {k: v for k, v in row.items() if k not in ("processed_at", "from_copy")}))
        elif table != "compression":
            out.append((table, row))
    return out


def copy_row(records) -> dict:
    """The compression row as stored."""
    assert records[-1][0] == "compression"
    return store.prepare("compression", records[-1][1])


def kept_after(records) -> store.KeptCopy | None:
    """What the store gives the next pass of the file (Store.kept_copy)."""
    stored = JsonlStore(io.StringIO())
    stored.write_file(records)
    files = records[0][1]
    return stored.kept_copy(files["path"], files["size_bytes"], files["mtime"])


@pytest.fixture
def stored_once(make_cfg, synth_archive, tmp_path):
    """A good file in tmp_path/archive, processed once: (cfg, candidate, its records)."""
    _, by_kind, _ = synth_archive
    path = tmp_path / "archive" / "Run1" / by_kind["good"].name
    path.parent.mkdir(parents=True)
    shutil.copy2(by_kind["good"], path)
    cfg, candidate = make_cfg(), candidate_for(tmp_path / "archive", path)
    return cfg, candidate, worker.process_file(cfg, candidate)


def test_a_file_processed_again_is_computed_from_its_copy_and_not_from_its_raw_file(
        stored_once, synth_archive, codec, tmp_path, monkeypatch, caplog):
    cfg, candidate, first = stored_once
    path = tmp_path / "archive" / candidate.path
    # Other samples, of the same size and modification time: only a read of
    # the raw file could tell.
    other = synth_archive[2][-1].path
    assert other.read_bytes() != path.read_bytes() and other.stat().st_size == candidate.size_bytes
    mtime = path.stat().st_mtime_ns
    shutil.copyfile(other, path)
    os.utime(path, ns=(mtime, mtime))
    assert candidate_for(tmp_path / "archive", path) == candidate
    monkeypatch.setattr(codec, "read_tdms", lambda *args, **kwargs: pytest.fail("the raw file was read"))
    with caplog.at_level("WARNING"):
        again = worker.process_file(cfg, candidate, kept_after(first))
    assert caplog.records == []
    assert (first[0][1]["from_copy"], again[0][1]["from_copy"]) == (False, True)
    assert same_numbers(again) == same_numbers(first)
    assert copy_row(again) == copy_row(first)                   # carried over, every column


@pytest.mark.parametrize("kind", ["good", "spiky", "unclosed"])
def test_a_pass_from_the_copy_stores_what_a_read_of_the_raw_file_stores(make_cfg, synth_archive, tmp_path, kind):
    _, by_kind, _ = synth_archive
    source = by_kind["good" if kind == "unclosed" else kind]
    path = tmp_path / "archive" / "Run1" / source.name
    if kind == "unclosed":
        write_as_the_recorder(path, source, "unclosed")
    else:
        path.parent.mkdir(parents=True)
        shutil.copy2(source, path)
    cfg, candidate = make_cfg(), candidate_for(tmp_path / "archive", path)
    first = worker.process_file(cfg, candidate)
    raw = worker.process_file(cfg, candidate)
    again = worker.process_file(cfg, candidate, kept_after(first))
    assert (raw[0][1]["from_copy"], again[0][1]["from_copy"]) == (False, True)
    assert same_numbers(again) == same_numbers(raw) == same_numbers(first)
    assert copy_row(again) == copy_row(first)
    readable = {row["detail"] for table, row in again + raw if table == "checks" and row["name"] == "readable"}
    assert readable == {worker.UNCLOSED_NOTE.format(100_000) if kind == "unclosed" else None}


@not_root
def test_a_raw_file_that_cannot_be_read_is_processed_again_from_its_copy(stored_once, tmp_path):
    cfg, candidate, first = stored_once
    path = tmp_path / "archive" / candidate.path
    path.chmod(0o000)
    try:
        again = worker.process_file(cfg, candidate, kept_after(first))
        unread = worker.process_file(cfg, candidate)
    finally:
        path.chmod(0o644)
    assert again[0][1]["from_copy"] and same_numbers(again) == same_numbers(first)
    # Read without its copy, the file gives an error: so the pass above did not read it.
    assert unread[0][1]["error"].startswith("PermissionError: ")


def test_the_rules_for_keeping_a_copy_go_by_the_size_of_the_raw_file(stored_once, make_cfg):
    # The copy is smaller than its raw file; it is the raw file that counts.
    _, candidate, first = stored_once
    kept = kept_after(first)
    assert kept.compression["flac_bytes"] < candidate.size_bytes
    again = worker.process_file(make_cfg(compression={"min_bytes": candidate.size_bytes}), candidate, kept)
    assert again[0][1]["from_copy"] is True


def test_the_properties_of_a_copy_are_compared_as_they_are_stored(make_cfg, tmp_path):
    # Stored, NaN and infinity become null, and NUL characters go (store.clean).
    root = tmp_path / "archive"
    odd = {"gain": float("nan"), "limit": float("inf"), "note": "a\x00b"}
    samples = np.random.default_rng(0).integers(-2000, 2000, size=50_000) * 1.25e-4
    path = write_tdms(root / "Run1" / "TDMS_20260401_100000.tdms", ["Channel"], {**GOOD_PROPS, **odd}, samples)
    cfg, candidate = make_cfg(), candidate_for(root, path)
    first = worker.process_file(cfg, candidate)
    stored = store.prepare("files", first[0][1])["props"]
    assert {key: stored[key] for key in odd} == {"gain": None, "limit": None, "note": "ab"}
    again = worker.process_file(cfg, candidate, kept_after(first))
    assert again[0][1]["from_copy"] is True and same_numbers(again) == same_numbers(first)


def damage(kind: str, flac: Path, codec, monkeypatch) -> None:
    """Make the kept copy `flac` other than its row describes, on the disk
    or (a sample) as the copy path reads it."""
    sidecar = flac.with_suffix(".json")
    if kind == "a sample":
        decode_flac = codec.decode_flac

        def decode_once_wrong(path):
            monkeypatch.setattr(codec, "decode_flac", decode_flac)  # only the first read
            samples, meta = decode_flac(path)
            samples.view("<u8")[0] ^= 1
            return samples, meta

        monkeypatch.setattr(codec, "decode_flac", decode_once_wrong)
    elif kind == "a byte of the FLAC file":
        data = bytearray(flac.read_bytes())
        data[len(data) // 2] ^= 0xFF
        flac.write_bytes(data)
    elif kind == "no FLAC file":
        flac.unlink()
    elif kind == "no sidecar":
        sidecar.unlink()
    elif kind == "neither file":
        flac.unlink()
        sidecar.unlink()
    elif kind == "the FLAC file cut short":
        os.truncate(flac, flac.stat().st_size // 2)
    else:                                       # the sidecar names other samples, in as many bytes
        text = sidecar.read_text()
        sidecar.write_text(text.replace(json.loads(text)["data_xxh64"], "0" * 16))


# How each kind of damage (see damage) is refused.
REFUSED_BECAUSE = {
    "a sample": r"its samples have data_xxh64 \w{16}, its row \w{16}$",
    "a byte of the FLAC file": "(it cannot be decoded: |it decodes to |its samples have data_xxh64 )",
    "no FLAC file": "it cannot be found: FileNotFoundError: ",
    "no sidecar": "it cannot be found: FileNotFoundError: ",
    "neither file": "it cannot be found: FileNotFoundError: ",
    "the FLAC file cut short": r"its files have \d+ and \d+ bytes, its row \d+ and \d+$",
    "the sidecar names other samples": r"its sidecar has data_xxh64 0{16}, its row has \w{16}$",
}


@pytest.mark.parametrize("kind", REFUSED_BECAUSE)
def test_a_copy_that_is_not_what_its_row_describes_is_made_anew_from_the_raw_file(
        stored_once, codec, tmp_path, monkeypatch, caplog, kind):
    cfg, candidate, first = stored_once
    flac = tmp_path / "compressed" / copy_row(first)["flac_path"]
    damage(kind, flac, codec, monkeypatch)
    with caplog.at_level("WARNING"):
        again = worker.process_file(cfg, candidate, kept_after(first))
    refused, removed = [record.getMessage() for record in caplog.records]
    refusal = f"the FLAC copy of {candidate.path} is not used, so the raw file is read: "
    assert refused.startswith(refusal) and re.match(REFUSED_BECAUSE[kind], refused[len(refusal):]), refused
    gone = "it is gone" if kind == "neither file" else "it was removed"
    assert removed == f"the FLAC copy of {candidate.path} is not what its row describes: {gone}"
    assert again[0][1]["from_copy"] is False and same_numbers(again) == same_numbers(first)
    c = copy_row(again)
    assert (c["status"], c["flac_path"], c["verified"]) == ("done", copy_row(first)["flac_path"], True)
    assert c["encode_s"] is not None                            # made anew, from the samples read
    # The new copy holds the samples, and the next pass is computed from it.
    assert worker.process_file(cfg, candidate, kept_after(again))[0][1]["from_copy"] is True


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO], ids=errno.errorcode.get)
def test_a_refused_copy_stays_while_the_raw_file_cannot_be_read_either(stored_once, codec, tmp_path,
                                                                     monkeypatch, code):
    # A copy that does not read back right may be sound (a disk that failed
    # for a moment), and then it holds the only samples at hand.
    cfg, candidate, first = stored_once
    before = snapshot(tmp_path / "compressed")
    damage("a sample", tmp_path / "compressed" / copy_row(first)["flac_path"], codec, monkeypatch)

    def read_tdms(path, *args, **kwargs):
        raise OSError(code, os.strerror(code), str(path))

    monkeypatch.setattr(codec, "read_tdms", read_tdms)
    if code in worker.SHARE_ERRORS:
        with pytest.raises(OSError):
            worker.process_file(cfg, candidate, kept_after(first))
    else:
        (_, f), *_ = worker.process_file(cfg, candidate, kept_after(first))
        assert f["error"].startswith("PermissionError: ") and f["from_copy"] is False
    assert snapshot(tmp_path / "compressed") == before


@pytest.mark.parametrize("change, sections, why, status", [
    (lambda kept: replace(kept, compression={**kept.compression, "codec": "polonaise-flac 1 sha256:0123456789abcdef"}),
     {}, "it was made by codec polonaise-flac 1 sha256:0123456789abcdef, this is ", "done"),
    (lambda kept: replace(kept, compression={**kept.compression, "flac_path": "elsewhere.flac"}),
     {}, "it is kept as elsewhere.flac, not where this worker keeps it", "done"),
    (lambda kept: replace(kept, read_note="the reader said something else"),
     {}, "its 'readable' check says 'the reader said something else', which this worker does not write", "done"),
    (lambda kept: replace(kept, read_note=worker.UNCLOSED_NOTE.format(kept.n_samples + 1)),
     {}, "its 'readable' check says 'the last segment was never closed; all 100001 samples up to ", "done"),
    (lambda kept: replace(kept, props={**kept.props, "wf_start_time": "2026-04-01T08:00:00.25Z"}),
     {}, "the channel properties in its sidecar differ from the stored ones", "done"),
    (lambda kept: kept, {"enabled": False}, f"a read of the raw file would not keep it: {worker.COPIES_OFF}", "skipped"),
    (lambda kept: kept, {"min_bytes": 10**9},
     "a read of the raw file would not keep it: smaller than compression.min_bytes", "skipped"),
], ids=["codec", "place", "readable", "readable, another count", "properties stored", "copies off",
        "min_bytes"])
def test_a_copy_that_may_be_sound_is_left_to_the_read_of_the_raw_file(
        stored_once, make_cfg, codec, tmp_path, caplog, change, sections, why, status):
    # Something other than the copy itself has changed: the codec, how this
    # worker keeps copies or writes notes, the stored properties (as an older
    # worker words them), the rules. A read of the raw file stores what it
    # always does, and checks the copy if it uses it.
    _, candidate, first = stored_once
    cfg = make_cfg(compression=sections)
    before = snapshot(tmp_path / "compressed")
    with caplog.at_level("WARNING"):
        again = worker.process_file(cfg, candidate, change(kept_after(first)))
    (refused,) = [record.getMessage() for record in caplog.records]
    assert refused.startswith(f"the FLAC copy of {candidate.path} is not used, so the raw file is read: {why}")
    assert again[0][1]["from_copy"] is False and same_numbers(again) == same_numbers(first)
    c = copy_row(again)
    assert (c["status"], c["codec"]) == (status, worker.compress.codec_id(codec))
    assert snapshot(tmp_path / "compressed") == before          # used as it is, or left alone
    assert c["encode_s"] is None or status == "skipped"         # (a copy that is not kept is made in a scratch folder)


def test_a_copy_whose_sidecar_was_changed_is_made_anew_when_the_file_is_tried_again(stored_once, tmp_path):
    # Its properties differ from the stored ones, so the read of the raw file
    # decides; they differ from the file's as well, so the copy goes (_round_trip).
    cfg, candidate, first = stored_once
    sidecar = (tmp_path / "compressed" / copy_row(first)["flac_path"]).with_suffix(".json")
    sidecar.write_text(sidecar.read_text().replace("T08:00:00.250000", "T08:00:01.250000"))
    again = worker.process_file(cfg, candidate, kept_after(first))
    assert again[0][1]["from_copy"] is False and same_numbers(again) == same_numbers(first)
    assert (copy_row(again)["status"], copy_row(again)["reason"]) == (
        "failed", f"{worker.MISMATCH}the channel properties in its sidecar differ from the file's; it was removed")
    assert kept_after(again) is None and known_after(again).only_copy_failed
    retried = worker.process_file(cfg, candidate)
    assert copy_row(retried)["status"] == "done" and copy_row(retried)["encode_s"] is not None
    assert worker.process_file(cfg, candidate, kept_after(retried))[0][1]["from_copy"] is True


def test_a_fault_in_reading_the_copy_leaves_it_alone_and_the_raw_file_is_read(
        stored_once, tmp_path, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise ZeroDivisionError("bug in reading the copy")

    cfg, candidate, first = stored_once
    before = snapshot(tmp_path / "compressed")
    monkeypatch.setattr(worker.compress, "decode_kept", broken)
    with caplog.at_level("WARNING"):
        again = worker.process_file(cfg, candidate, kept_after(first))
    fault, refused = caplog.records
    assert (fault.levelname, fault.getMessage()) == ("ERROR", f"reading the FLAC copy of {candidate.path} failed")
    assert fault.exc_info is not None
    assert refused.getMessage().endswith("so the raw file is read: ZeroDivisionError: bug in reading the copy")
    assert again[0][1]["from_copy"] is False and same_numbers(again) == same_numbers(first)
    assert copy_row(again)["encode_s"] is None and snapshot(tmp_path / "compressed") == before


def test_a_refused_copy_is_freed_before_the_raw_file_is_read(stored_once, codec, monkeypatch):
    # Memory is tight: the raw read must not find the samples of a refused
    # copy still there.
    cfg, candidate, first = stored_once
    decode_flac, read_tdms = codec.decode_flac, codec.read_tdms
    refs, alive = [], []

    def decode(path):
        samples, meta = decode_flac(path)
        if not refs:
            samples.view("<u8")[0] ^= 1                         # the copy path's read: refused
        refs.append(weakref.ref(root_array(samples)))
        return samples, meta

    def read(path):
        alive.append(refs[0]() is not None)
        return read_tdms(path)

    monkeypatch.setattr(codec, "decode_flac", decode)
    monkeypatch.setattr(codec, "read_tdms", read)
    gc.disable()
    try:
        again = worker.process_file(cfg, candidate, kept_after(first))
    finally:
        gc.enable()
    assert alive == [False] and again[0][1]["from_copy"] is False


@pytest.mark.parametrize("case", ["copies off", "small", "ends early", "analysis failed"])
def test_a_file_without_a_kept_copy_is_read_from_the_raw_file(make_cfg, synth_archive, tmp_path, monkeypatch,
                                                            case):
    _, by_kind, _ = synth_archive
    path = tmp_path / "archive" / "Run1" / by_kind["good"].name
    path.parent.mkdir(parents=True)
    raw = by_kind["good"].read_bytes()
    path.write_bytes(raw[:-1] if case == "ends early" else raw)
    sections = {"copies off": {"enabled": False}, "small": {"min_bytes": len(raw) + 1}}.get(case, {})
    if case == "analysis failed":
        monkeypatch.setattr(worker.metrics, "compute", lambda *args, **kwargs: 1 / 0)
    records = worker.process_file(make_cfg(compression=sections), candidate_for(tmp_path / "archive", path))
    assert kept_after(records) is None


def test_startup_checks(make_cfg, tmp_path):
    worker.startup_checks(make_cfg())
    inside = str(tmp_path / "archive" / "flac")
    with pytest.raises(ConfigError, match="inside archive.root"):
        worker.startup_checks(make_cfg(compression={"output_root": inside}))
    worker.startup_checks(make_cfg(compression={"output_root": inside, "enabled": False}))
    with pytest.raises(ConfigError, match="pipeline_repo"):
        worker.startup_checks(make_cfg(compression={"pipeline_repo": str(tmp_path)}))


@pytest.mark.parametrize("enabled", [True, False])
def test_startup_refuses_a_temporary_directory_inside_the_archive(make_cfg, tmp_path, monkeypatch, enabled):
    # The copies that are not kept are made there, also with copies off.
    (tmp_path / "archive" / "tmp").mkdir(parents=True)
    monkeypatch.setattr(worker.compress.tempfile, "tempdir", str(tmp_path / "archive" / "tmp"))
    with pytest.raises(ConfigError, match=r"temporary directory .* is inside archive.root"):
        worker.startup_checks(make_cfg(compression={"enabled": enabled}))


# -- the loop --------------------------------------------------------------------------

def lines(out: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def stored_paths(out) -> list[str]:
    return [obj["row"]["path"] for obj in lines(out) if obj["table"] == "files"]


def stored_from_copy(out) -> list[bool]:
    return [obj["row"]["from_copy"] for obj in lines(out) if obj["table"] == "files"]


@pytest.fixture
def small_archive(tmp_path):
    """Three short files in tmp_path/archive (where make_cfg points)."""
    files = synth.write_archive(tmp_path / "archive", run="RunA", files=3, seconds=4.0, seed=3)
    return tmp_path / "archive", files


def test_loop_processes_new_files_and_skips_unchanged_ones(make_cfg, small_archive, tmp_path, monkeypatch):
    root, files = small_archive
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(), JsonlStore(out))

    assert daemon.run_once() == (3, 0)
    first = lines(out)
    assert sorted(stored_paths(out)) == sorted(f"RunA/{f.path.name}" for f in files)
    # the band grid is written before anything else
    assert [o["table"] for o in first[:96]] == ["spectrogram_bands"] * 96
    assert [o["row"]["band"] for o in first[:96]] == list(range(1, 97))
    beats = [o["row"] for o in first if o["table"] == "heartbeat"]
    assert beats[0]["n_pending"] == 3 and beats[-1]["n_pending"] == 0
    assert all(b["worker"] == worker.WORKER_NAME and b["version"] == __version__ for b in beats)
    assert beats[-1]["last_path"] in stored_paths(out)
    assert sorted(p.name for p in (tmp_path / "compressed" / "RunA").iterdir()) == sorted(
        f.path.with_suffix(ext).name for f in files for ext in (".flac", ".json"))

    # nothing changed: nothing is processed again
    assert daemon.run_once() == (0, 0)
    assert len(stored_paths(out)) == 3

    # a new file appears: only that one is processed
    extra = synth.write_archive(tmp_path / "more", run="RunB", files=1, seconds=4.0, seed=4)[0]
    (root / "RunB").mkdir()
    shutil.copy2(extra.path, root / "RunB" / extra.path.name)
    assert daemon.run_once() == (1, 0)
    assert stored_paths(out)[-1] == f"RunB/{extra.path.name}"

    # a file whose mtime changed is processed again
    target = files[0].path
    os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 5))
    assert daemon.run_once() == (1, 0)
    assert stored_paths(out)[-1] == f"RunA/{target.name}"
    # Each was read from its raw file: it is new, or may have changed.
    assert stored_from_copy(out) == [False] * 5

    # --all processes everything, from the copies
    assert daemon.run_once(reprocess_all=True) == (4, 0)

    # a new worker version makes every stored file stale
    monkeypatch.setattr(worker, "__version__", "next")
    assert daemon.run_once() == (4, 0)
    assert stored_from_copy(out) == [False] * 5 + [True] * 8


class Settings(JsonlStore):
    """A store whose default levitation has `modes`, whatever was seeded."""

    def __init__(self, modes):
        super().__init__(io.StringIO())
        self.modes, self.later, self.reads = modes, (), 0

    def levitations(self):
        self.reads += 1
        return (Levitation(DEFAULT_LEVITATION, BEGINNING, modes=self.modes), *self.later)


def test_a_pass_tracks_the_modes_of_the_store_and_skips_those_without_a_frequency(make_cfg, small_archive):
    from poldq.config import Mode

    s = Settings((Mode("mode2", 64.1875, 0.5, True), Mode("modeX", None, 0.5, True)))
    daemon = worker.Daemon(make_cfg(metrics={"chunk_s": 2.0}), s)          # 4 s files: two chunks
    assert daemon.run_once() == (3, 0)
    rows = lines(s._out)
    modes = [o["row"] for o in rows if o["table"] == "modes"]
    assert modes and {row["mode"] for row in modes} == {"mode2"}           # not the configured mode1-3
    checked = {o["row"]["name"] for o in rows if o["table"] == "checks"}
    assert "mode_snr:mode2" in checked and not any("modeX" in name or "mode1" in name for name in checked)
    assert s.reads == 1 + 3                                     # at the start of the pass, after every file stored
    s.modes = (Mode("mode1", 41.3125, 0.5, True),)                         # edited on the website
    assert daemon.run_once(reprocess_all=True) == (3, 0) and s.reads == 8
    assert {o["row"]["mode"] for o in lines(s._out)[len(rows):] if o["table"] == "modes"} == {"mode1"}


def test_files_started_after_a_fill_use_it_and_those_in_flight_are_known_by_their_stamp(make_cfg, small_archive):
    from poldq.config import Mode

    class Filling(Settings):
        """Gives mode1 its frequency once the first file is stored, as PostgresStore does from its lines."""

        filled_at = None

        def write_file(self, records):
            super().write_file(records)
            if self.filled_at is None:
                self.modes, self.filled_at = (Mode("mode1", 41.3125, 0.5, True),), datetime.now(timezone.utc)

        def levitations(self):
            default, *later = super().levitations()
            return (replace(default, filled_at=self.filled_at), *later)

    s = Filling((Mode("mode1"),))
    assert worker.Daemon(make_cfg(metrics={"chunk_s": 2.0}, worker={"jobs": 2}), s).run_once() == (3, 0)
    stamps = {o["row"]["path"]: o["row"]["filled_at"] for o in lines(s._out) if o["table"] == "files"}
    tracked = {o["row"]["path"] for o in lines(s._out) if o["table"] == "modes"}
    # The first two were measured together, before the fill; the third after it, with mode1.
    assert sorted(stamp is None for stamp in stamps.values()) == [False, True, True]
    assert tracked == {path for path, stamp in stamps.items() if stamp is not None}


def test_the_configured_modes_are_seeded_before_the_first_pass(make_cfg, small_archive):
    from poldq.config import Mode

    modes = (Mode("mode1", 41.3125, 0.5, True), Mode("mode9"))
    s = JsonlStore(io.StringIO())
    cfg = make_cfg(metrics={"chunk_s": 2.0, "modes": modes})
    worker.Daemon(cfg, s).run_once()
    assert s.levitations() == cfg.timeline() and s.levitations()[0].modes == modes
    assert {o["row"]["mode"] for o in lines(s._out) if o["table"] == "modes"} == {"mode1"}


def test_a_file_gets_the_modes_of_the_levitation_it_starts_in(make_cfg, small_archive):
    from poldq.config import Mode

    s = Settings((Mode("mode1", 41.3125, 0.5, True),))
    daemon = worker.Daemon(make_cfg(metrics={"chunk_s": 2.0}), s)
    assert daemon.run_once() == (3, 0)
    files = [o["row"] for o in lines(s._out) if o["table"] == "files"]
    assert {row["levitation"] for row in files} == {DEFAULT_LEVITATION}
    starts = sorted(datetime.fromisoformat(row["t_start"]) for row in files)
    # A levitation that begins exactly where the last file starts.
    s.later = (Levitation("next", starts[-1], modes=(Mode("mode1", 64.1875, 0.5, True),)),)
    n = len(lines(s._out))
    assert daemon.run_once(reprocess_all=True) == (3, 0)
    rows = lines(s._out)[n:]
    of = {o["row"]["path"]: (datetime.fromisoformat(o["row"]["t_start"]), o["row"]["levitation"])
          for o in rows if o["table"] == "files"}
    assert all((levitation == "next") is (t == starts[-1]) for t, levitation in of.values())
    for row in (o["row"] for o in rows if o["table"] == "modes"):
        f0 = 64.1875 if of[row["path"]][1] == "next" else 41.3125
        assert row["freq_hz"] == pytest.approx(f0, abs=0.51)


def test_a_file_that_now_belongs_to_another_levitation_is_processed_again(make_cfg, small_archive):
    candidates = scan.scan(make_cfg().archive)
    now = datetime.now(timezone.utc)
    known = {c.path: Known(c.size_bytes, c.mtime, worker.__version__, now, False, False) for c in candidates}
    assert worker.choose_pending(candidates, known, now) == []
    moved = candidates[0].path
    known[moved] = replace(known[moved], moved=True)
    assert [c.path for c in worker.choose_pending(candidates, known, now)] == [moved]
    assert worker.choose_pending(candidates, known, now, done={moved}) == []


class Recording(JsonlStore):
    """Remembers, in order, the files and heartbeats the worker stores, and
    the last records of each file."""

    def __init__(self):
        super().__init__(io.StringIO())
        self.calls: list[tuple[str, object]] = []
        self.records: dict[str, list] = {}

    def write_file(self, records):
        super().write_file(records)
        self.calls.append(("file", records[0][1]["path"]))
        self.records[records[0][1]["path"]] = records

    def heartbeat(self, row):
        super().heartbeat(row)
        self.calls.append(("beat", dict(row)))

    def beats(self) -> list[dict]:
        return [row for kind, row in self.calls if kind == "beat"]


def test_heartbeat_at_every_scan_and_after_every_finished_file(make_cfg, small_archive):
    jobs = 2                                                    # in parallel, as in production
    recording = Recording()
    daemon = worker.Daemon(make_cfg(worker={"jobs": jobs}), recording)
    assert daemon.run_once() == (3, 0)
    calls = recording.calls
    assert [kind for kind, _ in calls] == ["beat", "file", "beat", "file", "beat", "file", "beat", "beat"]
    scan_beat = calls[0][1]
    assert (scan_beat["message"], scan_beat["n_pending"], scan_beat["last_path"]) == (
        "scan: 3 files, 3 to process", 3, None)
    for index, still_pending in ((1, 2), (3, 1), (5, 0)):       # each stored file, then its heartbeat
        path, beat = calls[index][1], calls[index + 1][1]
        assert (beat["message"], beat["last_path"], beat["n_pending"]) == (f"stored {path}", path, still_pending)
    assert (calls[-1][1]["message"], calls[-1][1]["n_pending"]) == ("pass done: 3 stored, 0 failed", 0)

    # A scan that finds nothing to do is a sign of life as well.
    del calls[:]
    assert daemon.run_once() == (0, 0)
    assert [(kind, row["message"]) for kind, row in calls] == [
        ("beat", "scan: 3 files, 0 to process"), ("beat", "pass done: 0 stored, 0 failed")]

    # A file that could not be stored gives a heartbeat too. A pass in which
    # nothing can be stored would otherwise be silent from its scan to its
    # end, and with a backlog that is longer than the heartbeat alert waits.
    refused = f"RunA/{small_archive[1][0].path.name}"

    class Picky(Recording):
        def write_file(self, records):
            if records[0][1]["path"] == refused:
                raise ValueError("value out of range\nDETAIL: a second line, as PostgreSQL adds one")
            super().write_file(records)

    picky = Picky()
    assert worker.Daemon(make_cfg(worker={"jobs": jobs}), picky).run_pass() == (2, 0, 1, 0, 0)
    assert [kind for kind, _ in picky.calls].count("file") == 2
    assert all(kind == "beat" for (kind, _), (before, _) in zip(picky.calls[1:], picky.calls) if before == "file")
    messages = [beat["message"] for beat in picky.beats()]
    not_stored = f"not stored {refused}: database refused the rows: ValueError: value out of range"
    assert messages[0] == "scan: 3 files, 3 to process" and len(messages) == 4
    assert sorted(messages[1:]) == sorted([not_stored] + [f"stored {path}" for kind, path in picky.calls
                                                          if kind == "file"])
    # n_pending counts the file that was not stored as still to do.
    pending = {beat["message"]: beat["n_pending"] for beat in picky.beats()}
    assert sorted(n for message, n in pending.items() if message.startswith("stored ")) == [1, 2]
    assert picky.beats()[-1]["n_pending"] == 1 and picky.beats()[-1]["last_path"] != refused

    # Every heartbeat is a complete row, and none of these reports a failed pass.
    beats = recording.beats() + picky.beats()
    for beat in beats:
        assert set(beat) == set(store.TABLES["heartbeat"])
        assert (beat["worker"], beat["version"], beat["ok"]) == (worker.WORKER_NAME, __version__, True)
        assert beat["at"].tzinfo is not None
    assert [beat["at"] for beat in beats] == sorted(beat["at"] for beat in beats)


def test_only_the_heartbeat_of_a_failed_pass_is_not_ok(make_cfg, small_archive, tmp_path):
    # `poldq once`: the error goes to the caller, and the heartbeat row says
    # so too, or Grafana would go on showing the last good state.
    recording = Recording()
    not_mounted = make_cfg(archive={"root": str(tmp_path / "not-mounted"), "skip_recent_minutes": 0})
    with pytest.raises(ConfigError, match="archive.root is not a directory"):
        worker.Daemon(not_mounted, recording).run_once()
    (beat,) = recording.beats()
    assert beat["message"].startswith("pass failed: ConfigError: archive.root is not a directory")
    assert beat["message"].startswith(worker.PASS_FAILED) and worker.PASS_FAILED == "pass failed: "
    assert (beat["ok"], beat["n_pending"]) == (False, None)

    # If not even the heartbeat can be written, the caller still gets the first error.
    class Down(JsonlStore):
        def known(self):
            raise store.StoreUnavailable("database unreachable")

        def heartbeat(self, row):
            raise store.StoreUnavailable("still unreachable")

    with pytest.raises(store.StoreUnavailable, match="database unreachable"):
        worker.Daemon(make_cfg(), Down(io.StringIO())).run_once()


def test_the_log_says_a_pass_is_done_only_after_its_last_heartbeat(make_cfg, small_archive, caplog):
    # The journal of `poldq once` ends with the pass's summary, unless the pass failed.
    class LostAtTheEnd(Recording):
        lost = False

        def heartbeat(self, row):
            if self.lost and row["message"].startswith("pass done: "):
                raise store.StoreUnavailable("database unreachable")
            super().heartbeat(row)

    recording = LostAtTheEnd()
    daemon = worker.Daemon(make_cfg(), recording)
    with caplog.at_level("INFO", logger="poldq.worker"):
        assert daemon.run_once() == (3, 0)
        recording.lost = True
        with pytest.raises(store.StoreUnavailable):
            daemon.run_once()
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("pass done: ")] == [
        "pass done: 3 stored, 0 failed"]


NOW = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
MTIME = datetime(2026, 4, 1, 10, 20, 0, 250000, tzinfo=timezone.utc)


def candidate_named(name):
    return scan.Candidate(f"RunA/{name}", "RunA", 100, MTIME)


def stored_as(**changes) -> Known:
    """What the store holds about a file that was processed long ago, is
    unchanged since and gave a good result; `changes` replace fields."""
    return replace(Known(100, MTIME, __version__, processed_at=NOW - timedelta(days=30), failed=False,
                         only_copy_failed=False), **changes)


def test_choose_pending_one_file():
    candidate = candidate_named("f.tdms")

    def pending(known, **options):
        return worker.choose_pending([candidate], known, NOW, **options) == [candidate]

    def pending_if_stored(**changes):
        return pending({candidate.path: stored_as(**changes)})

    assert pending({})                                             # never stored
    assert not pending_if_stored()                                 # stored and unchanged, however long ago
    assert pending({candidate.path: stored_as()}, reprocess_all=True)
    assert pending_if_stored(size_bytes=101)
    assert pending_if_stored(mtime=MTIME + timedelta(microseconds=1))
    assert pending_if_stored(worker_version="0.0.0-older")

    # A failed result is looked at again, but only once it is an hour old.
    wait = worker.RETRY_FAILED_AFTER
    assert wait == timedelta(hours=1)
    assert pending_if_stored(failed=True)
    assert pending_if_stored(failed=True, processed_at=NOW - wait - timedelta(seconds=1))
    assert not pending_if_stored(failed=True, processed_at=NOW - wait + timedelta(seconds=1))
    assert not pending_if_stored(failed=True, processed_at=NOW)
    # PostgreSQL may hand the time back in another zone; it is the same instant.
    berlin = timezone(timedelta(hours=2))
    assert not pending_if_stored(failed=True, processed_at=(NOW - timedelta(minutes=59)).astimezone(berlin))
    assert pending_if_stored(failed=True, processed_at=(NOW - timedelta(minutes=61)).astimezone(berlin))


def test_choose_pending_puts_new_files_first_and_limits_the_retries(monkeypatch):
    # While a full disk or a wrongly mounted share lasts, every retry fails
    # again. There may be thousands, and they must not keep new files waiting.
    assert worker.RETRIES_PER_PASS == 100
    monkeypatch.setattr(worker, "RETRIES_PER_PASS", 2)
    candidates = [candidate_named(name) for name in ("a", "b", "c", "d", "e", "f")]
    known = {
        "RunA/a": stored_as(failed=True, processed_at=NOW - timedelta(hours=2)),
        "RunA/b": stored_as(failed=True, processed_at=NOW - timedelta(hours=5)),   # has waited longest
        "RunA/c": stored_as(failed=True, processed_at=NOW - timedelta(hours=3)),
        "RunA/d": stored_as(),                                                     # nothing to do
        "RunA/e": stored_as(failed=True, mtime=MTIME + timedelta(seconds=1)),      # changed since: not a retry
        # f was never stored
    }
    chosen = worker.choose_pending(candidates, known, NOW)
    assert [c.path for c in chosen] == ["RunA/f", "RunA/e", "RunA/b", "RunA/c"]
    # the retry that did not fit is the first one of a later pass
    known["RunA/b"] = known["RunA/c"] = stored_as(failed=True, processed_at=NOW)
    assert [c.path for c in worker.choose_pending(candidates[:4], known, NOW)] == ["RunA/a"]
    # --all means all: every file once, the two that are new or changed still first
    everything = worker.choose_pending(candidates, known, NOW, reprocess_all=True)
    assert [c.path for c in everything] == ["RunA/f", "RunA/e", "RunA/d", "RunA/c", "RunA/b", "RunA/a"]


def test_choose_pending_takes_the_newest_data_first():
    # Path order is oldest first, and worse: the folders of old runs sort
    # before the run being taken now. After a new worker version, or on the
    # first start with a full archive, today's files would come last, hours
    # later, with the "no new file" alert firing all that time.
    def file(path, days_old):
        return scan.Candidate(path, path.split("/")[0], 100, NOW - timedelta(days=days_old))

    old_run = [file(f"00 - old_2020/TDMS_2020010{i}_000000.tdms", 2000 - i) for i in (1, 2, 3)]
    this_run = [file(f"Run03_2026_July/TDMS_2026070{i}_000000.tdms", 10 - i) for i in (1, 2, 3)]
    arrived = file("Run03_2026_July/TDMS_20260704_000000.tdms", 0)
    candidates = sorted(old_run + this_run + [arrived], key=lambda c: c.path)       # as scan() returns them
    assert candidates[0] in old_run and candidates[-1] == arrived

    def stored(candidate, **changes):
        return replace(Known(candidate.size_bytes, candidate.mtime, __version__, NOW - timedelta(days=1),
                             failed=False, only_copy_failed=False), **changes)

    # First start: nothing is stored. Newest first, the old run last.
    assert worker.choose_pending(candidates, {}, NOW) == [arrived, *reversed(this_run), *reversed(old_run)]

    # A new worker version (every stored file is stale) and one file that has
    # just arrived: that one first, then the backlog, newest first.
    by_older_worker = {c.path: stored(c, worker_version="0.0.0-older") for c in old_run + this_run}
    expected = [arrived, *reversed(this_run), *reversed(old_run)]
    assert worker.choose_pending(candidates, by_older_worker, NOW) == expected
    # The same with --all.
    unchanged = {c.path: stored(c) for c in old_run + this_run}
    assert worker.choose_pending(candidates, unchanged, NOW) == [arrived]
    assert worker.choose_pending(candidates, unchanged, NOW, reprocess_all=True) == expected

    # A file that has changed is as urgent as a new one, however old the
    # rest of its run: its stored rows describe a file that no longer exists.
    by_older_worker[old_run[0].path] = stored(old_run[0], size_bytes=99, worker_version="0.0.0-older")
    assert worker.choose_pending(candidates, by_older_worker, NOW) == [
        arrived, old_run[0], *reversed(this_run), old_run[2], old_run[1]]
    # Files written at the same moment: the later name first (names are times).
    twins = [scan.Candidate(f"RunA/{name}", "RunA", 1, MTIME) for name in ("a", "b")]
    assert [c.path for c in worker.choose_pending(twins, {}, NOW)] == ["RunA/b", "RunA/a"]


def test_choose_pending_leaves_out_what_a_run_of_several_passes_has_done():
    # `poldq once` scans again and again until nothing is left. What it has
    # stored must not come back, or --all would never end.
    candidates = [candidate_named(name) for name in ("a", "b", "c", "d", "e")]
    long_ago = NOW - timedelta(hours=3)
    known = {
        "RunA/a": stored_as(),                                              # stored by this run
        "RunA/b": stored_as(),                                              # not yet
        "RunA/c": stored_as(failed=True, processed_at=long_ago),            # stored by this run, as failed
        "RunA/d": stored_as(size_bytes=101),                                # stored by this run, changed since
        # e was never stored
    }
    done = {"RunA/a", "RunA/c", "RunA/d"}

    def chosen(**options):
        return [c.path for c in worker.choose_pending(candidates, known, NOW, **options)]

    assert chosen(reprocess_all=True, done=done) == ["RunA/e", "RunA/d", "RunA/b"]
    assert chosen(done=done) == ["RunA/e", "RunA/d"]                # c had its turn; the daemon retries it later
    assert chosen() == ["RunA/e", "RunA/d", "RunA/c"]               # the daemon: no run, the hourly retry
    assert chosen(reprocess_all=True) == ["RunA/e", "RunA/d", "RunA/c", "RunA/b", "RunA/a"]


def test_choose_pending_leaves_failed_copies_alone_while_no_copy_can_be_written(monkeypatch):
    # The output disk is below its reserve. A file whose copy was refused
    # would be read again in full only to be refused again, and every new
    # file is one more of them. With some hundreds of them the worker would
    # do little else than read the archive for nothing.
    candidates = [candidate_named(name) for name in ("a", "b", "c", "d", "e", "f", "g")]
    not_copied = {"failed": True, "only_copy_failed": True}
    not_read = {"failed": True, "only_copy_failed": False}

    def hours_ago(n):
        return NOW - timedelta(hours=n)

    known = {
        "RunA/a": stored_as(**not_copied, processed_at=hours_ago(5)),
        "RunA/b": stored_as(**not_read, processed_at=hours_ago(2)),
        "RunA/c": stored_as(**not_copied, processed_at=hours_ago(4)),
        "RunA/d": stored_as(**not_copied, mtime=MTIME + timedelta(seconds=1)),      # changed since
        "RunA/e": stored_as(**not_copied, worker_version="0.0.0-older"),
        "RunA/f": stored_as(**not_read, processed_at=hours_ago(3)),
        # g was never stored
    }

    def chosen(**options):
        return [c.path for c in worker.choose_pending(candidates, known, NOW, **options)]

    assert chosen() == ["RunA/g", "RunA/d", "RunA/e", "RunA/a", "RunA/c", "RunA/f", "RunA/b"]
    # Paused: a and c wait. What has another reason to be read is read all the same.
    assert chosen(copies_paused=True) == ["RunA/g", "RunA/d", "RunA/e", "RunA/f", "RunA/b"]
    assert chosen(copies_paused=True, reprocess_all=True) == [
        "RunA/g", "RunA/d", "RunA/f", "RunA/e", "RunA/c", "RunA/b", "RunA/a"]
    # The files that wait take no place among the retries of a pass.
    monkeypatch.setattr(worker, "RETRIES_PER_PASS", 1)
    assert chosen() == ["RunA/g", "RunA/d", "RunA/e", "RunA/a"]
    assert chosen(copies_paused=True) == ["RunA/g", "RunA/d", "RunA/e", "RunA/f"]


# -- a backlog must not keep new files waiting -------------------------------------------------

def test_a_pass_stores_the_newest_files_first_and_the_old_runs_last(make_cfg, tmp_path):
    archive = tmp_path / "archive"
    old = synth.write_archive(archive, run="00 - old_2020", files=2, seconds=4.0, seed=1)
    now = synth.write_archive(archive, run="Run03_2026_July", files=2, seconds=4.0, seed=2)
    for index, f in enumerate(old):                             # synth dates every file April 2026
        os.utime(f.path, (1_577_836_800 + index, 1_577_836_800 + index))
    assert [c.run for c in scan.scan(make_cfg().archive)] == ["00 - old_2020"] * 2 + ["Run03_2026_July"] * 2

    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out))
    expected = [f"{f.path.parent.name}/{f.path.name}" for f in (now[1], now[0], old[1], old[0])]
    assert daemon.run_once() == (4, 0)
    assert stored_paths(out) == expected
    assert daemon.run_once(reprocess_all=True) == (4, 0)
    assert stored_paths(out) == expected * 2


def test_a_pass_that_takes_long_ends_early_and_the_next_one_takes_the_new_file_first(
        make_cfg, small_archive, tmp_path, monkeypatch):
    assert worker.RESCAN_AFTER == timedelta(minutes=10)
    monkeypatch.setattr(worker, "RESCAN_AFTER", timedelta(0))   # the time is up at once: one file per pass
    root, files = small_archive
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 2}), JsonlStore(out))
    assert daemon.run_pass() == (1, 0, 0, 2, 0)                 # a pass always starts one file
    assert stored_paths(out) == [f"RunA/{files[2].path.name}"]
    assert [o["row"]["n_pending"] for o in lines(out) if o["table"] == "heartbeat"] == [3, 2]

    # A file arrives while the backlog is being worked off.
    arrived = synth.write_archive(tmp_path / "more", run="RunB", files=4, seconds=4.0, seed=4)[3]
    (root / "RunB").mkdir()
    shutil.copy2(arrived.path, root / "RunB" / arrived.path.name)
    assert daemon.run_pass() == (1, 0, 0, 2, 0)
    assert stored_paths(out)[-1] == f"RunB/{arrived.path.name}"  # before the two that were waiting
    assert daemon.run_pass() == (1, 0, 0, 1, 0)
    assert daemon.run_pass() == (1, 0, 0, 0, 0)
    assert stored_paths(out)[2:] == [f"RunA/{files[1].path.name}", f"RunA/{files[0].path.name}"]
    assert daemon.run_pass() == (0, 0, 0, 0, 0)


def test_the_daemon_does_not_sleep_while_files_are_left_over(make_cfg, small_archive, monkeypatch):
    monkeypatch.setattr(worker, "RESCAN_AFTER", timedelta(0))   # one file per pass
    out = io.StringIO()
    stop = threading.Event()
    daemon = worker.Daemon(make_cfg(), JsonlStore(out), stop)   # scan_interval_s is one hour

    def stop_when_idle():
        give_up = time.monotonic() + 120                        # a daemon that sleeps fails the test, not hangs it
        while '"idle;' not in out.getvalue() and time.monotonic() < give_up:
            time.sleep(0.02)
        stop.set()

    threading.Thread(target=stop_when_idle, daemon=True).start()
    daemon.run_forever()
    beats = [o["row"] for o in lines(out) if o["table"] == "heartbeat"]
    assert [beat["message"].split(" ")[0] for beat in beats] == ["scan:", "stored"] * 3 + ["idle;", "stopped"]
    assert [beat["n_pending"] for beat in beats] == [3, 2, 2, 1, 1, 0, 0, None]
    assert beats[-2]["message"] == "idle; last pass: 1 stored, 0 failed"


def test_once_goes_on_until_nothing_is_left_and_all_takes_every_file_once(make_cfg, small_archive, monkeypatch):
    monkeypatch.setattr(worker, "RESCAN_AFTER", timedelta(0))   # one file per pass
    root, files = small_archive
    recording = Recording()
    daemon = worker.Daemon(make_cfg(), recording)
    for reprocess_all in (False, True):
        del recording.calls[:]
        assert daemon.run_once(reprocess_all) == (3, 0)
        assert sorted(path for kind, path in recording.calls if kind == "file") == sorted(
            f"RunA/{f.path.name}" for f in files)               # each once, also with --all
        messages = [beat["message"] for beat in recording.beats()]
        assert [m for m in messages if m.startswith("scan:")] == [
            f"scan: 3 files, {n} to process" for n in (3, 2, 1)]
        stored = "3 stored (3 from their FLAC copies)" if reprocess_all else "3 stored"
        assert (messages[-1], recording.beats()[-1]["n_pending"]) == (f"pass done: {stored}, 0 failed", 0)
    assert daemon.run_once() == (0, 0)


def test_once_all_and_a_new_version_compute_every_file_from_its_copy(make_cfg, small_archive, monkeypatch):
    _, files = small_archive
    recording = Recording()
    daemon = worker.Daemon(make_cfg(), recording)
    assert daemon.run_once() == (3, 0)
    first = dict(recording.records)
    # The files swap their bytes and keep their sizes and times: read again,
    # each would give other numbers.
    contents = [f.path.read_bytes() for f in files]
    assert len({len(content) for content in contents}) == 1 and len(set(contents)) == 3
    for f, content in zip(files, contents[1:] + contents[:1]):
        st = f.path.stat()
        f.path.write_bytes(content)
        os.utime(f.path, ns=(st.st_atime_ns, st.st_mtime_ns))

    def from_their_copies():
        assert recording.records.keys() == first.keys()
        for path, records in recording.records.items():
            assert records is not first[path] and records[0][1]["from_copy"] is True, path
            assert same_numbers(records) == same_numbers(first[path]) and copy_row(records) == copy_row(first[path])

    del recording.calls[:]
    assert daemon.run_once(reprocess_all=True) == (3, 0)
    from_their_copies()
    messages = [beat["message"] for beat in recording.beats()]
    assert sorted(message for message in messages if message.startswith("stored ")) == sorted(
        f"stored {path} from its FLAC copy" for path in first)
    assert messages[-1] == "pass done: 3 stored (3 from their FLAC copies), 0 failed"
    first = dict(recording.records)
    # A new worker version: the running daemon takes every file again, and
    # says how once it is idle.
    monkeypatch.setattr(worker, "__version__", "next")
    stop = threading.Event()
    running = worker.Daemon(make_cfg(), recording, stop)
    run_pass = running.run_pass
    monkeypatch.setattr(running, "run_pass", lambda: (run_pass(), stop.set())[0])   # one pass, then stop
    running.run_forever()
    from_their_copies()
    assert [beat["message"] for beat in recording.beats()][-2:] == [
        "idle; last pass: 3 stored (3 from their FLAC copies), 0 failed", "stopped"]


def test_a_copy_that_is_found_and_then_refused_is_not_counted_as_the_source(
        make_cfg, small_archive, codec, tmp_path, monkeypatch):
    # The store gives the pass a kept copy of each file, and the child
    # refuses one of them: that file is read from its raw file, and the
    # messages must say so. The damage is on the disk, where the child sees it.
    recording = Recording()
    daemon = worker.Daemon(make_cfg(), recording)
    assert daemon.run_once() == (3, 0)
    victim = sorted(recording.records)[0]
    damage("the FLAC file cut short", tmp_path / "compressed" / copy_row(recording.records[victim])["flac_path"],
           codec, monkeypatch)
    del recording.calls[:]
    assert daemon.run_once(reprocess_all=True) == (3, 0)
    assert [recording.records[path][0][1]["from_copy"] for path in sorted(recording.records)] == [False, True, True]
    messages = [beat["message"] for beat in recording.beats()]
    assert sorted(message for message in messages if message.startswith("stored ")) == sorted(
        f"stored {path}" if path == victim else f"stored {path} from its FLAC copy" for path in recording.records)
    assert messages[-1] == "pass done: 3 stored (2 from their FLAC copies), 0 failed"


@pytest.mark.parametrize("lost", ["once", "every time"])
def test_once_all_does_not_leave_a_file_without_a_result_with_its_old_rows(make_cfg, small_archive, monkeypatch, lost):
    # `poldq once` is a new process each time, so for it every miss was the
    # first: nothing was stored, the old rows stayed, and the daemon, which
    # only looks at files that are new, changed or stored as failed, never
    # came back to the file.
    root, files = small_archive
    victim = f"RunA/{files[1].path.name}"
    recording = Recording()
    assert worker.Daemon(make_cfg(), recording).run_once() == (3, 0)
    before = recording.known()[victim]
    del recording.calls[:]

    daemon = worker.Daemon(make_cfg(), recording)               # the process of `poldq once --all`
    reason = "worker process died (signal 9); out of memory?"
    finish, misses = daemon._finish, []

    def lose_the_answer(candidate, records, why):
        if candidate.path == victim and (lost == "every time" or not misses):
            misses.append(candidate.path)
            records, why = None, reason                         # what _collect gives for a killed child
        return finish(candidate, records, why)

    monkeypatch.setattr(daemon, "_finish", lose_the_answer)
    result = daemon.run_once(reprocess_all=True)
    after = recording.known()[victim]
    assert after.processed_at > before.processed_at             # either way the old rows are gone
    messages = [beat["message"] for beat in recording.beats()]
    assert [m for m in messages if m.startswith("scan:")] == [
        "scan: 3 files, 3 to process", "scan: 3 files, 1 to process"]
    assert f"not stored {victim}: {reason}" in messages
    candidates = scan.scan(make_cfg().archive)
    in_an_hour = datetime.now(timezone.utc) + worker.RETRY_FAILED_AFTER + timedelta(minutes=1)
    if lost == "once":
        assert result == (3, 0) and len(misses) == 1 and after.failed is False
        assert worker.choose_pending(candidates, recording.known(), in_an_hour) == []
    else:
        # Stored as failed: exit code 1, listed in Grafana, and the daemon's hourly retry finds it.
        assert result == (2, 1) and len(misses) == 2 and after.failed is True
        row = last_rows(recording._out, "files")[victim]
        assert (row["quality"], row["error"]) == ("bad", reason)
        assert [c.path for c in worker.choose_pending(candidates, recording.known(), in_an_hour)] == [victim]
        assert (messages[-1], recording.beats()[-1]["n_pending"]) == (
            "pass done: 2 stored (2 from their FLAC copies), 1 failed", 0)


def test_unreadable_file_is_stored_as_bad_and_does_not_stop_the_others(make_cfg, small_archive):
    root, files = small_archive
    garbage = root / "RunA" / "TDMS_20200101_000000.tdms"      # the newest file: it is taken first
    garbage.write_bytes(b"garbage" * 50)
    old = time.time() - 3600
    os.utime(garbage, (old, old))
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out))
    assert daemon.run_once() == (4, 0)
    rows = {o["row"]["path"]: o["row"] for o in lines(out) if o["table"] == "files"}
    assert rows["RunA/TDMS_20200101_000000.tdms"]["quality"] == "bad"
    assert rows["RunA/TDMS_20200101_000000.tdms"]["error"]
    assert sum(r["error"] is None for r in rows.values()) == 3
    assert daemon.run_once() == (0, 0)                          # and it is not retried forever


def test_file_that_vanishes_while_being_read_is_not_stored(make_cfg, small_archive, monkeypatch):
    root, files = small_archive
    real = scan.scan(make_cfg().archive)
    ghost = scan.Candidate("RunA/TDMS_20200101_000000.tdms", "RunA", 123, real[0].mtime)
    monkeypatch.setattr(worker.scan, "scan", lambda archive: [ghost, *real])
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(), JsonlStore(out))
    assert daemon.run_once() == (3, 1)
    assert ghost.path not in stored_paths(out)


def test_sigterm_while_idle_stops_the_daemon(make_cfg, small_archive):
    out = io.StringIO()
    stop = threading.Event()
    daemon = worker.Daemon(make_cfg(), JsonlStore(out), stop)   # scan_interval_s is one hour

    def send_when(text):
        while text not in out.getvalue():
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send_when, args=('"idle;',), daemon=True).start()
    started = time.monotonic()
    with worker.stop_on_signals(stop):
        daemon.run_forever()                                     # returns instead of sleeping an hour
    assert time.monotonic() - started < 60
    assert stop.is_set()
    assert len(stored_paths(out)) == 3
    assert lines(out)[-1]["row"]["message"] == "stopped"
    # the handlers are restored afterwards
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_during_a_pass_finishes_the_file_in_progress_and_starts_no_other(
        make_cfg, tmp_path, signum):
    synth.write_archive(tmp_path / "archive", run="RunA", files=6, seconds=4.0, seed=5)
    out = io.StringIO()
    stop = threading.Event()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out), stop)

    def send_when(text):
        while text not in out.getvalue():
            time.sleep(0.005)
        os.kill(os.getpid(), signum)

    threading.Thread(target=send_when, args=('"scan: 6 files',), daemon=True).start()
    with worker.stop_on_signals(stop):
        daemon.run_forever()
    assert len(stored_paths(out)) <= 1                           # at most the file in flight
    assert lines(out)[-1]["row"]["message"] == "stopped"
    # nothing half-written is left in the output tree
    left = [p.name for p in (tmp_path / "compressed").rglob("*") if p.is_file()]
    assert not [name for name in left if name.startswith(".tmp-")]
    assert len(left) == 2 * len(stored_paths(out))


def test_a_failing_pass_does_not_end_the_daemon(make_cfg, small_archive, monkeypatch):
    calls = []

    class Flaky(JsonlStore):
        def known(self):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database is away")
            return super().known()

    out = io.StringIO()
    stop = threading.Event()
    daemon = worker.Daemon(make_cfg(worker={"scan_interval_s": 0}), Flaky(out), stop)
    original = daemon.run_pass

    def run_pass(*args, **kwargs):
        result = original(*args, **kwargs)
        stop.set()                                               # stop after the first good pass
        return result

    monkeypatch.setattr(daemon, "run_pass", run_pass)
    daemon.run_forever()
    beats = [o["row"] for o in lines(out) if o["table"] == "heartbeat"]
    assert len(calls) == 2 and len(stored_paths(out)) == 3
    # ok is false for the pass that failed as a whole and for nothing else:
    # not for the scan, the stored files, the idle worker or the stopped one.
    assert [(b["message"], b["n_pending"]) for b in beats if not b["ok"]] == [
        ("pass failed: RuntimeError: database is away", None)]
    assert beats[0]["ok"] is False                           # the first pass was the failed one
    kinds = [b["message"].split(" ")[0] for b in beats[1:]]
    assert kinds == ["scan:", "stored", "stored", "stored", "idle;", "stopped"]
    assert all(b["ok"] is True for b in beats[1:])
    assert (beats[-1]["message"], beats[-1]["n_pending"]) == ("stopped", None)


def test_stopping_a_worker_whose_last_pass_failed_leaves_the_heartbeat_not_ok(make_cfg, tmp_path, monkeypatch):
    # "stopped" with ok = true would end the heartbeat alert, and show a
    # green tile, although nothing was put right. (After a pass that ran,
    # "stopped" is ok: the test above.)
    recording = Recording()
    stop = threading.Event()
    not_mounted = make_cfg(archive={"root": str(tmp_path / "not-mounted")}, worker={"scan_interval_s": 0})
    daemon = worker.Daemon(not_mounted, recording, stop)
    report = daemon.beat_failed_pass

    def report_then_stop(exc):
        report(exc)
        if len(recording.beats()) == 2:                          # after the second failed pass
            stop.set()

    monkeypatch.setattr(daemon, "beat_failed_pass", report_then_stop)
    daemon.run_forever()
    beats = recording.beats()
    assert [(beat["message"].split(":")[0], beat["ok"], beat["n_pending"]) for beat in beats] == [
        ("pass failed", False, None), ("pass failed", False, None), ("stopped", False, None)]


def test_a_file_the_store_refuses_does_not_stop_the_others(make_cfg, small_archive):
    root, files = small_archive
    refused = f"RunA/{files[1].path.name}"

    class Picky(JsonlStore):
        def write_file(self, records):
            if records[0][1]["path"] == refused:
                raise ValueError("value out of range")     # e.g. a psycopg DataError
            super().write_file(records)

    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(), Picky(out))
    assert daemon.run_once() == (2, 1)
    assert refused not in stored_paths(out) and len(stored_paths(out)) == 2
    assert lines(out)[-1]["row"]["n_pending"] == 1          # still to do
    assert daemon.run_once() == (0, 1)                      # and it is tried again


def test_a_file_whose_rows_the_store_refuses_twice_is_recorded_as_failed(make_cfg, small_archive):
    # Without a row the file was in no table and no panel, and was processed
    # again on every pass for ever. (The store here takes the short error
    # row; one that refuses even that is the test above.)
    root, files = small_archive
    refused = f"RunA/{files[1].path.name}"

    class Picky(Recording):
        def write_file(self, records):
            if records[0][1]["path"] == refused and len(records) > 2:
                raise ValueError("value out of range")     # e.g. a psycopg DataError
            super().write_file(records)

    picky = Picky()
    daemon = worker.Daemon(make_cfg(), picky)
    assert daemon.run_pass() == (2, 0, 1, 0, 0)             # the first time: nothing, it is tried again
    assert refused not in picky.known()
    assert daemon.run_pass() == (0, 1, 0, 0, 0)             # the second time in a row: a row that says so
    reason = "database refused the rows: ValueError: value out of range"
    row = last_rows(picky._out, "files")[refused]
    assert (row["quality"], row["error"], row["t_start"]) == ("bad", reason, None)
    assert last_rows(picky._out, "checks")[refused]["detail"] == reason
    assert [beat["message"] for beat in picky.beats()][-1] == f"not stored {refused}: {reason}"
    assert picky.beats()[-1]["n_pending"] == 0
    assert daemon.run_pass() == (0, 0, 0, 0, 0)             # now it waits for the hourly retry
    assert picky.known()[refused].failed is True

    # `poldq once` gives the file its second attempt itself, and counts it as failed.
    again = Picky()
    assert worker.Daemon(make_cfg(), again).run_once() == (2, 1)
    assert last_rows(again._out, "files")[refused]["error"] == reason
    assert (again.beats()[-1]["message"], again.beats()[-1]["n_pending"]) == ("pass done: 2 stored, 1 failed", 0)


@pytest.mark.parametrize("jobs", [1, 2])
def test_an_unreachable_store_ends_the_pass(make_cfg, small_archive, jobs):
    class Down(JsonlStore):
        def write_file(self, records):
            raise store.StoreUnavailable("database unreachable")

    daemon = worker.Daemon(make_cfg(worker={"jobs": jobs}), Down(io.StringIO()))
    with pytest.raises(store.StoreUnavailable):
        daemon.run_once()
    # with two jobs a second file was in flight: it was waited for, not abandoned
    assert multiprocessing.active_children() == []
    assert not [p for p in (small_archive[0].parent / "compressed").rglob(".tmp-*")]


def test_a_lookup_of_a_kept_copy_that_fails_reads_the_raw_file_unless_the_store_is_down(
        make_cfg, small_archive, caplog):
    class Faulty(Recording):
        error = ValueError("value out of range")       # e.g. a psycopg DataError

        def kept_copy(self, path, size_bytes, mtime):
            raise self.error

    faulty = Faulty()
    daemon = worker.Daemon(make_cfg(), faulty)
    with caplog.at_level("ERROR"):
        assert daemon.run_once() == (3, 0)
        assert daemon.run_once(reprocess_all=True) == (3, 0)
    assert {records[0][1]["from_copy"] for records in faulty.records.values()} == {False}
    assert sorted(r.getMessage() for r in caplog.records if r.name == "poldq.worker") == sorted(
        2 * [f"could not look up the FLAC copy of {path}; its raw file is read" for path in faulty.records])
    faulty.error = store.StoreUnavailable("database unreachable")
    with pytest.raises(store.StoreUnavailable):
        daemon.run_once(reprocess_all=True)


def test_a_missing_codec_fails_the_pass_and_is_not_blamed_on_the_files(make_cfg, small_archive, tmp_path):
    out = io.StringIO()
    gone = make_cfg(compression={"pipeline_repo": str(tmp_path / "checkout-that-went-away")})
    with pytest.raises(ConfigError, match="pipeline_repo"):
        worker.Daemon(gone, JsonlStore(out)).run_pass()
    assert out.getvalue() == ""                              # no file was marked bad for it


# -- results that are looked at again after a while ----------------------------------------

def last_rows(out, table) -> dict[str, dict]:
    """The most recent row of `table` for each path."""
    return {o["row"]["path"]: o["row"] for o in lines(out) if o["table"] == table}


@not_root
def test_files_that_could_not_be_opened_are_read_again_after_a_while(make_cfg, tmp_path, monkeypatch):
    # Permission denied, as with a share mounted for the wrong user (an I/O
    # error of the share is not the same case: see SHARE_ERRORS in worker.py).
    # Size and mtime do not change when the cause is fixed, so only the retry
    # rule finds out.
    files = synth.write_archive(tmp_path / "archive", run="RunA", files=2, seconds=4.0, seed=3)
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out))
    for f in files:
        f.path.chmod(0o000)                             # listing works, reading does not
    try:
        assert daemon.run_once() == (2, 0)
    finally:
        for f in files:
            f.path.chmod(0o644)                         # the mount is fixed
    assert all(row["error"].startswith("PermissionError") and row["quality"] == "bad"
               for row in last_rows(out, "files").values())
    assert daemon.run_once() == (0, 0)                  # not on every pass ...
    monkeypatch.setattr(worker, "RETRY_FAILED_AFTER", timedelta(0))
    assert daemon.run_once() == (2, 0)                  # ... but once the wait is over
    rows = last_rows(out, "files")
    assert len(rows) == 2
    # (these 4 s files are too short for a chunk, hence "warn" and not "good")
    assert all(row["error"] is None and row["quality"] == "warn" for row in rows.values())
    assert daemon.run_once() == (0, 0)                  # a good result is final


@not_root
def test_a_failed_compression_is_tried_again_after_a_while(make_cfg, tmp_path, monkeypatch):
    # The output disk is full or not writable. The file itself is fine and
    # unchanged, so without the retry rule the second copy would stay missing.
    synth.write_archive(tmp_path / "archive", run="RunA", files=2, seconds=4.0, seed=3)
    compressed = tmp_path / "compressed"
    compressed.mkdir()
    compressed.chmod(0o555)                             # cannot be written to
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out))
    try:
        assert daemon.run_once() == (2, 0)
    finally:
        compressed.chmod(0o755)                         # the output root works again
    assert [row["status"] for row in last_rows(out, "compression").values()] == ["failed", "failed"]
    assert all(row["error"] is None for row in last_rows(out, "files").values())
    assert daemon.run_once() == (0, 0)
    monkeypatch.setattr(worker, "RETRY_FAILED_AFTER", timedelta(0))
    assert daemon.run_once() == (2, 0)
    assert [row["status"] for row in last_rows(out, "compression").values()] == ["done", "done"]
    assert len(list(compressed.rglob("*.flac"))) == 2
    assert daemon.run_once() == (0, 0)


def test_copies_refused_for_lack_of_room_are_not_read_again_before_there_is_room(make_cfg, tmp_path, monkeypatch):
    # compression.min_free_bytes: the copy is refused after the file has been
    # read. Read again an hour later, each such file was refused again, and
    # the files kept coming. Whether there is room is known before reading.
    archive = tmp_path / "archive"
    synth.write_archive(archive, run="RunA", files=2, seconds=4.0, seed=3)
    garbage = write_odd_file(archive / "RunA" / "garbage.tdms", "garbage")    # this one failed to be read
    reserve = shutil.disk_usage(tmp_path).free + 10 ** 12                     # more than is free
    recording = Recording()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}, compression={"min_free_bytes": reserve}), recording)

    def passed(run):
        """What `run` returns, the files it stored and its heartbeat messages."""
        del recording.calls[:]
        result = run()
        return (result, sorted(path for kind, path in recording.calls if kind == "file"),
                [beat["message"] for beat in recording.beats()])

    note = f"; {worker.COPIES_PAUSED}output disk nearly full: "
    assert worker.COPIES_PAUSED == "copies paused: "
    result, stored, messages = passed(daemon.run_once)
    assert result == (3, 0) and len(stored) == 3
    copies = last_rows(recording._out, "compression")
    assert len(copies) == 2 and "RunA/garbage.tdms" not in copies
    assert all(row["status"] == "failed" and row["reason"].startswith("output disk nearly full: ")
               for row in copies.values())
    assert not (tmp_path / "compressed").exists()
    # The scan and the end of the pass say that copies are paused, and why.
    assert messages[0].startswith("scan: 3 files, 3 to process" + note)
    assert messages[-1].startswith("pass done: 3 stored, 0 failed" + note)
    assert messages[-1].endswith(f" bytes free, compression.min_free_bytes is {reserve}")
    # The message after each file keeps its form: "stored <path>".
    assert sorted(messages[1:-1]) == sorted(f"stored {path}" for path in stored)

    assert passed(daemon.run_once)[:2] == ((0, 0), [])
    monkeypatch.setattr(worker, "RETRY_FAILED_AFTER", timedelta(0))           # an hour later
    # Only the file that could not be read is read again; the two others wait.
    result, stored, messages = passed(daemon.run_once)
    assert (result, stored) == ((1, 0), ["RunA/garbage.tdms"])
    assert messages[0].startswith("scan: 3 files, 1 to process" + note)
    # So does the daemon, and its idle heartbeat carries the note as well.
    stop = threading.Event()
    idle = worker.Daemon(make_cfg(worker={"jobs": 1, "scan_interval_s": 0},
                                  compression={"min_free_bytes": reserve}), recording, stop)
    run_pass = idle.run_pass
    monkeypatch.setattr(idle, "run_pass", lambda: (run_pass(), stop.set())[0])   # one pass, then stop
    _, stored, messages = passed(idle.run_forever)
    assert stored == ["RunA/garbage.tdms"]
    assert messages[-2].startswith("idle; last pass: 1 stored, 0 failed" + note) and messages[-1] == "stopped"
    assert not (tmp_path / "compressed").exists()

    # There is room again (here: a reserve that the disk can meet). The copies are made.
    roomy = worker.Daemon(make_cfg(worker={"jobs": 1}, compression={"min_free_bytes": 1}), recording)
    result, stored, messages = passed(roomy.run_once)
    assert result == (3, 0) and len(stored) == 3
    assert [row["status"] for row in last_rows(recording._out, "compression").values()] == ["done", "done"]
    assert len(list((tmp_path / "compressed").rglob("*.flac"))) == 2
    assert (messages[0], messages[-1]) == ("scan: 3 files, 3 to process", "pass done: 3 stored, 0 failed")
    garbage.unlink()
    assert passed(roomy.run_once)[:2] == ((0, 0), [])                         # a copy that is made is final


def test_a_running_worker_makes_the_missing_copies_once_there_is_room(make_cfg, tmp_path, monkeypatch):
    # The free space is asked at every scan, not once: the worker that paused
    # the copies is the one that makes them when the disk has room again.
    synth.write_archive(tmp_path / "archive", run="RunA", files=2, seconds=4.0, seed=3)
    reserve = shutil.disk_usage(tmp_path).free + 10 ** 12
    recording = Recording()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}, compression={"min_free_bytes": reserve}), recording)
    assert daemon.run_once() == (2, 0)
    monkeypatch.setattr(worker, "RETRY_FAILED_AFTER", timedelta(0))           # an hour later
    assert daemon.run_once() == (0, 0)                                        # paused: both files wait
    assert recording.beats()[-1]["message"].startswith("pass done: 0 stored, 0 failed; copies paused: ")
    # Room again. A lower reserve stands in for a disk with more room: the
    # files are processed in new processes, which a patched _free_bytes would not reach.
    daemon.cfg = make_cfg(worker={"jobs": 1}, compression={"min_free_bytes": 1})
    assert daemon.run_once() == (2, 0)
    assert [row["status"] for row in last_rows(recording._out, "compression").values()] == ["done", "done"]
    assert recording.beats()[-1]["message"] == "pass done: 2 stored, 0 failed"


def test_the_end_of_a_pass_says_that_copies_are_paused_if_the_disk_filled_during_it(
        make_cfg, tmp_path, monkeypatch):
    synth.write_archive(tmp_path / "archive", run="RunA", files=2, seconds=4.0, seed=3)
    reserve = shutil.disk_usage(tmp_path).free + 10 ** 12
    recording = Recording()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}, compression={"min_free_bytes": reserve}), recording)
    real, asked = worker.compress._free_bytes, []

    def room_at_the_scan_only(directory):       # this process only; the files' processes ask the real disk
        asked.append(directory)
        return reserve if len(asked) == 1 else real(directory)

    monkeypatch.setattr(worker.compress, "_free_bytes", room_at_the_scan_only)
    assert daemon.run_once() == (2, 0)
    messages = [beat["message"] for beat in recording.beats()]
    assert messages[0] == "scan: 2 files, 2 to process"
    assert all(row["status"] == "failed" for row in last_rows(recording._out, "compression").values())
    assert messages[-1].startswith("pass done: 2 stored, 0 failed; copies paused: output disk nearly full: ")


def test_a_reserve_changes_nothing_while_copies_are_off_or_the_free_space_is_unknown(
        make_cfg, tmp_path, monkeypatch, caplog):
    reserve = shutil.disk_usage(tmp_path).free + 10 ** 12
    off = worker.Daemon(make_cfg(compression={"enabled": False, "min_free_bytes": reserve}), Recording())
    assert off._output_disk_full() is None                  # no copies: nothing that could be paused
    assert off._with_note("idle") == "idle"

    def no_answer(directory):
        raise OSError("Stale file handle")

    daemon = worker.Daemon(make_cfg(compression={"min_free_bytes": reserve}), Recording())
    assert daemon._output_disk_full().startswith("output disk nearly full: ")
    monkeypatch.setattr(worker.compress, "_free_bytes", no_answer)
    with caplog.at_level("WARNING", logger="poldq.worker"):
        assert daemon._output_disk_full() is None           # the pass goes on, and holds no file back
    assert "cannot measure the free space under compression.output_root" in caplog.text
    assert "Stale file handle" in caplog.text


def test_only_a_result_that_may_come_out_differently_is_looked_at_again(make_cfg, tmp_path, monkeypatch):
    # Every retry is a full read and renews processed_at, which the "bad
    # file" alert goes by: a file that cannot come out differently, read
    # again every hour, would keep that alert firing for ever.
    run = tmp_path / "archive" / "RunA"
    tomorrow = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    write_odd_file(run / "garbage.tdms", "garbage")                 # perhaps the share, not the file
    write_tdms(run / "ahead.tdms", ["Channel"], {**GOOD_PROPS, "wf_start_time": start_time(tomorrow)})
    write_odd_file(run / "two_channels.tdms", "two channels")
    write_odd_file(run / "ni_scaling.tdms", "NI scaling")
    write_tdms(run / "clock_never_set.tdms", ["Channel"],
               {**GOOD_PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")})
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 1}), JsonlStore(out))
    assert daemon.run_once() == (5, 0)
    assert {path: (row["quality"], row["error"] is not None) for path, row in last_rows(out, "files").items()} == {
        "RunA/garbage.tdms": ("bad", True), "RunA/ahead.tdms": ("bad", True),
        "RunA/two_channels.tdms": ("unknown", False), "RunA/ni_scaling.tdms": ("unknown", False),
        "RunA/clock_never_set.tdms": ("bad", False)}
    assert daemon.run_once() == (0, 0)
    monkeypatch.setattr(worker, "RETRY_FAILED_AFTER", timedelta(0))      # an hour later
    assert daemon.run_once() == (2, 0)
    assert sorted(stored_paths(out)[5:]) == ["RunA/ahead.tdms", "RunA/garbage.tdms"]


# -- child processes that end without a result ----------------------------------------------

def test_collect_takes_a_child_that_died_while_answering_as_one_without_an_answer():
    # (Every other way a child can end is run for real further down.)
    class Receiver:
        def recv(self):
            raise OSError("got end of file during message")    # what multiprocessing raises then

        def close(self):
            pass

    class Process:
        exitcode = -9

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return False

    assert worker._collect(Receiver(), Process()) == (None, "worker process died (signal 9); out of memory?")


def test_a_file_without_result_is_recorded_from_the_second_time_in_a_row(make_cfg):
    daemon = worker.Daemon(make_cfg(), JsonlStore(io.StringIO()))
    candidate = scan.Candidate("RunA/f.tdms", "RunA", 100, datetime(2026, 4, 1, tzinfo=timezone.utc))
    reason = "worker process died (signal 9); out of memory?"
    assert daemon._without_result(candidate, reason) is None        # may not be the file's fault
    records = daemon._without_result(candidate, reason)
    assert [table for table, _ in records] == ["files", "checks"]
    files_row, check = records[0][1], records[1][1]
    assert (files_row["path"], files_row["quality"], files_row["error"]) == ("RunA/f.tdms", "bad", reason)
    assert (files_row["size_bytes"], files_row["mtime"], files_row["worker_version"]) == (
        100, candidate.mtime, __version__)
    assert (check["name"], check["quality"], check["detail"]) == ("readable", "bad", reason)
    store.JsonlStore(io.StringIO()).write_file(records)             # a complete, storable set of rows
    # Looked at again an hour later, one more dead process is enough.
    assert daemon._without_result(candidate, reason) is not None


# A stand-in for the upstream checkout: the real codec, except that reading a
# file misbehaves according to a word in its name:
#   poison    the reading process is killed with SIGKILL, which is what the
#             kernel's out-of-memory killer does
#   nomemory  MemoryError is raised
#   exit3     the process exits at once with code 3 (a crash in a C library)
#   lingers   the file is read normally, but a thread is left behind that
#             keeps the process from exiting after it has answered
#   slow      reading takes four seconds
FAKE_CODEC = """
import importlib.util, os, signal, threading, time
_spec = importlib.util.spec_from_file_location("_real_flaccodec", {real!r})
_real = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_real)
globals().update({{k: v for k, v in vars(_real).items() if not k.startswith("__")}})


def read_tdms(path, *args, **kwargs):
    name = os.path.basename(str(path))
    if "slow" in name:
        time.sleep(4)
    if "nomemory" in name:
        raise MemoryError()
    if "exit3" in name:
        os._exit(3)
    if "lingers" in name:
        threading.Thread(target=time.sleep, args=(600,)).start()
    if "poison" in name:
        time.sleep(1)       # let the other child start its own file first
        os.kill(os.getpid(), signal.SIGKILL)
    return _real.read_tdms(path, *args, **kwargs)
"""

# The daemon's passes, as run_forever() makes them: a failed pass is caught
# and the next one follows. One line {"table": "pass", ...} is printed per pass.
PASSES_SCRIPT = """
import json, sys
from poldq import config, worker
from poldq.store import JsonlStore

worker.CHILD_EXIT_S = 1.0          # so that the "lingers" case does not take long
daemon = worker.Daemon(config.load(), JsonlStore(sys.stdout))
for _ in range(int(sys.argv[1])):
    try:
        result = list(daemon.run_pass())
    except Exception as exc:
        result = type(exc).__name__
    print(json.dumps({"table": "pass", "row": {"result": result}}), flush=True)
"""


def run_passes(tmp_path, pipeline_repo, names, jobs, passes, timeout):
    """Run `passes` passes over an archive holding files with these names, in
    a process group of its own. Returns the parsed output lines, or None if
    the process was still running after `timeout` seconds. Fails if a child
    process outlives the daemon."""
    fake = tmp_path / "fake_checkout" / "pipeline"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("")
    (fake / "flaccodec.py").write_text(
        FAKE_CODEC.format(real=os.path.join(pipeline_repo, "pipeline", "flaccodec.py")))
    files = synth.write_archive(tmp_path / "archive", run="RunA", files=len(names), seconds=4.0, seed=7)
    for f, name in zip(files, names):
        f.path.rename(f.path.with_name(name))
    env = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    env.update({"POLDQ_ARCHIVE_ROOT": str(tmp_path / "archive"),
                "POLDQ_ARCHIVE_SKIP_RECENT_MINUTES": "0",
                "POLDQ_WORKER_JOBS": str(jobs),
                "POLDQ_METRICS_CHUNK_S": "2",
                "POLDQ_COMPRESSION_OUTPUT_ROOT": str(tmp_path / "compressed"),
                "POLDQ_COMPRESSION_PIPELINE_REPO": str(fake.parent),
                "POLDQ_COMPRESSION_MIN_BYTES": "0"})
    process = subprocess.Popen([sys.executable, "-B", "-c", PASSES_SCRIPT, str(passes)], env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        output, _ = process.communicate(timeout=timeout)
        # The daemon has exited. Whatever is still in its group (apart from
        # multiprocessing's helper, which goes within moments) was left behind.
        left_behind = True
        deadline = time.monotonic() + 10
        while left_behind and time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                left_behind = False
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)      # also the children, which ignore SIGTERM
        except ProcessLookupError:
            pass
        process.wait()
    assert not left_behind, "a child process outlived the daemon"
    return [json.loads(line) for line in output.splitlines()]


def test_a_killed_child_does_not_hang_the_daemon(tmp_path, pipeline_repo):
    # Two files in flight; the process of one is killed while the other is
    # still busy. (With a process pool this pass never returned.)
    found = run_passes(tmp_path, pipeline_repo, ["a_slow.tdms", "b_poison.tdms"], jobs=2, passes=1, timeout=60)
    assert found is not None, "the daemon was still stuck 60 s after a child had been killed"
    # (stored, given up, failed, left, from copy)
    assert [o["row"]["result"] for o in found if o["table"] == "pass"] == [[1, 0, 1, 0, 0]]
    assert [o["row"]["path"] for o in found if o["table"] == "files"] == ["RunA/a_slow.tdms"]


def test_a_file_whose_child_dies_is_recorded_and_holds_nothing_up(tmp_path, pipeline_repo):
    names = ["a_ok.tdms", "b_poison.tdms", "c_nomemory.tdms", "d_exit3.tdms", "e_lingers.tdms", "f_ok.tdms"]
    found = run_passes(tmp_path, pipeline_repo, names, jobs=1, passes=3, timeout=180)
    assert found is not None
    # Pass 1: the healthy files are stored, also those after the bad ones (and
    # the one whose process would not exit: its work was done). The three
    # without a result are only tried again. Pass 2: no result again, so now
    # they are recorded (given up). Pass 3: nothing is left to do.
    assert [o["row"]["result"] for o in found if o["table"] == "pass"] == [
        [3, 0, 3, 0, 0], [0, 3, 0, 0, 0], [0, 0, 0, 0, 0]]
    rows = [o["row"] for o in found if o["table"] == "files"]
    assert sorted(row["name"] for row in rows) == names          # every file once
    error = {row["name"]: row["error"] for row in rows}
    assert error["a_ok.tdms"] is None and error["e_lingers.tdms"] is None and error["f_ok.tdms"] is None
    assert error["b_poison.tdms"] == "worker process died (signal 9); out of memory?"
    assert error["c_nomemory.tdms"].startswith("MemoryError")
    assert error["d_exit3.tdms"] == "worker process exited with code 3 and no result"
    assert all(row["quality"] == "bad" for row in rows if row["error"])


# -- a network share that fails or stalls ---------------------------------------------------

def test_a_read_that_fails_for_the_share_is_no_verdict_on_the_file(make_cfg, synth_archive, codec, monkeypatch):
    # Stored as bad, a file the share failed to deliver for a moment set off
    # the "bad file" alert and waited an hour for its retry.
    root, by_kind, _ = synth_archive
    cfg = make_cfg(archive={"root": str(root), "skip_recent_minutes": 0})
    candidate = candidate_for(root, by_kind["good"])

    def fails_with(code):
        def read_tdms(path, *args, **kwargs):
            raise OSError(code, os.strerror(code), str(path))
        return read_tdms

    # What tells of the file itself, or of our right to read it, is stored at once.
    for code, name in ((errno.EACCES, "PermissionError"), (errno.ENOENT, "FileNotFoundError")):
        monkeypatch.setattr(codec, "read_tdms", fails_with(code))
        records = worker.process_file(cfg, candidate)
        assert [table for table, _ in records] == ["files", "checks"]
        assert records[0][1]["quality"] == "bad" and records[0][1]["error"].startswith(f"{name}: [Errno {code}]")

    # An I/O error is no verdict: no rows, the loop decides.
    monkeypatch.setattr(codec, "read_tdms", fails_with(errno.EIO))
    with pytest.raises(OSError) as raised:
        worker.process_file(cfg, candidate)
    assert raised.value.errno == errno.EIO
    # The child process answers without records ...
    receiver, sender = multiprocessing.Pipe(duplex=False)
    handlers = {s: signal.getsignal(s) for s in worker.STOP_SIGNALS}
    try:
        worker._child(sender, cfg, candidate)       # in this process, where the reader is patched
    finally:
        for s, handler in handlers.items():         # _child ignores the stop signals, as a child should
            signal.signal(s, handler)
    records, reason = receiver.recv()
    receiver.close()
    sender.close()
    assert records is None and reason.startswith("OSError: [Errno 5] Input/output error")
    # ... and the file stays pending. Only the second time in a row is it stored as failed.
    recording = Recording()
    daemon = worker.Daemon(cfg, recording)
    assert daemon._finish(candidate, records, reason) == (False, reason)
    assert recording.calls == []
    assert daemon._finish(candidate, records, reason) == (True, reason)
    row = last_rows(recording._out, "files")[candidate.path]
    assert (row["quality"], row["error"]) == ("bad", reason)


@pytest.fixture
def stalled(tmp_path, monkeypatch):
    """The one file the loop finds, whose read does not end by itself, as on
    a network share that has stalled: a named pipe that nobody writes to, so
    opening it waits. (scan() lists regular files only, so the loop is
    handed it directly.)

    A worker that does not kill the reading process in time would hang the
    test, and leave that process behind (it ignores SIGTERM). So after a
    minute the read is let go: it finds the end of the file. The tests check
    that their passes end long before that, so such a worker fails them
    instead."""
    path = tmp_path / "archive" / "RunA" / "TDMS_20260401_100000.tdms"
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    candidate = candidate_for(tmp_path / "archive", path)
    monkeypatch.setattr(worker.scan, "scan", lambda archive: [candidate])

    def let_go():
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass                                    # ENXIO: nobody is waiting to read

    timer = threading.Timer(60, let_go)
    timer.daemon = True
    timer.start()
    yield candidate
    timer.cancel()


def test_a_file_without_a_result_in_time_is_killed_and_tried_again(make_cfg, stalled):
    recording = Recording()
    daemon = worker.Daemon(make_cfg(worker={"file_timeout_s": 1}), recording)
    reason = "no result within 1 s (worker.file_timeout_s); its process was killed"
    # The first time: nothing is stored, and the file is still pending.
    started = time.monotonic()
    assert daemon.run_pass() == (0, 0, 1, 0, 0)
    assert time.monotonic() - started < 30          # it did not wait until the read was let go
    assert multiprocessing.active_children() == []
    assert [beat["message"] for beat in recording.beats()] == [
        "scan: 1 files, 1 to process", f"not stored {stalled.path}: {reason}"]
    assert recording.beats()[-1]["n_pending"] == 1 and stalled.path not in recording.known()
    # The second time in a row: stored as failed, with the reason.
    started = time.monotonic()
    assert daemon.run_pass() == (0, 1, 0, 0, 0)
    assert time.monotonic() - started < 30
    assert multiprocessing.active_children() == []
    row = last_rows(recording._out, "files")[stalled.path]
    assert (row["quality"], row["error"]) == ("bad", reason)
    assert recording.beats()[-1]["message"] == f"not stored {stalled.path}: {reason}"


def test_a_pass_that_is_given_up_waits_for_a_child_only_until_its_time_is_up(make_cfg, stalled, monkeypatch):
    real_start = worker._start

    def start_then_ctrl_c(process):
        real_start(process)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_start", start_then_ctrl_c)
    daemon = worker.Daemon(make_cfg(worker={"file_timeout_s": 1}), JsonlStore(io.StringIO()))
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        daemon.run_pass()
    # For its second only. (Had the worker waited until the read was let go,
    # the child would have answered in the end, and nothing else here would
    # tell.)
    assert time.monotonic() - started < 30
    assert multiprocessing.active_children() == []


def test_a_child_that_answers_at_the_last_moment_is_not_killed(make_cfg, tmp_path, monkeypatch):
    # The worker can be late to look, busy storing the results of another
    # file. A child that has answered by then is not killed for that.
    (f,) = synth.write_archive(tmp_path / "archive", run="RunA", files=1, seconds=4.0, seed=3)
    real_wait, timeouts = worker.connection.wait, []

    def look_late_once(children, timeout=None):
        timeouts.append(timeout)
        if len(timeouts) > 1:
            return real_wait(children, timeout)
        real_wait(children)         # the child answers,
        time.sleep(1.5)             # the worker looks only after the child's second is up,
        return []                   # and its own wait ran out just before the answer came

    monkeypatch.setattr(worker, "connection", SimpleNamespace(wait=look_late_once))
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"file_timeout_s": 1}), JsonlStore(out))
    assert daemon.run_pass() == (1, 0, 0, 0, 0)
    assert stored_paths(out) == [f"RunA/{f.path.name}"]
    assert len(timeouts) == 1 and 0 <= timeouts[0] <= 1     # the wait was to end when the second was up


def test_without_a_limit_every_child_is_waited_for_as_long_as_it_takes(make_cfg, small_archive, monkeypatch):
    timeouts = []
    real_wait = worker.connection.wait

    def wait(children, timeout=None):
        timeouts.append(timeout)
        return real_wait(children, timeout)

    monkeypatch.setattr(worker, "connection", SimpleNamespace(wait=wait))
    daemon = worker.Daemon(make_cfg(worker={"file_timeout_s": 0}), JsonlStore(io.StringIO()))
    assert daemon.run_pass() == (3, 0, 0, 0, 0)
    assert timeouts and set(timeouts) == {None}


# -- the archive is only ever read ------------------------------------------------------------

def strict_snapshot(root: Path) -> dict:
    """Content hash, size, mtime, ctime and mode of everything under root, and of root."""
    out = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        out[path.relative_to(root).as_posix()] = (
            digest, st.st_size, st.st_mtime_ns, st.st_ctime_ns, stat.S_IMODE(st.st_mode))
    return out


@not_root
def test_full_pass_over_a_read_only_archive_changes_nothing_in_it(make_cfg, codec, tmp_path):
    archive = tmp_path / "archive"
    files = synth.write_archive(archive, run="Run01_2026_April", files=7, seconds=20.0,
                                bad=synth.BAD_CASES, seed=1)
    files += synth.write_archive(archive, run="Run02_2026_May", files=1, seconds=20.0, fs=50000.0, seed=2)
    raw = files[0].path.read_bytes()
    old = time.time() - 7200
    crafted = {
        "TDMS_20200101_000000.tdms": b"garbage" * 50,           # not TDMS at all
        "TDMS_20200101_000001.tdms": b"",                       # empty
        "TDMS_20200101_000002.tdms": raw[:len(raw) // 2],       # cut in the data
        "TDMS_20200101_000003.tdms": raw[:20],                  # cut in the lead-in
        "TDMS_20200101_000004.tdms": raw[:150],                 # cut in the metadata
        "TDMS_20200101_000005.tdms": raw[:-3],                  # three bytes short
    }
    for name, content in crafted.items():
        path = archive / "Run01_2026_April" / name
        path.write_bytes(content)
        os.utime(path, (old, old))
    (archive / "notes.txt").write_text("a loose file")

    everything = [archive, *archive.rglob("*")]
    for path in everything:                                     # read-only, as the real mount is
        path.chmod(0o555 if path.is_dir() else 0o444)
    try:
        before = strict_snapshot(archive)
        out = io.StringIO()
        daemon = worker.Daemon(make_cfg(worker={"jobs": 2}), JsonlStore(out))
        assert daemon.run_once() == (14, 0)                     # every file gives rows; none stops the loop
        assert daemon.run_once() == (0, 0)
        assert strict_snapshot(archive) == before
    finally:
        for path in everything:
            path.chmod(0o755 if path.is_dir() else 0o644)

    rows = lines(out)
    by_name = {o["row"]["name"]: o["row"] for o in rows if o["table"] == "files"}
    for name in ("TDMS_20200101_000000.tdms", "TDMS_20200101_000001.tdms",
                 "TDMS_20200101_000003.tdms", "TDMS_20200101_000004.tdms"):
        assert by_name[name]["error"] and by_name[name]["quality"] == "bad" and by_name[name]["t_start"] is None
    # nptdms reads what is there of a file cut in its data; the rows say how
    # much, and that the file is bad. It gets no FLAC copy.
    assert by_name["TDMS_20200101_000002.tdms"]["n_samples"] < 50_000
    assert by_name["TDMS_20200101_000005.tdms"]["n_samples"] == 99_999
    skipped = {o["row"]["path"].split("/")[1]: o["row"]["reason"] for o in rows
               if o["table"] == "compression" and o["row"]["status"] == "skipped"}
    for name in ("TDMS_20200101_000002.tdms", "TDMS_20200101_000005.tdms"):
        assert (by_name[name]["quality"], by_name[name]["error"]) == ("bad", None)
        assert skipped[name].startswith("the file was not read cleanly: ")
    # (By path: the 50 kHz file has the name of the first file of the other run.)
    fs_hz = {o["row"]["path"]: o["row"]["fs_hz"] for o in rows if o["table"] == "files"}
    assert fs_hz[f"Run02_2026_May/{files[-1].path.name}"] == 50000.0     # as a round number

    # Every bundle decodes, with upstream's decoder, to exactly what upstream reads from the source.
    compressed = tmp_path / "compressed"
    done = [o["row"] for o in rows if o["table"] == "compression" and o["row"]["status"] == "done"]
    assert len(done) == 8                                       # the eight files that are whole
    for row in done:
        decoded, _ = codec.decode_flac(compressed / row["flac_path"])
        source, *_ = codec.read_tdms(archive / row["path"])
        assert decoded.dtype == np.float64 and decoded.tobytes() == source.tobytes(), row["path"]
    assert all(p.suffix in (".flac", ".json") and not p.name.startswith(".")
               for p in compressed.rglob("*") if p.is_file())


# -- stop signal sent to the whole process group, as systemd and Ctrl-C do --------------------

GROUP_SCRIPT = """
import sys, threading
from poldq import config, worker
from poldq.store import JsonlStore

stop = threading.Event()
daemon = worker.Daemon(config.load(), JsonlStore(sys.stdout), stop)
with worker.stop_on_signals(stop):
    daemon.run_forever()
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_to_the_whole_process_group_is_a_clean_stop(tmp_path, pipeline_repo, signum):
    synth.write_archive(tmp_path / "archive", run="RunA", files=8, seconds=60.0, seed=6)
    env = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    env.update({"POLDQ_ARCHIVE_ROOT": str(tmp_path / "archive"),
                "POLDQ_ARCHIVE_SKIP_RECENT_MINUTES": "0",
                "POLDQ_WORKER_JOBS": "1",
                "POLDQ_COMPRESSION_OUTPUT_ROOT": str(tmp_path / "compressed"),
                "POLDQ_COMPRESSION_PIPELINE_REPO": pipeline_repo,
                "POLDQ_COMPRESSION_MIN_BYTES": "0"})
    # start_new_session: the daemon and its children form a group of their own,
    # so the signal below reaches all of them and nothing else.
    process = subprocess.Popen([sys.executable, "-B", "-c", GROUP_SCRIPT], env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    seen = []
    try:
        for line in process.stdout:                       # wait until the first file is stored:
            seen.append(json.loads(line))                 # the child is then busy with the second
            if seen[-1]["table"] == "heartbeat" and seen[-1]["row"]["message"].startswith("stored "):
                break
        os.killpg(process.pid, signum)
        rest, errors = process.communicate(timeout=120)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    seen += [json.loads(line) for line in rest.splitlines()]

    assert process.returncode == 0, errors                # a clean exit, not death by signal
    assert "Traceback" not in errors, errors
    stored = [o["row"]["path"] for o in seen if o["table"] == "files"]
    assert 1 <= len(stored) < 8                           # stopped early ...
    assert seen[-1]["row"]["message"] == "stopped"
    names = sorted(p.name for p in (tmp_path / "compressed").rglob("*") if p.is_file())
    # ... and every file that was started was finished and stored: no
    # temporary file, and exactly one bundle per stored file
    assert names == sorted(os.path.basename(path)[:-5] + ext for path in stored for ext in (".flac", ".json"))


# -- a stop signal while a child process is being started ---------------------------------------
# The group test above hits that moment only now and then. These tests hold
# a child at a known point of its start-up instead.

def blocked_stop_signals() -> list[str]:
    """Names of the stop signals blocked in the calling thread."""
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    return sorted(s.name for s in worker.STOP_SIGNALS if s in blocked)


class Gate:
    """Goes to a child process among its arguments and holds the child up
    while it unpacks them, which is before its target function is called.
    There the child reports which stop signals it has blocked, then waits
    until the parent lets it through."""

    def __init__(self, report, let_through):
        self.report, self.let_through = report, let_through        # the child's ends of two pipes

    def __setstate__(self, state):                                 # runs in the child only
        self.__dict__.update(state)
        self.report.send(blocked_stop_signals())
        self.let_through.recv()


def child_behind_gate(gate, sender, cfg, candidate):
    """What the child runs: the worker's own _child, then a second report."""
    worker._child(sender, cfg, candidate)
    ignored = sorted(s.name for s in worker.STOP_SIGNALS if signal.getsignal(s) == signal.SIG_IGN)
    gate.report.send({"blocked": blocked_stop_signals(), "ignored": ignored})


def through_the_gate(start, cfg, candidate, signals=()) -> dict:
    """Start a child with `start`, send it `signals` while it waits at the
    gate, then let it through. Returns what happened, in plain values."""
    spawn = multiprocessing.get_context("spawn")
    report, report_in_child = spawn.Pipe(duplex=False)
    let_through_in_child, let_through = spawn.Pipe(duplex=False)
    receiver, sender = spawn.Pipe(duplex=False)
    process = spawn.Process(target=child_behind_gate,
                            args=(Gate(report_in_child, let_through_in_child), sender, cfg, candidate))
    start(process)
    for end in (report_in_child, let_through_in_child, sender):
        end.close()                                                # now only the child holds them
    result = {}
    try:
        assert report.poll(120), "the child never got as far as its arguments"
        result["blocked at the gate"] = report.recv()
        for signum in signals:
            os.kill(process.pid, signum)
        try:
            let_through.send(None)
        except OSError:
            pass                                                   # the child is gone already
        assert receiver.poll(120), "the child neither answered nor ended"
        try:
            records, reason = receiver.recv()
            result["answer"] = "records" if records is not None else reason
            result["after _child"] = report.recv()
        except EOFError:
            result["answer"] = None                                # it ended without an answer
        process.join(120)
        result["exit code"] = process.exitcode
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        for end in (report, let_through, receiver):
            end.close()
    return result


ABSENT = scan.Candidate("RunA/absent.tdms", "RunA", 10, datetime(2026, 4, 1, tzinfo=timezone.utc))
# A child that was started properly, got both stop signals before it reached
# _child, and went on to do its work (here: report that the file is missing).
UNHARMED = {"blocked at the gate": ["SIGINT", "SIGTERM"],
            "answer": "records",
            "after _child": {"blocked": [], "ignored": ["SIGINT", "SIGTERM"]},
            "exit code": 0}


def test_a_stop_signal_cannot_kill_a_child_that_is_still_starting(make_cfg):
    cfg = make_cfg()
    assert through_the_gate(worker._start, cfg, ABSENT, (signal.SIGTERM, signal.SIGINT)) == UNHARMED
    # Guard the guard: started the plain way, the same child has nothing
    # blocked and the same signal kills it.
    assert through_the_gate(lambda process: process.start(), cfg, ABSENT, (signal.SIGTERM,)) == {
        "blocked at the gate": [], "answer": None, "exit code": -signal.SIGTERM}


# The first child of a process is special: starting it also starts
# multiprocessing's resource tracker. With "tracker lifts the block" the
# tracker start behaves as on Python 3.11, which unblocks SIGINT and SIGTERM
# afterwards whatever was blocked before; newer versions restore the old mask.
FIRST_CHILD_SCRIPT = """
import json, signal, sys
from multiprocessing import resource_tracker

import test_worker
from poldq import config, worker

if sys.argv[1] == "tracker lifts the block":
    calls = []

    def like_python_3_11(real):
        def wrapped():
            calls.append(real)
            result = real()
            if len(calls) == 1:                 # the call that started the tracker
                signal.pthread_sigmask(signal.SIG_UNBLOCK, (signal.SIGINT, signal.SIGTERM))
            return result
        return wrapped

    resource_tracker.getfd = like_python_3_11(resource_tracker.getfd)
    resource_tracker.ensure_running = like_python_3_11(resource_tracker.ensure_running)

result = test_worker.through_the_gate(worker._start, config.load(), test_worker.ABSENT,
                                      (signal.SIGTERM, signal.SIGINT))
print(json.dumps(result))
"""


@pytest.mark.parametrize("tracker", ["tracker as it is", "tracker lifts the block"])
def test_the_first_child_of_a_process_is_protected_too(pipeline_repo, tracker):
    env = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    env["POLDQ_COMPRESSION_PIPELINE_REPO"] = pipeline_repo
    # so that the new process, and its child, can import this module
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [os.path.dirname(__file__), env.get("PYTHONPATH")]))
    done = subprocess.run([sys.executable, "-B", "-c", FIRST_CHILD_SCRIPT, tracker], env=env,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == UNHARMED, done.stderr


def test_start_blocks_the_stop_signals_only_while_the_child_is_created(monkeypatch):
    events = []
    monkeypatch.setattr(worker.resource_tracker, "ensure_running",
                        lambda: events.append(("tracker", blocked_stop_signals())))

    class Process:
        def start(self):
            events.append(("start", blocked_stop_signals()))

    worker._start(Process())
    # The resource tracker is seen to first, outside the block (see _start).
    assert events == [("tracker", []), ("start", ["SIGINT", "SIGTERM"])]
    assert blocked_stop_signals() == []

    class CannotStart:
        def start(self):
            raise OSError("cannot fork")

    with pytest.raises(OSError, match="cannot fork"):
        worker._start(CannotStart())
    assert blocked_stop_signals() == []                            # lifted again whatever happens

    # A block that somebody else had set is left as it was.
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
    try:
        worker._start(Process())
        assert blocked_stop_signals() == ["SIGTERM"]
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def test_a_stop_signal_that_arrives_while_a_child_starts_is_acted_on_afterwards():
    stop = threading.Event()

    class Process:
        def start(self):
            os.kill(os.getpid(), signal.SIGTERM)                   # as systemd does, at the worst moment

    with worker.stop_on_signals(stop):
        worker._start(Process())
        assert stop.wait(30)                                       # the request was kept, not lost
    assert blocked_stop_signals() == []


def test_a_stop_request_is_kept_even_if_logging_it_fails(monkeypatch):
    # The handler can run in the middle of a write to stderr; a log call
    # from inside it then raises "reentrant call".
    def reentrant(*args, **kwargs):
        raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")

    monkeypatch.setattr(worker.log, "info", reentrant)
    stop = threading.Event()
    with worker.stop_on_signals(stop):
        with pytest.raises(RuntimeError, match="reentrant call"):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(30)                                         # the handler interrupts this at the latest
    assert stop.is_set()


# Without stop_on_signals, Ctrl-C is Python's KeyboardInterrupt. A SIGINT
# that arrives while a child starts is raised when _start lifts the block,
# that is after the child has begun to run.

def test_ctrl_c_while_a_child_starts_surfaces_when_the_block_is_lifted():
    class Process:
        def start(self):
            os.kill(os.getpid(), signal.SIGINT)

    # Python's own handler, also where the tests run with SIGINT ignored
    # (a job started in the background by a script).
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            worker._start(Process())
            time.sleep(30)             # only reached if another thread took the signal: a moment later then
    finally:
        signal.signal(signal.SIGINT, before)
    assert blocked_stop_signals() == []


def test_a_child_is_waited_for_even_if_ctrl_c_arrives_while_it_starts(make_cfg, small_archive, monkeypatch):
    real_start = worker._start

    def start_then_ctrl_c(process):
        real_start(process)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_start", start_then_ctrl_c)
    out = io.StringIO()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 2}), JsonlStore(out))
    with pytest.raises(KeyboardInterrupt):
        daemon.run_pass()
    # The one child that had been started was waited for, not left behind
    # to finish (or be killed) on its own: it is gone, and its bundle is whole.
    assert multiprocessing.active_children() == []
    compressed = small_archive[0].parent / "compressed"
    assert sorted(p.suffix for p in compressed.rglob("*") if p.is_file()) == [".flac", ".json"]
    assert stored_paths(out) == []                                 # the pass itself was given up
    monkeypatch.setattr(worker, "_start", real_start)
    assert daemon.run_pass() == (3, 0, 0, 0, 0)                    # and the next one finds everything


def test_a_child_that_cannot_be_started_fails_the_pass_cleanly(make_cfg, small_archive, monkeypatch):
    def cannot_start(process):
        raise OSError("cannot fork")

    monkeypatch.setattr(worker, "_start", cannot_start)
    out = io.StringIO()
    with pytest.raises(OSError, match="cannot fork"):
        worker.Daemon(make_cfg(), JsonlStore(out)).run_pass()
    assert multiprocessing.active_children() == [] and stored_paths(out) == []
