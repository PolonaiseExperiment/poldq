"""The worker: process one file, and the loop that keeps doing so.

process_file() reads a file once, converts it to FLAC, reads the FLAC copy
back from the disk and returns all its records. Every number in them is
computed from the samples of that copy, which must equal the samples read
from the raw file bit for bit (_round_trip). A file processed again whose
raw file is unchanged is computed from its kept copy alone, without reading
the raw file, while the copy decodes to the number of samples and the hash
stored (_kept_samples). Every file gets a child process of its own. So
several files are processed in parallel, the large sample arrays never
travel between processes (only the small records do), and a file that
crashes its process or uses up the memory takes nothing else down with it.

Daemon is the loop: scan the archive, process what is new, store, heartbeat,
sleep. All state lives in PostgreSQL, so the loop can be stopped and started
at any point.
"""

from __future__ import annotations

import dataclasses
import errno
import logging
import math
import multiprocessing
import signal
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from multiprocessing import connection, resource_tracker
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import numpy as np
from nptdms import TdmsFile

from . import __version__, checks, compress, metrics, scan
from .config import Config
from .scan import Candidate
from .store import KeptCopy, Known, Record, Store, StoreUnavailable, clean

log = logging.getLogger(__name__)

# Key of this worker's row in table `heartbeat`. One machine runs one worker.
WORKER_NAME = "poldq"
# How the heartbeat message of a pass that failed as a whole begins. The
# NixOS VM test waits for it (nix/test.nix); Grafana alerts on heartbeat.ok,
# not on this text.
PASS_FAILED = "pass failed: "

# A file that could not be read, or whose compression failed, is processed
# again once its stored result is this old. The cause is often outside the
# file (a share mounted for the wrong user, a full output disk, a clock that
# is ahead), and then the file's size and mtime never change to tell us that
# it is worth another look.
RETRY_FAILED_AFTER = timedelta(hours=1)
# At most this many such files per pass. While the cause lasts they all fail
# again, and there can be thousands of them; without a limit the worker would
# do little else and new files would wait for hours. So when more files have
# failed than the passes of one hour take, each of them waits longer than
# RETRY_FAILED_AFTER for its turn.
RETRIES_PER_PASS = 100
# One cause is known before any file is read: the output disk has less than
# compression.min_free_bytes free. While that lasts, the files of which only
# the FLAC copy failed are not read again at all (see choose_pending). The
# heartbeat of the scan and the one at the end of a pass then say so, in a
# note that begins like this.
COPIES_PAUSED = "copies paused: "

# A pass starts no new file once this much time has passed since its scan.
# The files that are left wait for the next pass, which follows at once and
# begins with a new scan. So a file that arrives while a backlog is worked
# off (first start on a full archive, a new worker version, `poldq once
# --all`) waits minutes and not the hours the backlog takes.
RESCAN_AFTER = timedelta(minutes=10)

# The reader (upstream read_tdms) reads with nptdms. Of a file that ends
# early nptdms returns the samples that are there and says so only in a
# warning on this logger. (So nothing may switch those warnings off.)
READER_LOGGER = "nptdms"

# A TDMS file is a chain of segments. Each begins with a lead-in of 28 bytes
# that gives the offset of the next segment. The recorder writes that offset
# into the last lead-in when it closes the file; until then it is UNCLOSED.
# nptdms then reads to the end of the file and warns, once, that the last
# segment has less data than expected, also when nothing is missing
# (_unclosed_and_whole).
LEAD_IN_BYTES = 28
UNCLOSED = 0xFFFF_FFFF_FFFF_FFFF
# The detail of the good 'readable' check of such a file. A file processed
# again from its kept copy carries it over only in these words (_kept_samples).
UNCLOSED_NOTE = "the last segment was never closed; all {} samples up to the end of the file were read"

# The check of a file of which no bit-exact FLAC copy could be made, and
# that therefore has no numbers (_no_copy_records). Its detail is the reason
# in the compression row.
FLAC_COPY = "flac_copy"
# The reason in the compression row of a file whose copy is not kept because
# copies are switched off (the copy is still made, in a scratch directory).
COPIES_OFF = "compression.enabled is false"
# How the reason begins when a copy does not read back as the samples that
# were read; and how the reason of a copy that could not be kept goes on
# when the copy in a scratch directory failed as well.
MISMATCH = "read back, the copy does not match the file: "
SCRATCH_FAILED = "; the copy in a scratch directory: "

# A read that fails with one of these errors (errno) is no verdict on the
# file: the file server or the network failed. The server or the link is down
# or dropped the connection, the server no longer knows the file handle
# (ESTALE), or the read failed as such (EIO and EREMOTEIO; a network file
# system gives EIO for a read it could not complete, a damaged disk gives it
# too). Stored as bad, the file would set off the "bad file" alert and wait
# an hour for its retry. So process_file raises instead, and the loop treats
# the file as one whose process gave no result (Daemon._without_result): it
# is tried again in the next pass, and stored as failed only if it fails
# twice in a row. A file that fails twice running while the scans around it
# succeed is more likely damaged than the share. Every other error of the
# read is stored at once.
SHARE_ERRORS = frozenset({
    errno.EIO, errno.EREMOTEIO, errno.ESTALE, errno.ETIMEDOUT,
    errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET,
    errno.ECONNABORTED, errno.ECONNRESET, errno.ECONNREFUSED, errno.ENOTCONN,
    errno.ENOLINK, errno.ECOMM,
})

# How long a child process may take to exit after it has answered.
CHILD_EXIT_S = 10.0

# The signals that ask the worker to stop. systemd and Ctrl-C send them to
# every process of the group, children included.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


# -- one file ------------------------------------------------------------------

def _json_props(props: dict) -> dict:
    """TDMS channel properties in a form JSON can hold."""
    out = {}
    for key, value in props.items():
        if isinstance(value, np.datetime64):
            # TDMS times are UTC. NaT ("not a time") becomes null.
            value = None if np.isnat(value) else str(value.astype("datetime64[us]")) + "Z"
        elif isinstance(value, np.generic):
            value = value.item()
        if not isinstance(value, (bool, int, float, str, type(None))):
            value = str(value)
        out[str(key)] = value
    return out


def _error_records(base: dict, reason: str, *, retry: bool = True) -> list[Record]:
    """Records of a file that could not be read or analysed: quality 'bad',
    the reason as `error`, which brings the hourly retry, and as the detail
    of the only check, a bad 'readable'.

    retry=False is for a file of a kind the reader does not take (several
    channels, NI scaling). Reading it again would give the same, so `error`
    stays empty. And nothing is known about the data, hence quality
    'unknown' and not 'bad'. The reason is in the 'readable' check.
    """
    files = {**base, "quality": checks.BAD if retry else checks.UNKNOWN, "error": reason if retry else None}
    readable = checks.Check("readable", checks.BAD, None, reason)
    return [("files", files), ("checks", {"path": base["path"], **dataclasses.asdict(readable)})]


def _no_copy_records(base: dict, copy_row: dict, read_problem: str | None,
                     read_note: str | None = None) -> list[Record]:
    """Records of a file that was read, but of which no bit-exact FLAC copy
    could be made (_round_trip): no numbers at all, because every number is
    computed from such a copy.

    Quality 'bad' if the reader warned, else 'unknown': nothing is known
    about the data. `error` stays empty, like that of a file the reader does
    not take; the compression row alone says whether the worker comes back
    ('failed', see choose_pending). Checks: 'readable', and 'flac_copy',
    bad, with the reason. t_start stays NULL, so the file is listed in view
    unreadable_files with that reason. The compression row comes last.
    """
    rows: list[Record] = [("files", {**base, "quality": checks.BAD if read_problem else checks.UNKNOWN,
                                     "error": None})]
    for check in (checks.Check("readable", checks.BAD if read_problem else checks.GOOD, None,
                               read_problem or read_note),
                  checks.Check(FLAC_COPY, checks.BAD, None, copy_row["reason"])):
        rows.append(("checks", {"path": base["path"], **dataclasses.asdict(check)}))
    rows.append(("compression", copy_row))
    return rows


@contextmanager
def _without_index(source: Path):
    """The path of a link to `source` in a directory of its own.

    LabVIEW writes an index (.tdms_index) beside each file, and nptdms
    believes it before the file itself: with an index that was copied before
    the file was complete it returns a part of the samples and says nothing.
    Beside the link there is no index, so the structure comes from the file.
    """
    with compress.scratch_directory() as scratch:
        link = scratch / source.name
        link.symlink_to(source.absolute())
        yield link


def _channel_count(source: Path) -> int:
    """Number of channels in a TDMS file, from its metadata alone (no data
    is read); 0 if the metadata cannot be read either."""
    try:
        return sum(len(group.channels()) for group in TdmsFile.read_metadata(str(source)).groups())
    except Exception:
        return 0


def _unclosed_and_whole(source: Path) -> bool:
    """True if the last segment of a TDMS file was never closed (UNCLOSED)
    and nothing is missing from it all the same: it holds whole chunks, as
    its metadata declare them, up to the end of the file. nptdms has then
    read every sample.

    False for a file whose lead-ins are all closed. If one of them names an
    end beyond the end of the file, data are missing for certain; nptdms
    warns about that in the same words. `source` must have no index beside
    it (_without_index): nptdms takes the structure from an index first.
    """
    size = source.stat().st_size
    position = 0
    with source.open("rb") as file:
        while True:     # from lead-in to lead-in; each step goes forward
            file.seek(position)
            lead_in = file.read(LEAD_IN_BYTES)
            if len(lead_in) < LEAD_IN_BYTES or lead_in[:4] != b"TDSm":
                return False
            order = "big" if lead_in[4] & 0x40 else "little"     # kTocBigEndian in the ToC mask
            next_offset = int.from_bytes(lead_in[12:20], order)
            if next_offset == UNCLOSED:
                break
            position += LEAD_IN_BYTES + next_offset
            if position >= size:
                return False
    # nptdms reads an unclosed segment to the end of the file. A last chunk
    # that is not whole it reads in part, and says so here.
    status = TdmsFile.read_metadata(str(source)).file_status
    return status.incomplete_final_segment and all(
        channel.read_length == channel.expected_length for channel in (status.channel_statuses or {}).values())


class _Warnings(logging.Handler):
    """Keeps the text of the warnings logged while it is attached."""

    LIMIT = 5   # a file of many segments can warn once per segment

    def __init__(self):
        super().__init__(logging.WARNING)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
        except Exception:       # as every handler: a bad log call must not break the read
            self.handleError(record)
            return
        if text not in self.texts and len(self.texts) < self.LIMIT:
            self.texts.append(text)


@contextmanager
def _reader_warnings():
    """Collect what the TDMS reader warns about while the block runs."""
    handler = _Warnings()
    logger = logging.getLogger(READER_LOGGER)
    logger.addHandler(handler)
    try:
        yield handler.texts
    finally:
        logger.removeHandler(handler)


def _base_row(candidate: Candidate) -> dict:
    """The columns of a `files` row that do not depend on the file's content."""
    return {
        "path": candidate.path,
        "run": candidate.run,
        "name": PurePosixPath(candidate.path).name,
        "size_bytes": candidate.size_bytes,
        "mtime": candidate.mtime,
        "processed_at": datetime.now(timezone.utc),
        "worker_version": __version__,
        "from_copy": False,
    }


def process_file(cfg: Config, candidate: Candidate, kept: KeptCopy | None = None) -> list[Record]:
    """Read one file and return every record about it, `files` row first
    and its `compression` row last.

    The file is read once and converted to FLAC; every number in the
    records is computed from the samples decoded from that copy on the disk,
    after they were found equal to the samples read, bit for bit
    (_round_trip). A file of which no such copy can be made gets no numbers
    (_no_copy_records).

    `kept` is what the store holds of a file processed again with the size
    and modification time stored (Store.kept_copy). Its records are then
    computed from its kept copy alone, as a read of the raw file would give
    them, and the raw file is not opened, if the copy can stand in for it
    (_kept_samples). Otherwise the raw file is read as for a new file; a
    copy that is not what its row describes is removed once that read has
    succeeded, so that the copy is made anew.

    A file that cannot be read or analysed still gets a `files` row, with
    `error` set, quality 'bad' and a bad 'readable' check. Only a broken
    installation (codec not found), running out of memory or a read that
    failed for the share (SHARE_ERRORS) raises.

    `error` is set for what may pass (a share that cannot be read, a clock
    that is ahead): the loop looks at such a file again. What is in the file
    for good gives bad checks and no error.
    """
    # Outside the try: a missing codec is our problem, not the file's.
    codec = compress.load_codec(cfg.compression.pipeline_repo)
    source = Path(cfg.archive.root) / candidate.path
    base = _base_row(candidate)
    stale = None    # a kept copy that is not what its row describes
    if kept is not None:
        decoded, why, stale = _kept_samples(cfg, codec, candidate, kept, base["processed_at"])
        if decoded is not None:
            return _with_numbers(cfg, {**base, "from_copy": True}, decoded, kept.compression,
                                 None, kept.read_note)
        log.warning("the FLAC copy of %s is not used, so the raw file is read: %s", candidate.path, why)
    try:
        # The only read of the samples.
        with _without_index(source) as link, _reader_warnings() as warned:
            samples, props, group, channel = codec.read_tdms(link)
            # nptdms warns about a last segment that was never closed, once
            # and for certain. If it warned about nothing else, and nothing
            # is missing from that segment, the read was clean.
            unclosed = len(warned) == 1 and _unclosed_and_whole(link)
    except MemoryError:
        raise
    except codec.CodecUnsupported as exc:
        reason = f"{type(exc).__name__}: {exc}"
        # The reader says the same of a file in which it finds no channel at
        # all (empty, or cut inside its header). That one is unreadable.
        with _without_index(source) as link:
            channels = _channel_count(link)
        if channels == 0:
            return _error_records(base, reason)
        return _error_records(base, reason, retry=False)
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in SHARE_ERRORS:
            raise  # the share or the network, not the file; the loop decides
        return _error_records(base, f"{type(exc).__name__}: {exc}")
    if stale is not None:
        # Only now: a copy that cannot be read may be sound, and while the
        # raw file cannot be read either it is the only copy of the samples.
        log.warning("the FLAC copy of %s is not what its row describes: %s", candidate.path, _remove(stale))
    read_problem = "the reader warned: " + "; ".join(warned) if warned and not unclosed else None
    read_note = UNCLOSED_NOTE.format(samples.size) if unclosed else None
    try:
        copy_row, decoded = _round_trip(cfg, codec, candidate, samples, props, group, channel,
                                        read_problem, base["processed_at"])
    except MemoryError:
        raise  # may say nothing about the file; the loop decides (see Daemon)
    except Exception as exc:
        # _round_trip reports what goes wrong with a file in its row, so
        # this is a fault of ours; the error brings the hourly retry.
        log.exception("the FLAC copy of %s failed", candidate.path)
        return _error_records(base, f"FLAC copy failed: {type(exc).__name__}: {exc}")
    # Nothing below may see what was read from the raw file: the numbers
    # come from the copy. And the analysis needs memory of its own, so the
    # raw array goes now; only decode and compare held both arrays at once.
    del samples, props, group, channel
    if decoded is None:
        return _no_copy_records(base, copy_row, read_problem, read_note)
    return _with_numbers(cfg, base, decoded, copy_row, read_problem, read_note)


def _with_numbers(cfg: Config, base: dict, decoded: compress.Decoded, copy_row: dict,
                  read_problem: str | None, read_note: str | None) -> list[Record]:
    """The records of a file whose samples were read back from its FLAC copy
    (`decoded`), with its compression row `copy_row` last."""
    try:
        records = _analyse(cfg, {**base, "data_xxh64": copy_row["data_xxh64"]},
                           decoded.samples, decoded.props, read_problem, read_note)
    except MemoryError:
        raise  # may say nothing about the file; the loop decides (see Daemon)
    except Exception as exc:
        log.exception("analysis of %s failed", base["path"])
        # With the compression row, so that the copy that was made stays known.
        return _error_records(base, f"analysis failed: {type(exc).__name__}: {exc}") + [("compression", copy_row)]
    return records + [("compression", copy_row)]


def _kept_samples(cfg: Config, codec, candidate: Candidate, kept: KeptCopy,
                  now: datetime) -> tuple[compress.Decoded | None, str | None, Path | None]:
    """The samples of a file processed again, read back from its kept FLAC
    copy alone (`kept`, see process_file), if the copy can stand in for the
    raw file: then a read of the raw file would give the same samples, no
    warning of the reader (a copy is kept only of a file read cleanly) and
    the same note in the 'readable' check.

    Returns (decoded, None, None) if this codec made the copy, it is where
    this worker keeps it and it is the bundle its row describes
    (compress.decode_kept), its sidecar holds the channel properties stored,
    and the rules would keep it. Otherwise (None, why, stale): `stale` is
    the copy if it is not what its row describes, else None, and a read of
    the raw file then checks the copy as it checks any (_round_trip). Only
    the sidecar names the group and the channel, so they cannot be compared;
    nothing stored depends on them.
    """
    row = kept.compression
    # Another codec may read the raw file otherwise. (A change of our own
    # reading, or of nptdms, is not seen here: such a file is read again
    # only if its copy is moved away.)
    if row["codec"] != compress.codec_id(codec):
        return None, f"it was made by codec {row['codec']}, this is {compress.codec_id(codec)}", None
    if row["flac_path"] != compress.flac_path(candidate.path):
        return None, f"it is kept as {row['flac_path']}, not where this worker keeps it", None
    if kept.read_note not in (None, UNCLOSED_NOTE.format(kept.n_samples)):
        return None, f"its 'readable' check says {kept.read_note!r}, which this worker does not write", None
    flac = Path(cfg.compression.output_root) / row["flac_path"]
    try:
        decoded = compress.decode_kept(codec, flac, row, kept.n_samples)
        same_props = clean(_json_props(decoded.props)) == kept.props
        not_kept = _not_kept(cfg, candidate.size_bytes, decoded.props, decoded.samples.size, None, now)
    except MemoryError:
        raise
    except compress.CopyMismatch as exc:
        return None, str(exc), flac
    except Exception as exc:     # a fault of ours: the raw file gives the right numbers
        log.exception("reading the FLAC copy of %s failed", candidate.path)
        return None, f"{type(exc).__name__}: {exc}", None
    if not same_props:
        # The numbers use the sidecar's. Stored props differ as well in the
        # words of an older worker, or where PostgreSQL gives a very large
        # number back as an integer; so a read of the raw file decides.
        return None, "the channel properties in its sidecar differ from the stored ones", None
    if not_kept:
        return None, f"a read of the raw file would not keep it: {not_kept}", None
    return decoded, None, None


def _round_trip(cfg: Config, codec, candidate: Candidate, samples: np.ndarray, props: dict,
                group: str, channel: str, read_problem: str | None,
                now: datetime) -> tuple[dict, compress.Decoded | None]:
    """The FLAC copy of one file, and the samples read back from it.

    `samples`, `props`, `group` and `channel` are what the reader returned,
    `read_problem` what it warned about, `now` the moment of processing.
    Returns the file's `compression` row and the samples decoded from the
    copy on the disk, which matched `samples` bit for bit (and whose sidecar
    describes the channel as the file does); or the row and None if no such
    copy could be made, and the file then gets no numbers.

    The copy is kept under compression.output_root if the rules allow it
    (compress.keep_problem). Otherwise, and also if keeping it fails (no
    room, an output root that cannot be written, an error, a copy that does
    not read back right), the same round trip goes through a scratch
    directory, which is deleted afterwards. Such a row says why the copy is
    not kept, as before: 'skipped' with the reason, or 'failed' if keeping
    it failed, so that the worker comes back for it (choose_pending). It has
    no flac_path and no sizes, but `exact` and `verified` are true.

    A copy that cannot be made at all (compress.flac_problem; an encode that
    is not bit-exact or that the codec refuses) is 'skipped' and not tried
    again. Any other failure of the copy in the scratch directory as well is
    'failed', and tried again after RETRY_FAILED_AFTER.

    Only MemoryError escapes.
    """
    rel = PurePosixPath(candidate.path)
    row = {**compress.new_row(candidate.path), "verified": False, "decode_s": None,
           "codec": compress.codec_id(codec)}
    problem = compress.flac_problem(props, samples.size)
    if problem:
        row["reason"] = problem
        return row, None
    try:
        data_hash = codec.data_xxh64(samples)
    except MemoryError:
        raise
    except Exception as exc:
        row.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        return row, None
    row["data_xxh64"] = data_hash
    common = {"stem": rel.stem, "original_name": rel.name, "size_bytes": candidate.size_bytes,
              "data_hash": data_hash}

    not_kept = _not_kept(cfg, candidate.size_bytes, props, samples.size, read_problem, now)
    if not_kept is None:
        dest_dir = Path(cfg.compression.output_root) / rel.parent
        kept, decoded = _copy_and_read_back(codec, samples, props, group, channel, dest_dir=dest_dir,
                                            archive_root=cfg.archive.root, room=cfg.compression,
                                            kept=True, **common)
        row.update(kept)
        if decoded is not None:
            row.update(compress.kept_fields(candidate.path, kept["flac_bytes"], kept["sidecar_bytes"],
                                            size_bytes=candidate.size_bytes, n_samples=samples.size),
                       verified=True, decode_s=decoded.decode_s)
            return row, decoded
        if kept["status"] == "skipped":
            # Not bit-exact, or a shape the codec does not take: these
            # samples can have no copy, here or anywhere else.
            return row, None
        # Failed: the row keeps saying so (and why), whatever comes next.
    else:
        row["reason"] = not_kept

    try:
        with compress.scratch_directory() as scratch:
            # Nothing is kept here, so the room and the archive are no
            # concern (the daemon checks at start-up that the temporary
            # directory is not inside the archive: compress.check_scratch_root).
            attempt, decoded = _copy_and_read_back(codec, samples, props, group, channel, dest_dir=scratch,
                                                   archive_root=None, room=None, kept=False, **common)
    except MemoryError:
        raise
    except Exception as exc:    # no scratch directory could be made, or a fault of ours
        attempt, decoded = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}, None
    row.update({key: attempt.get(key) for key in ("encoding", "bits_per_sample", "exact", "encode_s")})
    if decoded is not None:
        row.update(verified=True, decode_s=decoded.decode_s)
        return row, decoded
    # No copy at all, so no numbers. A copy that cannot be made is final;
    # anything else may pass, and 'failed' brings the worker back.
    reason = row["reason"]
    if attempt["reason"] != reason:
        reason = f"{reason}{SCRATCH_FAILED}{attempt['reason']}" if reason else attempt["reason"]
    row.update(status="skipped" if attempt["status"] == "skipped" else "failed", reason=reason)
    return row, None


def _not_kept(cfg: Config, size_bytes: int, props: dict, n_samples: int, read_problem: str | None,
              now: datetime) -> str | None:
    """Why the copy of a file is not kept under compression.output_root
    (copies off, or compress.keep_problem), or None if it is."""
    if not cfg.compression.enabled:
        return COPIES_OFF
    return compress.keep_problem(cfg.compression, size_bytes=size_bytes,
                                 time_base=checks.read_time_base(props, n_samples, now=now),
                                 read_problem=read_problem)


def _remove(flac: Path) -> str:
    """Remove a kept bundle that cannot be trusted (compress.remove_bundle),
    so that the next attempt encodes the file again; says how that went."""
    try:
        removed = compress.remove_bundle(flac)
    except OSError as exc:
        return f"it could not be removed: {type(exc).__name__}: {exc}"
    return "it was removed" if removed else "it is gone"


def _copy_and_read_back(codec, samples: np.ndarray, props: dict, group: str, channel: str, *,
                        dest_dir: Path, stem: str, original_name: str, size_bytes: int,
                        data_hash: str, archive_root: str | None, room,
                        kept: bool) -> tuple[dict, compress.Decoded | None]:
    """compress.write_bundle into `dest_dir`, then read the bundle back.

    Returns the fields of write_bundle and the samples read back, or None if
    there are none that match. A bundle that does not read back as `samples`
    (compress.decode_verified, _check_sidecar) makes the status 'failed';
    a `kept` one is then removed, sidecar first, so that nothing trusts it
    later, and the next attempt encodes the file again.
    """
    bundle = compress.write_bundle(codec, samples, props, group, channel, dest_dir=dest_dir, stem=stem,
                                   original_name=original_name, size_bytes=size_bytes,
                                   data_hash=data_hash, archive_root=archive_root, room=room)
    if bundle["status"] != "done":
        return bundle, None
    flac = dest_dir / f"{stem}.flac"
    try:
        decoded = compress.decode_verified(codec, flac, samples, data_hash)
        _check_sidecar(decoded, props, group, channel)
    except compress.CopyMismatch as exc:
        reason = f"{MISMATCH}{exc}"
        if kept:
            reason += f"; {_remove(flac)}"
        return {**bundle, "status": "failed", "reason": reason, "flac_bytes": None, "sidecar_bytes": None}, None
    return bundle, decoded


def _check_sidecar(decoded: compress.Decoded, props: dict, group: str, channel: str) -> None:
    """Raise compress.CopyMismatch unless the sidecar describes the channel
    as the file does: the same group and channel names, and the same
    properties as they are stored (files.props). The time base, the stored
    properties and so every number are taken from the sidecar. (The time
    base is read from two of the properties, at the precision kept there.)"""
    if (decoded.group, decoded.channel) != (group, channel):
        raise compress.CopyMismatch(
            f"its sidecar names group {decoded.group!r} and channel {decoded.channel!r}, "
            f"the file {group!r} and {channel!r}")
    if clean(_json_props(decoded.props)) != clean(_json_props(props)):
        raise compress.CopyMismatch("the channel properties in its sidecar differ from the file's")


def _analyse(cfg: Config, base: dict, samples: np.ndarray, props: dict,
             read_problem: str | None = None, read_note: str | None = None) -> list[Record]:
    """The records of a file whose samples are at hand, `files` row first:
    files, checks, chunks, modes, band_power, spectra, spectra_low,
    spectra_fine, spectrogram and detected_lines.

    process_file passes the samples decoded from the file's FLAC copy and
    the channel properties of its sidecar, and adds the compression row
    itself.
    """
    path = base["path"]
    time_base = checks.read_time_base(props, samples.size, now=base["processed_at"])
    # Without a complete time base nothing can be placed in time, so only the
    # whole-file statistics are computed and t_start stays NULL.
    levitation = cfg.levitation_at(time_base.t_start) if time_base.ok else None
    modes = levitation.modes if levitation else ()
    m = metrics.compute(samples,
                        time_base.fs_hz if time_base.ok else None,
                        time_base.t_start if time_base.ok else None,
                        dataclasses.replace(cfg.metrics, modes=modes))
    results = checks.run(time_base, m, cfg.checks, modes, read_problem, read_note)

    duration = m.n_samples * time_base.increment_s if time_base.increment_s else None
    files_row = {
        **base,
        # Both or neither: a file is placed in time only by a usable time base.
        "t_start": time_base.t_start if time_base.ok else None,
        "t_end": (checks.end_time(time_base.t_start, time_base.increment_s, m.n_samples)
                  if time_base.ok else None),
        "fs_hz": time_base.fs_hz,
        "n_samples": m.n_samples,
        "duration_s": duration,
        "mean": m.mean, "std": m.std, "rms": m.rms, "min": m.min, "max": m.max,
        "n_levels": m.n_levels, "adc_step": m.adc_step, "effective_bits": m.effective_bits,
        "n_nonfinite": m.n_nonfinite, "trailing_zeros": m.trailing_zeros,
        "quality": checks.worst(results),
        "levitation": levitation.name if levitation else None,
        "filled_at": levitation.filled_at if levitation else None,
        "props": _json_props(props),
        # Data that end after the present are no fault of the file's alone:
        # the clock they were judged by may be the wrong one, and time
        # passes. The error makes the loop look again (RETRY_FAILED_AFTER).
        "error": f"time_base: {time_base.problem}" if time_base.ahead_of_clock else None,
    }
    records: list[Record] = [("files", files_row)]
    records += [("checks", {"path": path, **dataclasses.asdict(c)}) for c in results]
    records += [("chunks", {"path": path, **row}) for row in m.chunks]
    records += [("modes", {"path": path, **row}) for row in m.modes]
    records += [("band_power", {"path": path, **row}) for row in m.bands]
    if m.spectrum_freq_hz:
        records.append(("spectra", {"path": path, "freq_hz": m.spectrum_freq_hz, "psd": m.spectrum_psd}))
    if m.spectrum_low_psd:
        records.append(("spectra_low", {"path": path, "df_hz": m.spectrum_low_df_hz, "psd": m.spectrum_low_psd}))
    records += [("spectra_fine", {"path": path, **row}) for row in m.fine]
    records += [("spectrogram", {"path": path, **row}) for row in m.spectrogram]
    records += [("detected_lines", {"path": path, **row}) for row in m.lines]
    return records


# -- the loop ---------------------------------------------------------------------

@contextmanager
def stop_on_signals(stop: threading.Event):
    """While active, SIGTERM and SIGINT set `stop` instead of killing us."""
    def handler(signum, frame):
        # First, so that a log call that fails cannot lose the request.
        stop.set()
        log.info("received %s, stopping after the files in progress", signal.Signals(signum).name)

    previous = {s: signal.signal(s, handler) for s in STOP_SIGNALS}
    try:
        yield
    finally:
        for s, old in previous.items():
            signal.signal(s, old)


def _child(sender, cfg: Config, candidate: Candidate, kept: KeptCopy | None = None) -> None:
    """What a child process does: one file, one answer, exit.

    The answer is (records, None), or (None, reason) if process_file raised.
    """
    # Children ignore the stop signals (systemd and Ctrl-C send them to the
    # whole group). The parent alone decides: it starts no new file and waits
    # for the files in progress, so no half-written bundle is left behind.
    for s in STOP_SIGNALS:
        signal.signal(s, signal.SIG_IGN)
    # The parent started us with these signals blocked (see _start); now that
    # they are ignored, the block is no longer needed.
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOP_SIGNALS)
    try:
        answer = (process_file(cfg, candidate, kept), None)
    except Exception as exc:
        log.exception("processing %s failed", candidate.path)
        answer = (None, f"{type(exc).__name__}: {exc}")
    sender.send(answer)


def _start(process) -> None:
    """Start a child so that a stop signal cannot kill it while it starts.

    A new child takes a moment to reach the lines in _child that ignore the
    stop signals. A signal to the whole group in that moment would kill it,
    and the parent would see a broken pipe or a dead child instead of a clean
    stop. So the signals are blocked while the child is created: the child
    inherits the block, and a signal that arrives meanwhile waits. (CPython
    starts its own resource tracker the same way, bpo-33613.)

    In the parent a signal that waited is handled as soon as the block is
    lifted here. If the handler is Python's own for Ctrl-C (nobody called
    stop_on_signals), that raises KeyboardInterrupt out of this function
    although the child is running; the caller must still wait for the child.
    """
    # The first start() in a process also starts multiprocessing's resource
    # tracker, and Python 3.11 unblocks SIGINT and SIGTERM after doing that,
    # whatever was blocked before: the child would be created without the
    # block. So the tracker is started first, outside the block.
    resource_tracker.ensure_running()
    old = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    try:
        process.start()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _collect(receiver, process) -> tuple[list[Record] | None, str | None]:
    """Take the answer of a child that has finished, and see the child out.

    Returns (records, None), or (None, reason) if there are no records:
    process_file raised, or the child died without an answer (killed by the
    kernel because memory ran out, or crashed inside a C library).
    """
    try:
        records, reason = receiver.recv()
    except (EOFError, OSError):
        records, reason = None, None  # the pipe was closed without an answer
    receiver.close()
    # The child has nothing left to do but exit. It ignores SIGTERM, so if it
    # does not go by itself only SIGKILL ends it. (Waiting without a limit for
    # a child that ignores SIGTERM is how a daemon hangs for ever.)
    process.join(CHILD_EXIT_S)
    if process.is_alive():
        process.kill()
        process.join()
    if records is None and reason is None:
        code = process.exitcode
        reason = (f"worker process died (signal {-code}); out of memory?" if code < 0
                  else f"worker process exited with code {code} and no result")
    return records, reason


def _kill(receiver, process) -> None:
    """See out a child that has not answered in time (worker.file_timeout_s).
    SIGKILL, because it ignores SIGTERM (see _child)."""
    process.kill()
    process.join()
    receiver.close()


def _seconds_until(moment: float) -> float | None:
    """Seconds from now to `moment`, a time.monotonic() value; at least 0,
    and for math.inf None, which is "no limit" to connection.wait and to
    Connection.poll."""
    return None if moment == math.inf else max(0.0, moment - time.monotonic())


def choose_pending(candidates: list[Candidate], known: dict[str, Known], now: datetime,
                   reprocess_all: bool = False, done: frozenset[str] | set[str] = frozenset(),
                   copies_paused: bool = False) -> list[Candidate]:
    """The files to process in this pass, in this order.

    `known` is what the store holds (Store.known).

    1. Files that were never stored or have changed, newest first. They are
       the data being taken now, which the shift and the "no new file" alert
       wait for; they must not queue behind a backlog of old files.
    2. Files stored by another worker version or with the modes of another
       levitation (Known.moved) and, with `reprocess_all`, all other files;
       newest first.
    3. Files whose stored result is a failure older than RETRY_FAILED_AFTER:
       the one that has waited longest first, and no more than
       RETRIES_PER_PASS of them.

    "Newest" goes by modification time. `done` holds the paths that a run
    of several passes (`poldq once`) has stored so far: neither rule 2 nor
    rule 3 brings one of them back within that run.

    `copies_paused` says that no FLAC copy can be written at present (the
    output disk is nearly full, see Daemon.run_pass). Rule 3 then leaves out
    the files of which only the copy failed. Reading such a file again, all
    240 MB of it, would end at the same refusal; and every new file adds one
    more to them. They get their turn once there is room.
    """
    new, again, retries = [], [], []
    for candidate in candidates:
        stored = known.get(candidate.path)
        if stored is None or (stored.size_bytes, stored.mtime) != (candidate.size_bytes, candidate.mtime):
            new.append(candidate)
        elif candidate.path in done:
            continue
        elif reprocess_all or stored.moved or stored.worker_version != __version__:
            again.append(candidate)
        elif stored.failed and now - stored.processed_at > RETRY_FAILED_AFTER:
            if not (copies_paused and stored.only_copy_failed):
                retries.append(candidate)
    for group in (new, again):
        group.sort(key=lambda candidate: (candidate.mtime, candidate.path), reverse=True)
    retries.sort(key=lambda candidate: known[candidate.path].processed_at)
    return new + again + retries[:RETRIES_PER_PASS]


class PassResult(NamedTuple):
    """What one pass did with the files that were pending."""

    stored: int     # results stored
    given_up: int   # stored as failed, after giving nothing twice in a row (see Daemon._without_result)
    failed: int     # nothing stored; they are still pending
    left: int       # not started: the time was up, or a stop was requested
    from_copy: int  # of those stored, the ones computed from their kept FLAC copy alone


def _stored(n: int, from_copy: int) -> str:
    """'3 stored', and how many of them came from their kept FLAC copies
    alone, if any did: '3 stored (2 from their FLAC copies)'."""
    return f"{n} stored ({from_copy} from their FLAC copies)" if from_copy else f"{n} stored"


def _brief(text: str, limit: int = 200) -> str:
    """The first line of a text, cut to `limit` characters: an error message
    in a form that fits the heartbeat."""
    line = text.strip().split("\n", 1)[0]
    return line if len(line) <= limit else line[:limit - 3] + "..."


def startup_checks(cfg: Config) -> None:
    """Fail early, with a clear message, on a configuration that cannot work."""
    compress.load_codec(cfg.compression.pipeline_repo)  # read_tdms comes from it
    if cfg.compression.enabled:
        compress.check_output_root(cfg.archive.root, cfg.compression.output_root)
    # Copies that are not kept are made in the temporary directory, also
    # while compression is off.
    compress.check_scratch_root(cfg.archive.root)


class Daemon:
    """The scan / process / store loop."""

    def __init__(self, cfg: Config, store: Store, stop: threading.Event | None = None):
        self.cfg = cfg
        self.store = store
        self.stop = stop or threading.Event()
        self._last_path: str | None = None
        # path -> how many times in a row nothing could be stored for the
        # file (see _without_result)
        self._no_result: dict[str, int] = {}
        # Why no FLAC copy can be written, as found at the last scan and
        # again at the end of the pass; None if copies can be written (see
        # _output_disk_full)
        self._copies_paused: str | None = None

    def beat(self, n_pending: int | None, message: str, ok: bool = True) -> None:
        self.store.heartbeat({
            "worker": WORKER_NAME,
            "at": datetime.now(timezone.utc),
            "version": __version__,
            "last_path": self._last_path,
            "n_pending": n_pending,
            "message": message,
            "ok": ok,
        })

    def beat_failed_pass(self, exc: BaseException) -> None:
        """Report a pass that failed as a whole: the only heartbeat with
        ok = false. Grafana alerts on it. Never raises."""
        try:
            self.beat(None, f"{PASS_FAILED}{type(exc).__name__}: {exc}", ok=False)
        except Exception:
            log.warning("could not write the heartbeat either")

    def _output_disk_full(self) -> str | None:
        """Why no FLAC copy can be written at present (compress.nearly_full);
        None if copies can be written, or are switched off."""
        compression = self.cfg.compression
        if not compression.enabled:
            return None
        try:
            return compress.nearly_full(compression)
        except OSError as exc:
            # Nobody can tell. Then no file is held back: the copy of each
            # file meets the same problem and names it in the file's row.
            log.warning("cannot measure the free space under compression.output_root (%s): %s",
                        compression.output_root, exc)
            return None

    def _with_note(self, message: str) -> str:
        """`message`, and after it the note that copies are paused, if they are."""
        if self._copies_paused is None:
            return message
        return f"{message}; {COPIES_PAUSED}{self._copies_paused}"

    def _without_result(self, candidate: Candidate, reason: str) -> list[Record] | None:
        """What to store for a file whose results could not be stored: its
        child process gave no records, or the database refused them.

        The first time: nothing (None). The cause may have nothing to do with
        the file (something else used the memory, somebody killed the
        process), so the file stays pending and is tried again. From the
        second time in a row on: an error row, so that the file shows up in
        Grafana instead of being tried on every pass for ever.
        """
        count = self._no_result.get(candidate.path, 0) + 1
        # The count is cleared only by a result. A file that is stored here
        # and looked at again after RETRY_FAILED_AFTER then costs one dead
        # process per retry, not two.
        self._no_result[candidate.path] = count
        if count < 2:
            log.warning("nothing stored for %s (%s); it will be tried again", candidate.path, reason)
            return None
        log.error("nothing stored for %s, %d times in a row (%s); recording it as failed",
                  candidate.path, count, reason)
        return _error_records(_base_row(candidate), reason)

    def _kept_copy(self, candidate: Candidate) -> KeptCopy | None:
        """What the store holds of the kept FLAC copy of a file that may be
        processed from it (Store.kept_copy). A lookup that fails other than
        for a lost database gives None: the raw file is read, as before."""
        try:
            return self.store.kept_copy(candidate.path, candidate.size_bytes, candidate.mtime)
        except StoreUnavailable:
            raise
        except Exception:
            log.exception("could not look up the FLAC copy of %s; its raw file is read", candidate.path)
            return None

    def _write(self, candidate: Candidate, records: list[Record]) -> str | None:
        """Store the rows of one file. Returns None, or why they are not stored."""
        try:
            self.store.write_file(records)
        except StoreUnavailable:
            raise  # no database: no point in processing more files
        except Exception as exc:
            # The database refused this file's rows. Keep going with the
            # other files.
            log.exception("the database refused the rows of %s", candidate.path)
            return f"database refused the rows: {type(exc).__name__}: {exc}"
        return None

    def _finish(self, candidate: Candidate, records: list[Record] | None,
                reason: str | None) -> tuple[bool, str | None]:
        """Store what the child process of one file gave (see _collect).

        Returns (rows were written, why the results are not stored):
        (True, None) when the results are stored; (True, reason) when only a
        row saying what went wrong is; (False, reason) when nothing is, and
        the file is still pending.
        """
        root = self.cfg.archive.root
        if records is not None:
            if records[0][1].get("error") and not scan.unchanged(root, candidate):
                # The file vanished or changed while being read (for example
                # the archive mount dropped). That is no verdict on the file;
                # the next scan looks at it again.
                log.warning("%s changed or vanished while being read; not stored", candidate.path)
                return False, "the file changed or vanished while being read"
            reason = self._write(candidate, records)
            if reason is None:
                self._no_result.pop(candidate.path, None)
                return True, None
        failure = self._without_result(candidate, reason)
        # Unchanged: a file that is gone gets no row to say that it failed.
        written = (failure is not None and scan.unchanged(root, candidate)
                   and self._write(candidate, failure) is None)
        return written, reason

    def prepare_store(self) -> None:
        """What the store needs before the first pass: the spectrogram band
        grid, and the levitations and modes of the configuration."""
        self.store.replace_bands(metrics.band_rows(self.cfg.metrics))
        self.store.seed(self.cfg.timeline())

    def run_pass(self, reprocess_all: bool = False, done: set[str] | None = None) -> PassResult:
        """One pass over the archive: scan, then process what is pending.

        No new file is started once RESCAN_AFTER has passed since the scan;
        `left` in the result says how many files that leaves for the next
        pass. `reprocess_all` and `done` are those of choose_pending; the
        path of every file this pass stores is added to `done`.
        """
        # Checked on every pass, not only at start-up: if the codec checkout
        # goes away the installation is broken, and that must fail the pass
        # here instead of failing every file in its child.
        startup_checks(self.cfg)
        compress.remove_stale_scratch()
        candidates = scan.scan(self.cfg.archive)
        # The levitations and modes as they are now (edited on the website,
        # filled in by earlier files), for the files started from now on.
        cfg = self.cfg.with_timeline(self.store.levitations())
        # Asked here, before any file is read: a file of which only the copy
        # is missing would be read in full only to be refused again.
        self._copies_paused = self._output_disk_full()
        pending = choose_pending(candidates, self.store.known(), datetime.now(timezone.utc),
                                 reprocess_all, frozenset() if done is None else done,
                                 copies_paused=self._copies_paused is not None)
        found = self._with_note(f"scan: {len(candidates)} files, {len(pending)} to process")
        log.info("%s", found)
        self.beat(len(pending), found)
        if not pending:
            return PassResult(0, 0, 0, 0, 0)

        deadline = time.monotonic() + RESCAN_AFTER.total_seconds()
        # A child that has not answered this many seconds after its start is
        # killed (0 = never): a read that hangs on a network share that has
        # stalled would otherwise stall the worker for ever.
        limit = self.cfg.worker.file_timeout_s
        stored = given_up = failed = started = from_copy = 0
        todo = iter(pending)
        # pipe we read the answer from -> (child process, its file, when it is
        # killed if it has not answered: a time.monotonic() value, or math.inf)
        running: dict = {}
        # "spawn" gives every child a fresh interpreter: nothing (database
        # connection, signal handlers, the pipes of other children) is
        # inherited by accident.
        spawn = multiprocessing.get_context("spawn")
        try:
            while True:
                # At most `jobs` files are in flight, so a stop request only
                # has to wait for those. When the time is up no more are
                # started; but every pass starts one, or a pass could end
                # without having done anything.
                while (len(running) < self.cfg.worker.jobs and not self.stop.is_set()
                       and (started == 0 or time.monotonic() < deadline)):
                    candidate = next(todo, None)
                    if candidate is None:
                        break
                    started += 1
                    kept = self._kept_copy(candidate)
                    receiver, sender = spawn.Pipe(duplex=False)
                    process = spawn.Process(target=_child, args=(sender, cfg, candidate, kept))
                    try:
                        _start(process)
                    finally:
                        # In a finally, because _start can raise after the
                        # child has begun to run (Ctrl-C, see there), and
                        # a running child must be on the list or nobody
                        # waits for it.
                        # Now only the child holds the sending end, so the
                        # pipe closes when the child ends, however it ends.
                        # That is what wakes us up below if the child is
                        # killed.
                        sender.close()
                        if process.pid is None:     # it never started
                            receiver.close()
                        else:
                            kill_at = time.monotonic() + limit if limit else math.inf
                            running[receiver] = (process, candidate, kill_at)
                if not running:
                    break
                # Wait until a child answers or ends, or the time of the first
                # one is up.
                first = min(kill_at for _, _, kill_at in running.values())
                ready = connection.wait(list(running), _seconds_until(first))
                late = [receiver for receiver, (_, _, kill_at) in running.items()
                        if receiver not in ready and time.monotonic() >= kill_at]
                for receiver in ready + late:
                    process, candidate, _ = running.pop(receiver)
                    # Asked again, so that a child that answered at the last
                    # moment (while the files before it were stored) is
                    # collected and not killed.
                    if receiver.poll():
                        records, reason = _collect(receiver, process)
                    else:
                        _kill(receiver, process)
                        records, reason = None, (f"no result within {limit} s (worker.file_timeout_s); "
                                                 "its process was killed")
                    written, reason = self._finish(candidate, records, reason)
                    if written and done is not None:
                        done.add(candidate.path)
                    if reason is None:
                        stored += 1
                        self._last_path = candidate.path
                        files = records[0][1]
                        source = " from its FLAC copy" if files.get("from_copy") else ""
                        from_copy += bool(source)
                        log.info("stored %s%s: quality %s", candidate.path, source, files["quality"])
                        message = f"stored {candidate.path}{source}"
                        # Its lines may have filled in frequencies (store.auto_f0).
                        cfg = self.cfg.with_timeline(self.store.levitations())
                    else:
                        if written:
                            given_up += 1
                        else:
                            failed += 1
                        message = f"not stored {candidate.path}: {_brief(reason)}"
                    # After every file, stored or not: a pass in which
                    # nothing can be stored must not look like a dead worker.
                    self.beat(len(pending) - stored - given_up, message)
        finally:
            # Children are still running here only if the pass is being given
            # up (database unreachable, Ctrl-C). Wait for them, as a stop
            # request does, but only until their time is up; the bundles they
            # finish are found again by the next pass.
            for receiver, (process, _, kill_at) in running.items():
                if receiver.poll(_seconds_until(kill_at)):
                    _collect(receiver, process)
                else:
                    _kill(receiver, process)
        left = len(pending) - started
        if left and not self.stop.is_set():
            log.info("%d files are left for the next pass, which begins with a new scan", left)
        return PassResult(stored, given_up, failed, left, from_copy)

    def run_once(self, reprocess_all: bool = False) -> tuple[int, int]:
        """`poldq once`: process what is pending, then return.

        Returns (files stored, files that could not be processed or stored).
        Pass follows pass while files are left over, each with a new scan,
        so that new files are not kept waiting by a long run (`--all`). A
        file that gave nothing gets a second attempt in a last pass; without
        it the file would keep its old rows, and nothing would mark it for
        the daemon to try again.
        """
        done: set[str] = set()      # every file once, however many passes it takes
        stored = given_up = from_copy = 0
        second_attempt = False
        try:
            self.prepare_store()
            while True:
                last = self.run_pass(reprocess_all, done)
                stored += last.stored
                given_up += last.given_up
                from_copy += last.from_copy
                if self.stop.is_set():
                    break
                if last.left:
                    # Go on only if this pass got somewhere, or files that
                    # fail every time would keep the run going for ever.
                    if not (last.stored or last.given_up):
                        break
                elif last.failed and not second_attempt:
                    second_attempt = True
                else:
                    break
            failed = given_up + last.failed
            message = f"pass done: {_stored(stored, from_copy)}, {failed} failed"
            # Asked again: the disk may have filled, or been cleared, since the scan.
            self._copies_paused = self._output_disk_full()
            self.beat(last.failed + last.left, self._with_note(message))
            log.info("%s", message)
        except Exception as exc:
            # The caller gets the error; the heartbeat row must not go on
            # saying that all is well.
            self.beat_failed_pass(exc)
            raise
        return stored, failed

    def run_forever(self) -> None:
        """`poldq run`: pass after pass until `stop` is set."""
        self.prepare_store()
        interval = self.cfg.worker.scan_interval_s
        ok = True       # how the last pass went; `stopped` must not change it
        while not self.stop.is_set():
            left = 0
            try:
                last = self.run_pass()
                left = last.left
                if not left:
                    # Asked again: the disk may have filled, or been cleared, since the scan.
                    self._copies_paused = self._output_disk_full()
                    self.beat(last.failed, self._with_note(
                        f"idle; last pass: {_stored(last.stored, last.from_copy)}, "
                        f"{last.given_up + last.failed} failed"))
                ok = True
            except Exception as exc:
                # Database away, archive not mounted: neither is cured by
                # exiting. Say so and try again later.
                log.exception("pass failed; next attempt in %d s", interval)
                self.beat_failed_pass(exc)
                ok = False
            if not left:    # with files left over the next pass follows at once
                self.stop.wait(interval)
        try:
            # A stop cures nothing: after a failed pass the row stays not ok,
            # or stopping the worker would end the alert.
            self.beat(None, "stopped", ok=ok)
        except Exception:
            log.warning("could not write the final heartbeat")
