"""schema.sql and the SQL the store sends must agree.

No database is needed: schema.sql and every statement are parsed with pglast,
which is the real PostgreSQL parser. What this cannot prove (that PostgreSQL
accepts the values, that the views return what we expect) is covered by
tests/test_integration_pg.py, which needs a live database.
"""

import math
import re
from importlib import resources

import pytest
from pglast import ast, parse_sql
from pglast.enums import DropBehavior, ObjectType

from conftest import assert_columns_exist
from poldq import sqlcheck, store


def parse_one(sql: str):
    """Parse one statement written with psycopg placeholders."""
    (raw,) = parse_sql(re.sub(r"%(\(\w+\))?s", "NULL", sql))
    return raw.stmt


def test_schema_parses_and_has_the_expected_relations(schema):
    assert set(schema.tables) == {
        "files", "checks", "chunks", "modes", "band_power", "spectra", "spectra_low", "spectra_fine", "spectrogram",
        "spectrogram_bands",
        "compression", "heartbeat", "detected_lines", "levitations", "mode_settings", "logbook"}
    assert schema.views == {"run_reference", "file_timeline", "unreadable_files",
                            "livetime_daily", "spectrogram_long", "spectra_long", "mode_temperature",
                            "readout_state"}
    assert set(schema.tables) | schema.views == sqlcheck.schema_relations()


def test_views_have_the_columns_the_worker_and_its_tests_read(schema):
    files = list(schema.tables["files"])
    assert schema.columns["run_reference"] == [
        "run", "n_files", "n_samples_mode", "fs_mode", "rms_ref", "adc_step_ref"]
    # every column of files, then the run-relative ones
    assert schema.columns["file_timeline"] == files + ["gap_before_s", "segment", "flags", "verdict"]
    assert schema.columns["unreadable_files"] == [
        "path", "run", "name", "size_bytes", "mtime", "error", "processed_at", "reason"]
    assert schema.columns["livetime_daily"] == ["run", "day", "n_files", "live_s", "good_live_s"]
    assert schema.columns["spectrogram_long"] == ["path", "run", "t", "band", "f_lo", "f_hi", "psd_db"]
    assert schema.columns["spectra_long"] == ["path", "run", "t_start", "freq_hz", "psd"]
    assert schema.columns["readout_state"] == [
        "path", "run", "t", "t_end", "state", "reason", "n_jumps", "flat_s", "max_step_v", "min", "max",
        "lf_share"]


def test_views_are_dropped_and_created_again_every_time():
    # `poldq init-db` on an existing database relies on this: CREATE OR
    # REPLACE refuses a view whose columns have moved, and CREATE alone
    # refuses a view that exists.
    statements = [raw.stmt for raw in parse_sql(resources.files("poldq").joinpath("schema.sql").read_text())]
    (drop,) = [s for s in statements if isinstance(s, ast.DropStmt)]
    views = [s for s in statements if isinstance(s, ast.ViewStmt)]
    assert drop.removeType == ObjectType.OBJECT_VIEW and drop.missing_ok
    assert drop.behavior == DropBehavior.DROP_RESTRICT        # nobody else's view is deleted with ours
    assert {name[-1].sval for name in drop.objects} == {v.view.relname for v in views}
    assert statements.index(drop) < min(statements.index(v) for v in views)
    assert not any(v.replace for v in views)


def test_heartbeat_ok_cannot_be_missing(schema):
    ok = schema.tables["heartbeat"]["ok"]
    assert (ok.type, ok.not_null, ok.has_default) == ("bool", True, True)
    # The store names every column in its INSERT, so the default never
    # applies: the worker must always give a value (tests/test_worker.py).
    assert "ok" in store.TABLES["heartbeat"]


def test_store_writes_exactly_the_columns_of_the_schema(schema):
    # store.TABLES is what the INSERT statements are built from (see below),
    # so this compares the code that writes with the schema, not two lists.
    # People write the logbook, through Grafana; the worker never does.
    assert set(store.TABLES) == set(schema.tables) - {"logbook"}
    for table, columns in store.TABLES.items():
        assert len(set(columns)) == len(columns), table
        assert set(columns) == set(schema.tables[table]), table


@pytest.mark.parametrize("table", sorted(store.TABLES))
def test_insert_statement_matches_the_schema(schema, table):
    stmt = parse_one(store.insert_sql(table))
    assert isinstance(stmt, ast.InsertStmt)
    assert stmt.relation.relname == table
    columns = [c.name for c in stmt.cols]
    assert tuple(columns) == store.TABLES[table]
    assert set(columns) <= set(schema.tables[table])
    (values,) = stmt.selectStmt.valuesLists
    assert len(values) == len(columns)
    # a cast in the statement must name the column's real type
    for column, value in zip(columns, values):
        if isinstance(value, ast.TypeCast):
            declared = schema.tables[table][column]
            assert value.typeName.names[-1].sval == declared.type
            assert bool(value.typeName.arrayBounds) == declared.is_array


def test_single_precision_columns_are_exactly_those_of_the_schema(schema):
    expected = {(table, name): "real[]" if column.is_array else "real"
                for table, columns in schema.tables.items()
                for name, column in columns.items() if column.type == "float4"}
    assert store.REAL_COLUMNS == expected
    # and no other array columns exist that the store would not cast
    arrays = {(t, n) for t, cols in schema.tables.items() for n, c in cols.items() if c.is_array}
    assert arrays <= set(store.CASTS)


def test_deleting_the_files_row_removes_every_row_of_a_file(schema):
    # write_file relies on ON DELETE CASCADE to replace ALL rows of a file.
    assert store.FILE_TABLES[0] == "files"
    cascading = {table for table, parents in schema.cascades.items() if "files" in parents}
    assert set(store.FILE_TABLES[1:]) == cascading
    for table in store.FILE_TABLES:
        assert "path" in schema.tables[table]
    stmt = parse_one(store.DELETE_FILE_SQL)
    assert isinstance(stmt, ast.DeleteStmt) and stmt.relation.relname == "files"
    assert stmt.whereClause is not None
    assert schema.primary["files"] == {"path"}


@pytest.mark.parametrize("table, key", [("heartbeat", "worker")])
def test_upsert_statements(schema, table, key):
    stmt = parse_one(store.upsert_sql(table, key))
    assert isinstance(stmt, ast.InsertStmt) and stmt.relation.relname == table
    conflict = stmt.onConflictClause
    assert [e.name for e in conflict.infer.indexElems] == [key]
    assert schema.primary[table] == {key}          # ON CONFLICT needs a unique key
    updated = {target.name for target in conflict.targetList}
    assert updated == set(store.TABLES[table]) - {key}


def test_bands_are_replaced_as_a_whole(schema):
    stmt = parse_one(store.DELETE_BANDS_SQL)
    assert isinstance(stmt, ast.DeleteStmt) and stmt.relation.relname == "spectrogram_bands"
    assert stmt.whereClause is None


@pytest.mark.parametrize("sql", [store.KNOWN_SQL, store.STATUS_HEARTBEAT_SQL,
                                 store.STATUS_VERDICTS_SQL, store.STATUS_UNREADABLE_SQL,
                                 store.MODE_SETTINGS_SQL, store.EDITED_SQL, store.LEVITATIONS_SQL])
def test_select_statements_read_only_schema_relations(schema, sql):
    relations, _ = sqlcheck.relations_read(sql)
    assert relations and relations <= set(schema.tables) | schema.views
    assert_columns_exist(sql, schema.columns)


def test_status_reads_what_the_command_prints(schema):
    # cli._status looks these up by name in each heartbeat row.
    stmt = parse_one(store.STATUS_HEARTBEAT_SQL)
    outputs = [target.name or target.val.fields[-1].sval for target in stmt.targetList]
    assert outputs == ["worker", "version", "age_s", "n_pending", "last_path", "message", "ok"]


def test_known_reads_columns_that_exist(schema):
    from pglast.visitors import Visitor

    class ColumnRefs(Visitor):
        found = None

        def visit_ColumnRef(self, ancestors, node):
            self.found.append(tuple(field.sval for field in node.fields))

    stmt = parse_one(store.KNOWN_SQL)
    # One output column per field of Known, after the path, in the same order.
    outputs = [target.name or target.val.fields[-1].sval for target in stmt.targetList]
    assert outputs == ["path", *store.Known.__dataclass_fields__]
    # Every column is written alias.column and exists in that alias's table.
    join = stmt.fromClause[0]
    tables = {side.alias.aliasname: side.relname for side in (join.larg, join.rarg)}
    assert tables == {"f": "files", "c": "compression"}
    assert join.jointype.name == "JOIN_LEFT"      # a file without a compression row is still listed
    tables["l"] = "levitations"                    # of the subquery
    refs = ColumnRefs()
    refs.found = []
    refs(stmt)
    assert len(refs.found) >= 8
    for alias, column in refs.found:
        assert column in schema.tables[tables[alias]], (alias, column)


def test_kept_copy_reads_a_file_its_copy_and_its_readable_check(schema):
    stmt = parse_one(store.KEPT_COPY_SQL)
    # KeptCopy is built from the columns in this order.
    outputs = [target.name or target.val.fields[-1].sval for target in stmt.targetList]
    assert outputs == ["n_samples", "props", "detail", *store.TABLES["compression"]]
    # Inner joins: a file without a kept copy or a 'readable' check gives no row.
    (join,) = stmt.fromClause
    assert join.jointype.name == join.larg.jointype.name == "JOIN_INNER"
    sides = (join.larg.larg, join.larg.rarg, join.rarg)
    assert {side.alias.aliasname: side.relname for side in sides} == {"f": "files", "c": "compression",
                                                                       "r": "checks"}
    assert_columns_exist(store.KEPT_COPY_SQL, schema.columns)


def test_the_configuration_changes_its_own_rows_and_the_workers(schema):
    from pglast.stream import RawStream

    # A levitation is the row at its time: the configuration may rename it.
    seed = parse_one(store.SEED_LEVITATION_SQL)
    assert seed.relation.relname == "levitations"
    conflict = seed.onConflictClause
    assert [e.name for e in conflict.infer.indexElems] == ["since"]
    assert {t.name for t in conflict.targetList} == {"name", "note", "updated_by"}
    # Its modes: all of a row, but not of one a person edited.
    seed = parse_one(store.SEED_MODE_SQL)
    conflict = seed.onConflictClause
    key = [e.name for e in conflict.infer.indexElems]
    assert set(key) == schema.primary["mode_settings"]
    assert {t.name for t in conflict.targetList} == set(store.TABLES["mode_settings"]) - set(key)
    where = RawStream()(conflict.whereClause)
    assert where.startswith("mode_settings.updated_by IN ('config', 'poldq') AND ") and "IS DISTINCT FROM" in where
    for sql, table in ((store.DROP_LEVITATIONS_SQL, "levitations"), (store.DROP_MODES_SQL, "mode_settings")):
        drop = parse_one(sql)
        assert drop.relation.relname == table and "updated_by" in RawStream()(drop.whereClause)


def test_mode_settings_statements(schema):
    # the store reads the levitation, then the columns of config.Mode, in its order, then source
    stmt = parse_one(store.MODE_SETTINGS_SQL)
    outputs = [target.val.fields[-1].sval for target in stmt.targetList]
    from poldq.config import Mode
    assert outputs == ["levitation", *Mode.__dataclass_fields__, "source"]
    assert schema.primary["mode_settings"] == {"levitation", "name"}
    assert schema.cascades["mode_settings"] == {"levitations"}
    fill = parse_one(store.FILL_MODE_SQL)
    assert isinstance(fill, ast.UpdateStmt) and fill.relation.relname == "mode_settings"
    assert {t.name for t in fill.targetList} <= set(schema.tables["mode_settings"])
    assert {t.name for t in fill.targetList} == {"f0_hz", "updated_at", "updated_by"}
    filled = parse_one(store.FILLED_SQL)
    assert filled.relation.relname == "levitations" and [t.name for t in filled.targetList] == ["filled_at"]


def test_mode_settings_keeps_out_numbers_that_are_not_finite():
    # PostgreSQL orders NaN above every number, so "> 0" alone lets NaN and
    # infinity in; one such row (written with SQL, not through the form)
    # would keep store.auto_f0 from ever filling a mode.
    from pglast.enums import ConstrType
    from pglast.stream import RawStream

    statements = parse_sql(resources.files("poldq").joinpath("schema.sql").read_text())
    (create,) = [raw.stmt for raw in statements
                 if isinstance(raw.stmt, ast.CreateStmt) and raw.stmt.relation.relname == "mode_settings"]
    checks = {column.colname: [RawStream()(c.raw_expr) for c in column.constraints or ()
                               if c.contype == ConstrType.CONSTR_CHECK]
              for column in create.tableElts if isinstance(column, ast.ColumnDef)}
    assert checks["f0_hz"] == ["f0_hz > 0 AND f0_hz < 'Infinity'"]
    assert checks["half_width_hz"] == ["half_width_hz > 0 AND half_width_hz < 'Infinity'"]
    settings = [("mode1", 41.3125, math.nan, "manual"), ("mode4", None, 0.5, "auto")]
    assert store.auto_f0(settings, [120.0]) == {}                 # what the checks prevent


def test_mode_settings_columns(schema):
    columns = schema.tables["mode_settings"]
    assert not columns["f0_hz"].not_null                          # NULL = to be detected
    for name in ("half_width_hz", "check_snr", "source", "updated_at"):
        assert columns[name].not_null and columns[name].has_default, name
    assert schema.cascades["detected_lines"] == {"files"}
    assert schema.primary["detected_lines"] == {"path", "rank"}
