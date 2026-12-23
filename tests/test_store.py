import io
import json
import math
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import psycopg
import pytest
from psycopg.types.json import Jsonb

from poldq import store
from poldq.config import BEGINNING, Levitation, Mode
from poldq.store import JsonlStore, KeptCopy, Known, PostgresStore

T0 = datetime(2026, 4, 1, 8, 0, 0, 250000, tzinfo=timezone.utc)
PATH = "Run01_2026_April/TDMS_20260401_100000.tdms"


def records():
    """A small but complete set of records for one file, with awkward values."""
    return [
        ("files", {"path": PATH, "run": "Run01_2026_April", "name": "TDMS_20260401_100000.tdms",
                   "size_bytes": np.int64(240_000_292), "mtime": T0, "t_start": T0,
                   "fs_hz": np.float64(5000.0), "mean": float("nan"), "effective_bits": 11.2,
                   "quality": "good", "props": {"wf_increment": np.float64(2e-4), "bad": float("inf"),
                                                "text": "a\x00b"},
                   "processed_at": T0, "worker_version": "0.1.0"}),
        ("checks", {"path": PATH, "name": "readable", "quality": "good", "value": None, "detail": None}),
        ("chunks", {"path": PATH, "t": T0, "rms": 0.1, "p2p": 0.5, "kurtosis": float("-inf")}),
        ("spectra", {"path": PATH, "freq_hz": np.array([0.1, 0.2]), "psd": [1e-60, 1e60]}),
        ("spectrogram", {"path": PATH, "t": T0, "psd_db": [-80.5, None, float("nan")]}),
    ]


# -- cleaning ------------------------------------------------------------------------

def test_clean():
    assert store.clean(np.float64(1.5)) == 1.5 and type(store.clean(np.float64(1.5))) is float
    assert type(store.clean(np.int64(3))) is int
    assert store.clean(np.bool_(True)) is True
    assert store.clean(float("nan")) is None and store.clean(np.float32("inf")) is None
    assert store.clean(np.array([1.0, np.nan, -np.inf])) == [1.0, None, None]
    assert store.clean((1, [2.0, float("nan")])) == [1, [2.0, None]]
    assert store.clean({"a": {"b": float("nan")}, 1: "x\x00y"}) == {"a": {"b": None}, "1": "xy"}
    # jsonb takes a NUL in a key no more than in a value
    assert store.clean({"k\x00ey": [{"in\x00ner": np.float64("inf")}]}) == {"key": [{"inner": None}]}
    assert store.clean(T0) is T0 and store.clean(None) is None and store.clean("ok") == "ok"
    with pytest.raises(ValueError, match="without a time zone"):
        store.clean({"t": datetime(2026, 4, 1, 8, 0, 0)})


def test_prepare_fills_orders_and_rejects():
    row = store.prepare("chunks", {"t": T0, "path": PATH, "rms": np.float64(0.25)})
    assert list(row) == list(store.TABLES["chunks"])
    assert row == {"path": PATH, "t": T0, "rms": 0.25, "p2p": None, "kurtosis": None, "min": None, "max": None,
                   "max_step_v": None, "n_jumps": None, "flat_s": None, "pt_power_v2": None}
    with pytest.raises(ValueError, match="no column"):
        store.prepare("chunks", {"path": PATH, "rmss": 1.0})


def test_single_precision_columns_cannot_overflow_or_underflow():
    # PostgreSQL raises an error for a double that does not fit a `real`.
    row = store.prepare("spectra", {"path": PATH, "freq_hz": [0.1], "psd": [1e-60, 1e60, 2.5, None]})
    assert row["psd"] == [0.0, None, 2.5, None]
    assert row["freq_hz"] == [float(np.float32(0.1))]
    assert store.prepare("files", {"effective_bits": 11.2})["effective_bits"] == float(np.float32(11.2))
    # double precision columns are left alone
    assert store.prepare("modes", {"freq_hz": 0.1, "psd_peak": 1e-60}) == {
        "path": None, "t": None, "mode": None, "freq_hz": 0.1, "psd_peak": 1e-60, "snr_db": None,
        "line_power_v2": None, "noise_v2_hz": None, "drive_v2_per_s": None, "step_noise_v2_per_s": None}


def test_file_path_checks_that_records_belong_together():
    assert store.file_path(records()) == PATH
    with pytest.raises(ValueError, match="exactly one files row"):
        store.file_path(records()[1:])
    with pytest.raises(ValueError, match="does not belong"):
        store.file_path(records() + [("chunks", {"path": "other", "t": T0})])
    with pytest.raises(ValueError, match="does not belong"):
        store.file_path(records() + [("heartbeat", {"worker": "w", "path": PATH})])


# -- JSON lines ----------------------------------------------------------------------

def test_jsonl_format(schema):
    out = io.StringIO()
    JsonlStore(out).write_file(records())
    lines = out.getvalue().splitlines()
    assert len(lines) == len(records())
    parsed = [json.loads(line) for line in lines]          # every line is valid JSON
    for obj in parsed:
        assert set(obj) == {"table", "row"}
        # exactly the columns of schema.sql, missing values null
        assert set(obj["row"]) == set(schema.tables[obj["table"]])
    files = parsed[0]["row"]
    assert parsed[0]["table"] == "files"
    assert files["mtime"] == "2026-04-01T08:00:00.250000+00:00"      # ISO 8601, UTC
    assert datetime.fromisoformat(files["t_start"]) == T0
    assert files["size_bytes"] == 240_000_292 and files["mean"] is None and files["t_end"] is None
    assert files["props"] == {"wf_increment": 2e-4, "bad": None, "text": "ab"}
    assert parsed[2]["row"]["kurtosis"] is None
    assert parsed[3]["row"]["freq_hz"] == [float(np.float32(0.1)), float(np.float32(0.2))]
    assert parsed[3]["row"]["psd"] == [0.0, None]
    assert parsed[4]["row"]["psd_db"] == [-80.5, None, None]
    assert "NaN" not in out.getvalue() and "Infinity" not in out.getvalue()


def test_jsonl_times_are_written_in_utc():
    out = io.StringIO()
    cest = timezone(timedelta(hours=2))
    JsonlStore(out).heartbeat({"worker": "w", "at": T0.astimezone(cest), "version": "1"})
    assert json.loads(out.getvalue())["row"]["at"] == "2026-04-01T08:00:00.250000+00:00"


def test_jsonl_store_remembers_what_it_wrote():
    s = JsonlStore(io.StringIO())
    assert s.known() == {}
    s.write_file(records())
    assert s.known() == {PATH: Known(240_000_292, T0, "0.1.0", processed_at=T0, failed=False,
                                     only_copy_failed=False)}


def test_jsonl_store_remembers_failures_as_known_sql_defines_them():
    # failed = files.error is set, or compression.status is 'failed'
    # only_copy_failed = files.error is not set, compression.status is 'failed',
    # and the numbers are there (compression.verified)
    def known_after(error, compression_status, verified=True):
        files = {**records()[0][1], "error": error}
        rows = [("files", files)]
        if compression_status:
            rows.append(("compression", {"path": PATH, "status": compression_status, "at": T0,
                                         "verified": verified}))
        s = JsonlStore(io.StringIO())
        s.write_file(rows)
        known = s.known()[PATH]
        return known.failed, known.only_copy_failed

    assert known_after(None, None) == (False, False)
    assert known_after(None, "done") == (False, False)
    assert known_after(None, "skipped") == (False, False)
    assert known_after(None, "failed") == (True, True)
    assert known_after(None, "failed", verified=False) == (True, False)      # no numbers either
    assert known_after("ValueError: not a TDMS file", None) == (True, False)
    # Not only the copy: the file must be read again whether or not a copy can be written.
    assert known_after("ValueError: not a TDMS file", "failed") == (True, False)
    assert "(f.error IS NOT NULL OR coalesce(c.status = 'failed', false)) AS failed," in store.KNOWN_SQL
    assert "(f.error IS NULL AND coalesce(c.status = 'failed' AND c.verified, false)) AS only_copy_failed, " in store.KNOWN_SQL


def kept_records(files=(), readable=(), compression=()) -> list:
    """The records of a file whose numbers came from its kept FLAC copy,
    with changes to its files row, its 'readable' check and its compression
    row; None in place of the changes of a check or a compression row leaves
    that row out."""
    rows = [("files", {**records()[0][1], "n_samples": 10, "data_xxh64": "0123456789abcdef", **dict(files)})]
    if readable is not None:
        rows.append(("checks", {"path": PATH, "name": "readable", "quality": "good", "value": None,
                                "detail": "the last segment was never closed", **dict(readable)}))
    if compression is not None:
        rows.append(("compression", {"path": PATH, "status": "done", "encoding": "indexed", "bits_per_sample": 16,
                                     "flac_bytes": 7, "sidecar_bytes": 3, "exact": True,
                                     "data_xxh64": "0123456789abcdef", "at": T0, "verified": True,
                                     "flac_path": "Run01_2026_April/TDMS_20260401_100000.flac",
                                     "codec": "polonaise-flac 2", **dict(compression)}))
    return rows


def test_jsonl_store_gives_a_kept_copy_as_kept_copy_sql_defines_it():
    def kept_copy(*args, size_bytes=240_000_292, mtime=T0):
        s = JsonlStore(io.StringIO())
        s.write_file(kept_records(*args))
        return s.kept_copy(PATH, size_bytes, mtime)

    kept = kept_copy()
    assert kept == KeptCopy(10, {"wf_increment": 2e-4, "bad": None, "text": "ab"}, "the last segment was never closed",
                            store.prepare("compression", kept_records()[2][1]))
    assert list(kept.compression) == list(store.TABLES["compression"])     # every column, cleaned as stored
    assert kept_copy({}, {"detail": None}).read_note is None
    # Not with another size or time: the raw file has changed.
    assert kept_copy(size_bytes=240_000_293) is None and kept_copy(mtime=T0 + timedelta(microseconds=1)) is None
    for not_kept in [({"error": "time_base: ahead"},), ({}, {"quality": "bad"}), ({}, None),
                     ({}, {}, {"status": "skipped"}), ({}, {}, {"status": "failed"}), ({}, {}, {"verified": False}),
                     ({}, {}, {"verified": None}), ({}, {}, {"exact": False}), ({}, {}, {"flac_path": None}),
                     ({}, {}, {"data_xxh64": "fedcba9876543210"}), ({"data_xxh64": None}, {}, {"data_xxh64": None}),
                     ({}, {}, None)]:
        assert kept_copy(*not_kept) is None, not_kept
    # The file read again with the same size and time, and now in error: the
    # store holds the new rows only, and no kept copy.
    s = JsonlStore(io.StringIO())
    s.write_file(kept_records())
    assert s.kept_copy(PATH, 240_000_292, T0) == kept
    s.write_file(kept_records({"error": "time_base: ahead"}, {"quality": "bad"}, None))
    assert s.kept_copy(PATH, 240_000_292, T0) is None
    assert "AND c.data_xxh64 = f.data_xxh64" in store.KEPT_COPY_SQL
    assert " f.error IS NULL AND r.quality = 'good' AND c.status = 'done' AND c.verified AND c.exact AND " \
           "c.flac_path IS NOT NULL " in store.KEPT_COPY_SQL


def test_jsonl_other_tables():
    out = io.StringIO()
    s = JsonlStore(out)
    s.heartbeat({"worker": "poldq", "at": T0, "version": "0.1.0", "n_pending": 3, "ok": False})
    s.replace_bands([{"band": 1, "f_lo": 1.0, "f_hi": 1.5}, {"band": 2, "f_lo": 1.5, "f_hi": 2.25}])
    parsed = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [obj["table"] for obj in parsed] == ["heartbeat", "spectrogram_bands", "spectrogram_bands"]
    assert parsed[0]["row"] == {"worker": "poldq", "at": "2026-04-01T08:00:00.250000+00:00", "version": "0.1.0",
                                "last_path": None, "n_pending": 3, "message": None, "ok": False}


# -- PostgreSQL, against a fake connection ------------------------------------------------
# These tests check what PostgresStore sends and how it reacts to a lost
# connection. Whether PostgreSQL accepts it is tests/test_integration_pg.py.

class FakeConnection:
    def __init__(self, log, fail=None):
        self.log, self.fail, self.closed = log, fail, False
        self.results = []
        # The parameters of statements that find no row to change (rowcount
        # 0); every other statement changes one row.
        self.no_row = set()
        self.rowcount = -1

    @contextmanager
    def transaction(self):
        self.log.append("BEGIN")
        try:
            yield
        except BaseException:
            self.log.append("ROLLBACK")
            raise
        self.log.append("COMMIT")

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params=None, *, prepare=None):
        if self.fail:
            raise self.fail
        self.log.append(("execute", sql, params, prepare))
        self.rowcount = 0 if self.no_row and params in self.no_row else 1

    def executemany(self, sql, params):
        self.log.append(("executemany", sql, list(params)))

    def fetchall(self):
        return self.results.pop(0)

    def fetchone(self):
        return self.results.pop(0)[0]

    def close(self):
        self.closed = True


@pytest.fixture
def fake_db(monkeypatch):
    """Replaces psycopg.connect. `plan` holds, per connection attempt, None
    (works), an exception to raise from connect, or ("execute", exception)."""
    state = {"log": [], "plan": [], "connections": [], "sleeps": []}

    def connect(dsn, autocommit=False):
        assert autocommit is True
        step = state["plan"].pop(0) if state["plan"] else None
        if isinstance(step, Exception):
            raise step
        conn = FakeConnection(state["log"], fail=step[1] if step else None)
        state["connections"].append(conn)
        return conn

    monkeypatch.setattr(psycopg, "connect", connect)
    state["store"] = PostgresStore("postgresql:///test", sleep=state["sleeps"].append)
    return state


def test_write_file_replaces_all_rows_in_one_transaction(fake_db):
    shuffled = records()[::-1]                             # files row last on purpose
    fake_db["store"].write_file(shuffled)
    log = fake_db["log"]
    assert log[0] == "BEGIN" and log[-1] == "COMMIT" and log.count("BEGIN") == 1
    assert log[1] == ("execute", store.DELETE_FILE_SQL, (PATH,), None)
    inserts = log[2:-1]
    # parents first, whatever order the records came in
    assert [sql.split()[2] for _, sql, _ in inserts] == ["files", "checks", "chunks", "spectra", "spectrogram"]
    for _, sql, rows in inserts:
        table = sql.split()[2]
        assert sql == store.insert_sql(table)
        assert all(len(row) == len(store.TABLES[table]) for row in rows)


def test_values_are_adapted_for_postgres(fake_db):
    fake_db["store"].write_file(records())
    by_table = {sql.split()[2]: rows for kind, sql, rows in
                (entry for entry in fake_db["log"] if entry[0] == "executemany")}
    files = dict(zip(store.TABLES["files"], by_table["files"][0]))
    assert type(files["size_bytes"]) is int and type(files["fs_hz"]) is float
    assert files["mean"] is None                                   # NaN -> NULL
    assert isinstance(files["props"], Jsonb)                        # dict -> jsonb
    assert files["props"].obj == {"wf_increment": 2e-4, "bad": None, "text": "ab"}
    assert files["mtime"] == T0
    spectra = dict(zip(store.TABLES["spectra"], by_table["spectra"][0]))
    assert spectra["psd"] == [0.0, None] and all(type(v) is float for v in spectra["freq_hz"])
    spectrogram = dict(zip(store.TABLES["spectrogram"], by_table["spectrogram"][0]))
    assert spectrogram["psd_db"] == [-80.5, None, None]            # NaN -> NULL inside arrays
    assert not any(isinstance(v, float) and not math.isfinite(v)
                   for rows in by_table.values() for row in rows for v in row)


def test_reconnects_with_growing_pauses(fake_db):
    lost = psycopg.OperationalError("server closed the connection unexpectedly")
    fake_db["plan"] = [("execute", lost), psycopg.OperationalError("connection refused"), None]
    fake_db["store"].write_file(records())
    assert fake_db["sleeps"] == [1.0, 2.0]
    assert fake_db["connections"][0].closed                       # the broken one was dropped
    assert fake_db["log"].count("COMMIT") == 1 and fake_db["log"].count("ROLLBACK") == 1
    assert fake_db["log"][-1] == "COMMIT"


def test_gives_up_after_the_last_attempt(fake_db):
    fake_db["plan"] = [psycopg.OperationalError("connection refused")] * PostgresStore.ATTEMPTS
    with pytest.raises(store.StoreUnavailable, match="connection refused"):
        fake_db["store"].known()
    assert fake_db["sleeps"] == [1.0, 2.0, 4.0, 8.0]


def test_other_database_errors_are_not_retried(fake_db):
    fake_db["plan"] = [("execute", psycopg.errors.UndefinedTable("relation files does not exist"))]
    with pytest.raises(psycopg.errors.UndefinedTable):
        fake_db["store"].write_file(records())
    assert fake_db["sleeps"] == [] and fake_db["log"] == ["BEGIN", "ROLLBACK"]


def test_init_schema_sends_the_packaged_file_unprepared(fake_db):
    fake_db["store"].init_schema()
    # One transaction: the views are dropped and created again in it, so no
    # reader ever finds them missing.
    begin, (_, sql, params, prepare), commit = fake_db["log"]
    assert (begin, commit) == ("BEGIN", "COMMIT")
    assert "CREATE TABLE IF NOT EXISTS files" in sql
    assert "DROP VIEW IF EXISTS" in sql and "CREATE VIEW file_timeline" in sql
    # No parameters and no preparing: only then may a query hold many statements.
    assert params is None and prepare is False


def test_known_heartbeat_and_bands(fake_db):
    s = fake_db["store"]
    later = T0 + timedelta(minutes=5)
    s._connection().results.append([(PATH, 10, T0, "0.1.0", later, True, True)])
    assert s.known() == {PATH: Known(10, T0, "0.1.0", processed_at=later, failed=True,
                                     only_copy_failed=True)}
    assert fake_db["log"][1][1] == store.KNOWN_SQL
    fake_db["log"].clear()

    s.heartbeat({"worker": "poldq", "at": T0, "version": "0.1.0", "n_pending": 0, "message": "idle",
                 "ok": True})
    s.replace_bands([{"band": 1, "f_lo": 1.0, "f_hi": 1.5}])
    log = fake_db["log"]
    assert log.count("BEGIN") == log.count("COMMIT") == 2
    assert log[1][:3] == ("execute", store.upsert_sql("heartbeat", "worker"),
                          ("poldq", T0, "0.1.0", None, 0, "idle", True))
    assert "ok = EXCLUDED.ok" in log[1][1]                         # a later heartbeat replaces it
    assert log[4][:2] == ("execute", store.DELETE_BANDS_SQL)
    assert log[5] == ("executemany", store.insert_sql("spectrogram_bands"), [(1, 1.0, 1.5)])

    s.close()
    assert fake_db["connections"][0].closed


def test_kept_copy_is_one_query_by_path_size_and_time(fake_db):
    s = fake_db["store"]
    compression = tuple(f"value of {column}" for column in store.TABLES["compression"])
    s._connection().results += [[(10, {"wf_increment": 2e-4}, None, *compression)], [None]]
    assert s.kept_copy(PATH, 240_000_292, T0) == KeptCopy(10, {"wf_increment": 2e-4}, None,
                                                          dict(zip(store.TABLES["compression"], compression)))
    assert s.kept_copy(PATH, 240_000_292, T0) is None                     # no such row
    assert [entry[1:3] for entry in fake_db["log"] if entry[0] == "execute"] == [
        (store.KEPT_COPY_SQL, (PATH, 240_000_292, T0))] * 2
    assert fake_db["log"].count("BEGIN") == fake_db["log"].count("COMMIT") == 2


def test_status_gives_each_heartbeat_by_column_name(fake_db):
    s = fake_db["store"]
    conn = s._connection()
    columns = ("worker", "version", "age_s", "n_pending", "last_path", "message", "ok")
    conn.description = [SimpleNamespace(name=name) for name in columns]
    beat = ("poldq", "0.1.0", 12.4, None, None, "pass failed: ConfigError: no archive", False)
    conn.results += [[beat], [("good", 5), ("bad", 1)], [(2,)]]
    assert s.status() == {"heartbeats": [dict(zip(columns, beat))],
                          "verdicts": {"good": 5, "bad": 1}, "unreadable": 2}
    assert [entry[1] for entry in fake_db["log"] if entry[0] == "execute"] == [
        store.STATUS_HEARTBEAT_SQL, store.STATUS_VERDICTS_SQL, store.STATUS_UNREADABLE_SQL]


# -- what psycopg would put on the wire, checked against the schema's column types ---------
# No server is involved: psycopg's own adapters turn each value into bytes plus
# a PostgreSQL type, and that type must suit the column it is headed for.

def acceptable_types(column) -> set[int]:
    """Type OIDs PostgreSQL will take for a column of the schema (0 = untyped
    literal, which the server reads as the column's own type)."""
    from psycopg.postgres import types

    def oid(name):
        return types[name].oid

    scalar = {
        "text": {0, oid("text")},
        "int2": {oid("int2")},                           # in smallint[], which the statement casts
        "int4": {oid("int2"), oid("int4")},
        "int8": {oid("int2"), oid("int4"), oid("int8")},
        "float8": {oid("float8")},
        "float4": {oid("float8")},                       # the statement casts it to real
        "timestamptz": {oid("timestamptz")},             # never plain timestamp
        "bool": {oid("bool")},
        "jsonb": {oid("jsonb")},
    }[column.type]
    if column.is_array:                                  # 0: a list of None only
        return {0, *(types.get(element).array_oid for element in scalar)}
    return scalar


def assert_sendable(schema, table: str, row: dict) -> None:
    from psycopg.adapt import PyFormat, Transformer

    params = PostgresStore._params(table, row)
    transformer = Transformer()
    transformer.dump_sequence(params, [PyFormat.AUTO] * len(params))   # raises if not adaptable
    for name, value, oid in zip(store.TABLES[table], params, transformer.types):
        column = schema.tables[table][name]
        if value is not None:
            assert oid in acceptable_types(column), (table, name, value, oid)
        else:
            # The INSERT names every column, so a default does not fill in.
            assert not column.not_null, (table, name)


def test_real_records_are_sendable(schema, make_cfg, synth_archive, tmp_path):
    from poldq import scan, worker

    root, by_kind, _ = synth_archive
    garbage = tmp_path / "archive" / "Run1" / "garbage.tdms"
    garbage.parent.mkdir(parents=True)
    garbage.write_bytes(b"not a TDMS file")
    seen = set()
    for file_root, path in ((root, by_kind["good"]), (root, by_kind["constant"]),
                            (root, by_kind["trailing_zeros"]), (tmp_path / "archive", garbage)):
        cfg = make_cfg(archive={"root": str(file_root)})
        candidate, _ = scan.single_file(path, str(file_root))
        for table, row in worker.process_file(cfg, candidate):
            assert_sendable(schema, table, row)
            seen.add(table)
    assert seen == set(store.FILE_TABLES)


def test_other_rows_are_sendable(schema, make_cfg):
    from poldq import metrics, worker

    class Recording(store.Store):
        def __init__(self):
            self.rows = []

        def heartbeat(self, row):
            self.rows.append(("heartbeat", row))

    recording = Recording()
    daemon = worker.Daemon(make_cfg(), recording)
    daemon.beat(3, "scan")
    daemon.beat(None, "stopped")
    daemon.beat_failed_pass(RuntimeError("database is away"))
    assert [row["ok"] for _, row in recording.rows] == [True, True, False]
    rows = recording.rows + [("spectrogram_bands", row) for row in metrics.band_rows(daemon.cfg.metrics)]
    rows += [("mode_settings", row) for row in store.seed_rows(daemon.cfg.timeline(), T0)]
    assert {table for table, _ in rows} == {"heartbeat", "spectrogram_bands", "mode_settings"}
    for table, row in rows:
        assert_sendable(schema, table, row)


def test_assert_sendable_catches_a_time_without_zone_and_a_bare_dict(schema):
    # Guard the guard: the two mistakes this check exists for are caught.
    with pytest.raises(ValueError, match="without a time zone"):
        assert_sendable(schema, "chunks", {"path": PATH, "t": datetime(2026, 1, 1)})
    from psycopg.adapt import PyFormat, Transformer
    with pytest.raises(psycopg.ProgrammingError):
        Transformer().dump_sequence([{"a": 1}], [PyFormat.AUTO])


# -- mode settings -----------------------------------------------------------------------------

def default(*modes):
    """The levitations of a configuration that lists only [[metrics.modes]]."""
    return (Levitation("default", BEGINNING, modes=modes),)


def test_seed_rows_take_manual_with_a_frequency_and_auto_without():
    rows = store.seed_rows(default(Mode("mode1", 41.3125, 0.5, True, 1e-7, 1.0e-6, 1e6), Mode("mode4", None, 0.3, False)),
                           T0)
    assert rows == [
        {"levitation": "default", "name": "mode1", "f0_hz": 41.3125, "half_width_hz": 0.5, "check_snr": True, "source": "manual",
         "updated_at": T0, "updated_by": "config", "conv_per_v": 1e-7, "modal_mass": 1.0e-6, "q": 1e6},
        {"levitation": "default", "name": "mode4", "f0_hz": None, "half_width_hz": 0.3, "check_snr": False, "source": "auto",
         "updated_at": T0, "updated_by": "config", "conv_per_v": None, "modal_mass": None, "q": None}]


def setting(name, f0=None, half=0.5, source="auto"):
    return (name, f0, half, source)


def test_auto_f0_gives_the_strongest_free_line_in_name_order():
    settings = [setting("mode5"), setting("mode1", 41.3125, source="manual"), setting("mode4"),
                setting("mode2", 64.5, source="auto")]
    # strongest first: 41.3 is inside the window of mode1, 64.9 overlaps mode2's
    lines = [41.3, 64.9, 120.0, 150.0, 180.0]
    assert store.auto_f0(settings, lines) == {"mode4": 120.0, "mode5": 150.0}
    # mode4 took 120.0, so a line next to it is not free for mode5 either
    assert store.auto_f0(settings, [120.0, 120.8, 121.1]) == {"mode4": 120.0, "mode5": 121.1}
    # the two half widths together decide what overlaps
    wide = [setting("mode1", 100.0, half=2.0, source="manual"), setting("mode2", half=0.5)]
    assert store.auto_f0(wide, [102.4, 102.6]) == {"mode2": 102.6}


def test_auto_f0_gives_the_lowest_frequency_to_the_first_name():
    settings = [setting("mode2"), setting("mode1"), setting("mode3")]
    assert store.auto_f0(settings, [60.0, 40.0, 90.0]) == {"mode1": 40.0, "mode2": 60.0, "mode3": 90.0}
    # fewer free lines than modes: the strongest are taken, and the first names get them
    assert store.auto_f0(settings, [90.0, 60.0]) == {"mode1": 60.0, "mode2": 90.0}
    with_one = settings + [setting("mode0", 70.0, source="manual")]
    assert store.auto_f0(with_one, [90.0, 70.25, 40.0, 60.0, 30.0]) == {"mode1": 40.0, "mode2": 60.0, "mode3": 90.0}
    # a line fits the window of each mode it may go to
    mixed = [setting("mode1", half=0.5), setting("mode2", half=2.0)]
    assert store.auto_f0(mixed, [100.0, 103.0, 105.0]) == {"mode1": 100.0, "mode2": 105.0}


def test_auto_f0_takes_the_numbers_in_names_as_numbers():
    settings = [setting("mode10"), setting("mode9"), setting("mode4b"), setting("mode4a"), setting("4")]
    assert list(store.auto_f0(settings, [100.0, 200.0, 300.0, 400.0, 500.0])) == [
        "4", "mode4a", "mode4b", "mode9", "mode10"]
    assert store.auto_f0(settings, [100.0]) == {"4": 100.0}


def test_auto_f0_never_touches_manual_rows_or_rows_with_a_frequency():
    settings = [setting("mode1", source="manual"),              # manual without f0: left alone
                setting("mode2", 70.0),                         # auto with f0: keeps it (drift is tracked)
                setting("mode3")]
    assert store.auto_f0(settings, [70.1, 33.0]) == {"mode3": 33.0}
    assert store.auto_f0(settings, []) == {}
    assert store.auto_f0(settings, [70.2]) == {}                  # nothing free: stays NULL


def test_jsonl_levitations_come_from_the_configuration():
    out = io.StringIO()
    s = JsonlStore(out)
    s.seed(default(Mode("mode1"), Mode("mode2", 64.0, 0.5, True)))
    s.write_file(records() + [("detected_lines", {"path": PATH, "rank": 1, "f_hz": 33.0, "snr_db": 20.0})])
    (levitation,) = s.levitations()
    assert levitation.modes[0] == Mode("mode1")                  # no auto fill without a database
    assert out.getvalue().count('"mode_settings"') == 0


def test_seed_writes_levitations_first_and_then_their_modes(fake_db, caplog):
    s = fake_db["store"]
    s._connection().results += [[], [("default", BEGINNING, None, None), ("L2", T0, "a note", None),
                                     ("L3", T0 + timedelta(days=1), None, None)]]
    s.seed(default(Mode("mode1", 41.3125, 0.5, True)) + (Levitation("L2", T0, "a note", (Mode("mode1"),)),
                                                         Levitation("L3", T0 + timedelta(days=1))))
    begin, edited, drop, levitations, there, modes, drop_modes, commit = fake_db["log"]
    assert (begin, commit) == ("BEGIN", "COMMIT")
    assert edited[1] == store.EDITED_SQL and there[1] == store.LEVITATIONS_SQL
    # What the configuration no longer lists goes first: a name it gives again is free then.
    assert drop[1:3] == (store.DROP_LEVITATIONS_SQL, ([BEGINNING, T0, T0 + timedelta(days=1)],))
    # schema.sql makes the default levitation; only the others are written
    assert levitations[:2] == ("executemany", store.SEED_LEVITATION_SQL)
    assert [row["name"] for row in levitations[2]] == ["L2", "L3"]
    assert modes[:2] == ("executemany", store.SEED_MODE_SQL)
    assert [row[:6] + row[7:] for row in modes[2]] == [                # all but updated_at
        ("default", "mode1", 41.3125, 0.5, True, "manual", "config", None, None, None),
        ("L2", "mode1", None, 0.5, False, "auto", "config", None, None, None)]
    # A levitation without configured modes keeps those the worker gave it.
    assert drop_modes == ("executemany", store.DROP_MODES_SQL, [("default", ["mode1"]), ("L2", ["mode1"])])
    assert not caplog.records


def test_seed_names_what_it_does_not_apply_and_the_edits_it_removes(fake_db, caplog):
    before = T0 - timedelta(days=1)
    edited = [   # rows a person edited: levitation, name, the values, by, and since and owner of the levitation
        ("default", "mode1", 41.5, 0.5, True, None, None, None, "shifter", BEGINNING, "config"),
        ("default", "mode2", 64.0, 0.4, False, 1e-7, None, None, "shifter", BEGINNING, "config"),  # as configured
        ("Old", "mode1", 12.5, 0.5, False, 5e-8, 1e-6, 1e6, "shifter", before, "config"),
        ("W", "mode1", 20.0, 0.5, False, None, None, None, "shifter", before, "shifter")]    # begun on the website
    s = fake_db["store"]
    s._connection().results += [edited, [("default", BEGINNING, None, None), ("W", before, None, None)]]
    s.seed(default(Mode("mode1", 41.3125, 0.5, True, q=2e6), Mode("mode2", None, 0.4)) + (Levitation("W", T0),))
    assert [r.levelname for r in caplog.records] == ["WARNING"] * 3
    left_out, removed, kept = [r.getMessage() for r in caplog.records]
    assert left_out.startswith("not applied, because another levitation has the name: "
                               f"levitation W since {T0.isoformat()}.")
    assert removed.endswith("were edited on the website: Old/mode1 by shifter: f0_hz 12.5, half_width_hz 0.5, "
                            "check_snr False, conv_per_v 5e-08, modal_mass 1e-06, q 1000000.0")
    assert kept.endswith("edited the mode on the website: default/mode1 by shifter: f0_hz 41.3125 (in use: 41.5), "
                         "q 2000000.0 (in use: None)")


def test_levitations_are_read_with_their_modes(fake_db):
    s = fake_db["store"]
    s._connection().results += [
        [("default", BEGINNING, None, None), ("L2", T0, "a note", T0), ("L3", T0, None, None)],
        [("L2", "mode1", None, 0.5, False, None, None, None, "auto"),
         ("default", "mode1", 41.3125, 0.5, True, 1e-7, 1.0e-6, 1e6, "manual"),
         ("default", "mode4", None, 0.5, False, None, None, None, "auto")]]
    assert s.levitations() == (
        Levitation("default", BEGINNING, None, (Mode("mode1", 41.3125, 0.5, True, 1e-7, 1.0e-6, 1e6), Mode("mode4"))),
        Levitation("L2", T0, "a note", (Mode("mode1"),), T0), Levitation("L3", T0))
    assert [entry[1] for entry in fake_db["log"] if entry[0] == "execute"] == [
        store.NEW_MODES_SQL, store.LEVITATIONS_SQL, store.MODE_SETTINGS_SQL]


def in_default(rows):
    """Records whose file lies in the default levitation."""
    return [(table, {**row, "levitation": "default"} if table == "files" else row) for table, row in rows]


def test_write_file_fills_auto_modes_in_the_same_transaction(fake_db):
    s = fake_db["store"]
    lines = [("detected_lines", {"path": PATH, "rank": rank, "f_hz": f, "snr_db": 30.0 - rank})
             for rank, f in ((2, 41.3), (1, 120.0))]
    s._connection().results.append([("L2", "mode4", None, 0.5, False, None, None, "auto"),
                                    ("default", "mode1", 41.3125, 0.5, True, None, None, "manual"),
                                    ("default", "mode4", None, 0.5, False, None, None, "auto"),
                                    ("default", "mode5", None, 0.5, False, None, None, "auto")])
    s.write_file(in_default(records()) + lines)
    log = fake_db["log"]
    assert log.count("BEGIN") == 1 and log[-1] == "COMMIT"
    assert log[-4][:2] == ("execute", store.MODE_SETTINGS_SQL)
    # mode4 gets the strongest free line; 41.3 is mode1's, so mode5 stays NULL
    assert log[-3][:3] == ("execute", store.FILL_MODE_SQL, (120.0, "default", "mode4"))
    # and the files measured with the modes from before are measured again
    assert log[-2][:3] == ("execute", store.FILLED_SQL, ("default",))
    assert "source = 'auto' AND f0_hz IS NULL" in store.FILL_MODE_SQL
    assert "updated_by = 'poldq'" in store.FILL_MODE_SQL

    fake_db["log"].clear()
    s.write_file(records())                                        # no lines: mode_settings not read
    assert not any(entry[1] == store.MODE_SETTINGS_SQL for entry in fake_db["log"] if entry[0] == "execute")


def test_write_file_reports_only_the_modes_it_has_filled(fake_db, caplog):
    import logging

    s = fake_db["store"]
    conn = s._connection()
    conn.results.append([("default", "mode4", None, 0.5, False, None, None, "auto"),
                         ("default", "mode5", None, 0.5, False, None, None, "auto")])
    # mode5 was edited on the website after the settings were read: the
    # UPDATE finds no 'auto' row without f0 and changes nothing.
    conn.no_row.add((150.0, "default", "mode5"))
    lines = [("detected_lines", {"path": PATH, "rank": rank, "f_hz": f, "snr_db": 20.0})
             for rank, f in ((1, 120.0), (2, 150.0))]
    with caplog.at_level(logging.INFO, logger="poldq.store"):
        s.write_file(in_default(records()) + lines)
    fills = [entry[2] for entry in fake_db["log"] if entry[0] == "execute" and entry[1] == store.FILL_MODE_SQL]
    assert fills == [(120.0, "default", "mode4"), (150.0, "default", "mode5")]
    assert [entry[2] for entry in fake_db["log"] if entry[1] == store.FILLED_SQL] == [("default",)]
    assert [r.getMessage().split(":")[0] for r in caplog.records] == ["levitation default, mode mode4"]
