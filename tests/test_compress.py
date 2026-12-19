import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path, PurePosixPath

import numpy as np
import pytest

from conftest import snapshot
from poldq import checks, compress, synth
from poldq.config import Compression, ConfigError

PROPS = {"wf_increment": 2e-4, "wf_start_time": np.datetime64("2026-04-01T08:00:00.250000"),
         "NI_ChannelName": "Dev1/ai0"}
REL = "Run01_2026_April/sub/TDMS_20260401_100000.tdms"


def grid_signal(n=60_000, seed=0):
    """Samples on an exact ADC grid."""
    rng = np.random.default_rng(seed)
    return -0.31 + rng.integers(-2000, 2000, size=n) * 1.25e-4


@pytest.fixture
def dirs(tmp_path):
    archive, out = tmp_path / "archive", tmp_path / "compressed"
    archive.mkdir()
    return archive, out


def compress_file(codec, samples, props, group, channel, *, rel_path, size_bytes, time_base,
                  archive_root, cfg, read_problem=None) -> dict:
    """Keep a copy of `samples` if the rules allow it: the rules and the
    writing that worker._round_trip puts together, without the reading back.
    Returns the row for table `compression`."""
    row = compress.new_row(rel_path)
    reason = (compress.keep_problem(cfg, size_bytes=size_bytes, time_base=time_base, read_problem=read_problem)
              or compress.flac_problem(props, samples.size))
    if reason:
        row["reason"] = reason
        return row

    rel = PurePosixPath(rel_path)
    dest_dir = Path(cfg.output_root) / rel.parent
    try:
        row["data_xxh64"] = codec.data_xxh64(samples)
        bundle = compress.write_bundle(codec, samples, props, group, channel, dest_dir=dest_dir,
                              stem=rel.stem, original_name=rel.name, size_bytes=size_bytes,
                              data_hash=row["data_xxh64"], archive_root=archive_root, room=cfg)
    except Exception as exc:  # one bad file must not stop the worker (MemoryError included)
        row.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        return row
    row.update(bundle)
    if row["status"] == "done":
        row.update(compress.kept_fields(rel_path, row["flac_bytes"], row["sidecar_bytes"],
                               size_bytes=size_bytes, n_samples=samples.size))
    return row


def run(codec, samples, dirs, *, props=PROPS, rel=REL, size_bytes=None, min_bytes=0):
    archive, out = dirs
    return compress_file(
        codec, samples, props, "Group", "Channel",
        rel_path=rel, size_bytes=samples.nbytes if size_bytes is None else size_bytes,
        time_base=checks.read_time_base(props), archive_root=archive,
        cfg=Compression(output_root=str(out), min_bytes=min_bytes))


def everything_under(path):
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*")) if path.exists() else []


# -- the round trip ------------------------------------------------------------------

def test_round_trip_is_bit_identical(codec, dirs):
    samples = grid_signal()
    row = run(codec, samples, dirs)
    out = dirs[1]

    assert row["status"] == "done" and row["reason"] is None and row["exact"] is True
    assert row["path"] == REL
    assert row["flac_path"] == "Run01_2026_April/sub/TDMS_20260401_100000.flac"
    assert everything_under(out) == [
        "Run01_2026_April", "Run01_2026_April/sub",
        "Run01_2026_April/sub/TDMS_20260401_100000.flac",
        "Run01_2026_April/sub/TDMS_20260401_100000.json"]

    decoded, meta = codec.decode_flac(out / row["flac_path"])
    assert decoded.dtype == np.float64
    assert decoded.tobytes() == samples.tobytes()            # bit for bit
    assert row["data_xxh64"] == codec.data_xxh64(samples) == meta["data_xxh64"]

    flac = out / row["flac_path"]
    assert row["flac_bytes"] == flac.stat().st_size
    assert row["sidecar_bytes"] == flac.with_suffix(".json").stat().st_size
    assert row["ratio"] == pytest.approx(samples.nbytes / (row["flac_bytes"] + row["sidecar_bytes"]))
    assert row["ratio"] > 3
    assert row["bits_on_disk"] == pytest.approx(row["flac_bytes"] * 8 / samples.size)
    assert row["encoding"] in compress.EXACT_ENCODINGS and row["bits_per_sample"] in (16, 24)
    assert row["encode_s"] > 0 and row["at"].tzinfo is not None


def test_bundle_is_in_upstream_format(codec, dirs, tmp_path):
    # Upstream's own rebuild must accept what we wrote.
    samples = grid_signal()
    row = run(codec, samples, dirs)
    rebuilt = tmp_path / "rebuilt.tdms"
    report = codec.rebuild_tdms(dirs[1] / row["flac_path"], rebuilt, expect_data_xxh64=row["data_xxh64"])
    assert report["n_samples"] == samples.size
    data, props, group, channel = codec.read_tdms(rebuilt)
    assert data.tobytes() == samples.tobytes()
    assert (group, channel) == ("Group", "Channel")
    assert props["wf_start_time"] == PROPS["wf_start_time"] and props["wf_increment"] == 2e-4


@pytest.mark.parametrize("make, encoding", [
    # off-grid floats (+ 0.0 turns the -0.0 that round() produces into 0.0)
    (lambda: np.random.default_rng(1).normal(0, 1, 20_000).round(3) + 0.0, "indexed"),
    (lambda: np.full(20_000, 1.25), "affine_codes"),                              # constant
    (lambda: np.concatenate([grid_signal(15_000), np.zeros(5_000)]), "indexed"),  # zero tail
], ids=["off_grid", "constant", "zero_tail"])
def test_awkward_data_round_trips(codec, dirs, make, encoding):
    samples = make()
    row = run(codec, samples, dirs)
    assert (row["status"], row["encoding"], row["exact"]) == ("done", encoding, True)
    decoded, _ = codec.decode_flac(dirs[1] / row["flac_path"])
    assert decoded.tobytes() == samples.tobytes()


def test_data_the_codec_cannot_reproduce_is_refused_for_real(codec, dirs):
    # The codec's level table cannot tell -0.0 from 0.0, so a file holding
    # both does not decode bit for bit. No fake here: this is upstream's own
    # verification saying no, and we must then keep nothing.
    samples = np.array([0.0, -0.0, 1.0, -1.0] * 5_000)
    row = run(codec, samples, dirs)
    assert row["status"] == "skipped" and "not bit-exact" in row["reason"]
    assert row["exact"] is False and row["flac_path"] is None
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]


def test_real_synthetic_file_round_trips_and_archive_is_untouched(codec, synth_archive, tmp_path):
    root, by_kind, _ = synth_archive
    before = snapshot(root)
    source = by_kind["good"]
    samples, props, group, channel = codec.read_tdms(source)
    rel = source.relative_to(root).as_posix()
    row = compress_file(
        codec, samples, props, group, channel, rel_path=rel, size_bytes=source.stat().st_size,
        time_base=checks.read_time_base(props), archive_root=root,
        cfg=Compression(output_root=str(tmp_path / "out"), min_bytes=0))
    assert row["status"] == "done"
    decoded, meta = codec.decode_flac(tmp_path / "out" / row["flac_path"])
    assert decoded.tobytes() == samples.tobytes()
    assert meta["original_file_name"] == source.name
    assert snapshot(root) == before        # byte for byte, including mtimes and the file list


# -- nothing is written where or when it should not be ------------------------------------

def test_output_root_inside_the_archive_is_refused(tmp_path):
    archive = tmp_path / "archive"
    (archive / "Run1").mkdir(parents=True)
    for bad in (archive, archive / "compressed", archive / "Run1" / "deep" / "er",
                tmp_path / "archive" / ".." / "archive" / "x", ""):
        with pytest.raises(ConfigError):
            compress.check_output_root(archive, bad)
    link = tmp_path / "link"
    link.symlink_to(archive / "Run1")
    with pytest.raises(ConfigError, match="inside archive.root"):
        compress.check_output_root(archive, link / "out")      # a symlink into the archive
    compress.check_output_root(archive, tmp_path / "compressed")   # a sibling is fine
    compress.check_output_root(archive, tmp_path / "archive2")     # so is a similar name


def test_compress_itself_never_writes_into_the_archive(codec, tmp_path):
    # Even if the start-up check were skipped, the per-file guard holds.
    archive = tmp_path / "archive"
    archive.mkdir()
    row = compress_file(
        codec, grid_signal(), PROPS, "Group", "Channel", rel_path=REL, size_bytes=10 ** 6,
        time_base=checks.read_time_base(PROPS), archive_root=archive,
        cfg=Compression(output_root=str(archive / "flac"), min_bytes=0))
    assert row["status"] == "failed" and "inside the archive" in row["reason"]
    assert everything_under(archive) == []


def test_small_file_is_skipped_and_leaves_nothing(codec, dirs):
    row = run(codec, grid_signal(), dirs, size_bytes=1000, min_bytes=1001)
    assert row["status"] == "skipped" and "min_bytes" in row["reason"]
    assert row["flac_path"] is None and row["exact"] is None
    assert not dirs[1].exists()


def test_a_file_the_reader_warned_about_gets_no_copy(codec, dirs):
    # For example a file that ends early: the samples are not the whole
    # file, and a bundle marked exact would be taken for a copy of it.
    archive, out = dirs
    warning = "the reader warned: Last segment of file has less data than expected"
    samples = grid_signal()
    row = compress_file(
        codec, samples, PROPS, "Group", "Channel", rel_path=REL, size_bytes=samples.nbytes,
        time_base=checks.read_time_base(PROPS), archive_root=archive,
        cfg=Compression(output_root=str(out), min_bytes=0), read_problem=warning)
    assert (row["status"], row["reason"]) == ("skipped", "the file was not read cleanly: " + warning)
    assert (row["exact"], row["flac_path"], row["data_xxh64"]) == (None, None, None)
    assert everything_under(out) == []


def test_bad_time_base_and_empty_file_are_skipped(codec, dirs):
    row = run(codec, grid_signal(), dirs, props={"wf_increment": 2e-4})
    assert row["status"] == "skipped" and "time base" in row["reason"]
    row = run(codec, grid_signal(), dirs, props={**PROPS, "wf_increment": 1e-7})
    assert row["status"] == "skipped" and "FLAC" in row["reason"]
    row = run(codec, np.zeros(0), dirs)
    assert row["status"] == "skipped" and row["reason"] == "no samples"
    assert not dirs[1].exists()


def fake_codec(codec, **replacements):
    """The real codec with some functions replaced."""
    names = ("data_xxh64", "serialize_props", "encode_array_to_flac", "CodecUnsupported")
    fake = types.SimpleNamespace(**{name: getattr(codec, name) for name in names})
    for name, value in replacements.items():
        setattr(fake, name, value)
    return fake


def test_inexact_encode_is_skipped_and_leaves_nothing(codec, dirs):
    def lossy(*args, **kwargs):
        report = codec.encode_array_to_flac(*args, **kwargs)   # really writes both files
        return {**report, "exact": False, "encoding": "fixed_point", "max_abs_error_V": 1e-7}

    row = run(fake_codec(codec, encode_array_to_flac=lossy), grid_signal(), dirs)
    assert row["status"] == "skipped" and "not bit-exact" in row["reason"]
    assert row["exact"] is False and row["encoding"] == "fixed_point" and row["flac_path"] is None
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]


def test_codec_unsupported_is_skipped_and_leaves_nothing(codec, dirs):
    def refuse(data, flac_path, **kwargs):
        flac_path.write_bytes(b"partial")
        raise codec.CodecUnsupported("cannot handle this shape")

    row = run(fake_codec(codec, encode_array_to_flac=refuse), grid_signal(), dirs)
    assert (row["status"], row["reason"]) == ("skipped", "cannot handle this shape")
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]


def test_unexpected_error_is_failed_and_leaves_nothing(codec, dirs):
    def explode(data, flac_path, **kwargs):
        flac_path.write_bytes(b"partial")
        flac_path.with_suffix(".json").write_text("{")
        raise RuntimeError("disk on fire")

    row = run(fake_codec(codec, encode_array_to_flac=explode), grid_signal(), dirs)
    assert (row["status"], row["reason"]) == ("failed", "RuntimeError: disk on fire")
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]


def test_unwritable_output_root_is_failed_not_an_exception(codec, tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    row = compress_file(
        codec, grid_signal(), PROPS, "Group", "Channel", rel_path=REL, size_bytes=10 ** 6,
        time_base=checks.read_time_base(PROPS), archive_root=tmp_path / "archive",
        cfg=Compression(output_root=str(blocker / "out"), min_bytes=0))
    assert row["status"] == "failed" and row["reason"]


def test_the_free_space_is_measured_where_the_copy_goes(codec, dirs, monkeypatch):
    # The space is measured in the folder the bundle goes to, not at the output root.
    archive, out = dirs
    measured = []

    def free(directory):
        measured.append(directory)
        return 0

    monkeypatch.setattr(compress, "_free_bytes", free)
    samples = grid_signal()
    row = compress_file(codec, samples, PROPS, "Group", "Channel", rel_path=REL, size_bytes=samples.nbytes,
                            time_base=checks.read_time_base(PROPS), archive_root=archive,
                            cfg=Compression(output_root=str(out), min_bytes=0, min_free_bytes=1))
    assert row["status"] == "failed" and measured == [(out / REL).parent]


def test_no_copy_is_written_while_the_output_disk_is_nearly_full(codec, dirs):
    archive, out = dirs
    usage = shutil.disk_usage(archive)
    cfg = Compression(output_root=str(out), min_bytes=0, min_free_bytes=usage.free + 10 ** 12)
    samples = grid_signal()
    args = dict(rel_path=REL, size_bytes=samples.nbytes, time_base=checks.read_time_base(PROPS),
                archive_root=archive)

    row = compress_file(codec, samples, PROPS, "Group", "Channel", cfg=cfg, **args)
    # 'failed', not 'skipped': the worker comes back to a failed copy once there is room
    assert row["status"] == "failed" and "compression.min_free_bytes" in row["reason"]
    assert everything_under(out) == []          # not even the folders

    # room again: the same call now writes the bundle
    roomy = Compression(output_root=str(out), min_bytes=0, min_free_bytes=1)
    row = compress_file(codec, samples, PROPS, "Group", "Channel", cfg=roomy, **args)
    assert row["status"] == "done"

    # a bundle that is already there needs no room: nothing is written
    row = compress_file(codec, samples, PROPS, "Group", "Channel", cfg=cfg, **args)
    assert row["status"] == "done"


def test_the_free_space_check_is_off_by_default():
    assert Compression().min_free_bytes == 0


def test_nearly_full_is_asked_without_reading_a_file(tmp_path, monkeypatch):
    # The worker asks before a pass, to leave alone the files of which only
    # the copy is missing. Same rule and same words as in the row of a file.
    out = tmp_path / "not" / "there" / "yet"
    measured = []

    def free(directory):
        measured.append(directory)
        return 5000

    with monkeypatch.context() as patch:
        patch.setattr(compress, "_free_bytes", free)
        assert compress.nearly_full(Compression(output_root=str(out), min_free_bytes=5001)) == (
            "output disk nearly full: 5000 bytes free, compression.min_free_bytes is 5001")
        assert compress.nearly_full(Compression(output_root=str(out), min_free_bytes=5000)) is None
        assert measured == [out, out]                       # the output root, if no folder is named
        assert compress.nearly_full(Compression(output_root=str(out), min_free_bytes=5001), out / "Run1")
        assert measured[-1] == out / "Run1"
        # 0 = no check: the disk is not even asked
        del measured[:]
        assert compress.nearly_full(Compression(output_root=str(out))) is None and measured == []

    # For real: a folder that does not exist yet is measured where it will be.
    free_now = shutil.disk_usage(tmp_path).free
    assert compress.nearly_full(Compression(output_root=str(out), min_free_bytes=free_now + 10 ** 12))
    assert compress.nearly_full(Compression(output_root=str(out), min_free_bytes=1)) is None
    assert not out.exists() and not out.parent.parent.exists()      # asking creates nothing


# -- existing bundles -------------------------------------------------------------------

def test_existing_bundle_with_the_same_data_is_not_rewritten(codec, dirs):
    samples = grid_signal()
    first = run(codec, samples, dirs)
    flac = dirs[1] / first["flac_path"]
    stamp = (flac.stat().st_mtime_ns, flac.with_suffix(".json").stat().st_mtime_ns)

    def must_not_encode(*args, **kwargs):
        raise AssertionError("encoded again")

    second = run(fake_codec(codec, encode_array_to_flac=must_not_encode), samples, dirs)
    assert second["status"] == "done" and second["exact"] is True
    assert second["encode_s"] is None
    for key in ("encoding", "bits_per_sample", "flac_bytes", "sidecar_bytes", "ratio",
                "bits_on_disk", "data_xxh64", "flac_path"):
        assert second[key] == first[key], key
    assert (flac.stat().st_mtime_ns, flac.with_suffix(".json").stat().st_mtime_ns) == stamp


def test_changed_data_replaces_the_bundle(codec, dirs):
    first = run(codec, grid_signal(seed=0), dirs)
    changed = grid_signal(seed=1)
    second = run(codec, changed, dirs)
    assert second["status"] == "done" and second["data_xxh64"] != first["data_xxh64"]
    decoded, _ = codec.decode_flac(dirs[1] / second["flac_path"])
    assert decoded.tobytes() == changed.tobytes()


@pytest.mark.parametrize("damage", ["no_flac", "broken_json", "lossy_encoding"])
def test_incomplete_or_untrusted_bundle_is_encoded_again(codec, dirs, damage):
    samples = grid_signal()
    first = run(codec, samples, dirs)
    flac = dirs[1] / first["flac_path"]
    sidecar = flac.with_suffix(".json")
    if damage == "no_flac":
        flac.unlink()
    elif damage == "broken_json":
        sidecar.write_text("{ not json")
    else:
        sidecar.write_text(json.dumps({**json.loads(sidecar.read_text()), "encoding": "fixed_point"}))
    row = run(codec, samples, dirs)
    assert row["status"] == "done" and row["encode_s"] is not None
    decoded, _ = codec.decode_flac(flac)
    assert decoded.tobytes() == samples.tobytes()


def test_stale_temporary_files_of_a_killed_encode_are_removed(codec, dirs):
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    pid = ended.pid                                             # of a process that is no more
    dest = dirs[1] / "Run01_2026_April" / "sub"
    dest.mkdir(parents=True)
    stale = [dest / f".tmp-{pid}-TDMS_20260401_100000.flac", dest / f".tmp-{pid}-TDMS_20260401_100000.json"]
    other = dest / f".tmp-{pid}-TDMS_20260401_999999.flac"      # belongs to another file
    for p in (*stale, other):
        p.write_bytes(b"junk")
    row = run(codec, grid_signal(), dirs)
    assert row["status"] == "done"
    assert not any(p.exists() for p in stale) and other.exists()
    assert sorted(os.listdir(dest)) == [f".tmp-{pid}-TDMS_20260401_999999.flac",
                                        "TDMS_20260401_100000.flac", "TDMS_20260401_100000.json"]


def test_temporary_files_of_a_worker_that_is_still_running_are_left_alone(codec, dirs):
    # Two workers on one file at the same time, as when `poldq once --all` is
    # run by hand while the service is up. Neither may delete what the other
    # is writing: that made the other's encode fail with FileNotFoundError.
    samples = grid_signal()
    dest = dirs[1] / "Run01_2026_April" / "sub"
    dest.mkdir(parents=True)
    other_worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    theirs = [dest / f".tmp-{other_worker.pid}-TDMS_20260401_100000.flac",
              dest / f".tmp-{other_worker.pid}-TDMS_20260401_100000.json"]
    try:
        for p in theirs:
            p.write_bytes(b"half an encode")
        row = run(codec, samples, dirs)
        assert row["status"] == "done"
        assert [p.read_bytes() for p in theirs] == [b"half an encode"] * 2
    finally:
        other_worker.kill()
        other_worker.wait()
    # Now that worker is dead, its files are left-overs, and the next encode removes them.
    (dirs[1] / row["flac_path"]).unlink()
    assert run(codec, samples, dirs)["status"] == "done"
    assert sorted(os.listdir(dest)) == ["TDMS_20260401_100000.flac", "TDMS_20260401_100000.json"]


# -- failures while the bundle is put in place -------------------------------------------

def test_bundle_is_complete_even_if_its_directory_cannot_be_fsynced(codec, dirs, monkeypatch):
    real_fsync = compress._fsync

    def fsync(path):
        if Path(path).is_dir():
            raise OSError(errno.EINVAL, "Invalid argument")     # what some network filesystems answer
        real_fsync(path)

    monkeypatch.setattr(compress, "_fsync", fsync)
    samples = grid_signal()
    row = run(codec, samples, dirs)
    assert (row["status"], row["reason"], row["exact"]) == ("done", None, True)
    assert row["flac_path"] == "Run01_2026_April/sub/TDMS_20260401_100000.flac"
    decoded, _ = codec.decode_flac(dirs[1] / row["flac_path"])
    assert decoded.tobytes() == samples.tobytes()


def test_file_that_cannot_be_fsynced_is_failed_and_leaves_nothing(codec, dirs, monkeypatch):
    def fsync(path):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(compress, "_fsync", fsync)
    row = run(codec, grid_signal(), dirs)
    assert row["status"] == "failed" and "Input/output error" in row["reason"]
    assert row["flac_path"] is None
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]


def test_sidecar_is_put_in_place_last_so_it_never_describes_another_flac(codec, dirs, monkeypatch):
    # A sidecar under its final name says "the FLAC beside me is complete and
    # holds the data with this hash". That is only true if the sidecar is
    # renamed after the FLAC. The other way round, a failure between the two
    # renames would leave the NEW sidecar beside the OLD FLAC, and the next
    # run would trust that pair.
    old, new = grid_signal(seed=0), grid_signal(seed=1)
    first = run(codec, old, dirs)
    flac = dirs[1] / first["flac_path"]
    renamed = []
    real_replace = os.replace

    def replace(src, dst):
        renamed.append(Path(dst).name)
        if len(renamed) == 2:
            raise OSError(errno.EIO, "Input/output error")
        real_replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(compress.os, "replace", replace)
        failed = run(codec, new, dirs)
    assert failed["status"] == "failed" and "Input/output error" in failed["reason"]
    assert renamed == [flac.name, flac.with_suffix(".json").name]
    assert sorted(os.listdir(flac.parent)) == [flac.name, flac.with_suffix(".json").name]   # no temporaries

    again = run(codec, new, dirs)
    assert again["status"] == "done" and again["encode_s"] is not None      # encoded again, not trusted
    decoded, meta = codec.decode_flac(flac)
    assert decoded.tobytes() == new.tobytes() and meta["data_xxh64"] == codec.data_xxh64(new)


def test_kill_during_the_encode_leaves_no_bundle_under_its_final_name(pipeline_repo, codec, tmp_path):
    (source,) = [f.path for f in synth.write_archive(tmp_path / "archive", files=1, seconds=600.0)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    env.update({"POLDQ_ARCHIVE_ROOT": str(tmp_path / "archive"),
                "POLDQ_COMPRESSION_OUTPUT_ROOT": str(tmp_path / "compressed"),
                "POLDQ_COMPRESSION_PIPELINE_REPO": pipeline_repo})
    command = [sys.executable, "-m", "poldq.cli", "file", str(source), "--jsonl", os.devnull]
    dest = tmp_path / "compressed" / "Run99_synthetic"

    process = subprocess.Popen(command, env=env, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 120
    while not list(dest.glob(".tmp-*.flac")) and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.002)
    process.send_signal(signal.SIGKILL)                          # power cut, OOM killer, kill -9
    process.wait()
    final = sorted(p.name for p in dest.iterdir() if not p.name.startswith(".tmp-"))
    assert final in ([], [source.stem + ".flac", source.stem + ".json"])   # nothing, or a whole bundle
    if final:                                                    # the encode won the race: must be complete
        assert codec.decode_flac(dest / final[0])[0].tobytes() == codec.read_tdms(source)[0].tobytes()

    # The next run removes the left-overs and writes a complete, exact bundle.
    assert subprocess.run(command, env=env, stderr=subprocess.DEVNULL, timeout=120).returncode == 0
    assert sorted(p.name for p in dest.iterdir()) == [source.stem + ".flac", source.stem + ".json"]
    assert codec.decode_flac(dest / (source.stem + ".flac"))[0].tobytes() == codec.read_tdms(source)[0].tobytes()


# -- loading the codec ---------------------------------------------------------------------

def test_load_codec_is_the_upstream_module(codec, pipeline_repo):
    assert os.path.samefile(codec.__file__, os.path.join(pipeline_repo, "pipeline", "flaccodec.py"))
    assert compress.load_codec(pipeline_repo) is codec


def test_load_codec_with_a_wrong_path_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="pipeline_repo"):
        compress.load_codec(str(tmp_path))


def test_load_codec_writes_nothing_into_the_checkout(pipeline_repo, tmp_path):
    # Python would normally leave pipeline/__pycache__ behind. This runs in a
    # fresh interpreter on a copy of the checkout, because in this process
    # the codec is imported already.
    checkout = tmp_path / "checkout"
    (checkout / "pipeline").mkdir(parents=True)
    for name in ("__init__.py", "flaccodec.py"):
        shutil.copy(Path(pipeline_repo) / "pipeline" / name, checkout / "pipeline" / name)
    before = everything_under(checkout)
    script = ("import sys\n"
              "sys.pycache_prefix = sys.argv[2]        # poldq's own bytecode: not into src/\n"
              "from poldq import compress\n"
              "sys.pycache_prefix = None               # from here on Python writes __pycache__ beside the code\n"
              "assert not sys.dont_write_bytecode      # or this test would prove nothing\n"
              "codec = compress.load_codec(sys.argv[1])\n"
              "assert codec.data_xxh64 and not sys.dont_write_bytecode\n")
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    result = subprocess.run([sys.executable, "-c", script, str(checkout), str(tmp_path / "pycache")],
                            env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert everything_under(checkout) == before


# -- reading a copy back --------------------------------------------------------------

def bundle(codec, samples, dirs, **kwargs):
    """A kept bundle of `samples`: its .flac file and the hash of the samples."""
    row = run(codec, samples, dirs, **kwargs)
    assert row["status"] == "done", row
    return dirs[1] / row["flac_path"], row["data_xxh64"]


def test_a_copy_is_read_back_as_the_samples_and_properties_of_the_file(codec, dirs):
    samples = grid_signal()
    flac, data_hash = bundle(codec, samples, dirs)
    decoded = compress.decode_verified(codec, flac, samples, data_hash)
    assert decoded.samples is not samples and decoded.samples.tobytes() == samples.tobytes()
    assert decoded.samples.dtype == np.dtype("<f8") and decoded.samples.flags.writeable
    assert (decoded.group, decoded.channel) == ("Group", "Channel")
    assert decoded.props == PROPS and type(decoded.props["wf_start_time"]) is np.datetime64
    assert decoded.decode_s >= 0


def test_a_copy_is_compared_bit_for_bit(codec, dirs):
    # -0.0 == 0.0 for the processor. Not for us: the numbers must be of
    # exactly the samples that were read.
    samples = np.concatenate([grid_signal(15_000), np.zeros(5_000)])
    flac, data_hash = bundle(codec, samples, dirs)
    read = samples.copy()
    read[-3] = -0.0
    with pytest.raises(compress.CopyMismatch, match="^1 of 20000 samples differ from the samples read, "
                                                    "the first at index 19997$"):
        compress.decode_verified(codec, flac, read, data_hash)


def test_nans_must_have_the_same_payload(codec):
    quiet = np.array([1.0, np.nan, 3.0])
    other = quiet.copy()
    other.view("<u8")[1] |= 1                                   # another NaN, as NaN as the first
    assert np.isnan(other[1]) and np.array_equal(quiet, other, equal_nan=True)
    meta = {"data_xxh64": "x", "channel_properties": {}, "group_name": "G", "channel_name": "C"}
    fake = types.SimpleNamespace(decode_flac=lambda path: (other.copy(), meta),
                                 deserialize_props=codec.deserialize_props)
    with pytest.raises(compress.CopyMismatch, match="^1 of 3 samples differ"):
        compress.decode_verified(fake, Path("x.flac"), quiet, "x")
    assert compress.decode_verified(fake, Path("x.flac"), other, "x").samples.tobytes() == other.tobytes()


def test_a_copy_that_cannot_be_decoded_is_a_mismatch(codec, dirs):
    samples = grid_signal()
    flac, data_hash = bundle(codec, samples, dirs)
    with open(flac, "r+b") as f:
        f.truncate(flac.stat().st_size // 2)
    with pytest.raises(compress.CopyMismatch, match="^it cannot be decoded: "):
        compress.decode_verified(codec, flac, samples, data_hash)
    flac.unlink()
    with pytest.raises(compress.CopyMismatch, match="^it cannot be decoded: "):
        compress.decode_verified(codec, flac, samples, data_hash)


def test_a_copy_of_other_samples_is_a_mismatch(codec, dirs):
    samples = grid_signal()
    flac, data_hash = bundle(codec, samples, dirs)
    with pytest.raises(compress.CopyMismatch, match=f"^its sidecar has data_xxh64 {data_hash}, "
                                                    "the samples read have 0123456789abcdef$"):
        compress.decode_verified(codec, flac, samples, "0123456789abcdef")
    with pytest.raises(compress.CopyMismatch, match="^it decodes to 60000 samples, 59999 were read$"):
        compress.decode_verified(codec, flac, samples[:-1], data_hash)
    with pytest.raises(compress.CopyMismatch, match="must be float64"):
        compress.decode_verified(codec, flac, samples.astype(np.float32), data_hash)


def test_a_copy_with_broken_channel_properties_is_a_mismatch(codec, dirs):
    samples = grid_signal()
    flac, data_hash = bundle(codec, samples, dirs)
    sidecar = flac.with_suffix(".json")
    meta = json.loads(sidecar.read_text())
    for properties, match in (({"wf_start_time": {"t": "dt64", "v": "never"}},
                               "^its channel properties cannot be read: "),
                              (None, "^its sidecar has no channel properties$")):
        sidecar.write_text(json.dumps({**meta, "channel_properties": properties}))
        with pytest.raises(compress.CopyMismatch, match=match):
            compress.decode_verified(codec, flac, samples, data_hash)


def test_remove_bundle_removes_the_sidecar_first(codec, dirs, monkeypatch):
    flac, _ = bundle(codec, grid_signal(), dirs)
    removed = []
    real_unlink = os.unlink
    monkeypatch.setattr(compress.os, "unlink", lambda path: (removed.append(Path(path).name), real_unlink(path)))
    assert compress.remove_bundle(flac) is True
    assert removed == ["TDMS_20260401_100000.json", "TDMS_20260401_100000.flac"]
    assert everything_under(dirs[1]) == ["Run01_2026_April", "Run01_2026_April/sub"]
    assert compress.remove_bundle(flac) is False                       # gone already: no error


def test_a_kept_copy_is_read_back_by_its_row_alone(codec, dirs):
    # A file processed again: no raw samples to compare with, only the
    # number and the hash of those the copy was made of.
    samples = grid_signal()
    row = run(codec, samples, dirs)
    decoded = compress.decode_kept(codec, dirs[1] / row["flac_path"], row, samples.size)
    assert decoded.samples.tobytes() == samples.tobytes() and decoded.samples.dtype == np.dtype("<f8")
    assert (decoded.group, decoded.channel) == ("Group", "Channel")
    assert decoded.props == PROPS and decoded.decode_s >= 0


def decode_one_bit_wrong(codec):
    """The codec, but every copy reads back with one bit of its first sample flipped."""
    def decode_flac(path):
        samples, meta = codec.decode_flac(path)
        samples.view("<u8")[0] ^= 1
        return samples, meta

    return types.SimpleNamespace(decode_flac=decode_flac, data_xxh64=codec.data_xxh64,
                                 deserialize_props=codec.deserialize_props)


@pytest.mark.parametrize("changes, n_samples, match", [
    ({"data_xxh64": "0123456789abcdef"}, 60_000, r"^its sidecar has data_xxh64 \w{16}, its row has 0123456789abcdef$"),
    ({}, 59_999, "^it decodes to 60000 samples, 59999 are stored$"),
    ({"flac_bytes": 1}, 60_000, r"^its files have \d+ and \d+ bytes, its row 1 and \d+$"),
    ({"sidecar_bytes": 1}, 60_000, r"^its files have \d+ and \d+ bytes, its row \d+ and 1$"),
    ({"encoding": "fixed_point"}, 60_000, "^its sidecar has encoding '(affine_codes|indexed)', its row 'fixed_point'$"),
    ({"bits_per_sample": 8}, 60_000, r"^its sidecar has bits_per_sample \d+, its row 8$"),
], ids=["data_xxh64", "n_samples", "flac_bytes", "sidecar_bytes", "encoding", "bits_per_sample"])
def test_a_kept_copy_its_row_does_not_describe_is_a_mismatch(codec, dirs, changes, n_samples, match):
    samples = grid_signal()
    row = run(codec, samples, dirs)
    with pytest.raises(compress.CopyMismatch, match=match):
        compress.decode_kept(codec, dirs[1] / row["flac_path"], {**row, **changes}, n_samples)


def test_a_kept_copy_that_was_damaged_is_a_mismatch(codec, dirs):
    samples = grid_signal()
    row = run(codec, samples, dirs)
    flac = dirs[1] / row["flac_path"]
    sidecar = flac.with_suffix(".json")
    with pytest.raises(compress.CopyMismatch, match=r"^its samples have data_xxh64 \w{16}, its row \w{16}$"):
        compress.decode_kept(decode_one_bit_wrong(codec), flac, row, samples.size)
    written = sidecar.read_text()
    for properties, match in ((None, "^its sidecar has no channel properties$"),
                              ({"wf_start_time": {"t": "dt64", "v": "never"}}, "^its channel properties cannot be read: ")):
        sidecar.write_text(json.dumps({**json.loads(written), "channel_properties": properties}))
        with pytest.raises(compress.CopyMismatch, match=match):
            compress.decode_kept(codec, flac, {**row, "sidecar_bytes": sidecar.stat().st_size}, samples.size)
    sidecar.write_text(written)
    for gone in (sidecar, flac):
        moved = gone.with_name("elsewhere")
        gone.rename(moved)
        with pytest.raises(compress.CopyMismatch, match="^it cannot be found: FileNotFoundError: "):
            compress.decode_kept(codec, flac, row, samples.size)
        moved.rename(gone)
    compress.decode_kept(codec, flac, row, samples.size)                # whole again
    os.truncate(flac, row["flac_bytes"] // 2)
    with pytest.raises(compress.CopyMismatch, match="^its files have "):  # refused before it is decoded
        compress.decode_kept(codec, flac, row, samples.size)


# -- the rules for a copy, and its parts ----------------------------------------------

def test_what_samples_can_have_no_flac_copy_at_all():
    n = 1000
    assert compress.flac_problem(PROPS, n) is None
    # A clock that was never set is a matter of the time base, not of the copy.
    assert compress.flac_problem({**PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")}, n) is None
    assert compress.flac_problem(PROPS, 0) == "no samples"
    assert compress.flac_problem({"wf_increment": 2e-4}, n) == (
        "no usable time base: wf_start_time missing or not a time (None)")
    assert compress.flac_problem({**PROPS, "wf_increment": "x"}, n).startswith(
        "no usable time base: wf_increment missing or not a number")
    assert compress.flac_problem({**PROPS, "wf_increment": 1e-7}, n) == (
        "sample rate 10000000.0 Hz is outside FLAC's range")
    assert compress.flac_problem({**PROPS, "wf_increment": 2.0}, n) == "sample rate 0.5 Hz is outside FLAC's range"


def test_what_copies_are_not_kept():
    cfg = Compression(min_bytes=1000)
    good = checks.read_time_base(PROPS, 1000)
    never_set = checks.read_time_base({**PROPS, "wf_start_time": np.datetime64("1904-01-01T00:00:00")}, 1000)
    assert compress.keep_problem(cfg, size_bytes=1000, time_base=good, read_problem=None) is None
    assert compress.keep_problem(cfg, size_bytes=999, time_base=good, read_problem=None) == (
        "smaller than compression.min_bytes (999 < 1000)")
    assert compress.keep_problem(cfg, size_bytes=1000, time_base=never_set, read_problem=None) == (
        f"no usable time base: {never_set.problem}")
    assert compress.keep_problem(cfg, size_bytes=1, time_base=never_set, read_problem="the reader warned: x") == (
        "the file was not read cleanly: the reader warned: x")


def test_compress_keeps_its_row():
    # The columns of table compression up to `at`; the worker adds verified, decode_s and codec.
    row = compress.new_row(REL)
    assert set(row) == {"path", "status", "reason", "encoding", "bits_per_sample", "flac_bytes",
                        "sidecar_bytes", "ratio", "bits_on_disk", "exact", "data_xxh64", "encode_s",
                        "flac_path", "at"}
    assert (row["path"], row["status"], row["reason"]) == (REL, "skipped", None)


def test_codec_id_names_the_codec_and_the_source_it_came_from(codec):
    import hashlib

    digest = hashlib.sha256(Path(codec.__file__).read_bytes()).hexdigest()
    assert compress.codec_id(codec) == f"polonaise-flac {codec.CODEC_VERSION} sha256:{digest[:16]}"
    assert codec.CODEC_NAME == "polonaise-flac"


def test_write_bundle_anywhere(codec, tmp_path):
    # Without an archive and room to check: the scratch copy of the worker.
    samples = grid_signal()
    data_hash = codec.data_xxh64(samples)
    args = dict(dest_dir=tmp_path / "scratch", stem="f", original_name="f.tdms", size_bytes=samples.nbytes,
                data_hash=data_hash, archive_root=None)
    out = compress.write_bundle(codec, samples, PROPS, "Group", "Channel", room=None, **args)
    assert (out["status"], out["reason"], out["exact"]) == ("done", None, True)
    assert out["encode_s"] > 0 and out["flac_bytes"] > 0 and out["sidecar_bytes"] > 0
    assert everything_under(tmp_path / "scratch") == ["f.flac", "f.json"]
    # A bundle that is there already is not written again, room or not.
    no_room = Compression(min_free_bytes=2**62)
    again = compress.write_bundle(codec, samples, PROPS, "Group", "Channel", room=no_room, **args)
    assert (again["status"], again["encode_s"], again["flac_bytes"]) == ("done", None, out["flac_bytes"])
    other = grid_signal(seed=1)
    full = compress.write_bundle(codec, other, PROPS, "Group", "Channel", room=no_room,
                                 **{**args, "data_hash": codec.data_xxh64(other)})
    assert full["status"] == "failed" and full["reason"].startswith("output disk nearly full: ")
    with pytest.raises(MemoryError):
        compress.write_bundle(fake_codec(codec, encode_array_to_flac=lambda *a, **k: (_ for _ in ()).throw(MemoryError)),
                              other, PROPS, "Group", "Channel", room=None,
                              **{**args, "data_hash": codec.data_xxh64(other)})
    assert everything_under(tmp_path / "scratch") == ["f.flac", "f.json"]     # no temporary left


def test_write_bundle_never_writes_into_the_archive(codec, tmp_path):
    samples = grid_signal()
    archive = tmp_path / "archive"
    out = compress.write_bundle(codec, samples, PROPS, "Group", "Channel", dest_dir=archive / "Run1",
                                stem="f", original_name="f.tdms", size_bytes=1, room=None,
                                data_hash=codec.data_xxh64(samples), archive_root=archive)
    assert out["status"] == "failed" and "inside the archive" in out["reason"]
    assert not archive.exists()


# -- the scratch directory ------------------------------------------------------------

@pytest.fixture
def tmpdir_here(tmp_path, monkeypatch):
    """A temporary directory of the test's own, as $TMPDIR would give."""
    here = tmp_path / "tmp"
    here.mkdir()
    monkeypatch.setattr(compress.tempfile, "tempdir", str(here))
    return here


def test_the_scratch_directory_is_removed_however_the_block_ends(tmpdir_here):
    with compress.scratch_directory() as scratch:
        assert scratch.parent == tmpdir_here and scratch.name.startswith(compress.SCRATCH_PREFIX)
        (scratch / "f.flac").write_bytes(b"x")
    assert list(tmpdir_here.iterdir()) == []
    with pytest.raises(RuntimeError, match="encode failed"):
        with compress.scratch_directory() as scratch:
            (scratch / "f.flac").write_bytes(b"x")
            raise RuntimeError("encode failed")
    assert list(tmpdir_here.iterdir()) == []


def test_a_scratch_directory_that_cannot_be_removed_is_only_reported(tmpdir_here, caplog, monkeypatch):
    # (A directory without write permission is no example: tempfile then
    # changes the permissions and tries again.)
    with monkeypatch.context() as m:
        m.setattr(shutil, "rmtree", lambda *args, **kwargs: None)
        with compress.scratch_directory() as scratch:
            (scratch / "f.flac").write_bytes(b"x")
    assert [r.getMessage() for r in caplog.records] == [f"could not remove the scratch directory {scratch}"]
    shutil.rmtree(scratch)


def test_the_temporary_directory_must_not_be_inside_the_archive(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    (archive / "tmp").mkdir(parents=True)
    compress.check_scratch_root(archive)                                     # /tmp or $TMPDIR of the test run
    monkeypatch.setattr(compress.tempfile, "tempdir", str(archive / "tmp"))
    with pytest.raises(ConfigError, match=r"temporary directory .* is inside archive.root"):
        compress.check_scratch_root(archive)
    monkeypatch.setattr(compress.tempfile, "tempdir", str(archive))
    with pytest.raises(ConfigError):
        compress.check_scratch_root(archive)


def test_what_killed_processes_left_is_removed(tmpdir_here, caplog, monkeypatch):
    gone = subprocess.Popen([sys.executable, "-B", "-c", ""])
    gone.wait()
    left = tmpdir_here / f"{compress.SCRATCH_PREFIX}{gone.pid}-abc"
    mine = tmpdir_here / f"{compress.SCRATCH_PREFIX}{os.getpid()}-abc"
    other = tmpdir_here / f"{compress.SCRATCH_PREFIX}notes-abc"
    foreign = tmpdir_here / f"poldq-{gone.pid}-abc"     # another program's
    for folder in (left, mine, other, foreign):
        folder.mkdir()
        (folder / "f.flac").write_bytes(b"x")
    raw = tmpdir_here / "raw.tdms"
    raw.write_bytes(b"raw")
    (left / "f.tdms").symlink_to(raw)                    # as worker._without_index leaves it
    link = tmpdir_here / f"{compress.SCRATCH_PREFIX}{gone.pid}-link"
    link.symlink_to(other)                               # a link is never ours
    compress.remove_stale_scratch()
    assert not left.exists() and mine.exists() and other.exists() and foreign.exists()
    assert raw.read_bytes() == b"raw" and link.is_symlink() and (other / "f.flac").exists()
    assert [r.getMessage() for r in caplog.records] == [f"removing {left}, left by a process that was killed"]
    # Nor is a folder of another user.
    left.mkdir()
    monkeypatch.setattr(compress.os, "geteuid", lambda: os.getuid() + 1)
    compress.remove_stale_scratch()
    assert left.exists()
