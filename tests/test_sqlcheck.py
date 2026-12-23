import json

import pytest

from conftest import LOGBOOK_STRIKE, LOGBOOK_WRITE, as_sent, hex_literal
from poldq import sqlcheck
from poldq.sqlcheck import Query, SqlCheckError, check_query, substitute

KNOWN = sqlcheck.schema_relations()


def check(sql, variables=None):
    return check_query(Query("test", sql), KNOWN, variables)


# -- macro substitution --------------------------------------------------------------------

def test_time_macros():
    assert substitute("WHERE $__timeFilter(t_start)") == (
        f"WHERE t_start BETWEEN {sqlcheck.TIME_FROM} AND {sqlcheck.TIME_TO}")
    assert substitute("t > $__timeFrom() AND t < $__timeTo()") == (
        f"t > {sqlcheck.TIME_FROM} AND t < {sqlcheck.TIME_TO}")


def test_time_group_macros():
    assert substitute("SELECT $__timeGroup(t, '1h')") == "SELECT floor(extract(epoch from t)/60)*60"
    assert substitute("SELECT $__timeGroupAlias(t, $__interval)") == (
        'SELECT floor(extract(epoch from t)/60)*60 AS "time"')


@pytest.mark.parametrize("fill", ["NULL", "previous", "0", "-1.5"])
def test_time_group_takes_a_fill_value_that_is_not_sent_to_the_database(fill):
    assert substitute(f"SELECT $__timeGroup(t, '1h', {fill})") == substitute("SELECT $__timeGroup(t, '1h')")
    assert substitute(f"SELECT $__timeGroupAlias(t, $__interval, {fill})") == (
        'SELECT floor(extract(epoch from t)/60)*60 AS "time"')


def test_time_bounds_are_untyped_strings_as_in_grafana():
    # Grafana sends '2026-...Z' without a cast. If sqlcheck added one, a query
    # that only works with the cast would pass here and fail in Grafana.
    assert "::" not in sqlcheck.TIME_FROM + sqlcheck.TIME_TO
    assert substitute("$__timeFrom()::timestamptz") == sqlcheck.TIME_FROM + "::timestamptz"


# The PostgreSQL datasource finds a macro with \$(name)\(([^\)]*)\), splits
# the arguments at every comma and removes only blanks around them
# (grafana-postgresql-datasource 13.0.7, pinned in nix/module.nix,
# pkg/postgresql/macros.go; the same rules as the datasource built into
# Grafana 13.0). The next three tests hold sqlcheck to that.

@pytest.mark.parametrize("sql, message", [
    # Grafana would take 'coalesce(t_start' and 'now(' as the arguments and leave '))' behind.
    ("$__timeFilter(coalesce(t_start, now()))", "holds parentheses"),
    # Grafana would take t_start as the step and never see the fill value.
    ("$__timeGroup(date_trunc('day', t_start), '1d', NULL)", "holds parentheses"),
    ("$__timeGroupAlias(t, $__interval, coalesce(0))", "holds parentheses"),
    # Grafana would not expand these at all and send them to PostgreSQL as they are.
    ("$__timeFilter (t_start)", "blank between"),
    ("$__timeFrom\n()", "blank between"),
    # Grafana removes blanks around an argument, but no line break or tab,
    # and then cannot read the step or the fill value.
    ("$__timeGroup(t,\n'1h')", "second argument"),
    ("$__timeGroup(t, '1h',\tNULL)", "third argument"),
    ("$__timeGroup(t, 'hourly')", "second argument"),
    ("$__timeGroup(t, '0s')", "second argument"),            # the plugin would divide by 0
])
def test_a_macro_is_refused_in_the_forms_grafana_does_not_expand(sql, message):
    with pytest.raises(SqlCheckError, match=message):
        substitute(sql)


def test_macro_arguments_are_split_at_commas_and_blanks_around_them_are_dropped():
    assert substitute("$__timeGroup( t ,'1h' , previous )") == "floor(extract(epoch from t)/60)*60"
    assert substitute("$__timeGroup(\n  c.t, $__interval, NULL)").split() == (
        "floor(extract(epoch from c.t)/60)*60".split())     # a line break before the column is harmless
    assert substitute("x > $__timeFrom( )") == f"x > {sqlcheck.TIME_FROM}"       # blanks are no argument
    with pytest.raises(SqlCheckError, match="takes 1 argument"):
        substitute("$__timeFilter()")


def test_time_group_before_a_comma_is_read_as_time_group_alias():
    """Grafana does this "for pre 5.3 compatibility": a comma directly after
    the first place the macro stands turns every copy of it into
    $__timeGroupAlias. In a SELECT list that only names the column. In GROUP
    BY it is a syntax error, which the parser then reports here as well."""
    assert substitute("SELECT $__timeGroup(t, '1h'), 1") == (
        'SELECT floor(extract(epoch from t)/60)*60 AS "time", 1')
    assert substitute("SELECT $__timeGroup(t, '1h') , 1") == "SELECT floor(extract(epoch from t)/60)*60 , 1"
    with pytest.raises(SqlCheckError, match="does not parse"):
        check("SELECT avg(rms) FROM chunks GROUP BY $__timeGroup(t, '1h'), path")
    # The first place decides for all: here the second copy gets the alias too.
    with pytest.raises(SqlCheckError, match="does not parse"):
        check("SELECT $__timeGroup(t, '1h'), avg(rms) FROM chunks GROUP BY $__timeGroup(t, '1h')")
    check("SELECT $__timeGroup(t, '1h') AS \"time\", avg(rms) FROM chunks GROUP BY $__timeGroup(t, '1h')")


def test_interval_tokens():
    assert substitute("x / $__interval_ms") == "x / 60000"
    assert substitute("'$__interval'") == "'1m'"


def test_variables():
    assert substitute("run IN (${run:sqlstring})") == "run IN ('x')"            # default value
    assert substitute("run IN (${run:sqlstring})", {"run": "Run01,Run02"}) == "run IN ('Run01','Run02')"
    assert substitute("f = ${file:sqlstring}", {"file": "it's"}) == "f = 'it''s'"   # quotes doubled


def test_whole_query_after_substitution_is_valid_sql():
    sql = check("""
        SELECT $__timeGroupAlias(t, $__interval), mode, avg(snr_db)
        FROM modes JOIN files USING (path)
        WHERE $__timeFilter(t) AND run IN (${run:sqlstring}) AND mode IN (${mode:sqlstring})
        GROUP BY 1, 2 ORDER BY 1""", {"run": "Run01_2026_April", "mode": "mode1,mode2"})
    assert "$" not in sql and "'mode1','mode2'" in sql


# -- rejections ------------------------------------------------------------------------------

@pytest.mark.parametrize("sql, message", [
    ("SELECT $__unixEpochFilter(t) FROM files", "not allowed"),               # macro not on the list
    ("SELECT 1 FROM files WHERE $__timeFilter(t, 1)", "takes 1 argument"),
    ("SELECT $__timeGroup(t) FROM files", "takes 2 or 3 argument"),
    ("SELECT $__timeGroup(t, '1h', NULL, 4) FROM files", "takes 2 or 3 argument"),
    ("SELECT $__timeGroup(t, '1h', null) FROM files", "third argument"),       # Grafana takes NULL only
    ("SELECT 1 FROM files WHERE $__timeFilter(t", "unbalanced"),
    ("SELECT 1 FROM files -- a note", "SQL comment"),
    ("SELECT /* a note */ 1 FROM files", "SQL comment"),
    ("SELECT 1 FROM files WHERE run = '$run'", "unsupported variable"),       # bare $var
    ("SELECT 1 FROM files WHERE run IN (${run})", "unsupported variable"),    # no :sqlstring
    ("SELECT 1 FROM files WHERE run IN (${run:csv})", "unsupported variable"),
    ("SELECT 1 FROM files WHERE run IN ([[run]])", "does not parse"),
    ("SELEC 1", "does not parse"),
    ("DELETE FROM files", "only SELECT"),
    ("UPDATE files SET quality = 'good'", "only SELECT"),
    ("SELECT 1; DROP TABLE files", "only SELECT"),
    ("INSERT INTO checks VALUES ('a', 'b', 'good')", "only SELECT"),
    # A SELECT that writes or locks rows, also inside a WITH or a subquery.
    ("WITH u AS (UPDATE mode_settings SET f0_hz = NULL, source = 'auto' RETURNING name) "
     "SELECT name FROM u", "only SELECT is allowed, found UpdateStmt in a WITH"),
    ("WITH d AS (DELETE FROM files RETURNING path) SELECT path FROM d", "found DeleteStmt in a WITH"),
    ("WITH i AS (INSERT INTO checks VALUES ('a', 'b', 'good') RETURNING path) SELECT path FROM i",
     "found InsertStmt in a WITH"),
    ("WITH m AS (MERGE INTO mode_settings s USING files f ON s.name = f.path"
     " WHEN MATCHED THEN DELETE RETURNING s.name) SELECT name FROM m", "found MergeStmt in a WITH"),
    ("SELECT name FROM mode_settings FOR UPDATE", "locks rows"),
    ("SELECT * FROM (SELECT name FROM mode_settings FOR SHARE) AS s", "locks rows"),
    ("SELECT path INTO TEMP heartbeat FROM files", "creates a table"),       # heartbeat is a known name
])
def test_rejections(sql, message):
    with pytest.raises(SqlCheckError, match=message):
        check(sql)


# -- relation check ----------------------------------------------------------------------------

def test_schema_relations_are_the_tables_and_views():
    # The relations of the real schema.sql are pinned in test_schema.py.
    assert sqlcheck.schema_relations("CREATE TABLE a (x int); CREATE VIEW b AS SELECT 1") == {"a", "b"}


def test_unknown_relation_is_rejected():
    with pytest.raises(SqlCheckError, match=r"not in schema.sql: \['pg_user'\]"):
        check("SELECT * FROM pg_user")
    with pytest.raises(SqlCheckError, match="file_timelin"):
        check("SELECT verdict FROM file_timelin")                              # a typo
    with pytest.raises(SqlCheckError, match="secrets"):
        check("SELECT * FROM files WHERE path IN (SELECT path FROM secrets)")  # also in subqueries


def test_cte_names_and_joins_are_understood():
    check("WITH recent AS (SELECT * FROM file_timeline WHERE segment > 1) "
          "SELECT r.path, c.status FROM recent r LEFT JOIN compression c USING (path)")
    with pytest.raises(SqlCheckError, match="elsewhere"):
        check("WITH recent AS (SELECT * FROM elsewhere) SELECT * FROM recent")
    relations, ctes = sqlcheck.relations_read("WITH a AS (SELECT 1 FROM files) SELECT * FROM a, chunks")
    assert (relations, ctes) == ({"a", "files", "chunks"}, {"a"})


# -- finding queries and the command ---------------------------------------------------------------

def dashboard(*queries):
    return {"title": "Signal", "uid": "poldq-signal", "panels": [
        {"title": f"Panel {i}", "targets": [{"refId": "A", "rawSql": sql}]}
        for i, sql in enumerate(queries)]}


def test_find_queries_reports_where_each_one_is(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(json.dumps({**dashboard("SELECT 1", "SELECT 2"),
                                "templating": {"list": [{"name": "run", "query": {"rawSql": "SELECT 3"}}]}}))
    found = sqlcheck.find_queries(path)
    assert [q.raw for q in found] == ["SELECT 1", "SELECT 2", "SELECT 3"]
    assert "Signal/Panel 0/A" in found[0].source and str(path) in found[0].source


def test_main_exit_codes(tmp_path, capsys):
    good = tmp_path / "good"
    good.mkdir()
    (good / "a.json").write_text(json.dumps(dashboard("SELECT count(*) FROM files",
                                                      "SELECT at FROM heartbeat")))
    (good / "notes.txt").write_text("not json")                                # ignored
    assert sqlcheck.main([str(good)]) == 0
    assert "2 queries parsed OK, 0 failed" in capsys.readouterr().out

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(dashboard("SELECT 1 FROM files", "SELECT * FROM nowhere", "DROP TABLE files")))
    assert sqlcheck.main([str(good), str(bad)]) == 1
    captured = capsys.readouterr()
    assert "3 queries parsed OK, 2 failed" in captured.out
    assert captured.err.count("FAIL") == 2 and "Panel 1" in captured.err and "Panel 2" in captured.err

    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    assert sqlcheck.main([str(empty)]) == 1                                    # nothing found is suspicious
    assert "no rawSql" in capsys.readouterr().err


def test_main_plans_the_form_update_only_where_the_role_may_update(tmp_path, capsys, monkeypatch):
    # PostgreSQL checks privileges even for EXPLAIN: with a read-only role
    # (grafana, in the VM test) the form's UPDATE is only parsed.
    import contextlib
    import psycopg

    sent = []

    class Cursor:
        def __init__(self, may_update):
            self.may_update = may_update

        def execute(self, sql, params=None):
            sent.append(sql)

        def fetchone(self):
            return (self.may_update,)

        def fetchmany(self, n):
            return []

    class Connection:
        def __init__(self, may_update):
            self.may_update = may_update

        def transaction(self):
            return contextlib.nullcontext()

        def cursor(self):
            return contextlib.nullcontext(Cursor(self.may_update))

    path = tmp_path / "form.json"
    path.write_text(json.dumps({"panels": [
        {"type": "table", "title": "T", "targets": [{"refId": "A", "rawSql": "SELECT name FROM mode_settings"}]},
        {"type": sqlcheck.FORM_PANEL, "title": "F", "options": {"update": {"payload": {"rawSql": UPDATE}}}},
    ]}))
    for may_update, explained, summary in [(True, 1, "2 queries parsed and executed OK, 0 failed"),
                                          (False, 0, "1 queries parsed and executed OK, 0 failed")]:
        sent.clear()
        monkeypatch.setattr(psycopg, "connect", lambda dsn, autocommit: Connection(may_update))
        assert sqlcheck.main(["--dsn", "postgresql:///x", str(path)]) == 0
        assert sum(sql.startswith("EXPLAIN UPDATE mode_settings") for sql in sent) == explained
        out = capsys.readouterr().out
        assert summary in out
        assert ("1 form update(s) only parsed" in out) is not may_update


# -- the update request of a form panel ----------------------------------------------------

UPDATE = """UPDATE mode_settings
SET f0_hz = ${payload.f0_hz}, source = 'manual', updated_at = now(),
    updated_by = ${__user.login:sqlstring}
WHERE levitation = ${payload.levitation} AND name = ${payload.name}
RETURNING name"""


def form_panel(update_sql, read_sql="SELECT name, f0_hz FROM mode_settings WHERE name = ${payload.name}"):
    def request(raw):
        return {"method": "datasource", "payload": {"refId": "A", "rawSql": raw}}
    return {"title": "Signal", "panels": [{
        "title": "Form", "type": sqlcheck.FORM_PANEL,
        "targets": [{"refId": "A", "rawSql": "SELECT name FROM mode_settings"}],
        "options": {"initial": request(read_sql), "update": request(update_sql)}}]}


def form_queries(tmp_path, update_sql, **kwargs):
    path = tmp_path / "form.json"
    path.write_text(json.dumps(form_panel(update_sql, **kwargs)))
    return {q.kind: q for q in sqlcheck.find_queries(path)}


def test_form_requests_are_found_by_where_they_are(tmp_path):
    queries = form_queries(tmp_path, UPDATE)
    assert set(queries) == {sqlcheck.SELECT, sqlcheck.FORM_READ, sqlcheck.FORM_UPDATE}
    sql = check_query(queries[sqlcheck.FORM_UPDATE], KNOWN)
    assert "$" not in sql
    check_query(queries[sqlcheck.FORM_READ], KNOWN)


@pytest.mark.parametrize("update_sql, message", [
    ("UPDATE files SET quality = 'good' WHERE path = ${payload.name}", "only update mode_settings"),
    ("UPDATE mode_settings SET name = 'x' WHERE levitation = ${payload.levitation} AND name = ${payload.name}", r"may not set \['name'\]"),
    ("UPDATE mode_settings SET f0_hz = ${payload.f0_hz}", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = (SELECT max(f_hz) FROM detected_lines) WHERE levitation = 'L' AND name = 'a'",
     "only to a constant"),
    ("UPDATE mode_settings SET f0_hz = 1 FROM files WHERE levitation = 'L' AND name = 'a'", "WITH or FROM"),
    ("DELETE FROM mode_settings WHERE name = ${payload.name}", "must be one UPDATE"),
    ("UPDATE mode_settings SET f0_hz = 1 WHERE levitation = 'L' AND name = 'a'; DROP TABLE files", "must be one UPDATE"),
    ("SELECT 1 FROM mode_settings", "must be one UPDATE"),
    ("UPDATE public.mode_settings SET f0_hz = 1 WHERE levitation = 'L' AND name = 'a'", "only update mode_settings"),
    ("UPDATE mode_settings SET f0_hz = ${f0} WHERE levitation = 'L' AND name = 'a'", "unsupported variable"),
    # One row, the mode the form names; not every row, not a choice of rows.
    ("UPDATE mode_settings SET f0_hz = NULL, source = 'auto' WHERE true", "needs a WHERE clause levitation ="),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name = name", "needs a WHERE clause levitation ="),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name = ${payload.name}", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE levitation = 'L' AND name = 'a' AND true", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE levitation = 'L' OR name = 'a'", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE levitation = 'L' AND name <> 'a'", "needs a WHERE"),
    # A levitation: one row of constants, and nothing else.
    ("INSERT INTO mode_settings (name) VALUES ('a')", "only insert into levitations"),
    ("INSERT INTO levitations (name, note) VALUES ('a', 'b')", "may insert only"),
    ("INSERT INTO levitations VALUES ('a', '2026-01-01')", "may insert only"),
    ("INSERT INTO levitations (name, since) SELECT name, t_start FROM files", "one row"),
    ("INSERT INTO levitations (name, since) VALUES ('a', now())", "one row of constants"),
    ("INSERT INTO levitations (name, since) VALUES ('a', '2026-01-01'), ('b', '2026-01-02')", "one row"),
    # A WITH inside the INSERT, before its VALUES, would read a relation unseen.
    ("INSERT INTO levitations (name, since) WITH f AS (SELECT * FROM nosuch) VALUES ('a', '2026-01-01')",
     "one row of VALUES and nothing else"),
    ("INSERT INTO levitations (name, since) VALUES ('a', '2026-01-01') LIMIT (SELECT count(*) FROM files)",
     "one row of VALUES and nothing else"),
    ("INSERT INTO levitations (name, since) VALUES ('a', '2026-01-01') ON CONFLICT (name) DO UPDATE SET note = 'x'",
     "ON CONFLICT"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name <> ${payload.name}", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name IN (${payload.name}, 'mode2')", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name = ANY ('{mode1,mode2}')", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE source = ${payload.name}", "needs a WHERE"),
    ("UPDATE mode_settings SET f0_hz = NULL WHERE name = (SELECT min(name) FROM mode_settings)",
     "needs a WHERE"),
])
def test_form_update_is_held_to_mode_settings(tmp_path, update_sql, message):
    query = form_queries(tmp_path, update_sql)[sqlcheck.FORM_UPDATE]
    with pytest.raises(SqlCheckError, match=message):
        check_query(query, KNOWN)


BEGIN = "INSERT INTO levitations (name, since, updated_by) VALUES (${payload.name}, ${payload.since}, 'x') "
SET = "UPDATE mode_settings SET updated_by = {} WHERE levitation = ${{payload.levitation}} AND name = ${{payload.name}}"


@pytest.mark.parametrize("update_sql, message", [
    # What the levitation form may do on a conflict: give the row of that name the new values.
    (BEGIN + "ON CONFLICT (name) DO UPDATE SET since = (SELECT max(t_start) FROM files)", "ON CONFLICT"),
    (BEGIN + "ON CONFLICT (name) DO UPDATE SET name = 'renamed'", "ON CONFLICT"),
    (BEGIN + "ON CONFLICT (name) DO UPDATE SET since = EXCLUDED.updated_by", "ON CONFLICT"),
    (BEGIN + "ON CONFLICT (since) DO UPDATE SET since = EXCLUDED.since", "ON CONFLICT"),
    (BEGIN + "ON CONFLICT ON CONSTRAINT levitations_pkey DO UPDATE SET since = EXCLUDED.since", "ON CONFLICT"),
    (BEGIN + "ON CONFLICT (name) DO UPDATE SET since = EXCLUDED.since WHERE levitations.note IS NULL", "ON CONFLICT"),
    (BEGIN + "RETURNING (SELECT string_agg(path, ',') FROM files)", "RETURNING"),
    (BEGIN + "RETURNING lower(name)", "RETURNING"),
    # What the mode form may write: the payload and constants, nothing that runs or reads.
    (SET.format("pg_advisory_lock(1)::text"), "only to a constant"),
    (SET.format("query_to_xml('SELECT * FROM files', true, true, '')::text"), "only to a constant"),
    (SET.format("lo_from_bytea(0, 'x')::text"), "only to a constant"),
    (SET.format("clock_timestamp()::text"), "only to a constant"),
    (SET.format("CASE WHEN (SELECT true FROM files LIMIT 1) THEN 'a' END"), "only to a constant"),
    (SET.format("'a' || current_user"), "only to a constant"),
    (SET.format("'a'") + " RETURNING (SELECT count(*) FROM files)", "RETURNING"),
])
def test_a_form_writes_nothing_but_what_it_was_given(tmp_path, update_sql, message):
    query = form_queries(tmp_path, update_sql)[sqlcheck.FORM_UPDATE]
    with pytest.raises(SqlCheckError, match=message):
        check_query(query, KNOWN)


def test_a_form_may_begin_a_levitation(tmp_path):
    insert = ("INSERT INTO levitations (name, since, updated_by) VALUES (${payload.name}, ${payload.since}, "
              "${__user.login:sqlstring}) ON CONFLICT (name) DO UPDATE SET since = EXCLUDED.since RETURNING name")
    check_query(form_queries(tmp_path, insert)[sqlcheck.FORM_UPDATE], KNOWN)
    check_query(form_queries(tmp_path, BEGIN + "ON CONFLICT (name) DO NOTHING")[sqlcheck.FORM_UPDATE], KNOWN)
    mode = SET.format("CASE WHEN ${payload.f0_hz} IS NULL THEN 'auto' ELSE 'manual' END") + " RETURNING name"
    check_query(form_queries(tmp_path, mode)[sqlcheck.FORM_UPDATE], KNOWN)


def test_only_the_update_request_of_a_form_panel_may_write(tmp_path):
    # The initial request of the form reads only, and may not name the user.
    queries = form_queries(tmp_path, UPDATE,
                           read_sql="UPDATE mode_settings SET f0_hz = 1 WHERE name = ${payload.name}")
    with pytest.raises(SqlCheckError, match="only SELECT"):
        check_query(queries[sqlcheck.FORM_READ], KNOWN)
    # Also not inside a WITH: the form's requests run as a role that may update.
    queries = form_queries(tmp_path, UPDATE, read_sql=(
        "WITH u AS (UPDATE mode_settings SET f0_hz = NULL, source = 'auto' RETURNING name)"
        " SELECT name FROM u WHERE name = ${payload.name}"))
    with pytest.raises(SqlCheckError, match="only SELECT"):
        check_query(queries[sqlcheck.FORM_READ], KNOWN)
    queries = form_queries(tmp_path, UPDATE, read_sql="SELECT ${__user.login:sqlstring}")
    with pytest.raises(SqlCheckError, match="unsupported variable"):
        check_query(queries[sqlcheck.FORM_READ], KNOWN)
    # The same UPDATE in an ordinary panel, or in a panel's targets, is refused.
    with pytest.raises(SqlCheckError, match="unsupported variable"):
        check(UPDATE)
    with pytest.raises(SqlCheckError, match="only SELECT"):
        check("UPDATE mode_settings SET f0_hz = 1 WHERE levitation = 'L' AND name = 'a'")
    path = tmp_path / "other.json"
    path.write_text(json.dumps({"panels": [{"type": "table", "options": {
        "update": {"payload": {"rawSql": "UPDATE mode_settings SET f0_hz = 1 WHERE levitation = 'L' AND name = 'a'"}}}}]}))
    (query,) = sqlcheck.find_queries(path)
    assert query.kind == sqlcheck.SELECT
    with pytest.raises(SqlCheckError, match="only SELECT"):
        check_query(query, KNOWN)


# -- the logbook ---------------------------------------------------------------------------

def test_a_form_may_write_the_logbook_and_cross_out_an_entry(tmp_path):
    for sql in (LOGBOOK_WRITE, LOGBOOK_STRIKE):
        check_query(form_queries(tmp_path, sql)[sqlcheck.FORM_UPDATE], KNOWN)
    # And with the values the form's script sends in place of the payload.
    for t, t_end in (("'2026-03-01T10:00:00+01:00'", "'2026-03-01T11:30:00+01:00'"), ("now()", "NULL")):
        sent = as_sent(LOGBOOK_WRITE, "someone", t=t, t_end=t_end, text=hex_literal("it's \\ $__timeFrom()\né"),
                       who=hex_literal(""))
        assert sqlcheck.check_form_update(sent) == ("logbook", "INSERT")
    assert sqlcheck.check_form_update(as_sent(LOGBOOK_STRIKE, id="7")) == ("logbook", "UPDATE")


ENTRY = "INSERT INTO logbook (t, t_end, text, who, entered_as) VALUES "
VALUES = "(now(), NULL, 'a', '', 'x')"


@pytest.mark.parametrize("update_sql, message", [
    # An entry: these five columns, one row, and nothing that runs or reads.
    ("INSERT INTO logbook (t, t_end, text, who, entered_as, created_at) VALUES (now(), NULL, 'a', '', 'x', now())",
     "exactly"),
    ("INSERT INTO logbook (id, t, t_end, text, who, entered_as) VALUES (1, now(), NULL, 'a', '', 'x')", "exactly"),
    ("INSERT INTO logbook (t, text, who, entered_as) VALUES (now(), 'a', '', 'x')", "exactly"),
    ("INSERT INTO logbook VALUES (1, now(), NULL, 'a', '', 'x', now(), NULL)", "exactly"),
    (ENTRY + VALUES + ", " + VALUES, "one row"),
    (ENTRY.replace(" VALUES ", " ") + "SELECT t_start, NULL, path, '', 'x' FROM files", "one row"),
    (ENTRY + "((SELECT max(t_start) FROM files), NULL, 'a', '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, (SELECT string_agg(path, ',') FROM files), '', 'x')", "only a constant"),
    (ENTRY + "(clock_timestamp(), NULL, 'a', '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, pg_read_file('x'), '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, 'a', '', current_user)", "only a constant"),
    (ENTRY + "(now()::text::timestamptz, NULL, 'a', '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, convert_from(decode('41', 'base64'), 'UTF8'), '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, convert_from(decode('41', 'hex'), 'LATIN1'), '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, convert_from('\\x41', 'UTF8'), '', 'x')", "only a constant"),
    # decode of something that is not a constant
    (ENTRY + "(now(), NULL, convert_from(decode(current_user, 'hex'), 'UTF8'), '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, convert_from(decode('41' || '42', 'hex'), 'UTF8'), '', 'x')", "only a constant"),
    (ENTRY + "(now(), NULL, convert_from(decode((SELECT path FROM files LIMIT 1), 'hex'), 'UTF8'), '', 'x')",
     "only a constant"),
    (ENTRY.replace(" VALUES ", " WITH f AS (SELECT * FROM nosuch) VALUES ") + VALUES,
     "one row of VALUES and nothing else"),
    (ENTRY + VALUES + " ORDER BY (SELECT max(path) FROM files)", "one row of VALUES and nothing else"),
    (ENTRY + VALUES + " LIMIT 1", "one row of VALUES and nothing else"),
    (ENTRY + VALUES + " OFFSET (SELECT count(*) FROM files)", "one row of VALUES and nothing else"),
    (ENTRY + VALUES + " ON CONFLICT DO NOTHING", "ON CONFLICT"),
    ("WITH f AS (SELECT 1) " + ENTRY + VALUES, "WITH"),
    (ENTRY + VALUES + " RETURNING (SELECT count(*) FROM files)", "RETURNING"),
    # Crossing out: struck_at = now() of the one entry, if it stands, and nothing else.
    ("UPDATE logbook SET text = 'changed' WHERE id = ${payload.id} AND struck_at IS NULL", "only set struck_at"),
    ("UPDATE logbook SET struck_at = now(), who = 'x' WHERE id = 1 AND struck_at IS NULL", "only set struck_at"),
    ("UPDATE logbook SET struck_at = NULL WHERE id = 1 AND struck_at IS NOT NULL", "only set struck_at"),
    ("UPDATE logbook SET struck_at = '2000-01-01' WHERE id = 1 AND struck_at IS NULL", "only set struck_at"),
    ("UPDATE logbook SET struck_at = now() WHERE id = ${payload.id} RETURNING id", "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now() WHERE struck_at IS NULL", "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now()", "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now() WHERE id = 1 AND struck_at IS NULL OR true", "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now() WHERE id >= 1 AND struck_at IS NULL", "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now() WHERE id = (SELECT max(id) FROM logbook) AND struck_at IS NULL",
     "needs a WHERE clause id"),
    ("UPDATE logbook SET struck_at = now() FROM files WHERE id = 1 AND struck_at IS NULL", "WITH or FROM"),
    ("DELETE FROM logbook WHERE id = ${payload.id}", "must be one UPDATE or INSERT"),
    # The same statements on another table: this door is the logbook's alone.
    (LOGBOOK_WRITE.replace("logbook", "heartbeat"), "only insert into levitations or logbook, not heartbeat"),
    (LOGBOOK_STRIKE.replace("logbook", "files"), "only update mode_settings or logbook, not files"),
    (LOGBOOK_STRIKE.replace("logbook", "public.logbook"), "not public.logbook"),
])
def test_the_logbook_takes_an_entry_and_its_crossing_out_and_nothing_else(tmp_path, update_sql, message):
    query = form_queries(tmp_path, update_sql)[sqlcheck.FORM_UPDATE]
    with pytest.raises(SqlCheckError, match=message):
        check_query(query, KNOWN)


WRITTEN = dict(zip(("t", "t_end", "text", "who", "entered_as"), (
    "${payload.t}", "${payload.t_end}", "convert_from(decode(${payload.text}, 'hex'), 'UTF8')",
    "convert_from(decode(${payload.who}, 'hex'), 'UTF8')", "${__user.login:sqlstring}")))


@pytest.mark.parametrize("column, value, message", [
    # A dashboard variable: an address sets it, and the request is JSON text the data source expands.
    ("text", "convert_from(decode(${about:sqlstring}, 'hex'), 'UTF8')", "names dashboard variable"),
    ("text", "${about:sqlstring}", "names dashboard variable"),
    # The payload pasted as it is, a fixed value, a macro.
    ("text", "${payload.text}", r"not so: \['text'\]"),
    ("who", "convert_from(decode('41', 'hex'), 'UTF8')", r"not so: \['who'\]"),
    ("entered_as", "'admin'", r"not so: \['entered_as'\]"),
    ("entered_as", "${payload.who}", r"not so: \['entered_as'\]"),
    ("t", "'2030-03-10 14:00 Europe/Berlin'", r"not so: \['t'\]"),
    ("t_end", "$__timeTo()", r"not so: \['t_end'\]"),
    ("t_end", "now()", r"not so: \['t_end'\]"),
])
def test_the_logbook_form_writes_each_column_from_the_payload_or_the_login(tmp_path, column, value, message):
    sql = (f"INSERT INTO logbook ({', '.join(WRITTEN)}) VALUES ({', '.join({**WRITTEN, column: value}.values())}) "
           "RETURNING id")
    with pytest.raises(SqlCheckError, match=message):
        check_query(form_queries(tmp_path, sql)[sqlcheck.FORM_UPDATE], KNOWN)


def test_a_forms_read_names_no_dashboard_variable(tmp_path):
    queries = form_queries(tmp_path, UPDATE, read_sql="SELECT id FROM logbook WHERE text = ${about:sqlstring}")
    with pytest.raises(SqlCheckError, match="names dashboard variable"):
        check_query(queries[sqlcheck.FORM_READ], KNOWN)
    # Elsewhere a variable is as usual.
    check("SELECT id FROM logbook WHERE text = ${about:sqlstring}")
