"""Shared fixtures.

Tests that need the upstream codec look for a checkout of
polonaise_data_pipeline in $POLDQ_COMPRESSION_PIPELINE_REPO, else in
../upstream/polonaise_data_pipeline next to this repository, and are skipped
if there is none.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, replace
from importlib import resources
from pathlib import Path

import pytest

from poldq import scan, synth
from poldq.config import Config, Mode

PROJECT = Path(__file__).resolve().parents[1]
# Read before the autouse fixture below removes POLDQ_* from the environment.
_PIPELINE_REPO = Path(os.environ.get("POLDQ_COMPRESSION_PIPELINE_REPO")
                      or PROJECT.parent / "upstream" / "polonaise_data_pipeline")


@pytest.fixture(autouse=True)
def _no_poldq_environment(monkeypatch):
    """A developer's POLDQ_* variables must not change what the tests see."""
    for name in list(os.environ):
        if name.startswith("POLDQ_") and name != "POLDQ_TEST_DSN":
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _nothing_warned_about_yet(monkeypatch):
    """scan warns about a name in archive.runs once per process and remembers
    it in a module-level set. Every test starts with an empty one, so that
    what a test sees does not depend on the tests that ran before it."""
    monkeypatch.setattr(scan, "_warned", set())


@pytest.fixture(scope="session")
def pipeline_repo() -> str:
    if not (_PIPELINE_REPO / "pipeline" / "flaccodec.py").is_file():
        pytest.skip(f"no checkout of polonaise_data_pipeline at {_PIPELINE_REPO}")
    return str(_PIPELINE_REPO)


@pytest.fixture(scope="session")
def codec(pipeline_repo):
    from poldq.compress import load_codec

    return load_codec(pipeline_repo)


# The lines of the synthetic files as mode1 to mode3, and three modes whose
# frequency is not known.
SYNTH_MODES = (*(Mode(f"mode{i}", f_hz, 0.5, True) for i, (f_hz, _) in enumerate(synth.LINES, 1)),
               Mode("mode4"), Mode("mode5"), Mode("mode6"))

SYNTH_MODES_JSON = json.dumps([asdict(mode) for mode in SYNTH_MODES])      # for POLDQ_METRICS_MODES


@pytest.fixture
def make_cfg(tmp_path, pipeline_repo):
    """make_cfg(section={key: value}, ...) -> Config suited to small test files.

    Archive in tmp_path/archive, compressed output in tmp_path/compressed,
    10 s chunks, nothing skipped for being small or recent, SYNTH_MODES.
    """
    def make(**sections) -> Config:
        cfg = Config()
        defaults = {
            "archive": {"root": str(tmp_path / "archive"), "skip_recent_minutes": 0},
            "metrics": {"chunk_s": 10.0, "welch_segment_s": 2.0, "modes": SYNTH_MODES},
            "compression": {"output_root": str(tmp_path / "compressed"),
                            "pipeline_repo": pipeline_repo, "min_bytes": 0},
            "worker": {"scan_interval_s": 3600},
        }
        for changes in (defaults, sections):
            for section, values in changes.items():
                cfg = replace(cfg, **{section: replace(getattr(cfg, section), **values)})
        return cfg
    return make


ALL_BAD = synth.BAD_CASES


@pytest.fixture(scope="session")
def synth_archive(tmp_path_factory):
    """A small synthetic archive: (root, {kind: path}, [SynthFile, ...]).

    Seven 20 s files at 5 kHz: one good, the five bad cases, one good.
    Session-wide and shared: tests must not write into it.
    """
    root = tmp_path_factory.mktemp("synth") / "archive"
    files = synth.write_archive(root, files=7, seconds=20.0, bad=ALL_BAD, seed=1)
    by_kind = {}
    for f in files:
        by_kind.setdefault(f.kind, f.path)
    return root, by_kind, files


def snapshot(root: Path) -> dict:
    """Everything under root: content hash, size and mtime of every entry."""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        st = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        out[path.relative_to(root).as_posix()] = (digest, st.st_size, st.st_mtime_ns)
    return out


# -- the logbook's two requests -------------------------------------------------------

# What the logbook's forms send as their update requests: an entry, and the
# crossing out of one. The form's script gives every ${payload.<id>} as a
# ready SQL literal, free text as the hex of its UTF-8 bytes.
LOGBOOK_WRITE = """INSERT INTO logbook (t, t_end, text, who, entered_as)
VALUES (${payload.t}, ${payload.t_end},
        convert_from(decode(${payload.text}, 'hex'), 'UTF8'),
        convert_from(decode(${payload.who}, 'hex'), 'UTF8'),
        ${__user.login:sqlstring})
RETURNING id"""
LOGBOOK_STRIKE = "UPDATE logbook SET struck_at = now() WHERE id = ${payload.id} AND struck_at IS NULL RETURNING id"


def hex_literal(text: str) -> str:
    """Free text as the form's script sends it."""
    return "'" + text.encode().hex() + "'"


def as_sent(sql: str, login: str = "", **payload: str) -> str:
    """A request of a form as it reaches the database: the payload's SQL
    literals and Grafana's login in place."""
    for name, literal in payload.items():
        sql = sql.replace("${payload.%s}" % name, literal)
    return sql.replace("${__user.login:sqlstring}", "'" + login.replace("'", "''") + "'")


# -- schema.sql as data --------------------------------------------------------------

@dataclass(frozen=True)
class Column:
    type: str            # e.g. 'text', 'float8', 'float4'
    is_array: bool
    not_null: bool       # NOT NULL or part of the primary key
    has_default: bool


@dataclass(frozen=True)
class Schema:
    tables: dict         # table -> {column: Column}
    primary: dict        # table -> set of primary key columns
    views: set
    cascades: dict       # table -> set of tables it references ON DELETE CASCADE
    columns: dict        # table or view -> its column names, in order


def _view_columns(select, relations: dict) -> list:
    """Names of the columns a view of schema.sql returns, in order.

    Understands what those views are made of (tables, earlier views, WITH,
    joins, "alias.*"), not SQL in general.
    """
    from pglast import ast

    relations = dict(relations)
    for cte in select.withClause.ctes if select.withClause else ():
        relations[cte.ctename] = _view_columns(cte.ctequery, relations)
    sources = {}         # name usable in front of a dot -> its columns

    def add(item):
        if isinstance(item, ast.JoinExpr):
            add(item.larg)
            add(item.rarg)
        elif isinstance(item, ast.RangeVar):
            sources[item.alias.aliasname if item.alias else item.relname] = relations[item.relname]
        # A function in FROM (unnest) is only ever read through explicit names.

    for item in select.fromClause or ():
        add(item)
    names = []
    for target in select.targetList:
        value = target.val
        if isinstance(value, ast.ColumnRef) and isinstance(value.fields[-1], ast.A_Star):
            for source in [value.fields[0].sval] if len(value.fields) == 2 else list(sources):
                names += sources[source]
        else:
            assert target.name or isinstance(value, ast.ColumnRef), "a view column without a name"
            names.append(target.name or value.fields[-1].sval)
    return names


def assert_columns_exist(sql: str, columns: dict) -> None:
    """Every column a SELECT names exists in a relation that it reads.

    `columns` is Schema.columns. A check for mistyped names in SQL that
    cannot be run without a database; `alias.column` is checked against the
    relation behind the alias, a bare name against all relations read.
    """
    from pglast import ast, parse_sql
    from pglast.visitors import Visitor

    class Names(Visitor):
        def __init__(self):
            super().__init__()
            self.relations, self.refs, self.aliases = {}, [], set()

        def visit_RangeVar(self, ancestors, node):
            self.relations[node.alias.aliasname if node.alias else node.relname] = node.relname

        def visit_ColumnRef(self, ancestors, node):
            self.refs.append([f.sval for f in node.fields if isinstance(f, ast.String)])

        def visit_ResTarget(self, ancestors, node):
            if node.name:
                self.aliases.add(node.name)      # may be used in ORDER BY

    (raw,) = parse_sql(sql.replace("%s", "NULL"))
    names = Names()
    names(raw.stmt)
    assert names.relations, sql
    for relation in names.relations.values():
        assert relation in columns, f"unknown relation {relation} in: {sql}"
    everything = names.aliases.union(*(columns[r] for r in names.relations.values()))
    for ref in names.refs:
        if len(ref) == 2:
            assert ref[0] in names.relations, f"unknown alias {ref[0]} in: {sql}"
            assert ref[1] in columns[names.relations[ref[0]]], f"no column {'.'.join(ref)} in: {sql}"
        elif len(ref) == 1:
            assert ref[0] in everything, f"no column {ref[0]} in: {sql}"


@pytest.fixture(scope="session")
def schema() -> Schema:
    """schema.sql parsed with the real PostgreSQL parser."""
    from pglast import ast, parse_sql
    from pglast.enums import ConstrType

    tables, primaries, views, cascades, all_columns = {}, {}, set(), {}, {}
    sql = resources.files("poldq").joinpath("schema.sql").read_text()
    for raw in parse_sql(sql):
        stmt = raw.stmt
        if isinstance(stmt, ast.ViewStmt):
            views.add(stmt.view.relname)
            all_columns[stmt.view.relname] = _view_columns(stmt.query, all_columns)
        if not isinstance(stmt, ast.CreateStmt):
            continue
        name = stmt.relation.relname
        columns, primary = {}, set()
        cascades[name] = set()
        for element in stmt.tableElts:
            if isinstance(element, ast.Constraint):
                if element.contype == ConstrType.CONSTR_PRIMARY:
                    primary |= {key.sval for key in element.keys}
                continue
            kinds = {c.contype for c in element.constraints or ()}
            for c in element.constraints or ():
                if c.contype == ConstrType.CONSTR_FOREIGN and c.fk_del_action == "c":
                    cascades[name].add(c.pktable.relname)
            if ConstrType.CONSTR_PRIMARY in kinds:
                primary.add(element.colname)
            columns[element.colname] = Column(
                type=element.typeName.names[-1].sval,
                is_array=bool(element.typeName.arrayBounds),
                not_null=ConstrType.CONSTR_NOTNULL in kinds,
                has_default=ConstrType.CONSTR_DEFAULT in kinds,
            )
        for key in primary:
            columns[key] = replace(columns[key], not_null=True)
        tables[name] = columns
        primaries[name] = primary
        all_columns[name] = list(columns)
    return Schema(tables, primaries, views, cascades, all_columns)
