"""Lossless FLAC copy of a file, and the samples read back from it.

The codec is the upstream one (polonaise_data_pipeline/pipeline/flaccodec.py).
It is imported from a checkout at run time and never copied here, so the
bundles we write are the same format the transfer pipeline writes.

Every number the worker stores is computed from samples decoded from a FLAC
copy on disk that matched the samples read from the raw file bit for bit
(decode_verified; the flow is worker._round_trip). The copy is kept under
compression.output_root when the rules allow it (keep_problem). Otherwise
it is made in a scratch directory (scratch_directory), read back and
deleted. A file processed again is computed from its kept copy alone, if
that still decodes to those samples (decode_kept; worker._kept_samples).

Rules this module guarantees:

* The archive is never written to. The output root must lie outside it.
* Only bit-exact encodes are kept. Anything else leaves no file behind.
* A bundle appears under its final name only when it is complete: the files
  are written under temporary names in the destination directory and renamed.
* A copy counts only once it has been read back from the disk and found
  equal, bit for bit, to the samples that were read.
* A kept copy stands in for the raw file only while it is the bundle its
  row describes and decodes to the number of samples and the hash stored.
"""

from __future__ import annotations

import glob
import hashlib
import importlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import numpy as np

from .checks import TimeBase, read_time_base
from .config import Compression, ConfigError

log = logging.getLogger(__name__)

# Encodings whose decode is bit-exact by the codec's contract. The third one,
# 'fixed_point', is lossy and never kept.
EXACT_ENCODINGS = ("affine_codes", "indexed")
# libsndfile's FLAC sample-rate ceiling (same limit as upstream).
FLAC_MAX_RATE_HZ = 655350
# What the name of a scratch directory begins with, before the process id
# (scratch_directory).
SCRATCH_PREFIX = "poldq-scratch-"


class CopyMismatch(Exception):
    """The bundle on disk does not decode to the samples that were read."""


class Decoded(NamedTuple):
    """A bundle read back from the disk and found equal to the samples read
    (decode_verified), or to the samples its row describes (decode_kept)."""

    samples: np.ndarray     # float64, decoded from the .flac on disk
    props: dict             # the channel properties in the sidecar
    group: str | None       # the group and channel names in the sidecar
    channel: str | None
    decode_s: float         # seconds to read the bundle back and compare it


# Identity of each codec source file this process has loaded (codec_id).
_CODEC_IDS: dict[str, str] = {}


def load_codec(pipeline_repo: str):
    """Import and return upstream's `pipeline.flaccodec` module.

    `pipeline_repo` is a checkout of polonaise_data_pipeline. Its directory
    is appended to sys.path (appended, not prepended, so that its other
    top-level names cannot shadow anything of ours).
    """
    repo = Path(pipeline_repo).resolve()
    source = repo / "pipeline" / "flaccodec.py"
    if not source.is_file():
        # Name both ways to set it: `poldq file` is often run without a
        # configuration file, and needs the checkout even with --no-compress.
        raise ConfigError(
            f"compression.pipeline_repo: {source} not found. The TDMS reader and the FLAC "
            "codec are taken from a checkout of polonaise_data_pipeline: set "
            "compression.pipeline_repo in the configuration file, or the environment "
            "variable POLDQ_COMPRESSION_PIPELINE_REPO, to that checkout")
    if str(repo) not in sys.path:
        sys.path.append(str(repo))
    # The checkout is not ours to write to (on NixOS it cannot be written to
    # at all), so Python must not leave a __pycache__ directory in it.
    write_bytecode_before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        module = importlib.import_module("pipeline.flaccodec")
    finally:
        sys.dont_write_bytecode = write_bytecode_before
    if Path(module.__file__).resolve() != source:
        raise ConfigError(
            f"imported pipeline.flaccodec from {module.__file__}, not from {source}; "
            "another package named 'pipeline' is in the way")
    # Read now, with the module: if its source cannot be read, the
    # installation is broken, and that must not surface later as a problem
    # of the file being processed.
    codec_id(module)
    return module


def codec_id(codec) -> str:
    """Name, version and source of the codec: what compression.codec records.

    "polonaise-flac 2 sha256:<the first 16 hex digits of the SHA-256 of
    flaccodec.py>". The codec's version number alone does not change with
    every change of its code; the hash does. Read once per process and
    source file (each file is processed in a fresh process).
    """
    source = str(Path(codec.__file__).resolve())
    if source not in _CODEC_IDS:
        digest = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        name = getattr(codec, "CODEC_NAME", "unnamed-codec")
        version = getattr(codec, "CODEC_VERSION", "unversioned")
        _CODEC_IDS[source] = f"{name} {version} sha256:{digest[:16]}"
    return _CODEC_IDS[source]


def _inside(parent: Path, child: Path) -> bool:
    parent, child = parent.resolve(), child.resolve()
    return child == parent or parent in child.parents


def check_output_root(archive_root: str | Path, output_root: str | Path) -> None:
    """Refuse an output root that is the archive or lies inside it.

    Called at start-up, before any file is processed.
    """
    if not str(output_root):
        raise ConfigError("compression.output_root is empty")
    if _inside(Path(archive_root), Path(output_root)):
        raise ConfigError(
            f"compression.output_root ({output_root}) is inside archive.root "
            f"({archive_root}); the archive must never be written to")


def check_scratch_root(archive_root: str | Path) -> None:
    """Refuse a temporary directory that is the archive or lies inside it.

    A copy that is not kept is made in a scratch directory below it
    (scratch_directory). Called at start-up, before any file is processed;
    the worker's processes inherit the same $TMPDIR.
    """
    parent = Path(tempfile.gettempdir())
    if _inside(Path(archive_root), parent):
        raise ConfigError(
            f"the temporary directory ({parent}, from $TMPDIR) is inside archive.root "
            f"({archive_root}); the copies that are not kept are made there, and the "
            "archive must never be written to")


@contextmanager
def scratch_directory():
    """A new, empty directory for a copy that is not kept.

    It lies in the temporary directory ($TMPDIR, else /tmp; the NixOS
    service has a private one) and is removed with everything in it when the
    block ends, however it ends. Only a process that is killed leaves it
    behind; the process id in its name lets remove_stale_scratch() find it.
    """
    # A removal that fails raises nothing, it is only reported: the copy has
    # been read back by then, and a directory left behind must not cost the
    # file its numbers.
    scratch = tempfile.TemporaryDirectory(prefix=f"{SCRATCH_PREFIX}{os.getpid()}-", ignore_cleanup_errors=True)
    try:
        yield Path(scratch.name)
    finally:
        scratch.cleanup()
        if os.path.lexists(scratch.name):
            log.warning("could not remove the scratch directory %s", scratch.name)


def remove_stale_scratch() -> None:
    """Delete the scratch directories of processes that are gone. Only a
    real directory of our own user can be one: the temporary directory may
    be shared, and a link there must lead nowhere."""
    for left in Path(tempfile.gettempdir()).glob(f"{SCRATCH_PREFIX}*-*"):
        pid = left.name[len(SCRATCH_PREFIX):].split("-")[0]
        try:
            st = left.lstat()
        except OSError:
            continue
        if (stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
                and pid.isdigit() and not Path("/proc", pid).exists()):
            log.warning("removing %s, left by a process that was killed", left)
            shutil.rmtree(left, ignore_errors=True)


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _forget_cached(path: Path) -> None:
    """Ask the kernel to drop its cached pages of `path`, so that the next
    read comes from the disk and not from memory. Best effort: the pages of
    a file that was flushed (fsync) are clean, and only clean pages go."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (OSError, AttributeError):
        pass
    finally:
        os.close(fd)


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0 sends nothing; it only asks
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists and belongs to another user
    return True


def _remove_stale_temporaries(dest_dir: Path, stem: str) -> None:
    """Remove what a killed encode of this file left behind.

    Temporary names carry the process id of their writer. A file whose
    writer is still alive is not stale: another worker (for example
    `poldq once` run by hand while the service is up) is encoding the same
    file right now, and deleting its files would make that encode fail.
    """
    for path in dest_dir.glob(f".tmp-*-{glob.escape(stem)}.*"):
        pid = path.name.split("-")[1]
        if pid.isdigit() and _process_exists(int(pid)):
            continue
        path.unlink(missing_ok=True)


def _existing_bundle(flac: Path, sidecar: Path, data_hash: str) -> dict | None:
    """The sidecar of a complete bundle holding exactly this data, else None."""
    if not (flac.is_file() and sidecar.is_file()):
        return None
    try:
        meta = json.loads(sidecar.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get("data_xxh64") != data_hash or meta.get("encoding") not in EXACT_ENCODINGS:
        return None
    return meta


def _free_bytes(directory: Path) -> int:
    """Free space on the disk that `directory` is on, or will be on."""
    existing = next(p for p in (directory, *directory.parents) if p.exists())
    return shutil.disk_usage(existing).free


def nearly_full(cfg: Compression, directory: Path | None = None) -> str | None:
    """Why no new copy may be written at present, or None if one may be.

    Copies stop while the disk has less than compression.min_free_bytes free
    (0 = no check). `directory` is where the copy would go; without it the
    output root is measured. write_bundle asks for every file it would
    encode, after the file has been read. The worker asks once per pass,
    before it reads anything, and then does not read a file again of which
    only the copy is missing (worker.choose_pending).
    """
    if cfg.min_free_bytes <= 0:
        return None
    free = _free_bytes(Path(cfg.output_root) if directory is None else directory)
    if free >= cfg.min_free_bytes:
        return None
    return (f"output disk nearly full: {free} bytes free, "
            f"compression.min_free_bytes is {cfg.min_free_bytes}")


def new_row(rel_path: str) -> dict:
    """A row for table `compression` that says nothing yet."""
    return {
        "path": rel_path, "status": "skipped", "reason": None,
        "encoding": None, "bits_per_sample": None,
        "flac_bytes": None, "sidecar_bytes": None, "ratio": None, "bits_on_disk": None,
        "exact": None, "data_xxh64": None, "encode_s": None, "flac_path": None,
        "at": datetime.now(timezone.utc),
    }


def flac_problem(props: dict, n_samples: int) -> str | None:
    """Why these samples can have no FLAC copy at all, or None if they can.

    A FLAC file needs samples, and a sample rate (1 / wf_increment) in
    FLAC's range of 1 to FLAC_MAX_RATE_HZ Hz; its sidecar needs a start time
    (wf_start_time). Whether that start time is right does not matter here:
    a clock that was never set, or is wrong, is a matter of the time base
    and not of the copy (see keep_problem).
    """
    if n_samples == 0:
        return "no samples"
    time_base = read_time_base(props, n_samples)
    if time_base.increment_s is None or "wf_start_time" not in props:
        return f"no usable time base: {time_base.problem}"
    if not 1 <= round(time_base.fs_hz) <= FLAC_MAX_RATE_HZ:
        return f"sample rate {time_base.fs_hz} Hz is outside FLAC's range"
    return None


def keep_problem(cfg: Compression, *, size_bytes: int, time_base: TimeBase,
                 read_problem: str | None) -> str | None:
    """Why the copy of a file is not kept under the output root, or None if
    it is.

    `time_base` is the file's as judged at the moment of processing
    (checks.read_time_base with `now`), `read_problem` what the reader warned
    about while reading it. A copy that is not kept is still made, in a
    scratch directory (worker._round_trip).
    """
    if read_problem:
        # A bundle is marked exact and is trusted later. A copy of samples
        # that are not the whole file (it ends early) must not look like one.
        return f"the file was not read cleanly: {read_problem}"
    if size_bytes < cfg.min_bytes:
        return f"smaller than compression.min_bytes ({size_bytes} < {cfg.min_bytes})"
    if not time_base.ok:
        return f"no usable time base: {time_base.problem}"
    return None


def flac_path(rel_path: str) -> str:
    """Where the kept copy of the file `rel_path` is, relative to the output root."""
    rel = PurePosixPath(rel_path)
    return (rel.parent / f"{rel.stem}.flac").as_posix()


def kept_fields(rel_path: str, flac_bytes: int, sidecar_bytes: int, *, size_bytes: int,
                n_samples: int) -> dict:
    """The columns of a `compression` row that describe a kept bundle."""
    return {
        "flac_bytes": flac_bytes,
        "sidecar_bytes": sidecar_bytes,
        "ratio": size_bytes / (flac_bytes + sidecar_bytes),
        "bits_on_disk": flac_bytes * 8 / n_samples,
        "flac_path": flac_path(rel_path),
    }


def write_bundle(codec, samples: np.ndarray, props: dict, group: str, channel: str, *,
                 dest_dir: Path, stem: str, original_name: str, size_bytes: int,
                 data_hash: str, archive_root: str | Path | None,
                 room: Compression | None) -> dict:
    """Put the bundle <dest_dir>/<stem>.flac + <stem>.json of `samples` in place.

    A complete bundle that is there already and holds exactly these samples
    in an exact encoding is left as it is (encode_s stays None). Otherwise
    the free space is checked if `room` is given (nearly_full), the samples
    are encoded under temporary names (.tmp-<pid>-<stem>.*), both files are
    flushed to disk and renamed, the sidecar last. Nothing is ever created
    inside `archive_root` (None: no such check). `data_hash` is
    codec.data_xxh64(samples).

    Returns the fields status ('done', 'skipped' or 'failed'), reason,
    encoding, bits_per_sample, exact, encode_s, flac_bytes and sidecar_bytes
    of a `compression` row. Raises nothing for a problem with the file, only
    MemoryError (which may say nothing about the file). Leaves no temporary
    file behind.
    """
    out = {"status": "skipped", "reason": None, "encoding": None, "bits_per_sample": None,
           "exact": None, "encode_s": None, "flac_bytes": None, "sidecar_bytes": None}
    flac = dest_dir / f"{stem}.flac"
    sidecar = dest_dir / f"{stem}.json"
    # Temporary names live in the destination directory so that the final
    # rename stays on one filesystem and is atomic.
    tmp_flac = dest_dir / f".tmp-{os.getpid()}-{stem}.flac"
    tmp_json = tmp_flac.with_suffix(".json")

    try:
        # Second line of defence after check_output_root: never create
        # anything inside the archive, whatever the paths look like.
        if archive_root is not None and _inside(Path(archive_root), dest_dir):
            raise ConfigError(f"destination {dest_dir} is inside the archive {archive_root}")

        meta = _existing_bundle(flac, sidecar, data_hash)
        if meta is not None:
            # Same data already stored (we only ever rename verified, bit-exact
            # bundles into place), so there is nothing to write. encode_s stays
            # NULL because no encoding happened this time.
            out.update(encoding=meta.get("encoding"), bits_per_sample=meta.get("bits_per_sample"),
                       exact=True)
        else:
            full = nearly_full(room, dest_dir) if room is not None else None
            if full:
                # Stop before the disk is full: by default it also holds the
                # database. 'failed' and not 'skipped', because the worker
                # comes back to a failed copy: copying resumes by itself once
                # there is room. Until then the worker leaves the file alone,
                # and afterwards it takes at most RETRIES_PER_PASS such files
                # per pass (worker.choose_pending).
                out.update(status="failed", reason=full)
                return out
            dest_dir.mkdir(parents=True, exist_ok=True)
            _remove_stale_temporaries(dest_dir, stem)
            started = time.perf_counter()
            report = codec.encode_array_to_flac(
                samples, tmp_flac,
                wf_increment=props["wf_increment"],
                wf_start_time=props["wf_start_time"],
                exact=True,
                # The same extra fields upstream's encode_tdms_to_flac writes,
                # so that upstream's rebuild_tdms works on our bundles.
                extra_meta={
                    "group_name": group,
                    "channel_name": channel,
                    "channel_properties": codec.serialize_props(props),
                    "data_xxh64": data_hash,
                    "original_file_xxh64": None,
                    "original_file_bytes": size_bytes,
                    "original_file_name": original_name,
                })
            out.update(encoding=report["encoding"], bits_per_sample=report["bits_per_sample"],
                       exact=bool(report["exact"]), encode_s=time.perf_counter() - started)
            if not report["exact"]:
                out["reason"] = (f"encode is not bit-exact (encoding {report['encoding']}, "
                                 f"max error {report['max_abs_error_V']} V)")
                return out
            # Flush to disk before renaming: an existing bundle is trusted
            # later, so a power cut must not leave a truncated one behind.
            _fsync(tmp_flac)
            _fsync(tmp_json)
            os.replace(tmp_flac, flac)
            # The sidecar goes last: its presence marks the bundle complete.
            os.replace(tmp_json, sidecar)
            try:
                _fsync(dest_dir)  # makes the two renames survive a power cut
            except OSError:
                # Not every filesystem can do this for a directory. The
                # bundle is complete under its final names either way, so
                # this must not turn it into a failure.
                pass

        out.update(status="done", flac_bytes=flac.stat().st_size, sidecar_bytes=sidecar.stat().st_size)
    except MemoryError:
        raise   # may say nothing about the file; the worker's loop decides
    except codec.CodecUnsupported as exc:
        out.update(status="skipped", reason=str(exc))
    except Exception as exc:  # one bad file must not stop the worker
        out.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
    finally:
        for tmp in (tmp_flac, tmp_json):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return out


def _decode(codec, flac: Path, data_hash: str, whose: str) -> tuple[np.ndarray, dict]:
    """The samples and the sidecar of the bundle `flac`, read from the disk.

    Raises CopyMismatch if it cannot be decoded, if its sidecar does not
    name `data_hash` (`whose` says whose hash that is) or if the samples are
    not float64. MemoryError is raised as it is.
    """
    # Read what is on the disk, not what is still in memory from writing it.
    _forget_cached(flac)
    _forget_cached(flac.with_suffix(".json"))
    try:
        samples, meta = codec.decode_flac(flac)
    except MemoryError:
        raise
    except Exception as exc:
        raise CopyMismatch(f"it cannot be decoded: {type(exc).__name__}: {exc}") from None
    if not isinstance(meta, dict) or meta.get("data_xxh64") != data_hash:
        found = meta.get("data_xxh64") if isinstance(meta, dict) else None
        raise CopyMismatch(f"its sidecar has data_xxh64 {found}, {whose} {data_hash}")
    if not isinstance(samples, np.ndarray) or samples.dtype != np.dtype("<f8"):
        raise CopyMismatch(f"it decodes to {getattr(samples, 'dtype', type(samples).__name__)}, not float64")
    return samples, meta


def _decoded(codec, samples: np.ndarray, meta: dict, started: float) -> Decoded:
    """The Decoded of samples read back with the sidecar `meta`, whose
    channel properties must be there and readable (else CopyMismatch)."""
    properties = meta.get("channel_properties")
    if not isinstance(properties, dict):
        raise CopyMismatch("its sidecar has no channel properties")
    try:
        properties = codec.deserialize_props(properties)
    except MemoryError:
        raise
    except Exception as exc:
        raise CopyMismatch(f"its channel properties cannot be read: {type(exc).__name__}: {exc}") from None
    return Decoded(samples, properties, meta.get("group_name"), meta.get("channel_name"),
                   time.perf_counter() - started)


def decode_verified(codec, flac: Path, reference: np.ndarray, data_hash: str) -> Decoded:
    """Read the bundle `flac` (and its sidecar) back from the disk.

    Raises CopyMismatch unless it decodes to exactly `reference`, the
    samples that were read, compared bit for bit (so -0.0 is not +0.0, and
    NaNs must have the same payload), and its sidecar names `data_hash`
    (codec.data_xxh64 of `reference`). The comparison works on views of the
    two arrays: no third copy of the data is made. A bundle that cannot be
    decoded at all is a mismatch too. MemoryError is raised as it is.
    """
    started = time.perf_counter()
    if reference.dtype != np.dtype("<f8"):
        raise CopyMismatch(f"the samples read are {reference.dtype}; they must be float64")
    decoded, meta = _decode(codec, flac, data_hash, "the samples read have")
    if decoded.shape != reference.shape:
        raise CopyMismatch(f"it decodes to {decoded.size} samples, {reference.size} were read")
    # Bitwise, through views of the same bytes as unsigned integers.
    differ = decoded.view("<u8") != reference.view("<u8")
    if differ.any():
        raise CopyMismatch(f"{np.count_nonzero(differ)} of {reference.size} samples differ from "
                           f"the samples read, the first at index {int(np.argmax(differ))}")
    del differ
    return _decoded(codec, decoded, meta, started)


def decode_kept(codec, flac: Path, row: dict, n_samples: int) -> Decoded:
    """Read the kept bundle `flac` back from the disk by its `compression`
    row alone, without the raw file (worker._kept_samples).

    Raises CopyMismatch unless it is the bundle the row describes: both its
    files there with the row's sizes, a sidecar that names the row's
    data_xxh64, encoding and bits per sample, and `n_samples` float64
    samples whose codec.data_xxh64 is the row's. That is the hash of the
    samples read from the raw file when the copy was made, and the copy
    matched them bit for bit then. MemoryError is raised as it is.
    """
    started = time.perf_counter()
    try:
        sizes = (flac.stat().st_size, flac.with_suffix(".json").stat().st_size)
    except OSError as exc:
        raise CopyMismatch(f"it cannot be found: {type(exc).__name__}: {exc}") from None
    # A copy cut short, or written over, is refused before it is decoded.
    if sizes != (row["flac_bytes"], row["sidecar_bytes"]):
        raise CopyMismatch(f"its files have {sizes[0]} and {sizes[1]} bytes, its row "
                           f"{row['flac_bytes']} and {row['sidecar_bytes']}")
    samples, meta = _decode(codec, flac, row["data_xxh64"], "its row has")
    for key in ("encoding", "bits_per_sample"):
        if meta.get(key) != row[key]:
            raise CopyMismatch(f"its sidecar has {key} {meta.get(key)!r}, its row {row[key]!r}")
    if samples.shape != (n_samples,):
        raise CopyMismatch(f"it decodes to {samples.size} samples, {n_samples} are stored")
    found = codec.data_xxh64(samples)
    if found != row["data_xxh64"]:
        raise CopyMismatch(f"its samples have data_xxh64 {found}, its row {row['data_xxh64']}")
    return _decoded(codec, samples, meta, started)


def remove_bundle(flac: Path) -> bool:
    """Remove the bundle `flac`: its sidecar first, because the sidecar's
    presence marks a bundle complete, then the FLAC file. A file that is not
    there is no error. Returns whether there was anything to remove."""
    removed = False
    for path in (flac.with_suffix(".json"), flac):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        else:
            removed = True
    return removed
