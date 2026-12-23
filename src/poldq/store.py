"""Where records go: PostgreSQL, or JSON lines (`poldq file`; the tests also run the Daemon on it).

A record is a pair (table name, row), where row is a dictionary keyed by the
column names of schema.sql. Both stores accept the same records.

TABLES below is the list of columns this code writes. The INSERT statements
are built from it, and tests/test_schema.py compares it with schema.sql, so a
column renamed in one place and not the other fails a test, not production.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources

import numpy as np

from .config import DEFAULT_LEVITATION, Levitation, Mode

log = logging.getLogger(__name__)

Record = tuple[str, dict]

TABLES: dict[str, tuple[str, ...]] = {
    "files": (
        "path", "run", "name", "size_bytes", "mtime",
        "t_start", "t_end", "fs_hz", "n_samples", "duration_s",
        "mean", "std", "rms", "min", "max",
        "n_levels", "adc_step", "effective_bits", "n_nonfinite", "trailing_zeros",
        "quality", "props", "error", "processed_at", "worker_version", "data_xxh64",
        "levitation", "filled_at", "from_copy",
    ),
    "checks": ("path", "name", "quality", "value", "detail"),
    "chunks": ("path", "t", "rms", "p2p", "kurtosis",
               "min", "max", "max_step_v", "n_jumps", "flat_s", "pt_power_v2"),
    "modes": ("path", "t", "mode", "freq_hz", "psd_peak", "snr_db", "line_power_v2",
              "noise_v2_hz", "drive_v2_per_s", "step_noise_v2_per_s"),
    "band_power": ("path", "t", "f_lo", "f_hi", "power_v2"),
    "spectra": ("path", "freq_hz", "psd"),
    "spectra_low": ("path", "df_hz", "psd"),
    "spectra_fine": ("path", "hz", "f_hz", "df_hz", "stretches", "db"),
    "spectrogram": ("path", "t", "psd_db"),
    "compression": (
        "path", "status", "reason", "encoding", "bits_per_sample",
        "flac_bytes", "sidecar_bytes", "ratio", "bits_on_disk",
        "exact", "data_xxh64", "encode_s", "flac_path", "at",
        "verified", "decode_s", "codec",
    ),
    "detected_lines": ("path", "rank", "f_hz", "snr_db"),
    "spectrogram_bands": ("band", "f_lo", "f_hi"),
    "levitations": ("name", "since", "note", "updated_by", "filled_at"),
    "mode_settings": (
        "levitation", "name", "f0_hz", "half_width_hz", "check_snr", "source", "updated_at", "updated_by",
        "conv_per_v", "modal_mass", "q",
    ),
    "heartbeat": ("worker", "at", "version", "last_path", "n_pending", "message", "ok"),
}

# The tables holding the rows of one file. `files` comes first; every other
# one references files(path) ON DELETE CASCADE, so deleting the files row
# removes all rows of that file.
FILE_TABLES = ("files", "checks", "chunks", "modes", "band_power", "spectra", "spectra_low", "spectra_fine",
               "spectrogram", "compression", "detected_lines")

# Columns that are single precision in schema.sql, with their SQL type.
# PostgreSQL REJECTS a double that is too small or too large for a `real`
# (for example a PSD of 1e-60) instead of rounding it, and one such value
# would fail the whole file. So these are rounded to single precision here.
REAL_COLUMNS = {
    ("files", "effective_bits"): "real",
    ("spectra", "freq_hz"): "real[]",
    ("spectra", "psd"): "real[]",
    ("spectra_low", "psd"): "real[]",
    ("spectrogram", "psd_db"): "real[]",
    ("spectrogram_bands", "f_lo"): "real",
    ("spectrogram_bands", "f_hi"): "real",
}
# The SQL type of each column that needs a cast in an INSERT.
CASTS = {**REAL_COLUMNS, ("spectra_fine", "db"): "smallint[]"}


def clean(value):
    """Make a value safe for PostgreSQL and JSON.

    numpy scalars and arrays become Python values, NaN and infinity become
    None (also inside lists and dictionaries), and NUL characters, which
    PostgreSQL text and jsonb cannot hold, are removed (also from the keys
    of dictionaries). A time without a time zone is refused: PostgreSQL
    would silently read it in the session's zone.
    """
    if isinstance(value, np.ndarray):
        value = value.tolist()
    elif isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime) and value.tzinfo is None:
        raise ValueError(f"time without a time zone: {value!r}")
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {clean(str(k)): clean(v) for k, v in value.items()}
    return value


def _to_real(value):
    """Round a cleaned number (or list of numbers) to single precision."""
    if isinstance(value, list):
        return [_to_real(v) for v in value]
    if value is None:
        return None
    with np.errstate(over="ignore"):
        rounded = float(np.float32(value))
    # Too large for single precision becomes infinity, hence NULL; too small
    # becomes 0.
    return rounded if math.isfinite(rounded) else None


def prepare(table: str, row: dict) -> dict:
    """A complete, clean row: every column of the table, in order.

    Columns missing from `row` become None. A key that is not a column of
    the table is an error.
    """
    columns = TABLES[table]
    unknown = set(row) - set(columns)
    if unknown:
        raise ValueError(f"table {table} has no column(s) {sorted(unknown)}")
    out = {}
    for column in columns:
        value = clean(row.get(column))
        if (table, column) in REAL_COLUMNS:
            value = _to_real(value)
        out[column] = value
    return out


def file_path(records: list[Record]) -> str:
    """The path all records of one file share. Raises if they do not."""
    paths = [row["path"] for table, row in records if table == "files"]
    if len(paths) != 1:
        raise ValueError(f"expected exactly one files row, found {len(paths)}")
    for table, row in records:
        if table not in FILE_TABLES or row.get("path") != paths[0]:
            raise ValueError(f"record for table {table} does not belong to file {paths[0]}")
    return paths[0]


def seed_rows(levitations: tuple[Levitation, ...], now: datetime) -> list[dict]:
    """Rows for table `mode_settings` from the configuration: a mode with a
    frequency is 'manual', one without is 'auto' (the worker fills it in)."""
    return [{"levitation": levitation.name, "name": m.name, "f0_hz": m.f0_hz, "half_width_hz": m.half_width_hz,
             "check_snr": m.check_snr, "source": "auto" if m.f0_hz is None else "manual",
             "updated_at": now, "updated_by": "config",
             "conv_per_v": m.conv_per_v, "modal_mass": m.modal_mass, "q": m.q}
            for levitation in levitations for m in levitation.modes]


# The values of a mode that the configuration gives.
SEEDED_VALUES = ("f0_hz", "half_width_hz", "check_snr", "conv_per_v", "modal_mass", "q")


def _report_seed(levitations: tuple[Levitation, ...], seeded: list[Levitation], edited: list[tuple]) -> None:
    """Warn, in one line each, about what of the configuration Store.seed did
    not apply, and about the edited modes it removed. `edited` are the rows
    of EDITED_SQL, read before the seed changed anything."""
    left_out = [l for l in levitations if l not in seeded]
    if left_out:
        log.warning("not applied, because another levitation has the name: %s. A levitation is the one that "
                    "begins at its since: give it the since of that one, or another name",
                    ", ".join(f"levitation {l.name} since {l.since.isoformat()}" for l in left_out))
    listed = {l.since for l in levitations}
    configured = {(l.since, m.name): (l.name, m) for l in seeded for m in l.modes}
    lost, kept = [], []
    for levitation, name, *values, who, since, owner in edited:
        values = dict(zip(SEEDED_VALUES, values))
        if owner == "config" and since not in listed:
            lost.append(f"{levitation}/{name} by {who}: " + ", ".join(f"{c} {v}" for c, v in values.items()))
        elif (since, name) in configured:
            levitation, mode = configured[since, name]
            differ = [f"{c} {getattr(mode, c)} (in use: {values[c]})" for c in SEEDED_VALUES
                      if getattr(mode, c) is not None and getattr(mode, c) != values[c]]
            if differ:
                kept.append(f"{levitation}/{name} by {who}: " + ", ".join(differ))
    if lost:
        log.warning("levitations that the configuration no longer lists are removed with their modes; these "
                    "were edited on the website: %s", "; ".join(lost))
    if kept:
        log.warning("configured values not applied, because a person edited the mode on the website: %s",
                    "; ".join(kept))


def _name_order(name: str) -> tuple:
    """Sort key of a mode name: numbers in it count as numbers, so that
    mode9 comes before mode10."""
    parts = re.split(r"(\d+)", name)
    return [int(part) if i % 2 else part for i, part in enumerate(parts)], name


def auto_f0(settings: list[tuple], lines: list[float]) -> dict[str, float]:
    """The frequencies to give the 'auto' modes that have none.

    `settings` are rows (name, f0_hz, half_width_hz, source) of table
    `mode_settings`, `lines` the detected lines of one file, strongest
    first. One line per such mode is taken, strongest first, each one that
    no other mode tracks: whose window (line +/- half width) does not
    overlap the window of a mode with a frequency or of a line taken before.
    The half width of a line taken is the largest of those modes, so that it
    fits whichever of them it goes to. In name order (mode9 before mode10)
    the modes get the lines from the lowest frequency up, as modes are
    numbered. Returns {name: f0_hz}; a mode with no line left is not in it.
    """
    empty = sorted((row for row in settings if row[3] == "auto" and row[1] is None),
                   key=lambda row: _name_order(row[0]))
    half = max((row[2] for row in empty), default=0.0)
    windows = [(f0, other_half) for _, f0, other_half, _ in settings if f0 is not None]
    taken: list[float] = []
    for line in lines:
        if len(taken) < len(empty) and all(abs(line - f0) >= half + other_half for f0, other_half in windows):
            windows.append((line, half))
            taken.append(line)
    return {row[0]: line for row, line in zip(empty, sorted(taken))}


class StoreUnavailable(Exception):
    """The store cannot be reached at all (as opposed to: it refused one
    row). The worker gives up the current pass and tries again later."""


@dataclass(frozen=True)
class Known:
    """What the store holds about one processed file, as far as the worker
    needs it to decide whether the file must be processed again."""

    size_bytes: int
    mtime: datetime
    worker_version: str
    processed_at: datetime
    # True if the file could not be read or analysed (files.error is set) or
    # its compression failed (compression.status = 'failed').
    failed: bool
    # True if keeping the FLAC copy is all that failed: the file has its
    # numbers (compression.verified), files.error is not set and
    # compression.status = 'failed'. Such a file is worth another look only
    # while a copy can be written (see worker.choose_pending).
    only_copy_failed: bool
    # True if the file now belongs to another levitation than the one whose
    # modes were looked for in it: a levitation was added, or its time changed.
    moved: bool = False


@dataclass(frozen=True)
class KeptCopy:
    """What the store holds about a file whose numbers came from its kept
    FLAC copy: enough to compute them again from that copy alone, and to
    check that it is the copy they came from (worker._kept_samples)."""

    n_samples: int
    props: dict                 # files.props, as stored
    read_note: str | None       # the detail of its 'readable' check, which is good
    compression: dict           # its compression row, every column, as stored


class Store:
    """The interface both stores implement."""

    def known(self) -> dict[str, Known]:
        """{path: Known} of every stored file."""
        raise NotImplementedError

    def kept_copy(self, path: str, size_bytes: int, mtime: datetime) -> KeptCopy | None:
        """What the store holds of file `path` if it was stored with this size
        and modification time and its numbers came from its kept FLAC copy
        (KEPT_COPY_SQL); else None."""
        raise NotImplementedError

    def write_file(self, records: list[Record]) -> None:
        """Replace all rows of one file with these records."""
        raise NotImplementedError

    def heartbeat(self, row: dict) -> None:
        """Insert or update the heartbeat row of one worker."""
        raise NotImplementedError

    def replace_bands(self, rows: list[dict]) -> None:
        """Replace the whole content of table `spectrogram_bands`."""
        raise NotImplementedError

    def seed(self, levitations: tuple[Levitation, ...]) -> None:
        """Bring the levitations and modes of the configuration into the
        store. Never changes a mode that somebody edited on the website, nor
        a frequency the worker found where the configuration gives none."""
        raise NotImplementedError

    def levitations(self) -> tuple[Levitation, ...]:
        """Every levitation in order of time, with its modes in name order."""
        raise NotImplementedError

    def close(self) -> None:
        pass


# -- JSON lines ----------------------------------------------------------------

def _json_default(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    raise TypeError(f"cannot write {type(value).__name__} as JSON")


class JsonlStore(Store):
    """Writes each record as one line: {"table": ..., "row": {...}}.

    `out` is an open text stream. Nothing is read back; known() remembers
    only what this object wrote. The levitations are those of the
    configuration (seed), and no frequency is ever filled in. `poldq file` uses
    write_file alone; the other methods let the tests run the Daemon on it.
    """

    def __init__(self, out):
        self._out = out
        self._known: dict[str, Known] = {}
        self._kept: dict[str, KeptCopy | None] = {}
        self._levitations: tuple[Levitation, ...] = ()

    def _write(self, table: str, row: dict) -> None:
        line = json.dumps({"table": table, "row": prepare(table, row)},
                          default=_json_default, allow_nan=False)
        self._out.write(line + "\n")

    def known(self):
        return dict(self._known)

    def write_file(self, records):
        path = file_path(records)
        for table, row in records:
            self._write(table, row)
        self._out.flush()
        # The same facts PostgresStore.known() reads back with KNOWN_SQL.
        files = next(row for table, row in records if table == "files")
        compression = next((row for table, row in records if table == "compression"), {})
        error = files.get("error") is not None
        copy_failed = compression.get("status") == "failed"
        self._known[path] = Known(files["size_bytes"], files["mtime"], files["worker_version"],
                                  files["processed_at"], failed=error or copy_failed,
                                  only_copy_failed=copy_failed and not error
                                  and bool(compression.get("verified")))
        self._kept[path] = _kept_copy(records)

    def kept_copy(self, path, size_bytes, mtime):
        known = self._known.get(path)
        if known is None or (known.size_bytes, known.mtime) != (size_bytes, mtime):
            return None
        return self._kept[path]

    def heartbeat(self, row):
        self._write("heartbeat", row)
        self._out.flush()

    def replace_bands(self, rows):
        for row in rows:
            self._write("spectrogram_bands", row)
        self._out.flush()

    def seed(self, levitations):
        self._levitations = levitations

    def levitations(self):
        return self._levitations


def _kept_copy(records: list[Record]) -> KeptCopy | None:
    """The KeptCopy of one file's records, by the rule of KEPT_COPY_SQL."""
    files = prepare("files", next(row for table, row in records if table == "files"))
    copy = prepare("compression", next((row for table, row in records if table == "compression"), {}))
    readable = next((row for table, row in records if table == "checks" and row["name"] == "readable"), {})
    if not (files["error"] is None and readable.get("quality") == "good" and copy["status"] == "done"
            and copy["verified"] and copy["exact"] and copy["flac_path"] is not None
            and copy["data_xxh64"] is not None and copy["data_xxh64"] == files["data_xxh64"]):
        return None
    return KeptCopy(files["n_samples"], files["props"], readable["detail"], copy)


# -- PostgreSQL ------------------------------------------------------------------

def insert_sql(table: str) -> str:
    """INSERT statement for one row of a table, with psycopg placeholders."""
    columns = TABLES[table]
    # The explicit cast spares PostgreSQL from guessing the type of a list
    # that is empty or all NULL.
    values = ", ".join(f"%s::{CASTS[table, c]}" if (table, c) in CASTS else "%s" for c in columns)
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({values})"


def upsert_sql(table: str, key: str) -> str:
    """INSERT, or UPDATE of every other column when the key already exists."""
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in TABLES[table] if c != key)
    return f"{insert_sql(table)} ON CONFLICT ({key}) DO UPDATE SET {updates}"


DELETE_FILE_SQL = "DELETE FROM files WHERE path = %s"
DELETE_BANDS_SQL = "DELETE FROM spectrogram_bands"
# One row per stored file, in the order of the fields of Known. The flags
# are never NULL: a file without a compression row has not failed to compress.
# A file has moved if it was measured with the modes of another levitation
# than the one its start lies in (config.Config.levitation_at is the same
# rule), or with its modes from before a fill.
KNOWN_SQL = (
    "SELECT f.path, f.size_bytes, f.mtime, f.worker_version, f.processed_at, "
    "(f.error IS NOT NULL OR coalesce(c.status = 'failed', false)) AS failed, "
    "(f.error IS NULL AND coalesce(c.status = 'failed' AND c.verified, false)) AS only_copy_failed, "
    "(f.t_start IS NOT NULL AND (f.levitation, f.filled_at) IS DISTINCT FROM (SELECT (l.name, l.filled_at) "
    "FROM levitations l WHERE l.since <= f.t_start ORDER BY l.since DESC LIMIT 1)) AS moved "
    "FROM files f LEFT JOIN compression c ON c.path = f.path")
# What Store.kept_copy reads: the facts of a file whose numbers came from its
# kept FLAC copy, a bundle that was read back and matched, while the file has
# the size and modification time stored. Its 'readable' check is good: a copy
# is kept only of a file read cleanly (compress.keep_problem). A file whose
# analysis failed has no numbers, and so nothing to check a copy against.
KEPT_COPY_SQL = (
    "SELECT f.n_samples, f.props, r.detail, " + ", ".join(f"c.{column}" for column in TABLES["compression"])
    + " FROM files f JOIN compression c ON c.path = f.path"
    " JOIN checks r ON r.path = f.path AND r.name = 'readable'"
    " WHERE f.path = %s AND f.size_bytes = %s AND f.mtime = %s AND f.error IS NULL AND r.quality = 'good'"
    " AND c.status = 'done' AND c.verified AND c.exact AND c.flac_path IS NOT NULL"
    " AND c.data_xxh64 = f.data_xxh64")


# The modes a person edited, with the time and owner of their levitation:
# Store.seed leaves them alone and says so.
EDITED_SQL = (f"SELECT s.levitation, s.name, {', '.join(f's.{c}' for c in SEEDED_VALUES)}, s.updated_by, l.since, "
              "l.updated_by FROM mode_settings s JOIN levitations l ON l.name = s.levitation "
              "WHERE s.updated_by NOT IN ('config', 'poldq')")
# A levitation is the one at its time. The configuration's that it no longer
# lists go, with their modes ('default' is always listed).
DROP_LEVITATIONS_SQL = "DELETE FROM levitations WHERE updated_by = 'config' AND since <> ALL (%s)"
# The row at the configured time, whoever began it, takes the configured name
# (its modes follow), unless another levitation has that name.
SEED_LEVITATION_SQL = (
    "INSERT INTO levitations (name, since, note, updated_by) SELECT %(name)s, %(since)s, %(note)s, 'config' "
    "WHERE NOT EXISTS (SELECT FROM levitations WHERE name = %(name)s AND since <> %(since)s) "
    "ON CONFLICT (since) DO UPDATE SET name = EXCLUDED.name, note = EXCLUDED.note, updated_by = EXCLUDED.updated_by "
    "WHERE (levitations.name, levitations.note, levitations.updated_by) "
    "IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.note, EXCLUDED.updated_by)")
# What the configuration sets in a mode. It wins over the worker's rows too,
# but a frequency the worker found (source 'auto') stays where it gives none.
_SEEDED = {c: f"EXCLUDED.{c}" for c in (*SEEDED_VALUES, "source")}
_SEEDED["f0_hz"] = "coalesce(EXCLUDED.f0_hz, CASE WHEN mode_settings.source = 'auto' THEN mode_settings.f0_hz END)"
SEED_MODE_SQL = (
    f"{insert_sql('mode_settings')} ON CONFLICT (levitation, name) DO UPDATE SET "
    + ", ".join(f"{c} = {value}" for c, value in _SEEDED.items())
    + ", updated_at = EXCLUDED.updated_at, updated_by = EXCLUDED.updated_by"
    + " WHERE mode_settings.updated_by IN ('config', 'poldq') AND ("
    + ", ".join(f"mode_settings.{c}" for c in _SEEDED) + ") IS DISTINCT FROM (" + ", ".join(_SEEDED.values()) + ")")
# A levitation whose configuration lists modes has those, and the ones a person edited.
DROP_MODES_SQL = ("DELETE FROM mode_settings WHERE levitation = %s AND updated_by IN ('config', 'poldq') "
                  "AND name <> ALL (%s)")
# A levitation begun on the website has no modes yet: it gets the names of the
# one before it, without frequencies, and the worker looks for them.
NEW_MODES_SQL = (
    "INSERT INTO mode_settings (levitation, name, half_width_hz, updated_by) "
    "SELECT l.name, s.name, s.half_width_hz, 'poldq' FROM levitations l "
    "JOIN mode_settings s ON s.levitation = (SELECT b.name FROM levitations b "
    "WHERE b.since < l.since AND EXISTS (SELECT FROM mode_settings WHERE levitation = b.name) "
    "ORDER BY b.since DESC LIMIT 1) "
    "WHERE NOT EXISTS (SELECT FROM mode_settings WHERE levitation = l.name)")
LEVITATIONS_SQL = "SELECT name, since, note, filled_at FROM levitations ORDER BY since"
MODE_SETTINGS_SQL = ("SELECT levitation, name, f0_hz, half_width_hz, check_snr, conv_per_v, modal_mass, q, source "
                     "FROM mode_settings ORDER BY levitation, name")
# The condition repeats the rule of auto_f0, so that a row changed on the
# website meanwhile is left alone.
FILL_MODE_SQL = ("UPDATE mode_settings SET f0_hz = %s, updated_at = now(), updated_by = 'poldq' "
                 "WHERE levitation = %s AND name = %s AND source = 'auto' AND f0_hz IS NULL")
FILLED_SQL = "UPDATE levitations SET filled_at = now() WHERE name = %s"
STATUS_HEARTBEAT_SQL = (
    "SELECT worker, version, extract(epoch FROM now() - at) AS age_s, n_pending, last_path, message, ok "
    "FROM heartbeat ORDER BY worker")
# A file without a start time is in no timeline; its own quality counts.
STATUS_VERDICTS_SQL = ("SELECT coalesce(t.verdict, f.quality) AS verdict, count(*) FROM files f "
                       "LEFT JOIN file_timeline t USING (path) GROUP BY 1 ORDER BY 1")
STATUS_UNREADABLE_SQL = "SELECT count(*) FROM unreadable_files"


class PostgresStore(Store):
    """Writes to PostgreSQL with psycopg 3.

    Every public method is one transaction. If the connection is lost the
    transaction is retried on a new connection after a growing pause; this
    is safe because every write here replaces rows and can be repeated.
    When the retries are used up, StoreUnavailable is raised. Any other
    database error (for example a value PostgreSQL rejects) is raised as it
    is and concerns only the rows of that call.
    """

    ATTEMPTS = 5

    def __init__(self, dsn: str, sleep=time.sleep):
        # `sleep` is replaceable so that the daemon can make the pauses end
        # early when it is asked to stop.
        self._dsn = dsn
        self._sleep = sleep
        self._conn = None

    def _connection(self):
        import psycopg

        if self._conn is None or self._conn.closed:
            # autocommit: no transaction stays open between our explicit ones.
            self._conn = psycopg.connect(self._dsn, autocommit=True)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _run(self, work):
        """Call work(cursor) inside one transaction and return its result."""
        import psycopg

        delay = 1.0
        for attempt in range(1, self.ATTEMPTS + 1):
            try:
                conn = self._connection()
                with conn.transaction(), conn.cursor() as cur:
                    return work(cur)
            except psycopg.OperationalError as exc:
                self.close()
                if attempt == self.ATTEMPTS:
                    raise StoreUnavailable(f"database unreachable: {str(exc).strip()}") from exc
                log.warning("database problem (%s); attempt %d of %d, retrying in %.0f s",
                            str(exc).strip(), attempt, self.ATTEMPTS, delay)
                self._sleep(delay)
                delay *= 2

    @staticmethod
    def _params(table: str, row: dict) -> tuple:
        """The values of one row in column order, in the form psycopg needs."""
        from psycopg.types.json import Jsonb

        # A dictionary is always destined for a jsonb column (files.props).
        return tuple(Jsonb(v) if isinstance(v, dict) else v
                     for v in prepare(table, row).values())

    def init_schema(self) -> None:
        """Apply schema.sql. Every statement in it can be re-run."""
        schema = resources.files("poldq").joinpath("schema.sql").read_text()
        # prepare=False: a string holding many statements cannot be prepared.
        self._run(lambda cur: cur.execute(schema, prepare=False))

    def known(self):
        def work(cur):
            cur.execute(KNOWN_SQL)
            return {path: Known(*facts) for path, *facts in cur.fetchall()}
        return self._run(work)

    def kept_copy(self, path, size_bytes, mtime):
        def work(cur):
            cur.execute(KEPT_COPY_SQL, (path, size_bytes, mtime))
            return cur.fetchone()
        row = self._run(work)
        if row is None:
            return None
        n_samples, props, read_note, *compression = row
        return KeptCopy(n_samples, props, read_note, dict(zip(TABLES["compression"], compression)))

    def write_file(self, records):
        """Replace all rows of one file, then give its detected lines to the
        'auto' modes without a frequency (auto_f0), in one transaction."""
        path = file_path(records)
        params: dict[str, list[tuple]] = {}
        for table, row in records:
            params.setdefault(table, []).append(self._params(table, row))
        detected = sorted((row for table, row in records if table == "detected_lines"),
                          key=lambda row: row["rank"])
        lines = [row["f_hz"] for row in detected]
        levitation = next(row for table, row in records if table == "files").get("levitation")

        def work(cur):
            # Deleting the files row removes every row of this file (cascade).
            cur.execute(DELETE_FILE_SQL, (path,))
            for table in FILE_TABLES:
                if table in params:
                    cur.executemany(insert_sql(table), params[table])
            if not lines or levitation is None:
                return {}
            cur.execute(MODE_SETTINGS_SQL)
            settings = [(name, f0, half, source) for of, name, f0, half, *_, source in cur.fetchall()
                        if of == levitation]
            filled = {}
            for name, f0 in auto_f0(settings, lines).items():
                cur.execute(FILL_MODE_SQL, (f0, levitation, name))
                if cur.rowcount == 1:       # 0: the row was changed on the website meanwhile
                    filled[name] = f0
            if filled:
                cur.execute(FILLED_SQL, (levitation,))
            return filled
        for name, f0 in self._run(work).items():
            log.info("levitation %s, mode %s: f0_hz set to %.4f, a free line of %s",
                     levitation, name, f0, path)

    def heartbeat(self, row):
        params = self._params("heartbeat", row)
        self._run(lambda cur: cur.execute(upsert_sql("heartbeat", "worker"), params))

    def replace_bands(self, rows):
        params = [self._params("spectrogram_bands", row) for row in rows]

        def work(cur):
            cur.execute(DELETE_BANDS_SQL)
            cur.executemany(insert_sql("spectrogram_bands"), params)
        self._run(work)

    def seed(self, levitations):
        """Store.seed, with a warning for what of the configuration is not
        applied, and for the edited modes of a levitation it removes."""
        now = datetime.now(timezone.utc)
        rows = [{"name": l.name, "since": l.since, "note": l.note}
                for l in levitations if l.name != DEFAULT_LEVITATION]

        def work(cur):
            cur.execute(EDITED_SQL)
            edited = cur.fetchall()
            cur.execute(DROP_LEVITATIONS_SQL, ([l.since for l in levitations],))
            cur.executemany(SEED_LEVITATION_SQL, rows)
            cur.execute(LEVITATIONS_SQL)
            there = {(name, since) for name, since, *_ in cur.fetchall()}
            seeded = [l for l in levitations if (l.name, l.since) in there]
            cur.executemany(SEED_MODE_SQL, [self._params("mode_settings", row) for row in seed_rows(seeded, now)])
            cur.executemany(DROP_MODES_SQL, [(l.name, [m.name for m in l.modes]) for l in seeded if l.modes])
            return edited, seeded
        edited, seeded = self._run(work)
        _report_seed(levitations, seeded, edited)

    def levitations(self):
        def work(cur):
            cur.execute(NEW_MODES_SQL)
            # filled_at before the modes: a fill in between then has the
            # files measured once more, instead of never.
            cur.execute(LEVITATIONS_SQL)
            levitations = cur.fetchall()
            cur.execute(MODE_SETTINGS_SQL)
            modes: dict[str, list[Mode]] = {}
            for levitation, *mode, _ in cur.fetchall():
                modes.setdefault(levitation, []).append(Mode(*mode))
            return tuple(Levitation(name, since, note, tuple(modes.get(name, ())), filled_at)
                         for name, since, note, filled_at in levitations)
        return self._run(work)

    def status(self) -> dict:
        """What `poldq status` prints: heartbeats and file counts by verdict."""
        def work(cur):
            cur.execute(STATUS_HEARTBEAT_SQL)
            names = [d.name for d in cur.description]
            heartbeats = [dict(zip(names, r)) for r in cur.fetchall()]
            cur.execute(STATUS_VERDICTS_SQL)
            verdicts = dict(cur.fetchall())
            cur.execute(STATUS_UNREADABLE_SQL)
            unreadable = cur.fetchone()[0]
            return {"heartbeats": heartbeats, "verdicts": verdicts, "unreadable": unreadable}
        return self._run(work)
