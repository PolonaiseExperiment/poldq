"""End to end against a real PostgreSQL: init-db, synth, once, then the views.

Skipped unless POLDQ_TEST_DSN is set, for example

    POLDQ_TEST_DSN='postgresql:///poldq?host=/run/postgresql' \\
        python -m pytest tests/test_integration_pg.py

Everything is created inside a schema of its own (poldq_test_<random>), which
is dropped at the end, so the real tables of that database are not touched.
The role needs the right to create a schema in the database.

The synthetic archive holds ten 20 s files in this order:

    0 good, 1 constant, 2 trailing_zeros, 3 short, 4 pause, 5 spiky, 6-9 good

plus three files that get no place in time: one of garbage that cannot be
read, and two readable ones whose clock was wrong (never set; a day ahead).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from pglast import parse_sql

from conftest import (LOGBOOK_STRIKE, LOGBOOK_WRITE, PROJECT, SYNTH_MODES_JSON, as_sent, assert_columns_exist,
                      hex_literal)
from poldq import __version__, sqlcheck, synth

DSN = os.environ.get("POLDQ_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="POLDQ_TEST_DSN is not set")

RUN = "RunIT_2026_April"
BAD = ("constant", "trailing_zeros", "short", "pause", "spiky")
GARBAGE = "TDMS_20200101_000000.tdms"
CLOCK_NOT_SET = "TDMS_20200101_000001.tdms"       # wf_start_time is LabVIEW's zero, 1904
CLOCK_AHEAD = "TDMS_20200101_000002.tdms"         # wf_start_time is tomorrow
N_FILES = 13

# The queries the assertions use. They are module constants so that
# test_queries_are_valid can check them without a database.
TIMELINE_SQL = """
    SELECT name, quality, verdict, flags, segment, gap_before_s, n_samples
    FROM file_timeline WHERE run = %s ORDER BY t_start"""
UNREADABLE_SQL = "SELECT name, error, reason FROM unreadable_files WHERE run = %s ORDER BY name"
FAILED_CHECKS_SQL = """
    SELECT f.name, c.name, c.quality FROM checks c JOIN files f USING (path)
    WHERE f.run = %s AND c.quality <> 'good' ORDER BY f.name, c.name"""
REFERENCE_SQL = """
    SELECT n_files, n_samples_mode, fs_mode, rms_ref, adc_step_ref
    FROM run_reference WHERE run = %s"""
LIVETIME_SQL = "SELECT day, n_files, live_s, good_live_s FROM livetime_daily WHERE run = %s"
COMPRESSION_SQL = """
    SELECT f.name, c.status, c.exact, c.flac_path, c.ratio, c.reason
    FROM compression c JOIN files f USING (path) WHERE f.run = %s"""
# What the numbers of each file were computed from.
PROVENANCE_SQL = """
    SELECT f.name, f.n_samples, f.data_xxh64, c.data_xxh64, c.status, c.verified, c.decode_s, c.codec
    FROM files f LEFT JOIN compression c USING (path) WHERE f.run = %s"""
BANDS_SQL = "SELECT count(*), min(band), max(band), min(f_lo), max(f_hi) FROM spectrogram_bands"
SPECTROGRAM_SQL = """
    SELECT (SELECT count(*) FROM spectrogram_long),
           (SELECT coalesce(sum(cardinality(psd_db)), 0) FROM spectrogram),
           (SELECT count(*) FROM spectrogram_long WHERE psd_db IS NOT NULL)"""
SPECTROGRAM_FILES_SQL = """
    SELECT path, run, count(*), count(DISTINCT t), min(band), max(band)
    FROM spectrogram_long GROUP BY path, run ORDER BY path"""
SPECTRA_SQL = """
    SELECT (SELECT count(*) FROM spectra_long WHERE path = %s),
           (SELECT cardinality(freq_hz) FROM spectra WHERE path = %s),
           (SELECT min(psd) FROM spectra_long WHERE path = %s)"""
# Arrays compare element by element, so DISTINCT counts the frequency lists
# that differ in any bit.
FREQUENCIES_SQL = "SELECT count(*), count(DISTINCT freq_hz), min(cardinality(freq_hz)) FROM spectra"
HEARTBEAT_SQL = """
    SELECT worker, version, n_pending, ok, message, extract(epoch FROM now() - at) FROM heartbeat"""
# PostgreSQL takes NaN and infinity in a float column; the worker must not send them.
NOT_NUMBERS_SQL = """
    SELECT (SELECT count(*) FROM files
             WHERE mean IN ('NaN', 'Infinity', '-Infinity') OR std IN ('NaN', 'Infinity', '-Infinity')
                OR rms IN ('NaN', 'Infinity', '-Infinity') OR adc_step IN ('NaN', 'Infinity', '-Infinity')
                OR effective_bits IN ('NaN', 'Infinity', '-Infinity')),
           (SELECT count(*) FROM chunks
             WHERE rms IN ('NaN', 'Infinity', '-Infinity') OR p2p IN ('NaN', 'Infinity', '-Infinity')
                OR kurtosis IN ('NaN', 'Infinity', '-Infinity')),
           (SELECT count(*) FROM modes
             WHERE freq_hz IN ('NaN', 'Infinity', '-Infinity') OR psd_peak IN ('NaN', 'Infinity', '-Infinity')
                OR snr_db IN ('NaN', 'Infinity', '-Infinity')),
           (SELECT count(*) FROM spectrogram
             WHERE 'NaN' = ANY (psd_db) OR 'Infinity' = ANY (psd_db) OR '-Infinity' = ANY (psd_db)),
           (SELECT count(*) FROM spectra
             WHERE 'NaN' = ANY (psd) OR 'Infinity' = ANY (psd) OR '-Infinity' = ANY (psd)
                OR 'NaN' = ANY (freq_hz) OR 'Infinity' = ANY (freq_hz) OR '-Infinity' = ANY (freq_hz))"""
# What the constant file leaves undefined, per chunk: kurtosis, the three
# tracked lines (mode4-6 have no frequency), and every band of the spectrogram.
NULLS_SQL = """
    SELECT (SELECT count(*) FROM chunks WHERE path = %s AND kurtosis IS NULL),
           (SELECT count(*) FROM chunks WHERE path = %s),
           (SELECT count(*) FROM modes WHERE path = %s AND freq_hz IS NULL AND psd_peak IS NULL AND snr_db IS NULL),
           (SELECT count(*) FROM modes WHERE path = %s),
           (SELECT count(*) FROM spectrogram_long WHERE path = %s AND psd_db IS NULL),
           (SELECT count(*) FROM spectrogram_long WHERE path = %s)"""
TIMES_SQL = """
    SELECT (SELECT count(*) FROM files WHERE (t_start IS NULL) <> (t_end IS NULL)),
           (SELECT count(*) FROM files WHERE t_end < t_start),
           (SELECT count(*) FROM files WHERE t_end > processed_at + interval '1 hour'),
           (SELECT count(*) FROM files WHERE t_start IS NULL)"""
PROCESSED_SQL = "SELECT path, processed_at FROM files WHERE run = %s ORDER BY path"
MODE_SETTINGS_SQL = """
    SELECT name, f0_hz, half_width_hz, check_snr, source, updated_by FROM mode_settings
    WHERE levitation = 'default' ORDER BY name"""
DETECTED_SQL = "SELECT rank, f_hz, snr_db FROM detected_lines WHERE path = %s ORDER BY rank"
TRACKED_SQL = "SELECT DISTINCT mode FROM modes WHERE path = %s ORDER BY mode"
COUNTS_SQL = """
    SELECT (SELECT count(*) FROM files), (SELECT count(*) FROM checks), (SELECT count(*) FROM chunks),
           (SELECT count(*) FROM modes), (SELECT count(*) FROM band_power), (SELECT count(*) FROM spectra),
           (SELECT count(*) FROM spectrogram), (SELECT count(*) FROM compression)"""
ADDED_COLUMN_SQL = "SELECT count(*), count(added_later) FROM file_timeline WHERE run = %s"
# The ten files with a place in time, and their kept copies.
FILES_SQL = "SELECT * FROM files WHERE run = %s AND t_start IS NOT NULL ORDER BY path"
COPIES_SQL = "SELECT * FROM compression WHERE status = 'done' ORDER BY path"
FROM_COPY_SQL = "SELECT count(*) FILTER (WHERE from_copy), count(*) FILTER (WHERE NOT from_copy) FROM files"
ALL_SQL = [TIMELINE_SQL, UNREADABLE_SQL, FAILED_CHECKS_SQL, REFERENCE_SQL, LIVETIME_SQL,
           COMPRESSION_SQL, PROVENANCE_SQL, BANDS_SQL, SPECTROGRAM_SQL, SPECTROGRAM_FILES_SQL, SPECTRA_SQL,
           FREQUENCIES_SQL, HEARTBEAT_SQL, NOT_NUMBERS_SQL, NULLS_SQL, TIMES_SQL,
           PROCESSED_SQL, COUNTS_SQL, MODE_SETTINGS_SQL, DETECTED_SQL, TRACKED_SQL,
           FILES_SQL, COPIES_SQL, FROM_COPY_SQL]
# The views of our schema with their object ids. Not in ALL_SQL: it reads the
# catalog, not relations of schema.sql. A view that is dropped and created
# again gets a new id.
VIEW_IDS_SQL = """
    SELECT c.relname, c.oid::bigint
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relkind = 'v'"""


def test_queries_are_valid(schema):
    """Runs without a database: the SQL above parses, reads only relations of
    schema.sql and names only columns they have. (It cannot tell whether
    PostgreSQL accepts the queries or whether the views return what we expect.)"""
    known = sqlcheck.schema_relations()
    for sql in ALL_SQL:
        sqlcheck.check_query(sqlcheck.Query("test_integration_pg", sql.replace("%s", "'x'")), known)
        assert_columns_exist(sql, schema.columns)
    with pytest.raises(AssertionError, match="no column added_later"):   # not there until a test adds it
        assert_columns_exist(ADDED_COLUMN_SQL, schema.columns)
    parse_sql(VIEW_IDS_SQL)                                              # reads the catalog: syntax only


def write_tdms(path, wf_start_time) -> None:
    """One second of noise at 5 kHz with the given start time."""
    from nptdms import ChannelObject, TdmsWriter

    data = np.random.default_rng(0).normal(0.0, 0.01, 5000)
    properties = {"wf_increment": 2e-4, "wf_start_time": wf_start_time}
    with TdmsWriter(str(path)) as writer:
        writer.write_segment([ChannelObject("Group", "Channel", data, properties=properties)])


@pytest.fixture(scope="module")
def db(tmp_path_factory, pipeline_repo):
    """Runs init-db, synth and once in a private schema; yields what the tests need."""
    import psycopg
    from psycopg import conninfo

    tmp = tmp_path_factory.mktemp("integration")
    archive, compressed = tmp / "archive", tmp / "compressed"
    schema = f"poldq_test_{uuid.uuid4().hex[:12]}"
    # Same database, but every unqualified table name now means our schema.
    dsn = conninfo.make_conninfo(DSN, options=f"-c search_path={schema}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    env.update({
        "POLDQ_DATABASE_DSN": dsn,
        "POLDQ_ARCHIVE_ROOT": str(archive),
        "POLDQ_ARCHIVE_SKIP_RECENT_MINUTES": "0",
        "POLDQ_METRICS_CHUNK_S": "10",
        "POLDQ_METRICS_MODES": SYNTH_MODES_JSON,
        "POLDQ_COMPRESSION_OUTPUT_ROOT": str(compressed),
        "POLDQ_COMPRESSION_PIPELINE_REPO": pipeline_repo,
        "POLDQ_COMPRESSION_MIN_BYTES": "0",
    })

    def cli(*argv, returncode=0, **other_env):
        """Run poldq; `other_env` replaces variables for this one call."""
        result = subprocess.run([sys.executable, "-m", "poldq.cli", *argv], env={**env, **other_env},
                                capture_output=True, text=True, timeout=900)
        assert result.returncode == returncode, f"poldq {' '.join(argv)}:\n{result.stderr}"
        return result

    admin = psycopg.connect(DSN, autocommit=True)
    admin.execute(f"CREATE SCHEMA {schema}")
    try:
        cli("init-db")
        cli("init-db")                                   # safe to run repeatedly
        listing = cli("synth", str(archive), "--run", RUN, "--files", "10", "--seconds", "20",
                      "--bad", ",".join(BAD)).stdout
        kinds = [(line.split()[0], os.path.basename(line.split()[1])) for line in listing.splitlines()]
        garbage = archive / RUN / GARBAGE
        garbage.write_bytes(b"this is not a TDMS file" * 100)
        # Good data, wrong clock. Whole seconds, far from the limit of one hour.
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None, microsecond=0)
        write_tdms(archive / RUN / CLOCK_NOT_SET, np.datetime64("1904-01-01T00:00:00"))
        write_tdms(archive / RUN / CLOCK_AHEAD, np.datetime64(tomorrow, "us"))
        for name in (GARBAGE, CLOCK_NOT_SET, CLOCK_AHEAD):
            os.utime(archive / RUN / name, (1_577_836_800, 1_577_836_800))
        cli("once")
        with psycopg.connect(dsn, autocommit=True) as conn:
            yield SimpleNamespace(conn=conn, cli=cli, kinds=kinds, archive=archive,
                                  compressed=compressed, dsn=dsn)
    finally:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")   # removes every row we created
        admin.close()


def timeline(db) -> list[SimpleNamespace]:
    """The rows of file_timeline in time order, each with the synthetic kind."""
    kind_of = {name: kind for kind, name in db.kinds}
    rows = db.conn.execute(TIMELINE_SQL, (RUN,)).fetchall()
    return [SimpleNamespace(kind=kind_of[name], name=name, quality=quality, verdict=verdict,
                            flags=list(flags), segment=segment,
                            gap=None if gap is None else float(gap), n_samples=n_samples)
            for name, quality, verdict, flags, segment, gap, n_samples in rows]


@needs_db
def test_timeline_lists_the_readable_files_in_time_order(db):
    rows = timeline(db)
    assert [(r.kind, r.name) for r in rows] == db.kinds
    assert [r.kind for r in rows] == ["good", *BAD, "good", "good", "good", "good"]


@needs_db
def test_constant_and_trailing_zeros_are_bad(db):
    by_kind = {r.kind: r for r in timeline(db)}
    constant, zeros = by_kind["constant"], by_kind["trailing_zeros"]
    assert (constant.quality, constant.verdict) == ("bad", "bad")
    assert (zeros.quality, zeros.verdict) == ("bad", "bad")
    # By-products the run-relative flags should catch as well: the constant
    # level (1.25 V) is far above the run's RMS, and the zero tail adds a
    # level that is off the ADC grid.
    assert "RMS_OUTLIER" in constant.flags
    assert "ADC_STEP" in zeros.flags
    failed = db.conn.execute(FAILED_CHECKS_SQL, (RUN,)).fetchall()
    assert (constant.name, "not_constant", "bad") in failed
    assert (zeros.name, "no_trailing_zeros", "bad") in failed


@needs_db
def test_short_file_is_flagged_relative_to_its_run(db):
    by_kind = {r.kind: r for r in timeline(db)}
    short = by_kind["short"]
    assert short.n_samples == 50_000
    assert short.quality == "good"            # nothing wrong with the file itself
    assert short.flags == ["DUR!="]           # but it is not as long as the others
    assert short.verdict == "warn"


@needs_db
def test_pause_starts_a_new_segment(db):
    rows = timeline(db)
    assert [r.segment for r in rows] == [1, 1, 1, 1, 2, 2, 2, 2, 2, 2]
    pause = rows[4]
    assert pause.kind == "pause"
    assert pause.gap == pytest.approx(300.0, abs=1.0)
    assert (pause.quality, pause.verdict, pause.flags) == ("good", "good", [])
    assert rows[0].gap is None                # nothing before the first file
    for r in rows[1:4] + rows[5:]:
        assert 0.5 < r.gap < 0.7              # ordinary rollover gaps


@needs_db
def test_spiky_file_is_a_warning(db):
    by_kind = {r.kind: r for r in timeline(db)}
    spiky = by_kind["spiky"]
    assert (spiky.quality, spiky.verdict, spiky.flags) == ("warn", "warn", [])
    failed = db.conn.execute(FAILED_CHECKS_SQL, (RUN,)).fetchall()
    assert (spiky.name, "spikes", "warn") in failed


@needs_db
def test_good_files_are_good(db):
    good = [r for r in timeline(db) if r.kind == "good"]
    assert len(good) == 5
    assert all((r.quality, r.verdict, r.flags) == ("good", "good", []) for r in good)


@needs_db
def test_files_without_a_place_in_time_are_listed_separately_with_the_reason(db):
    rows = {name: (error, reason) for name, error, reason in db.conn.execute(UNREADABLE_SQL, (RUN,)).fetchall()}
    assert set(rows) == {GARBAGE, CLOCK_NOT_SET, CLOCK_AHEAD}
    assert not set(rows) & {r.name for r in timeline(db)}
    # Could not be read: the reason is the error.
    error, reason = rows[GARBAGE]
    assert error and reason == error
    # Readable, but the time base is unusable: the reason is the bad check.
    assert rows[CLOCK_NOT_SET] == (
        None, "time_base: wf_start_time=1904-01-01T00:00:00+00:00 is before 2000 (clock not set)")
    # Ahead of the clock: that may pass, so it is an error (the worker looks
    # again); the reason reads like that of the other time-base problem.
    error, reason = rows[CLOCK_AHEAD]
    assert error == reason
    assert reason.startswith("time_base: wf_start_time=") and reason.endswith(": a clock is wrong")
    failed = db.conn.execute(FAILED_CHECKS_SQL, (RUN,)).fetchall()
    assert (GARBAGE, "readable", "bad") in failed
    assert (CLOCK_NOT_SET, "time_base", "bad") in failed and (CLOCK_AHEAD, "time_base", "bad") in failed


@needs_db
def test_a_file_has_both_a_start_and_an_end_or_neither(db):
    one_sided, backwards, in_the_future, no_start = db.conn.execute(TIMES_SQL).fetchone()
    assert (one_sided, backwards, in_the_future) == (0, 0, 0)
    assert no_start == 3


@needs_db
def test_run_reference_is_built_from_the_good_files(db):
    (n_files, n_samples_mode, fs_mode, rms_ref, adc_step_ref), = db.conn.execute(REFERENCE_SQL, (RUN,)).fetchall()
    assert n_files == 8                       # every file that is not bad: 5 good + short + pause + spiky
    assert n_samples_mode == 100_000 and float(fs_mode) == 5000.0
    assert rms_ref == pytest.approx(0.162, abs=0.005)
    assert adc_step_ref == pytest.approx(20 / 65536, rel=1e-3)


@needs_db
def test_livetime(db):
    (day, n_files, live_s, good_live_s), = db.conn.execute(LIVETIME_SQL, (RUN,)).fetchall()
    assert day == datetime(2026, 4, 1, tzinfo=timezone.utc)
    assert n_files == 10
    assert live_s == pytest.approx(9 * 20 + 10)          # nine full files and the short one
    assert good_live_s == pytest.approx(6 * 20)          # verdict good: 5 good + pause


@needs_db
def test_livetime_days_are_utc_days_whatever_the_session_time_zone(db):
    import psycopg

    # The files start at 08:00 UTC on 1 April. That is 1 April in Tokyo and
    # in Los Angeles as well, but their midnights are other instants.
    for zone in ("UTC", "Asia/Tokyo", "America/Los_Angeles"):
        with psycopg.connect(db.dsn, autocommit=True) as conn:
            conn.execute(f"SET TIME ZONE '{zone}'")
            (day, *_), = conn.execute(LIVETIME_SQL, (RUN,)).fetchall()
        assert day == datetime(2026, 4, 1, tzinfo=timezone.utc), zone


@needs_db
def test_compression_rows_and_files(db):
    rows = db.conn.execute(COMPRESSION_SQL, (RUN,)).fetchall()
    done = {name for name, status, *_ in rows if status == "done"}
    assert done == {name for _, name in db.kinds}        # every file that has a place in time
    assert len(rows) == 12                               # the garbage has no row at all
    for name, status, exact, flac_path, ratio, reason in rows:
        if name in done:
            assert exact is True and (db.compressed / flac_path).is_file() and ratio > 1, name
        else:
            assert name in (CLOCK_NOT_SET, CLOCK_AHEAD) and status == "skipped", name
            assert reason.startswith("no usable time base: ") and flac_path is None


@needs_db
def test_every_number_comes_from_a_copy_that_was_read_back(db):
    rows = db.conn.execute(PROVENANCE_SQL, (RUN,)).fetchall()
    assert len(rows) == 13
    for name, n_samples, files_hash, copy_hash, status, verified, decode_s, codec in rows:
        if name == GARBAGE:                              # nothing read, no numbers, no copy
            assert (n_samples, files_hash, status) == (None, None, None)
            continue
        # The copy is kept (done) or not (skipped: the clock was wrong); either
        # way the numbers are of the samples it decoded to.
        assert n_samples > 0 and files_hash == copy_hash and len(files_hash) == 16, name
        assert verified is True and decode_s >= 0, name
        assert codec.startswith("polonaise-flac 2 sha256:") and len(codec) == len("polonaise-flac 2 sha256:") + 16


@needs_db
def test_spectrogram_and_spectra_views(db):
    assert db.conn.execute(BANDS_SQL).fetchone() == (96, 1, 96, 1.0, 2500.0)
    unrolled, stored, not_null = db.conn.execute(SPECTROGRAM_SQL).fetchone()
    # 9 full files with 2 chunks, the short one with 1; the constant file's
    # chunks are stored with every band NULL
    assert unrolled == stored == (9 * 2 + 1) * 96
    assert 0 < not_null < unrolled
    path = f"{RUN}/{db.kinds[0][1]}"
    n_long, n_stored, min_psd = db.conn.execute(SPECTRA_SQL, (path, path, path)).fetchone()
    assert n_long == n_stored > 100 and min_psd > 0


@needs_db
def test_spectrogram_long_names_the_file_and_its_run(db):
    chunks = {name: 1 if kind == "short" else 2 for kind, name in db.kinds}
    assert db.conn.execute(SPECTROGRAM_FILES_SQL).fetchall() == [
        (f"{RUN}/{name}", RUN, n * 96, n, 1, 96) for name, n in sorted(chunks.items())]


@needs_db
def test_all_spectra_have_the_same_frequencies_bit_for_bit(db):
    # Ten files of different length and content, one sample rate.
    n_spectra, different_lists, shortest = db.conn.execute(FREQUENCIES_SQL).fetchone()
    assert (n_spectra, different_lists) == (10, 1) and shortest > 100


@needs_db
def test_what_is_undefined_is_null_and_nothing_is_nan_or_infinity(db):
    assert db.conn.execute(NOT_NUMBERS_SQL).fetchone() == (0, 0, 0, 0, 0)
    constant = f"{RUN}/{dict(db.kinds)['constant']}"
    (no_kurtosis, n_chunks, no_line, n_lines, no_band, n_bands) = db.conn.execute(
        NULLS_SQL, (constant,) * 6).fetchone()
    assert no_kurtosis == n_chunks == 2
    assert no_line == n_lines == 2 * 3
    assert no_band == n_bands == 2 * 96


@needs_db
def test_heartbeat(db):
    (worker, version, n_pending, ok, message, age_s), = db.conn.execute(HEARTBEAT_SQL).fetchall()
    assert (worker, version, n_pending, ok) == ("poldq", __version__, 0, True)
    assert message.startswith("pass done: ")
    assert 0 <= float(age_s) < 3600


@needs_db
def test_a_pass_that_fails_as_a_whole_shows_in_the_heartbeat_and_in_status(db):
    failed = db.cli("once", returncode=1, POLDQ_ARCHIVE_ROOT=str(db.archive.parent / "not-mounted"))
    assert "archive.root is not a directory" in failed.stderr and "Traceback" not in failed.stderr
    (_, _, n_pending, ok, message, _), = db.conn.execute(HEARTBEAT_SQL).fetchall()
    assert (ok, n_pending) == (False, None)
    assert message.startswith("pass failed: ConfigError: archive.root is not a directory")
    first_line = db.cli("status").stdout.splitlines()[0]
    assert first_line.startswith("heartbeat: poldq version ") and "LAST PASS FAILED" in first_line

    db.cli("once")                                        # the next pass that runs puts it right
    (_, _, n_pending, ok, message, _), = db.conn.execute(HEARTBEAT_SQL).fetchall()
    assert (ok, n_pending) == (True, 0) and message.startswith("pass done: ")
    assert "LAST PASS FAILED" not in db.cli("status").stdout


def view_ids(db) -> dict:
    return dict(db.conn.execute(VIEW_IDS_SQL).fetchall())


@needs_db
def test_init_db_again_creates_the_views_anew_and_keeps_every_row(db):
    counts = db.conn.execute(COUNTS_SQL).fetchone()
    before = view_ids(db)
    assert set(before) == {"run_reference", "file_timeline", "unreadable_files",
                           "livetime_daily", "spectrogram_long", "spectra_long", "mode_temperature",
                           "readout_state"}
    db.cli("init-db")
    db.cli("init-db")                                     # twice in a row, on a database with rows
    after = view_ids(db)
    assert set(after) == set(before)
    assert all(after[name] != before[name] for name in before)      # dropped and created, not kept
    assert db.conn.execute(COUNTS_SQL).fetchone() == counts
    assert len(timeline(db)) == 10                        # and the new views answer


@needs_db
def test_init_db_copes_with_a_new_column_in_files(db):
    # file_timeline shows every column of files, and CREATE OR REPLACE VIEW
    # refuses a view whose columns have moved. That is why init-db drops
    # the views first.
    db.conn.execute("ALTER TABLE files ADD COLUMN added_later integer")
    try:
        db.cli("init-db")
        assert db.conn.execute(ADDED_COLUMN_SQL, (RUN,)).fetchone() == (10, 0)
    finally:
        # CASCADE takes along the views that show the column; init-db brings them back.
        db.conn.execute("ALTER TABLE files DROP COLUMN added_later CASCADE")
        db.cli("init-db")
    assert len(timeline(db)) == 10


@needs_db
def test_modes_are_seeded_from_the_configuration_and_lines_are_detected(db):
    assert db.conn.execute(MODE_SETTINGS_SQL).fetchall() == [
        ("mode1", 41.3125, 0.5, True, "manual", "config"),
        ("mode2", 64.1875, 0.5, True, "manual", "config"),
        ("mode3", 89.5625, 0.5, True, "manual", "config"),
        # The synthetic data hold no line that mode1-3 do not track: nothing to fill in.
        ("mode4", None, 0.5, False, "auto", "config"),
        ("mode5", None, 0.5, False, "auto", "config"),
        ("mode6", None, 0.5, False, "auto", "config")]
    good = f"{RUN}/{db.kinds[0][1]}"
    lines = db.conn.execute(DETECTED_SQL, (good,)).fetchall()
    assert [rank for rank, _, _ in lines] == [1, 2, 3]
    assert [f for _, f, _ in lines] == pytest.approx([64.1875, 41.3125, 89.5625], abs=0.01)
    assert all(snr > 30 for _, _, snr in lines)
    assert [mode for mode, in db.conn.execute(TRACKED_SQL, (good,)).fetchall()] == ["mode1", "mode2", "mode3"]
    # The short file (10 s, one Welch segment) has no lines: in so short a
    # spectrum noise alone gives some, and mode4-6 would take them.
    short = f"{RUN}/{dict(db.kinds)['short']}"
    assert db.conn.execute(DETECTED_SQL, (short,)).fetchall() == []


@needs_db
def test_mode_amplitude_and_temperature_by_equipartition(db):
    import psycopg

    good = f"{RUN}/{db.kinds[0][1]}"
    amplitude = dict(synth.LINES)[41.3125]
    query = ("SELECT freq_hz, line_power_v2, amp_rms_v, t_k, t_k_per_force_psd FROM mode_temperature "
             "WHERE path = %s AND mode = 'mode1'")
    rows = db.conn.execute(query, (good,)).fetchall()
    assert rows
    # A sine of amplitude A has an rms of A / sqrt(2); the noise in the 5 bins adds a little.
    assert [amp for _, _, amp, *_ in rows] == pytest.approx([amplitude / math.sqrt(2)] * len(rows), rel=0.01)
    assert all(t is None and per is None for *_, t, per in rows)       # no calibration: no temperature
    db.conn.execute("UPDATE mode_settings SET conv_per_v = 1e-7, modal_mass = 1.0e-6, q = 1e6 WHERE name = 'mode1'")
    try:
        for f, power, _, t, per in db.conn.execute(query, (good,)).fetchall():
            energy = 1.0e-6 * (2 * math.pi * f) ** 2 * (1e-7) ** 2 * power
            assert t == pytest.approx(energy / 1.380649e-23, rel=1e-12)
            # Q / (4 k_B M w): 1e6 / (4 x 1.380649e-23 x 1e-6 x 2 pi x 41.31) = 6.98e31 K per N^2/Hz
            assert per == pytest.approx(1e6 / (4 * 1.380649e-23 * 1.0e-6 * 2 * math.pi * f), rel=1e-12)
            assert per == pytest.approx(6.98e31, rel=0.01)
    finally:
        db.conn.execute("UPDATE mode_settings SET conv_per_v = NULL, modal_mass = NULL, q = NULL WHERE name = 'mode1'")
    for column in ("conv_per_v", "modal_mass", "q"):
        for value in (0.0, -1.0, math.nan, math.inf):
            with pytest.raises(psycopg.errors.CheckViolation):
                db.conn.execute(f"UPDATE mode_settings SET {column} = %s WHERE name = 'mode1'", (value,))


@needs_db
def test_mode_settings_refuses_numbers_that_are_not_finite(db):
    import psycopg

    for column, value in (("f0_hz", math.nan), ("f0_hz", math.inf), ("f0_hz", 0.0),
                          ("half_width_hz", math.nan), ("half_width_hz", math.inf), ("half_width_hz", -0.5)):
        with pytest.raises(psycopg.errors.CheckViolation):
            db.conn.execute(f"UPDATE mode_settings SET {column} = %s WHERE name = 'mode4'", (value,))
    assert db.conn.execute(MODE_SETTINGS_SQL).fetchall()[3] == ("mode4", None, 0.5, False, "auto", "config")


@needs_db
def test_website_edits_are_kept_and_an_auto_mode_without_frequency_is_filled(db):
    # What the form on the website does: mode1 narrower, by hand; mode3
    # cleared and handed back to the worker.
    db.conn.execute("UPDATE mode_settings SET half_width_hz = 0.4, source = 'manual', updated_at = now(), "
                    "updated_by = 'shifter' WHERE name = 'mode1'")
    db.conn.execute("UPDATE mode_settings SET f0_hz = NULL, source = 'auto', updated_at = now(), "
                    "updated_by = 'shifter' WHERE name = 'mode3'")
    good = db.archive / RUN / db.kinds[0][1]

    def process_again():
        os.utime(good, ns=(good.stat().st_atime_ns, good.stat().st_mtime_ns + 1_000_000_000))
        db.cli("once")                                    # that file is new again

    try:
        db.cli("init-db")                                 # the configuration never overwrites a row
        settings = {row[0]: row[1:] for row in db.conn.execute(MODE_SETTINGS_SQL).fetchall()}
        assert settings["mode1"] == (41.3125, 0.4, True, "manual", "shifter")
        assert settings["mode3"] == (None, 0.5, True, "auto", "shifter")

        process_again()
        settings = {row[0]: row[1:] for row in db.conn.execute(MODE_SETTINGS_SQL).fetchall()}
        f0, half, check_snr, source, updated_by = settings["mode3"]
        assert f0 == pytest.approx(89.5625, abs=0.01)      # the strongest line mode1 and mode2 do not track
        assert (half, check_snr, source, updated_by) == (0.5, True, "auto", "poldq")
        assert settings["mode4"][0] is None               # mode3 has that line now: none left
        assert settings["mode1"] == (41.3125, 0.4, True, "manual", "shifter")
        # The pass read the settings before the fill: mode3 was not tracked in that file.
        path = f"{RUN}/{db.kinds[0][1]}"
        assert [mode for mode, in db.conn.execute(TRACKED_SQL, (path,)).fetchall()] == ["mode1", "mode2"]
        # Nor in the others: every file with a time is due to be measured again.
        from poldq.store import KNOWN_SQL
        assert sum(moved for *_, moved in db.conn.execute(KNOWN_SQL).fetchall()) == 10
    finally:
        # mode3 keeps the line it was given, which is where it was. The files
        # are processed once more, with mode1-3, so that the tests after this
        # one find their rows as before (with mode3 rows and a mode_snr:mode3
        # check, which the file lacks now).
        db.conn.execute("UPDATE mode_settings SET half_width_hz = 0.5 WHERE name = 'mode1'")
        process_again()


def stored(conn, sql, *params) -> list[dict]:
    """The rows as dicts, without what every pass writes anew."""
    from psycopg.rows import dict_row

    rows = conn.cursor(row_factory=dict_row).execute(sql, params).fetchall()
    return [{k: v for k, v in row.items() if k not in ("processed_at", "from_copy")} for row in rows]


@needs_db
def test_unchanged_files_are_skipped_and_all_reprocesses_without_duplicates(db):
    counts = db.conn.execute(COUNTS_SQL).fetchone()
    assert counts[0] == N_FILES                            # ten in the timeline and three outside it
    before = db.conn.execute(PROCESSED_SQL, (RUN,)).fetchall()
    files, copies = stored(db.conn, FILES_SQL, RUN), stored(db.conn, COPIES_SQL)
    assert len(files) == len(copies) == 10

    db.cli("once")
    assert db.conn.execute(PROCESSED_SQL, (RUN,)).fetchall() == before

    db.cli("once", "--all")
    after = db.conn.execute(PROCESSED_SQL, (RUN,)).fetchall()
    assert [p for p, _ in after] == [p for p, _ in before]
    assert all(new > old for (_, new), (_, old) in zip(after, before))
    assert db.conn.execute(COUNTS_SQL).fetchone() == counts   # replaced, not added
    # Each file with a kept copy was computed from it, to the same numbers;
    # the three without one were read again.
    assert db.conn.execute(FROM_COPY_SQL).fetchone() == (10, 3)
    assert stored(db.conn, FILES_SQL, RUN) == files and stored(db.conn, COPIES_SQL) == copies


@needs_db
def test_the_kept_copy_postgresql_gives_is_the_one_the_jsonl_store_gives(empty_schema, make_cfg):
    import io

    from poldq import scan, store, worker

    conn, pg = empty_schema
    pg.init_schema()
    cfg = make_cfg()
    synth.write_archive(cfg.archive.root, files=1, seconds=20.0, seed=1)
    (candidate,) = scan.scan(cfg.archive)
    records = worker.process_file(cfg, candidate)
    jsonl = store.JsonlStore(io.StringIO())
    for target in (pg, jsonl):
        target.write_file(records)
    key = (candidate.path, candidate.size_bytes, candidate.mtime)
    kept = pg.kept_copy(*key)
    assert kept is not None and kept == jsonl.kept_copy(*key)
    # The rows of a copy that stands in for the raw file give it again.
    pg.write_file(worker.process_file(cfg, candidate, kept))
    assert pg.kept_copy(*key) == kept
    assert conn.execute(FROM_COPY_SQL).fetchone() == (1, 0)
    # Each of these makes the copy unfit (see JsonlStore's rule, tested in test_store).
    for change in ["UPDATE files SET error = 'time_base: ahead'",
                   "UPDATE checks SET quality = 'bad' WHERE name = 'readable'",
                   "DELETE FROM checks WHERE name = 'readable'",
                   "UPDATE compression SET status = 'skipped'", "UPDATE compression SET status = 'failed'",
                   "UPDATE compression SET verified = false", "UPDATE compression SET verified = NULL",
                   "UPDATE compression SET exact = false", "UPDATE compression SET flac_path = NULL",
                   "UPDATE compression SET data_xxh64 = 'fedcba9876543210'", "DELETE FROM compression"]:
        with conn.transaction(force_rollback=True):
            conn.execute(change)
            assert conn.execute(store.KEPT_COPY_SQL, key).fetchone() is None, change
    assert conn.execute(store.KEPT_COPY_SQL, key).fetchone() is not None
    for other in [(candidate.path, candidate.size_bytes + 1, candidate.mtime),
                  (candidate.path, candidate.size_bytes, candidate.mtime + timedelta(microseconds=1))]:
        assert pg.kept_copy(*other) is None


@needs_db
def test_files_stored_before_from_copy_get_it_and_are_computed_from_their_copies(empty_schema, make_cfg):
    from poldq import scan, worker

    conn, pg = empty_schema
    pg.init_schema()
    cfg = make_cfg()
    synth.write_archive(cfg.archive.root, files=1, seconds=20.0, seed=1)
    (candidate,) = scan.scan(cfg.archive)
    pg.write_file(worker.process_file(cfg, candidate))
    # The table as it was before the column; CASCADE takes the views that show it along.
    conn.execute("ALTER TABLE files DROP COLUMN from_copy CASCADE")
    pg.init_schema()
    assert conn.execute("SELECT from_copy FROM file_timeline").fetchall() == [(None,)]
    kept = pg.kept_copy(candidate.path, candidate.size_bytes, candidate.mtime)
    pg.write_file(worker.process_file(cfg, candidate, kept))
    assert conn.execute("SELECT from_copy FROM file_timeline").fetchall() == [(True,)]


@needs_db
def test_stored_files_count_as_unchanged_and_failed_ones_are_due_again_later(db):
    # What PostgresStore.known() reads back (KNOWN_SQL), put through the
    # worker's own rule. This is the check that sizes and modification times
    # survive the round trip through PostgreSQL exactly; if they did not,
    # every file would be processed again on every pass.
    from poldq import scan, worker
    from poldq.config import Archive
    from poldq.store import PostgresStore

    pg = PostgresStore(db.dsn)
    try:
        known = pg.known()
    finally:
        pg.close()
    candidates = scan.scan(Archive(root=str(db.archive), skip_recent_minutes=0))
    assert len(candidates) == len(known) == N_FILES
    # Tried again: the file that could not be read, and the one that is
    # ahead of the clock. A clock that was never set is in the file for good.
    again = sorted(f"{RUN}/{name}" for name in (GARBAGE, CLOCK_AHEAD))
    assert sorted(path for path, facts in known.items() if facts.failed) == again
    assert all(facts.failed is False for path, facts in known.items() if path not in again)
    # Every copy here was written or skipped, and the two failures are of
    # the file, not of its copy.
    assert all(facts.only_copy_failed is False for facts in known.values())

    now = datetime.now(timezone.utc)
    assert worker.choose_pending(candidates, known, now) == []
    later = now + worker.RETRY_FAILED_AFTER + timedelta(minutes=1)
    assert sorted(c.path for c in worker.choose_pending(candidates, known, later)) == again
    # So a full output disk would keep neither of them from being read again.
    assert sorted(c.path for c in worker.choose_pending(candidates, known, later, copies_paused=True)) == again


@needs_db
def test_a_failed_copy_is_known_as_such_and_waits_while_copies_are_paused(db):
    """The one case the last column of KNOWN_SQL is for: files.error not set,
    compression.status 'failed'. The change is rolled back, so the other
    tests see the rows as they were."""
    from poldq import scan, worker
    from poldq.config import Archive
    from poldq.store import KNOWN_SQL, Known

    with db.conn.transaction(force_rollback=True):
        path = db.conn.execute(
            "SELECT path FROM compression WHERE status = 'done' ORDER BY path LIMIT 1").fetchone()[0]
        db.conn.execute("UPDATE compression SET status = 'failed', reason = 'output disk nearly full: test' "
                        "WHERE path = %s", (path,))
        known = {p: Known(*facts) for p, *facts in db.conn.execute(KNOWN_SQL).fetchall()}
    assert len(known) == N_FILES                                    # the join adds no row
    assert [p for p, facts in known.items() if facts.only_copy_failed] == [path]
    assert known[path].failed is True
    candidates = scan.scan(Archive(root=str(db.archive), skip_recent_minutes=0))
    later = datetime.now(timezone.utc) + worker.RETRY_FAILED_AFTER + timedelta(minutes=1)
    again = sorted(f"{RUN}/{name}" for name in (GARBAGE, CLOCK_AHEAD))
    assert sorted(c.path for c in worker.choose_pending(candidates, known, later)) == sorted(again + [path])
    assert sorted(c.path for c in worker.choose_pending(candidates, known, later, copies_paused=True)) == again


@needs_db
def test_status_command(db):
    out = db.cli("status").stdout.splitlines()
    assert out[0].startswith(f"heartbeat: poldq version {__version__}, ") and ", pending 0, " in out[0]
    assert out[1:] == ["files good: 6", "files warn: 2", "files bad: 5", "files unknown: 0",
                       "files unreadable: 3"]


# -- levitations and the upgrade -------------------------------------------------------------------

# Table mode_settings as it was before 0.4.0, with what three kinds of rows held.
OLD_SETTINGS = """
    CREATE TABLE mode_settings (
        name text PRIMARY KEY, f0_hz double precision, half_width_hz double precision NOT NULL DEFAULT 0.5,
        check_snr boolean NOT NULL DEFAULT false, source text NOT NULL DEFAULT 'auto',
        updated_at timestamptz NOT NULL DEFAULT now(), updated_by text);
    INSERT INTO mode_settings (name, f0_hz, source, updated_by) VALUES
        ('mode1', 40.0, 'manual', 'config'), ('mode2', 66.0, 'manual', 'shifter'), ('mode3', 90.5, 'auto', 'poldq')"""
ROWS_SQL = """SELECT levitation, name, f0_hz, conv_per_v, updated_by FROM mode_settings
    ORDER BY levitation COLLATE "C", name"""


@pytest.fixture
def empty_schema():
    """A store in a schema of its own, dropped afterwards."""
    import psycopg
    from poldq.store import PostgresStore

    name = f"poldq_levitation_{os.getpid()}"
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {name}")
        conn.execute(f"SET search_path TO {name}")
        pg = PostgresStore(psycopg.conninfo.make_conninfo(DSN, options=f"-c search_path={name}"))
        try:
            yield conn, pg
        finally:
            pg.close()
            conn.execute(f"DROP SCHEMA {name} CASCADE")


@needs_db
def test_the_configuration_updates_its_own_rows_and_no_others(empty_schema):
    from poldq.config import BEGINNING, Levitation, Mode

    conn, pg = empty_schema
    conn.execute(OLD_SETTINGS)
    for _ in range(2):                                      # the upgrade, and once more
        pg.init_schema()
    given = (Levitation("default", BEGINNING, modes=(
        Mode("mode1", 41.0, conv_per_v=1e-7, modal_mass=1e-6, q=1e6), Mode("mode2", 65.0), Mode("mode3"),
        Mode("mode4"))),)
    pg.seed(given)
    assert conn.execute("SELECT q FROM mode_settings WHERE name = 'mode1'").fetchone() == (1e6,)
    assert conn.execute(ROWS_SQL).fetchall() == [
        ("default", "mode1", 41.0, 1e-7, "config"),         # a corrected frequency and a new calibration arrive
        ("default", "mode2", 66.0, None, "shifter"),        # edited on the website: kept
        ("default", "mode3", 90.5, None, "poldq"),          # found by the worker: kept
        ("default", "mode4", None, None, "config")]
    stamp = conn.execute("SELECT updated_at FROM mode_settings WHERE name = 'mode1'").fetchone()
    pg.seed(given)
    assert conn.execute("SELECT updated_at FROM mode_settings WHERE name = 'mode1'").fetchone() == stamp


@needs_db
def test_a_levitation_begun_on_the_website_gets_modes_and_moves_the_files_after_it(empty_schema):
    from poldq.config import BEGINNING, Levitation, Mode

    conn, pg = empty_schema
    pg.init_schema()
    pg.seed((Levitation("default", BEGINNING, modes=(Mode("mode1", 40.0), Mode("mode2", 65.0, 0.3))),))
    began = datetime(2026, 2, 1, tzinfo=timezone.utc)
    for name, t in (("before", began - timedelta(seconds=1)), ("after", began), ("no_time", None)):
        conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, worker_version, levitation)"
                     " VALUES (%s, 'R', %s, 1, now(), %s, %s, 'x', %s)",
                     (name, name, t, t, None if t is None else "default"))
    moved = lambda: {path for path, known in pg.known().items() if known.moved}
    assert moved() == set()
    conn.execute("INSERT INTO levitations (name, since, updated_by) VALUES ('L2', %s, 'shifter')", (began,))
    assert moved() == {"after"}
    default, second = pg.levitations()
    assert [(m.name, m.f0_hz, m.half_width_hz) for m in second.modes] == [("mode1", None, 0.5), ("mode2", None, 0.3)]
    # The strongest line of a file goes to a mode of the file's own levitation.
    after = {"path": "after", "run": "R", "name": "after", "size_bytes": 1, "mtime": began, "t_start": began,
             "t_end": began, "quality": "good", "processed_at": began, "worker_version": "x", "levitation": "L2"}
    pg.write_file([("files", after), ("detected_lines", {"path": "after", "rank": 1, "f_hz": 43.0, "snr_db": 30.0})])
    assert [(l, n, f) for l, n, f, *_ in conn.execute(ROWS_SQL).fetchall()] == [
        ("L2", "mode1", 43.0), ("L2", "mode2", None), ("default", "mode1", 40.0), ("default", "mode2", 65.0)]
    # It was measured without that mode: once more, with the modes read now.
    assert moved() == {"after"}
    pg.write_file([("files", {**after, "filled_at": pg.levitations()[1].filled_at})])
    assert moved() == set()


@needs_db
def test_the_default_levitation_stays_first(empty_schema):
    import psycopg
    from poldq.config import BEGINNING

    conn, pg = empty_schema
    pg.init_schema()
    # What the levitation form sends, whatever name and time it is given.
    form = ("INSERT INTO levitations (name, since, updated_by) VALUES (%s, %s, 'x') "
            "ON CONFLICT (name) DO UPDATE SET since = EXCLUDED.since, updated_by = EXCLUDED.updated_by")
    for name, since in (("default", "2100-01-01T00:00:00Z"), ("default", "1960-01-01T00:00:00Z"),
                        ("early", "1969-12-31T23:59:59Z"), ("early", "1970-01-01T00:00:00Z")):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(form, (name, since))
    conn.execute("DELETE FROM levitations")
    pg.init_schema()                                       # the worker assumes it: it comes back
    assert conn.execute("SELECT name, since FROM levitations").fetchall() == [("default", BEGINNING)]


@needs_db
def test_a_levitation_begun_over_stored_files_measures_them_once_with_the_modes_it_finds(empty_schema, make_cfg):
    from poldq import worker

    conn, pg = empty_schema
    pg.init_schema()
    daemon = worker.Daemon(make_cfg(worker={"jobs": 2}), pg)
    files = synth.write_archive(daemon.cfg.archive.root, files=4, seconds=20.0, seed=1)
    assert daemon.run_once() == (4, 0)
    # From here on the raw files hold nothing, in as many bytes and with the
    # same times: the numbers below can only come from the kept copies.
    for f in files:
        st = f.path.stat()
        f.path.write_bytes(bytes(st.st_size))
        os.utime(f.path, ns=(st.st_atime_ns, st.st_mtime_ns))
    conn.execute("INSERT INTO levitations (name, since, updated_by) VALUES ('L2', %s, 'shifter')",
                 (synth.FIRST_START - timedelta(minutes=1),))
    # Every file moves to L2, whose modes have no frequency. The first file
    # stored gives them its lines; the one measured beside it has none.
    assert daemon.run_once() == (4, 0)
    assert daemon.run_once() == (2, 0)                     # those two, now with the modes
    assert daemon.run_once() == (0, 0)
    found = conn.execute("SELECT name, f0_hz FROM mode_settings WHERE levitation = 'L2' AND f0_hz IS NOT NULL "
                         "ORDER BY name").fetchall()
    assert [name for name, _ in found] == ["mode1", "mode2", "mode3"]
    assert [f0 for _, f0 in found] == pytest.approx(sorted(f for f, _ in synth.LINES), abs=0.01)  # lowest first
    assert conn.execute("SELECT count(DISTINCT f.path) FILTER (WHERE m.mode = 'mode3'), count(DISTINCT f.path) "
                        "FROM files f LEFT JOIN modes m USING (path) WHERE f.levitation = 'L2'").fetchone() == (4, 4)
    assert conn.execute(FROM_COPY_SQL).fetchone() == (4, 0)


@needs_db
def test_a_configured_levitation_is_the_one_at_its_time(empty_schema, caplog):
    from poldq.config import BEGINNING, Levitation, Mode

    conn, pg = empty_schema
    pg.init_schema()
    t1, t2, t3 = (datetime(2026, month, 1, tzinfo=timezone.utc) for month in (2, 3, 4))
    default = Levitation("default", BEGINNING, modes=(Mode("mode1", 40.0),))
    levitations = lambda: conn.execute("SELECT name, since, updated_by FROM levitations ORDER BY since").fetchall()
    pg.seed((default, Levitation("A", t1, modes=(Mode("mode1", 41.0),))))
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, worker_version, levitation)"
                 " VALUES ('f', 'R', 'f', 1, now(), %s, 'x', 'A')", (t1,))
    conn.execute("UPDATE mode_settings SET conv_per_v = 1e-7, updated_by = 'shifter' WHERE levitation = 'A'")
    # Renamed in the configuration: the same levitation. Its file and its edited mode follow.
    b = Levitation("B", t1, modes=(Mode("mode1", 41.0),))
    pg.seed((default, b))
    assert levitations()[1:] == [("B", t1, "config")]
    assert conn.execute("SELECT levitation FROM files").fetchone() == ("B",)
    assert conn.execute(ROWS_SQL).fetchall()[0] == ("B", "mode1", 41.0, 1e-7, "shifter")
    # Begun on the website, then configured at that time: the configuration's from then on.
    conn.execute("INSERT INTO levitations (name, since, updated_by) VALUES ('W', %s, 'shifter')", (t2,))
    pg.levitations()                                         # the worker gives it the modes of B
    c = Levitation("C", t2, modes=(Mode("mode1", 50.0),))
    pg.seed((default, b, c))
    assert levitations()[1:] == [("B", t1, "config"), ("C", t2, "config")]
    assert conn.execute(ROWS_SQL).fetchall()[1] == ("C", "mode1", 50.0, None, "config")
    assert not caplog.records
    # Dated anew: another levitation. The old one goes, and a warning names its edited mode.
    pg.seed((default, replace(b, since=t1 + timedelta(days=1)), c))
    assert levitations()[1:] == [("B", t1 + timedelta(days=1), "config"), ("C", t2, "config")]
    assert conn.execute("SELECT levitation FROM files").fetchone() == (None,)        # to be measured again
    (record,) = caplog.records
    assert record.getMessage().endswith("B/mode1 by shifter: f0_hz 41.0, half_width_hz 0.5, check_snr False, "
                                        "conv_per_v 1e-07, modal_mass None, q None")
    # No longer configured: gone. A name another levitation has: left out, and the start goes on.
    conn.execute("INSERT INTO levitations (name, since, updated_by) VALUES ('D', %s, 'shifter')", (t3,))
    pg.seed((default, Levitation("D", t1)))
    assert levitations() == [("default", BEGINNING, "config"), ("D", t3, "shifter")]
    assert caplog.records[-1].getMessage().startswith("not applied, because another levitation has the name: "
                                                      f"levitation D since {t1.isoformat()}")


@needs_db
def test_the_configuration_wins_over_the_worker_but_not_over_a_person(empty_schema, caplog):
    from poldq.config import BEGINNING, Levitation, Mode

    conn, pg = empty_schema
    pg.init_schema()
    given = lambda *modes: (Levitation("default", BEGINNING, modes=modes),)
    rows = lambda: conn.execute("SELECT name, f0_hz, half_width_hz, check_snr, source, updated_by FROM mode_settings "
                                "ORDER BY name").fetchall()
    pg.seed(given(Mode("mode1"), Mode("mode2"), Mode("mode3")))
    for name, f0 in (("mode1", 41.0), ("mode2", 65.0)):                    # found by the worker
        conn.execute("UPDATE mode_settings SET f0_hz = %s, updated_by = 'poldq' WHERE name = %s", (f0, name))
    conn.execute("UPDATE mode_settings SET f0_hz = 90.0, source = 'manual', updated_by = 'shifter' "
                 "WHERE name = 'mode3'")
    configured = given(Mode("mode1", half_width_hz=0.3), Mode("mode2", 66.0), Mode("mode3", 89.0, check_snr=True))
    for _ in range(2):                                     # said at every start
        caplog.clear()
        pg.seed(configured)
        assert rows() == [("mode1", 41.0, 0.3, False, "auto", "config"),       # no frequency given: the found one stays
                          ("mode2", 66.0, 0.5, False, "manual", "config"),
                          ("mode3", 90.0, 0.5, False, "manual", "shifter")]
        (record,) = caplog.records
        assert record.getMessage().endswith("edited the mode on the website: default/mode3 by shifter: "
                                            "f0_hz 89.0 (in use: 90.0), check_snr True (in use: False)")
    # A mode the configuration no longer lists goes, unless a person edited it.
    pg.seed(given(Mode("mode1", half_width_hz=0.3)))
    assert [row[0] for row in rows()] == ["mode1", "mode3"]


@needs_db
def test_a_mode_that_swings_high_is_not_a_lost_lock(empty_schema):
    conn, pg = empty_schema
    pg.init_schema()
    t = datetime(2026, 2, 1, tzinfo=timezone.utc)
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, worker_version)"
                 " VALUES ('f', 'R', 'f', 1, %s, %s, %s, 'x')", (t, t, t + timedelta(seconds=60)))
    springs, mode = 0.1 ** 2, 0.45 ** 2                    # V^2: the mode holds 95 % of the variance
    conn.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s) VALUES ('f', %s, %s, 0, 0.0)",
                 (t, math.sqrt(springs + mode)))
    conn.execute("INSERT INTO band_power (path, t, f_lo, f_hi, power_v2) VALUES ('f', %s, 0.5, 1.0, %s)", (t, springs))
    state = lambda: conn.execute("SELECT state, lf_share::float8 FROM readout_state").fetchone()
    assert state() == ("out of lock", pytest.approx(0.047, abs=0.001))       # a line nobody tracks
    conn.execute("INSERT INTO modes (path, t, mode, line_power_v2) VALUES ('f', %s, 'mode1', %s)", (t, mode))
    assert state() == ("in lock", pytest.approx(1.0))
    conn.execute("UPDATE modes SET line_power_v2 = %s", (1.01 * (springs + mode),))        # more than the variance
    assert state() == ("in lock", 1.0)
    conn.execute("DELETE FROM band_power")
    assert state() == ("in lock", None)                                      # not measured is not 100 %


# -- the logbook ---------------------------------------------------------------------

def logbook_grant() -> str:
    """The statement of nix/module.nix that gives role poldq_settings its
    rights on the logbook."""
    module = PROJECT / "nix" / "module.nix"
    if not module.exists():
        pytest.skip("the package is built without the folder nix")
    (grant,) = [line.strip() for line in module.read_text().splitlines()
                if line.strip().startswith("GRANT") and " ON logbook TO poldq_settings;" in line]
    return grant


@pytest.fixture
def forms_role(empty_schema):
    """A connection as a role of this test with the module's rights of role
    poldq_settings on the logbook (roles belong to the whole server)."""
    import psycopg

    conn, pg = empty_schema
    pg.init_schema()
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    role = f"{schema}_settings"
    conn.execute(f"CREATE ROLE {role} NOLOGIN")
    try:
        conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        conn.execute(logbook_grant().replace("poldq_settings", role))
        dsn = psycopg.conninfo.make_conninfo(DSN, options=f"-c search_path={schema} -c role={role}")
        with psycopg.connect(dsn, autocommit=True) as form:
            yield conn, form, dsn
    finally:
        conn.execute(f"DROP OWNED BY {role}")
        conn.execute(f"DROP ROLE {role}")


@needs_db
def test_the_logbook_takes_only_entries_that_make_sense(empty_schema):
    import psycopg

    conn, pg = empty_schema
    pg.init_schema()
    entry = "INSERT INTO logbook (t, t_end, text, who, entered_as) VALUES (%s, %s, %s, %s, %s) RETURNING id"
    t = datetime(2026, 3, 1, 9, tzinfo=timezone.utc)
    conn.execute(entry, (t, t + timedelta(hours=1), "a" * 500, "x" * 40, "x" * 200))
    conn.execute(entry, (t, None, " a moment\n", "", ""))
    for t_entry, t_end, text, who in (
            (t, None, "", ""), (t, None, " \t\r\n ", ""), (t, None, "a" * 501, ""),   # empty, too long
            (t, None, "a" * 500 + " ", ""), (t, None, "a" * 500 + " " * 100000, ""),  # too long with blanks
            (t, None, "x", "x" * 41),
            (t, t, "x", ""), (t, t - timedelta(seconds=1), "x", ""),                  # a period that ends before it begins
            ("infinity", None, "x", ""), ("-infinity", None, "x", ""), (t, "infinity", "x", "")):
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(entry, (t_entry, t_end, text, who, ""))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(entry, (t, None, "x", "", "x" * 201))
    for t_entry, text in ((None, "x"), (t, None)):
        with pytest.raises(psycopg.errors.NotNullViolation):
            conn.execute(entry, (t_entry, None, text, "", ""))
    assert conn.execute("SELECT count(*), min(who), max(created_at) <= now() FROM logbook WHERE struck_at IS NULL"
                        ).fetchone() == (2, "", True)


@needs_db
def test_the_forms_role_writes_an_entry_and_crosses_it_out_and_nothing_else(forms_role, tmp_path, capsys):
    import psycopg

    conn, form, dsn = forms_role
    text = "it's a \\ test\nof $__timeFilter(t) and ${payload.text}: 5 µK"
    write = as_sent(LOGBOOK_WRITE, "someone", t="'2026-03-01T10:00:00+01:00'", t_end="NULL",
                    text=hex_literal(text), who=hex_literal("AB"))
    (entry,), = form.execute(write).fetchall()
    assert form.execute("SELECT t, t_end, text, who, entered_as, struck_at FROM logbook WHERE id = %s",
                        (entry,)).fetchone() == (
        datetime(2026, 3, 1, 9, tzinfo=timezone.utc), None, text, "AB", "someone", None)
    strike = as_sent(LOGBOOK_STRIKE, id=str(entry))
    assert form.execute(strike).fetchall() == [(entry,)]
    assert form.execute(strike).fetchall() == []                     # once
    for statement in (f"DELETE FROM logbook WHERE id = {entry}",
                      f"UPDATE logbook SET text = 'changed' WHERE id = {entry}",
                      f"UPDATE logbook SET t = now() WHERE id = {entry}",
                      "INSERT INTO logbook (id, t, text, entered_as) OVERRIDING SYSTEM VALUE VALUES (99, now(), 'x', '')",
                      "INSERT INTO logbook (t, text, entered_as, created_at) VALUES (now(), 'x', '', now())",
                      "INSERT INTO logbook (t, text, entered_as, struck_at) VALUES (now(), 'x', '', now())",
                      "SELECT count(*) FROM files"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            form.execute(statement)
    assert conn.execute("SELECT count(*), min(text) FROM logbook").fetchone() == (1, text)
    # poldq check-sql plans both requests as this role: it may write them.
    path = tmp_path / "logbook.json"
    path.write_text(json.dumps({"panels": [
        {"type": sqlcheck.FORM_PANEL, "title": title, "options": {"update": {"payload": {"rawSql": sql}}}}
        for title, sql in (("Write", LOGBOOK_WRITE), ("Cross out", LOGBOOK_STRIKE))]}))
    assert sqlcheck.main(["--dsn", dsn, str(path)]) == 0
    out = capsys.readouterr().out
    assert "2 queries parsed and executed OK, 0 failed" in out and "only parsed" not in out


@needs_db
def test_init_db_keeps_the_logbook_and_brings_it_to_a_database_without_it(empty_schema):
    conn, pg = empty_schema
    pg.init_schema()
    entry = "INSERT INTO logbook (t, text, entered_as) VALUES (now(), 'x', '') RETURNING id"
    (first,), = conn.execute(entry).fetchall()
    conn.execute("UPDATE logbook SET struck_at = now()")
    before = conn.execute("SELECT * FROM logbook").fetchall()
    pg.init_schema()
    assert conn.execute("SELECT * FROM logbook").fetchall() == before
    assert conn.execute(entry).fetchone() == (first + 1,)
    # A database of an older version, without the table.
    conn.execute("DROP TABLE logbook")
    pg.init_schema()
    assert conn.execute(entry).fetchone() == (1,)
    assert conn.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND indexname = 'logbook_t'"
                        ).fetchone()[0].endswith("USING btree (t)")
