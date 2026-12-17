"""Check every SQL query used by the Grafana dashboards and alert rules.

Grafana JSON hides its SQL in ``rawSql`` strings that nothing checks until a
panel is opened. This tool finds them all and checks them against
``schema.sql``:

1. only the allowed Grafana macros and variable forms are used,
2. after macro substitution each query parses with the real PostgreSQL
   parser (pglast),
3. every query is one SELECT that only reads (no INSERT, UPDATE, DELETE or
   MERGE in a WITH, no SELECT INTO, no FOR UPDATE or FOR SHARE), and every
   table or view it reads exists in ``schema.sql``,
4. with ``--dsn``, each query is also executed read-only against a database.

Steps 1-3 need no database. Step 4 is what the NixOS VM test runs.

One exception to "only SELECT": the update request of a Business Forms panel
(``options.update.payload.rawSql`` of a panel of type ``volkovlabs-form-panel``)
must be one of two statements, and reads no other relation: an UPDATE of table
``mode_settings`` that sets only the columns in ``FORM_UPDATE_COLUMNS`` of one
row, ``WHERE levitation = ${payload.levitation} AND name = ${payload.name}``, to
values made of constants alone (_written); or an INSERT of one row of
constants into table ``levitations``, which on a conflict on the name sets only
``FORM_INSERT_SET`` to the values given. RETURNING may name columns. The
requests of such a panel may use ``${payload.<id>}`` (the values the form
sends); the update may also use ``${__user.login:sqlstring}``. With ``--dsn``
the update is only EXPLAINed, and only if the connected role may write to the
table. This guards against mistakes in our own dashboards, not against an
attacker: role poldq_settings is what limits the form.

    poldq check-sql grafana/dashboards grafana/alerting
    poldq check-sql --dsn postgresql:///poldq --var run=Run01 grafana/
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

# Fixed values the macros are replaced with. The time window is deliberately
# wide so that execution against a test database returns rows.
#
# These are plain quoted strings WITHOUT a type, because that is what Grafana
# sends. So a query that needs a real timestamp must cast it itself:
# write $__timeFrom()::timestamptz. With --dsn, PostgreSQL then rejects here
# what it would reject in Grafana (for example extract(epoch FROM $__timeTo())).
TIME_FROM = "'2000-01-01T00:00:00Z'"
TIME_TO = "'2100-01-01T00:00:00Z'"

# name -> (allowed numbers of arguments, replacement template)
#
# $__timeGroup takes an optional third argument, the fill value: NULL,
# previous or a number. Grafana does not send it to the database; it uses it
# to insert the missing time buckets itself. Write NULL wherever the data can
# have gaps, so that a pause is drawn as a gap.
MACROS = {
    "__timeFilter": ((1,), "{0} BETWEEN " + TIME_FROM + " AND " + TIME_TO),
    "__timeFrom": ((0,), TIME_FROM),
    "__timeTo": ((0,), TIME_TO),
    "__timeGroup": ((2, 3), "floor(extract(epoch from {0})/60)*60"),
    "__timeGroupAlias": ((2, 3), 'floor(extract(epoch from {0})/60)*60 AS "time"'),
}
_FILL = re.compile(r"NULL|previous|-?\d+(\.\d+)?")
# The second argument of $__timeGroup: $__interval or a fixed step like '1d'.
_STEP = re.compile(r"'?(\$__interval|0*[1-9]\d*(ms|[smhdwMy]))'?")
# Plain $__name tokens without arguments.
TOKENS = {"__interval_ms": "60000", "__interval": "1m"}

# How the PostgreSQL datasource reads a macro (grafana-postgresql-datasource
# 13.0.7, pinned in nix/module.nix, pkg/postgresql/macros.go; the same rules
# as the datasource built into Grafana 13.0), which this module follows so
# that it refuses what Grafana would get wrong:
# - It finds a macro with the regular expression \$(name)\(([^\)]*)\). So "("
#   follows the name directly, and the arguments end at the FIRST ")": an
#   argument cannot hold a function call.
# - It splits the arguments at every comma and removes blanks around them,
#   but no line break or tab.
# - It reads $__timeGroup(...) as $__timeGroupAlias(...) when a comma follows
#   the first place this same text stands in the query.
# - Before all that it removes SQL comments. This module does not follow
#   that: it refuses a query with a comment. Comments belong in build.py.
# Blanks after the name are matched here only so that they can be refused
# with a message that says why.
_MACRO = re.compile(r"\$(__[A-Za-z]+)(\s*)\(")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):sqlstring\}")
_LEFTOVER = re.compile(r"\$\{?[A-Za-z_]")

# The Business Forms panel and what its update request may change.
FORM_PANEL = "volkovlabs-form-panel"
FORM_UPDATE_TABLE = "mode_settings"
FORM_UPDATE_COLUMNS = frozenset(
    {"f0_hz", "half_width_hz", "check_snr", "conv_per_v", "modal_mass", "q", "source", "updated_at", "updated_by"})
FORM_INSERT_TABLE = "levitations"
FORM_INSERT_COLUMNS = frozenset({"name", "since", "updated_by"})
FORM_INSERT_SET = frozenset({"since", "updated_by"})
_PAYLOAD = re.compile(r"\$\{payload\.[A-Za-z_][A-Za-z0-9_]*\}")
USER_LOGIN = "${__user.login:sqlstring}"

# Query.kind: an ordinary query; a request of a form panel that reads; the
# update request of a form panel.
SELECT, FORM_READ, FORM_UPDATE = "select", "form read", "form update"


class SqlCheckError(Exception):
    """A query broke one of the rules. The message says which and where."""


@dataclass(frozen=True)
class Query:
    source: str  # file and a human-readable location inside it
    raw: str
    kind: str = SELECT


def _split_args(text: str) -> list[str]:
    """Split a macro argument string at its commas, as Grafana does. Nothing
    between the parentheses means no argument."""
    return [arg.strip(" ") for arg in text.split(",")] if text.strip() else []


def substitute(sql: str, variables: dict[str, str] | None = None) -> str:
    """Replace Grafana macros and ``${name:sqlstring}`` variables.

    Raises SqlCheckError for unknown macros, wrong argument counts, a macro
    written in a way Grafana does not expand as meant (see above ``_MACRO``),
    or any variable not written as ``${name:sqlstring}``.
    """
    variables = variables or {}
    if "--" in sql or "/*" in sql:
        raise SqlCheckError(
            "SQL comment (-- or /*) in a query: Grafana removes comments before it expands "
            "macros, which this check does not follow. Keep comments in grafana/build.py")
    out, pos = [], 0
    while True:
        m = _MACRO.search(sql, pos)
        if not m:
            out.append(sql[pos:])
            break
        name = m.group(1)
        if name not in MACROS:
            raise SqlCheckError(f"macro ${name}(...) is not allowed")
        if m.group(2):
            raise SqlCheckError(
                f"blank between ${name} and its parenthesis; Grafana expands a macro only "
                "when '(' follows the name directly")
        end = sql.find(")", m.end())
        if end < 0:
            raise SqlCheckError(f"unbalanced parentheses after ${name}(")
        if "(" in sql[m.end(): end]:
            raise SqlCheckError(
                f"an argument of ${name} holds parentheses; Grafana ends a macro at the first "
                "')'. Give the macro a plain column or alias and compute the expression in a "
                "subquery or CTE")
        args = _split_args(sql[m.end(): end])
        n_args, template = MACROS[name]
        if len(args) not in n_args:
            wanted = " or ".join(str(n) for n in n_args)
            raise SqlCheckError(f"${name} takes {wanted} argument(s), got {len(args)}")
        if len(args) >= 2 and not _STEP.fullmatch(args[1]):
            raise SqlCheckError(
                f"the second argument of ${name} must be $__interval or one whole step like "
                f"'1d' or '90m' (not 0, not '1h30m' or '1.5h'), with only blanks around it, "
                f"got {args[1]!r}")
        if len(args) == 3 and not _FILL.fullmatch(args[2]):
            raise SqlCheckError(
                f"the third argument of ${name} must be NULL, previous or a number, "
                f"with only blanks around it, got {args[2]!r}")
        if name == "__timeGroup":
            whole = sql[m.start(): end + 1]
            after_first = sql.find(whole) + len(whole)
            if sql[after_first: after_first + 1] == ",":
                template = MACROS["__timeGroupAlias"][1]
        out.append(sql[pos: m.start()])
        out.append(template.format(*args))
        pos = end + 1
    text = "".join(out)
    for token, value in TOKENS.items():
        text = text.replace("$" + token, value)

    def var(m: re.Match) -> str:
        value = variables.get(m.group(1), "x")
        return ",".join("'" + v.replace("'", "''") + "'" for v in value.split(","))

    text = _VAR.sub(var, text)
    left = _LEFTOVER.search(text)
    if left:
        snippet = text[left.start(): left.start() + 30]
        raise SqlCheckError(
            f"unsupported variable or macro near {snippet!r}; "
            "write variables as ${name:sqlstring}"
        )
    return text


def find_queries(path: Path) -> list[Query]:
    """Every ``rawSql`` string in a JSON file, with where it was found and,
    for the requests of a form panel, which request it is."""
    found: list[Query] = []

    def walk(node, where: str, keys: tuple[str, ...], form: bool) -> None:
        if isinstance(node, dict):
            form = form or node.get("type") == FORM_PANEL
            label = node.get("title") or node.get("refId") or node.get("uid")
            here = f"{where}/{label}" if isinstance(label, str) and label else where
            for key, value in node.items():
                if key == "rawSql" and isinstance(value, str):
                    kind = SELECT
                    if form and keys[-3:] == ("options", "update", "payload"):
                        kind = FORM_UPDATE
                    elif form and keys[-3:] == ("options", "initial", "payload"):
                        kind = FORM_READ
                    found.append(Query(f"{path}:{here}", value, kind))
                else:
                    walk(value, here, keys + (key,), form)
        elif isinstance(node, list):
            for item in node:
                walk(item, where, keys, form)

    walk(json.loads(path.read_text()), "", (), False)
    return found


def schema_relations(schema_sql: str | None = None) -> set[str]:
    """Names of all tables and views defined in schema.sql."""
    from pglast import ast, parse_sql

    if schema_sql is None:
        schema_sql = resources.files("poldq").joinpath("schema.sql").read_text()
    names = set()
    for raw in parse_sql(schema_sql):
        stmt = raw.stmt
        if isinstance(stmt, ast.CreateStmt):
            names.add(stmt.relation.relname)
        elif isinstance(stmt, ast.ViewStmt):
            names.add(stmt.view.relname)
    return names


def relations_read(sql: str) -> tuple[set[str], set[str]]:
    """(relations referenced, CTE names defined) in one or more statements,
    each of which must be a SELECT that only reads."""
    from pglast import ast, parse_sql
    from pglast.visitors import Visitor

    class Collect(Visitor):
        def __init__(self) -> None:
            super().__init__()
            self.relations: set[str] = set()
            self.ctes: set[str] = set()

        def visit_RangeVar(self, ancestors, node: ast.RangeVar) -> None:
            self.relations.add(node.relname)

        def visit_CommonTableExpr(self, ancestors, node: ast.CommonTableExpr) -> None:
            self.ctes.add(node.ctename)

        # Ways a SELECT can still write or lock, also in a subquery.
        def visit_InsertStmt(self, ancestors, node) -> None:
            raise SqlCheckError(f"only SELECT is allowed, found {type(node).__name__} in a WITH")

        visit_UpdateStmt = visit_DeleteStmt = visit_MergeStmt = visit_InsertStmt

        def visit_IntoClause(self, ancestors, node) -> None:
            raise SqlCheckError("SELECT INTO creates a table; a query may only read")

        def visit_LockingClause(self, ancestors, node) -> None:
            raise SqlCheckError("FOR UPDATE or FOR SHARE locks rows; a query may only read")

    collector = Collect()
    for raw in parse_sql(sql):
        if not isinstance(raw.stmt, ast.SelectStmt):
            raise SqlCheckError(f"only SELECT is allowed, found {type(raw.stmt).__name__}")
        collector(raw.stmt)
    return collector.relations, collector.ctes


def _written(value) -> bool:
    """Whether a value is one a form may write: a constant (the payload
    becomes one), a cast of one, now(), or CASE WHEN <one> IS NULL ..."""
    from pglast import ast

    if isinstance(value, ast.A_Const):
        return True
    if isinstance(value, (ast.TypeCast, ast.NullTest)):
        return _written(value.arg)
    if isinstance(value, ast.FuncCall):
        return [name.sval for name in value.funcname] == ["now"] and not value.args
    if isinstance(value, ast.CaseExpr):
        return (value.arg is None and all(_written(w.expr) and _written(w.result) for w in value.args)
                and (value.defresult is None or _written(value.defresult)))
    return False


def _check_returning(stmt) -> None:
    from pglast import ast

    # pglast 8 (the grammar of PostgreSQL 18) has a returningClause, older versions a returningList.
    clause = getattr(stmt, "returningClause", None)
    returning = (clause.exprs if clause else getattr(stmt, "returningList", None)) or ()
    if not all(isinstance(target.val, ast.ColumnRef) and len(target.val.fields) == 1 for target in returning):
        raise SqlCheckError("RETURNING of a form panel may only name columns")


def _check_form_insert(stmt) -> None:
    """One row of constants into FORM_INSERT_TABLE; on a conflict on the
    name, that row gets the new values of FORM_INSERT_SET."""
    from pglast import ast

    if stmt.relation.relname != FORM_INSERT_TABLE or stmt.relation.schemaname:
        raise SqlCheckError(f"a form panel may only insert into {FORM_INSERT_TABLE}, "
                            f"not {stmt.relation.relname}")
    columns = {target.name for target in stmt.cols or ()}
    if not columns or not columns <= FORM_INSERT_COLUMNS:
        raise SqlCheckError(f"a form panel may insert only {sorted(FORM_INSERT_COLUMNS)}")
    rows = getattr(stmt.selectStmt, "valuesLists", None) or ()
    if len(rows) != 1 or not all(isinstance(value, ast.A_Const) for value in rows[0]):
        raise SqlCheckError("the insert request of a form panel must be one row of constants")
    if stmt.withClause is not None:
        raise SqlCheckError("the insert request of a form panel may not have WITH")
    conflict = stmt.onConflictClause
    if conflict is not None:
        infer = conflict.infer
        target = [element.name for element in (infer.indexElems or ())] if infer else []
        updates = {t.name: [getattr(f, "sval", None) for f in getattr(t.val, "fields", ())]
                   for t in conflict.targetList or ()}
        if (target != ["name"] or infer.conname or infer.whereClause or conflict.whereClause
                or any(column not in FORM_INSERT_SET or value != ["excluded", column]
                       for column, value in updates.items())):
            raise SqlCheckError(f"a form panel may only add ON CONFLICT (name) DO UPDATE SET <column> = "
                                f"EXCLUDED.<column> for columns of {sorted(FORM_INSERT_SET)}")
    _check_returning(stmt)


def check_form_update(sql: str) -> str:
    """The one statement that may write: a row for FORM_INSERT_TABLE
    (_check_form_insert), or an UPDATE of FORM_UPDATE_TABLE that sets
    FORM_UPDATE_COLUMNS only, to values a form may write (_written), of the
    one row WHERE levitation = <a constant> AND name = <a constant>
    (${payload.name} becomes one). Returns the table it writes to."""
    from pglast import ast, parse_sql
    from pglast.enums import A_Expr_Kind, BoolExprType

    statements = parse_sql(sql)
    if len(statements) == 1 and isinstance(statements[0].stmt, ast.InsertStmt):
        _check_form_insert(statements[0].stmt)
        return FORM_INSERT_TABLE
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.UpdateStmt):
        raise SqlCheckError("the update request of a form panel must be one UPDATE")
    stmt = statements[0].stmt
    if stmt.relation.relname != FORM_UPDATE_TABLE or stmt.relation.schemaname:
        raise SqlCheckError(f"a form panel may only update {FORM_UPDATE_TABLE}, "
                            f"not {stmt.relation.relname}")
    columns = {target.name for target in stmt.targetList}
    if not columns <= FORM_UPDATE_COLUMNS:
        raise SqlCheckError(f"a form panel may not set {sorted(columns - FORM_UPDATE_COLUMNS)}")
    if not all(_written(target.val) for target in stmt.targetList):
        raise SqlCheckError("a form panel may set a column only to a constant, a cast of one, now(), "
                            "or CASE WHEN <a constant> IS NULL ...")
    where = stmt.whereClause
    key = []
    if isinstance(where, ast.BoolExpr) and where.boolop == BoolExprType.AND_EXPR:
        key = [getattr(part.lexpr.fields[0], "sval", None) for part in where.args
               if isinstance(part, ast.A_Expr) and part.kind == A_Expr_Kind.AEXPR_OP
               and [op.sval for op in part.name] == ["="]
               and isinstance(part.lexpr, ast.ColumnRef) and len(part.lexpr.fields) == 1
               and isinstance(part.rexpr, ast.A_Const)]
    if sorted(map(str, key)) != ["levitation", "name"] or len(where.args) != 2:
        raise SqlCheckError("the update request of a form panel needs a WHERE clause levitation = "
                            "${payload.levitation} AND name = ${payload.name}, so that it changes one mode")
    if stmt.withClause is not None or stmt.fromClause:
        raise SqlCheckError("the update request of a form panel may not have WITH or FROM")
    _check_returning(stmt)
    return FORM_UPDATE_TABLE


def check_query(query: Query, known: set[str], variables: dict[str, str] | None = None) -> str:
    """Validate one query without a database. Returns the substituted SQL."""
    from pglast.parser import ParseError

    raw = query.raw
    if query.kind in (FORM_READ, FORM_UPDATE):
        raw = _PAYLOAD.sub("NULL", raw)
    if query.kind == FORM_UPDATE:
        raw = raw.replace(USER_LOGIN, "'grafana-user'")
    sql = substitute(raw, variables)
    try:
        if query.kind == FORM_UPDATE:
            relations, ctes = {check_form_update(sql)}, set()
        else:
            relations, ctes = relations_read(sql)
    except ParseError as exc:
        raise SqlCheckError(f"does not parse as PostgreSQL: {exc}") from exc
    unknown = relations - ctes - known
    if unknown:
        raise SqlCheckError(f"reads relation(s) not in schema.sql: {sorted(unknown)}")
    return sql


def json_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        files.extend(sorted(p.rglob("*.json")) if p.is_dir() else [p])
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="poldq check-sql", description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="+", type=Path, help="JSON files or directories")
    ap.add_argument("--dsn", help="also execute each query read-only against this database")
    ap.add_argument("--var", action="append", default=[], metavar="NAME=VALUE",
                    help="value for a ${NAME:sqlstring} variable (comma-separate several)")
    args = ap.parse_args(argv)
    variables = dict(v.split("=", 1) for v in args.var)

    known = schema_relations()
    conn = None
    if args.dsn:
        import psycopg

        conn = psycopg.connect(args.dsn, autocommit=True)

    n_ok = n_bad = n_unplanned = 0
    for file in json_files(args.paths):
        for query in find_queries(file):
            try:
                sql = check_query(query, known, variables)
                if conn is not None:
                    with conn.transaction(), conn.cursor() as cur:
                        cur.execute("SET TRANSACTION READ ONLY")
                        if query.kind == FORM_UPDATE:
                            # PostgreSQL checks privileges even for EXPLAIN, and
                            # the form writes as role poldq_settings: a read-only
                            # role (grafana, in the VM test) cannot plan the
                            # update, so it is only parsed there.
                            cur.execute("SELECT has_any_column_privilege(%s, 'UPDATE')",
                                        (check_form_update(sql),))
                            if cur.fetchone()[0]:
                                cur.execute("EXPLAIN " + sql)  # plans it, changes nothing
                            else:
                                n_unplanned += 1
                        else:
                            cur.execute(sql)
                        cur.fetchmany(5)
                n_ok += 1
            except Exception as exc:  # report every failure, then exit non-zero
                n_bad += 1
                print(f"FAIL {query.source}\n     {exc}", file=sys.stderr)
    mode = "parsed and executed" if conn is not None else "parsed"
    print(f"{n_ok - n_unplanned} queries {mode} OK, {n_bad} failed")
    if n_unplanned:
        print(f"{n_unplanned} form update(s) only parsed: this role may not write to their tables")
    if n_ok + n_bad == 0:
        print("no rawSql found in the given paths", file=sys.stderr)
        return 1
    return 1 if n_bad else 0


if __name__ == "__main__":
    sys.exit(main())
