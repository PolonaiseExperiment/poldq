"""Checks on the generated Grafana files (grafana/dashboards, grafana/alerting).

There is no Grafana and no PostgreSQL where these tests normally run, so they
check everything that can be checked from the files alone:

* the committed JSON is what grafana/build.py generates,
* every panel, variable and alert uses the names build.py defines,
* panel ids are unique and panels do not overlap,
* every query passes poldq.sqlcheck (syntax, macros, relation names),
* every COLUMN a query uses exists in schema.sql (a small resolver below;
  sqlcheck does not look at columns),
* the datasource's known traps are avoided (see the build.py docstring),
* every column named by a field override or panel option is in the query,
* what some queries RETURN, by running them in SQLite on a few rows (see the
  section "what some queries return" for how far that can be trusted),
* what the views behind the panels return (run_reference, file_timeline,
  livetime_daily), in the same way (section "what the views return"),
* the colours of mode1 to mode6, the same on every plot (section "the colours of the modes"),
* the form panels that edit tables mode_settings, levitations and logbook, on
  pages of their own in another Grafana organisation (section "the forms"),
  and the logbook's marks, links and table on the dashboards.

With POLDQ_TEST_DSN set, the queries are also executed against that database.
"""

from __future__ import annotations

import ast as python_ast
import decimal
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tomllib
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

import pytest

pglast = pytest.importorskip("pglast")
from pglast import ast  # noqa: E402
from pglast.enums import SetOperation  # noqa: E402
from pglast.parser import ParseError  # noqa: E402
from pglast.stream import RawStream  # noqa: E402

from conftest import LOGBOOK_STRIKE, LOGBOOK_WRITE, as_sent  # noqa: E402
from poldq import sqlcheck  # noqa: E402

PROJECT = Path(__file__).resolve().parents[1]
BUILD = PROJECT / "grafana" / "build.py"
DASHBOARD_DIR = PROJECT / "grafana" / "dashboards"
RULES_FILE = PROJECT / "grafana" / "alerting" / "rules.json"
# The pages of the forms, in Grafana's organisation Settings: the settings
# of the worker, and the logbook.
SETTINGS_DIR = PROJECT / "grafana" / "settings"
SETTINGS_FILE = SETTINGS_DIR / "settings.json"
LOGBOOK_FILE = SETTINGS_DIR / "logbook.json"
DASHBOARD_NAMES = ["overview", "signal", "mode", "timeline", "storage", "modes", "precalibration", "calibration"]
# The wall displays: modes, and precalibration for a run without calibration.
WALLS = ["modes", "precalibration"]
CORE_PANELS = {"stat", "timeseries", "table", "state-timeline", "heatmap", "xychart", "barchart"}

_spec = importlib.util.spec_from_file_location("grafana_build", BUILD)
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)

# Panels that show the current state and therefore ignore the time range.
# Every other panel must use the dashboard time range. Adding a panel here is
# a decision: say why in its description.
NOT_TIME_RANGED = {("overview", "Worker"), ("overview", "Worker status"),
                   ("overview", "Newest data"), ("calibration", "Mode settings"), ("calibration", "Levitations"),
                   ("precalibration", "Q per mode (newest levitation that gives one)"),
                   *((wall, title) for wall in WALLS for title in ("Worker", "Newest data"))}
# Panels that do not use the Run variable: those about the worker and the
# newest data cover all runs (the wall displays show the overview's tiles),
# the mode settings and the levitations hold for every run, and the logbook
# is one for all runs. (The spectra
# of dashboard signal show one file, which the File variable picks among the
# chosen runs; they use the Run variable for the file of a clicked time, see
# build.FILE_LINK.)
# Every other panel must filter by run.
NOT_RUN_FILTERED = {("overview", "Worker"), ("overview", "Worker status"),
                    ("overview", "Newest data"), ("calibration", "Mode settings"), ("calibration", "Levitations"),
                    ("timeline", "Logbook"),
                    *((wall, title) for wall in WALLS for title in ("Worker", "Newest data"))}
# Template variables: name -> multi-value.
VARIABLES_WANTED = {"run": True, "mode": True, "file": False, "focus": False, "span": False}
# The boxes of the frequency window (text-box variables) and the dashboards
# that have them.
WINDOW_BOXES = ["fmin", "fmax"]
WINDOWED = {"signal", "precalibration"}
# The hidden text-box variables, which the URL alone sets: the time of the
# point a link came from (build.FILE_LINK), and on dashboard mode the name
# of its series (build.MODE_LINK).
CLICKED = "clicked"
LINE = "line"
HIDDEN = {"signal": [CLICKED], "mode": [CLICKED, LINE]}
# Grafana reads at most this many rows from one SQL query (row_limit in the
# [dataproxy] section of its configuration; 1,000,000 unless someone changed it).
GRAFANA_ROW_LIMIT = 1_000_000


# --- reading the files ---------------------------------------------------------


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


SCHEMA_SQL = (PROJECT / "src" / "poldq" / "schema.sql").read_text()

DASHBOARDS = {name: load(DASHBOARD_DIR / f"{name}.json") for name in DASHBOARD_NAMES}
SETTINGS = load(SETTINGS_FILE)
LOGBOOK = load(LOGBOOK_FILE)
SETTINGS_PAGES = {"settings": SETTINGS, "logbook": LOGBOOK}
RULES = load(RULES_FILE)
ALERT_RULES = [rule for group in RULES["groups"] for rule in group["rules"]]
# The core panels of the seven dashboards. The page of the forms is tested on
# its own at the end, Grafana's list of alerts, which has no query, with the
# wall displays, and the text that leads to the forms with them (on page
# calibration).
PANELS = [(name, panel) for name, dash in DASHBOARDS.items() for panel in dash["panels"]
          if panel["type"] not in (build.FORM_PANEL, build.ALERT_LIST, "text")]
FORM_PANELS = [(name, panel) for name, page in SETTINGS_PAGES.items() for panel in page["panels"]
               if panel["type"] == build.FORM_PANEL]
ALERT_LISTS = [(name, panel) for name, dash in DASHBOARDS.items() for panel in dash["panels"]
               if panel["type"] == build.ALERT_LIST]
PANEL_IDS = [f"{name}/{panel['title']}" for name, panel in PANELS]
ALL_FILES = [DASHBOARD_DIR / f"{name}.json" for name in DASHBOARD_NAMES] + [RULES_FILE, SETTINGS_FILE, LOGBOOK_FILE]
# Every SELECT in every file, as sqlcheck finds them (panels, variables,
# alerts), without the requests of the form panel.
QUERIES = [q for path in ALL_FILES for q in sqlcheck.find_queries(path) if q.kind == sqlcheck.SELECT]
QUERY_IDS = [q.source.replace(str(PROJECT) + "/", "") for q in QUERIES]


def parsed(raw_sql: str) -> ast.SelectStmt:
    """A query with Grafana's macros replaced, as a PostgreSQL syntax tree."""
    return pglast.parse_sql(sqlcheck.substitute(raw_sql))[0].stmt


# --- a small column resolver -----------------------------------------------------
# Enough SQL to follow schema.sql and our queries: tables, views, CTEs, joins,
# sub-selects, "alias.*" and functions in FROM. Not a general SQL analyser.


def from_sources(items, scope: dict[str, list[str]]) -> dict[str, list[str]]:
    """FROM clause -> {name usable as qualifier: its columns}."""
    found: dict[str, list[str]] = {}
    for item in items or ():
        if isinstance(item, ast.JoinExpr):
            found.update(from_sources([item.larg, item.rarg], scope))
        elif isinstance(item, ast.RangeVar):
            assert item.relname in scope, f"unknown relation {item.relname}"
            found[item.alias.aliasname if item.alias else item.relname] = scope[item.relname]
        elif isinstance(item, ast.RangeSubselect):
            found[item.alias.aliasname] = output_columns(item.subquery, scope)
        elif isinstance(item, ast.RangeFunction):
            # unnest(...) AS u (a, b)  or  ... AS u
            names = [c.sval for c in item.alias.colnames or ()] or [item.alias.aliasname]
            found[item.alias.aliasname] = names
        else:
            raise AssertionError(f"FROM item not understood: {type(item).__name__}")
    return found


def with_ctes(select: ast.SelectStmt, scope: dict[str, list[str]]) -> dict[str, list[str]]:
    scope = dict(scope)
    for cte in select.withClause.ctes if select.withClause else ():
        scope[cte.ctename] = output_columns(cte.ctequery, scope)
    return scope


def output_columns(select: ast.SelectStmt, scope: dict[str, list[str]]) -> list[str]:
    """Names of the columns a SELECT returns, in order."""
    if select.op != SetOperation.SETOP_NONE:  # UNION: names come from the left arm
        return output_columns(select.larg, with_ctes(select, scope))
    scope = with_ctes(select, scope)
    sources = from_sources(select.fromClause, scope)
    names: list[str] = []
    for res in select.targetList:
        val = res.val
        if isinstance(val, ast.ColumnRef) and isinstance(val.fields[-1], ast.A_Star):
            qualifiers = [val.fields[0].sval] if len(val.fields) == 2 else list(sources)
            for q in qualifiers:
                names.extend(sources[q])
        elif res.name:
            names.append(res.name)
        else:
            while isinstance(val, ast.TypeCast):  # a::text is still called a
                val = val.arg
            if isinstance(val, ast.ColumnRef):
                names.append(val.fields[-1].sval)
            elif isinstance(val, ast.FuncCall):
                names.append(val.funcname[-1].sval)
            else:
                names.append("?column?")
    return names


def schema_columns() -> dict[str, list[str]]:
    """{table or view name: column names}, from src/poldq/schema.sql."""
    relations: dict[str, list[str]] = {}
    for raw in pglast.parse_sql((PROJECT / "src" / "poldq" / "schema.sql").read_text()):
        stmt = raw.stmt
        if isinstance(stmt, ast.CreateStmt):
            relations[stmt.relation.relname] = [
                e.colname for e in stmt.tableElts if isinstance(e, ast.ColumnDef)]
        elif isinstance(stmt, ast.ViewStmt):
            relations[stmt.view.relname] = output_columns(stmt.query, relations)
    return relations


SCHEMA = schema_columns()


def walk(node):
    """Every syntax node below `node`. A nested SELECT is yielded but not entered."""
    if isinstance(node, tuple):
        for item in node:
            yield from walk(item)
    elif isinstance(node, ast.Node):
        yield node
        if not isinstance(node, ast.SelectStmt):
            for attribute in node.__slots__:
                yield from walk(getattr(node, attribute))


def every_node(node):
    """Every syntax node below `node`, nested SELECTs included."""
    if isinstance(node, tuple):
        for item in node:
            yield from every_node(item)
    elif isinstance(node, ast.Node):
        yield node
        for attribute in node.__slots__:
            yield from every_node(getattr(node, attribute))


def is_text(node, *texts: str) -> bool:
    """Is `node` a quoted string constant (one of `texts`, if any are given)?"""
    return (isinstance(node, ast.A_Const) and isinstance(node.val, ast.String)
            and (not texts or node.val.sval in texts))


def column_problems(select: ast.SelectStmt, scope: dict[str, list[str]],
                    outer: dict[str, list[str]] | None = None) -> list[str]:
    """Column references in `select` that match no column in reach."""
    if select.op != SetOperation.SETOP_NONE:
        scope = with_ctes(select, scope)
        return column_problems(select.larg, scope, outer) + column_problems(select.rarg, scope, outer)
    problems: list[str] = []
    for cte in select.withClause.ctes if select.withClause else ():
        problems += column_problems(cte.ctequery, scope)
        scope = {**scope, cte.ctename: output_columns(cte.ctequery, scope)}
    sources = {**(outer or {}), **from_sources(select.fromClause, scope)}
    reachable = {c for columns in sources.values() for c in columns}
    reachable |= {res.name for res in select.targetList if res.name}  # ORDER BY an alias

    for attribute in select.__slots__:
        if attribute == "withClause":
            continue
        for node in walk(getattr(select, attribute)):
            if isinstance(node, ast.SelectStmt):
                problems += column_problems(node, scope, sources)
            elif isinstance(node, ast.JoinExpr):
                for side in (node.larg, node.rarg):  # a USING column must be on both sides
                    there = {c for columns in from_sources([side], scope).values() for c in columns}
                    problems += [f"USING ({c.sval})" for c in node.usingClause or ()
                                 if c.sval not in there]
            elif isinstance(node, ast.ColumnRef):
                parts = [f.sval for f in node.fields if isinstance(f, ast.String)]
                star = isinstance(node.fields[-1], ast.A_Star)
                if len(node.fields) == 2:
                    qualifier = parts[0]
                    if qualifier not in sources:
                        problems.append(f"{qualifier}.? (no such table alias)")
                    elif not star and parts[1] not in sources[qualifier]:
                        problems.append(".".join(parts))
                elif not star and parts[0] not in reachable:
                    problems.append(parts[0])
    return problems


# --- the generator ---------------------------------------------------------------


def test_check_notices_stale_and_stray_files(tmp_path):
    """--check must fail when a file differs; a rebuild must restore every byte."""
    copy = tmp_path / "grafana"
    shutil.copytree(PROJECT / "grafana", copy, ignore=shutil.ignore_patterns("__pycache__"))

    def run(*arguments: str) -> int:
        return subprocess.run([sys.executable, str(copy / "build.py"), *arguments],
                              capture_output=True).returncode

    assert run("--check") == 0
    with open(copy / "dashboards" / "signal.json", "a") as f:
        f.write(" ")
    assert run("--check") == 1
    assert run() == 0 and run("--check") == 0
    for path in ALL_FILES:
        assert (copy / path.relative_to(PROJECT / "grafana")).read_bytes() == path.read_bytes()

    (copy / "dashboards" / "forgotten.json").write_text("{}")  # would be provisioned too
    assert run("--check") == 1


def test_generator_uses_only_the_standard_library():
    tree = python_ast.parse(BUILD.read_text())
    modules = set()
    for node in python_ast.walk(tree):
        if isinstance(node, python_ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, python_ast.ImportFrom):
            modules.add((node.module or "").split(".")[0])
    assert modules <= set(sys.stdlib_module_names), modules - set(sys.stdlib_module_names)


def test_generated_files_are_ascii():
    # The alert file is read by a YAML parser; plain ASCII JSON cannot surprise it.
    for path in ALL_FILES:
        assert path.read_text(encoding="utf-8").isascii(), path


# --- shared names ------------------------------------------------------------------


def test_dashboard_uids_follow_the_file_names():
    assert [DASHBOARDS[name]["uid"] for name in DASHBOARD_NAMES] == [
        f"poldq-{name}" for name in DASHBOARD_NAMES]
    titles = [dash["title"] for dash in DASHBOARDS.values()]
    assert len(set(titles)) == len(titles)


def test_everything_but_the_form_reads_through_the_read_only_datasource():
    wanted = build.DATASOURCE
    uid = wanted["uid"]
    assert wanted == {"type": "grafana-postgresql-datasource", "uid": "poldq-pg"}
    for name, panel in PANELS:
        assert panel["datasource"] == wanted, f"{name}/{panel['title']}"
        assert panel["targets"], f"{name}/{panel['title']} has no query"
        for query in panel["targets"]:
            assert query["datasource"] == wanted, f"{name}/{panel['title']}"
    for name, dash in DASHBOARDS.items():
        for variable in dash["templating"]["list"]:
            if variable["type"] == "query":
                assert variable["datasource"] == wanted, f"{name}/${variable['name']}"
    for rule in ALERT_RULES:
        assert rule["data"][0]["datasourceUid"] == uid, rule["uid"]
        assert rule["data"][0]["model"]["datasource"] == wanted, rule["uid"]


def test_variables():
    multi = VARIABLES_WANTED
    used = set()
    for name, dash in DASHBOARDS.items():
        variables = {v["name"]: v for v in dash["templating"]["list"]}
        assert "run" in variables, f"{name} has no run variable"
        boxes = [v["name"] for v in variables.values() if v["type"] == "textbox" and v["hide"] == 0]
        hidden = [v["name"] for v in variables.values() if v["type"] == "textbox" and v["hide"] != 0]
        assert boxes == (WINDOW_BOXES if name in WINDOWED else []), name
        assert hidden == HIDDEN.get(name, []), name
        for var_name, variable in variables.items():
            if var_name in boxes + hidden:
                continue
            assert var_name in multi, f"{name}: variable {var_name} is not in VARIABLES_WANTED"
            assert variable["multi"] is multi[var_name], f"{name}/${var_name}"
            assert variable["type"] == "query" and variable["query"]["rawSql"]
        used |= set(variables) - set(boxes) - set(hidden)
        # A query may only use variables its own dashboard defines.
        for query in sqlcheck.find_queries(DASHBOARD_DIR / f"{name}.json"):
            for ref in re.findall(r"\$\{(\w+):sqlstring\}", query.raw):
                assert ref in variables, f"{query.source} uses ${ref}"
    assert used == set(multi)


def test_dashboards_link_to_each_other_the_walls_first():
    """The links to the wall displays come first and say so: the way back to
    the wall after a click on it. After the dashboards, the logbook; the
    pages of organisation Settings link to all and to each other."""
    uids = {dash["uid"] for dash in DASHBOARDS.values()}
    walls = [build.DASHBOARDS[key] for key in build.WALL_DISPLAYS]
    for name, dash in [*DASHBOARDS.items(), *SETTINGS_PAGES.items()]:
        links = [(link["url"].removeprefix("/d/").split("?")[0], link["title"]) for link in dash["links"]]
        after = [page for page in SETTINGS_PAGES.values()
                 if page["uid"] != dash["uid"] and (name in SETTINGS_PAGES or page is LOGBOOK)]
        assert links[-len(after):] == [(page["uid"], page["title"].split(" - ")[-1]) for page in after], name
        assert {uid for uid, _title in links[:-len(after)]} == uids - {dash["uid"]}, name
        back = [(uid, title.split(" - ")[-1] + " (wall)") for uid, title in walls if uid != dash["uid"]]
        assert links[:len(back)] == back, name
        assert not any("(wall)" in title for _uid, title in links[len(back):]), name


def test_page_mode_refreshes_as_signal_does_the_walls_every_minute():
    """A refresh of Mode reads the fine spectra of up to 300 files, seconds
    of the database: every 5 minutes, half the length of a file."""
    assert {DASHBOARDS[name]["refresh"] for name in build.WALL_DISPLAYS} == {"1m"}
    assert DASHBOARDS["mode"]["refresh"] == DASHBOARDS["signal"]["refresh"] == "5m"


# Grafana's own quick ranges of the time picker (from, to, display), in its
# order: packages/grafana-ui/src/components/DateTimePickers/options.ts, 13.3.2.
GRAFANA_QUICK_RANGES = [
    ("now-5m", "now", "Last 5 minutes"), ("now-15m", "now", "Last 15 minutes"),
    ("now-30m", "now", "Last 30 minutes"), ("now-1h", "now", "Last 1 hour"), ("now-3h", "now", "Last 3 hours"),
    ("now-6h", "now", "Last 6 hours"), ("now-12h", "now", "Last 12 hours"), ("now-24h", "now", "Last 24 hours"),
    ("now-2d", "now", "Last 2 days"), ("now-7d", "now", "Last 7 days"), ("now-30d", "now", "Last 30 days"),
    ("now-90d", "now", "Last 90 days"), ("now-6M", "now", "Last 6 months"), ("now-1y", "now", "Last 1 year"),
    ("now-2y", "now", "Last 2 years"), ("now-5y", "now", "Last 5 years"),
    ("now-1d/d", "now-1d/d", "Yesterday"), ("now-2d/d", "now-2d/d", "Day before yesterday"),
    ("now-7d/d", "now-7d/d", "This day last week"), ("now-1w/w", "now-1w/w", "Previous week"),
    ("now-1M/M", "now-1M/M", "Previous month"), ("now-1Q/fQ", "now-1Q/fQ", "Previous fiscal quarter"),
    ("now-1y/y", "now-1y/y", "Previous year"), ("now-1y/fy", "now-1y/fy", "Previous fiscal year"),
    ("now/d", "now/d", "Today"), ("now/d", "now", "Today so far"), ("now/w", "now/w", "This week"),
    ("now/w", "now", "This week so far"), ("now/M", "now/M", "This month"), ("now/M", "now", "This month so far"),
    ("now/y", "now/y", "This year"), ("now/y", "now", "This year so far"),
    ("now/fQ", "now", "This fiscal quarter so far"), ("now/fQ", "now/fQ", "This fiscal quarter"),
    ("now/fy", "now", "This fiscal year so far"), ("now/fy", "now/fy", "This fiscal year"),
]


def test_every_dashboard_offers_grafanas_quick_ranges_but_the_fiscal_ones():
    """A dashboard that names quick ranges (timepicker.quick_ranges) gets them
    in its time picker in place of Grafana's: transformSaveModelToScene.ts,
    and through the server's conversion to the new dashboard schema
    v1_to_v2alpha1.go and transformSaveModelSchemaV2ToScene.ts (13.3.2). The
    same list on every dashboard: Grafana's, in its order and words, without
    the fiscal ranges."""
    wanted = [{"display": display, "from": start, "to": end}
              for start, end, display in GRAFANA_QUICK_RANGES if "fiscal" not in display]
    assert len(wanted) == len(GRAFANA_QUICK_RANGES) - 6 == 30
    for name, dash in DASHBOARDS.items():
        assert dash["timepicker"] == {"quick_ranges": wanted}, name
        assert not [r for r in dash["timepicker"]["quick_ranges"]
                    if "fiscal" in r["display"].lower() or "f" in r["from"] + r["to"]], name
    # The pages of organisation Settings show no time: no time picker
    # (timepicker.hidden is hideTimeControls in transformSaveModelToScene.ts).
    for name, page in SETTINGS_PAGES.items():
        assert page["timepicker"] == {"hidden": True}, name


# --- panels ----------------------------------------------------------------------


def test_panel_ids_are_unique_and_panels_do_not_overlap():
    for name, dash in DASHBOARDS.items():
        ids = [panel["id"] for panel in dash["panels"]]
        assert len(ids) == len(set(ids)), f"{name}: duplicate panel id"
        for panel in dash["panels"]:
            g = panel["gridPos"]
            assert g["w"] > 0 and g["h"] > 0 and g["x"] >= 0 and g["y"] >= 0
            assert g["x"] + g["w"] <= 24, f"{name}/{panel['title']} leaves the 24-column grid"
        for a, b in combinations(dash["panels"], 2):
            ga, gb = a["gridPos"], b["gridPos"]
            apart = (ga["x"] + ga["w"] <= gb["x"] or gb["x"] + gb["w"] <= ga["x"]
                     or ga["y"] + ga["h"] <= gb["y"] or gb["y"] + gb["h"] <= ga["y"])
            assert apart, f"{name}: {a['title']!r} overlaps {b['title']!r}"


@pytest.mark.parametrize("name", [*DASHBOARD_NAMES, *SETTINGS_PAGES])
def test_every_row_fills_the_grid(name):
    """No hole beside a panel: the panels of each row, which share a height,
    fill the 24 columns."""
    dash = SETTINGS_PAGES.get(name) or DASHBOARDS[name]
    rows_ = {}
    for panel in dash["panels"]:
        grid = panel["gridPos"]
        rows_.setdefault((grid["y"], grid["h"]), []).append(grid["w"])
    assert len({y for y, _h in rows_}) == len(rows_), f"{name}: panels of one row differ in height"
    assert {sum(widths) for widths in rows_.values()} == {build.GRID_COLUMNS}, (name, rows_)


@pytest.mark.parametrize(("name", "panel"), PANELS, ids=PANEL_IDS)
def test_panel_basics(name, panel):
    assert panel["type"] in CORE_PANELS, "core Grafana panels only, no plugins"
    assert panel["title"] and panel["description"]
    # Without a version Grafana may "migrate" the options as if they were old.
    assert panel["pluginVersion"]
    assert len({query["refId"] for query in panel["targets"]}) == len(panel["targets"])
    for query in panel["targets"]:
        assert query["rawSql"].strip()
        assert query["rawQuery"] is True
        # The datasource's default is time_series; never rely on it.
        assert query["format"] in ("table", "time_series")


@pytest.mark.parametrize(("name", "panel"), PANELS, ids=PANEL_IDS)
def test_panel_uses_the_time_range(name, panel):
    raw = panel["targets"][0]["rawSql"]
    ranged = "$__timeFilter(" in raw or "$__timeFrom()" in raw
    if (name, panel["title"]) in NOT_TIME_RANGED:
        assert not ranged, "remove this panel from NOT_TIME_RANGED"
    else:
        assert ranged, "query ignores the dashboard time range (see NOT_TIME_RANGED)"


@pytest.mark.parametrize(("name", "panel"), PANELS, ids=PANEL_IDS)
def test_columns_named_in_the_panel_exist_in_its_query(name, panel):
    query = panel["targets"][0]
    select = parsed(query["rawSql"])
    columns = output_columns(select, SCHEMA)

    if query["format"] == "time_series":
        assert columns[0] == "time", "time_series needs a first column called \"time\""
        assert select.sortClause, "time_series rows must be ordered by time"
        if "metric" in columns:
            # (time, metric, value): Grafana names each field by a metric VALUE,
            # so a name can only be one that the query writes as a literal.
            assert len(columns) == 3, "the metric form needs exactly three columns"
            columns = re.findall(r"'([^']*)'", query["rawSql"])

    # A second query of the panel brings columns of its own.
    columns += [c for other in panel["targets"][1:] for c in output_columns(parsed(other["rawSql"]), SCHEMA)]
    named = [o["matcher"]["options"] for o in panel["fieldConfig"]["overrides"]
             if o["matcher"]["id"] == "byName"]
    options = panel["options"]
    if "xField" in options:  # barchart
        named.append(options["xField"])
    for series in options.get("series", []):  # xychart
        named += [series[axis]["matcher"]["options"] for axis in ("x", "y") if axis in series]
    for name_ in named:
        assert name_ in columns, f"{name_!r} is not a column of the query: {columns}"

    # A stat that shows chosen fields (reduceOptions.fields "/^name$/") names a column.
    fields = options.get("reduceOptions", {}).get("fields", "")
    if fields:
        match = re.fullmatch(r"/\^(\w+)\$/", fields)
        assert match and match.group(1) in columns, f"{fields!r} names no column of {columns}"

    if panel["type"] == "state-timeline":
        if query["format"] == "table":
            assert columns[0] == "time" and len(columns) == 3, "expect start, end, state"
        else:
            # Time buckets: "time" and one number per bucket, which the value
            # mappings turn into a state.
            assert columns[0] == "time" and len(columns) == 2, "expect time, state"
            assert "$__timeGroup(" in query["rawSql"] and panel["fieldConfig"]["defaults"]["mappings"]
    if panel["type"] == "heatmap":
        # The heatmap takes no long rows: one field per band, which is what
        # the time_series format makes of a "metric" column.
        assert query["format"] == "time_series"
        assert options["calculate"] is False
        assert output_columns(select, SCHEMA)[1] == "metric"
        # The default hides cells <= 1e-9, which is every decibel value.
        assert options["filterValues"]["le"] < -1000
    if panel["type"] == "xychart":
        # The XY chart needs the table format. The panel names its x column;
        # it is also the first numeric column, which is x when none is named.
        # Every query is drawn against it.
        (series,) = options["series"]
        for each in panel["targets"]:
            assert each["format"] == "table"
            assert output_columns(parsed(each["rawSql"]), SCHEMA)[0] == series["x"]["matcher"]["options"]


@pytest.mark.parametrize(("name", "panel"), PANELS, ids=PANEL_IDS)
def test_panel_follows_the_run_variable(name, panel):
    filtered = "IN (${run:sqlstring})" in panel["targets"][0]["rawSql"]
    if (name, panel["title"]) in NOT_RUN_FILTERED:
        assert not filtered, "remove this panel from NOT_RUN_FILTERED"
    else:
        assert filtered, "query ignores the Run variable (see NOT_RUN_FILTERED)"


def test_dashboards_are_shown_in_central_european_time():
    """Every viewer sees the same times, whatever the browser's zone."""
    assert build.DISPLAY_TIMEZONE == "Europe/Berlin"
    for name, dash in DASHBOARDS.items():
        assert dash["timezone"] == build.DISPLAY_TIMEZONE, name
        # A panel could override the dashboard's time zone for itself.
        for panel in dash["panels"]:
            assert "timezone" not in panel["options"], f"{name}/{panel['title']}"


# --- SQL -------------------------------------------------------------------------


def test_every_file_has_queries():
    for path in ALL_FILES:
        assert sqlcheck.find_queries(path), path


@pytest.mark.parametrize("query", QUERIES, ids=QUERY_IDS)
def test_query_passes_sqlcheck(query):
    sqlcheck.check_query(query, sqlcheck.schema_relations())


@pytest.mark.parametrize("query", QUERIES, ids=QUERY_IDS)
def test_query_columns_exist_in_schema(query):
    assert column_problems(parsed(query.raw), SCHEMA) == []


@pytest.mark.parametrize("query", QUERIES, ids=QUERY_IDS)
def test_query_avoids_datasource_traps(query):
    raw = query.raw
    # The datasource strips comments before macros; keep comments in build.py.
    assert "--" not in raw and "/*" not in raw, "no SQL comments inside queries"
    # $__timeGroup(...) followed by a comma is rewritten to "... AS time".
    assert not re.search(r"\$__timeGroup\([^)]*\)\s*,", raw), "use GROUP BY 1, not the macro"
    assert raw.count("$__timeGroup(") <= 1
    # A macro argument ends at the first ")": it must be a plain column.
    for macro, argument in re.findall(r"\$(__\w+)\(([^)]*)\)", raw):
        assert "(" not in argument, f"${macro}: argument must not contain a function call"


# --- the time macros are strings without a type ----------------------------------
# Grafana writes $__timeFrom() and $__timeTo() as quoted strings, and
# $__timeFilter(col) as  col BETWEEN '...' AND '...'. PostgreSQL has to work
# out what the string is. Next to a timestamp column it can. In
# extract(epoch FROM $__timeTo()), date_trunc('day', $__timeFrom()) or
# $__timeTo() - $__timeFrom() it cannot, and the panel shows an error.

TIME_MACROS = {"$__timeFrom()": "poldq time from", "$__timeTo()": "poldq time to"}


def uncast_time_bounds(raw_sql: str) -> list[str]:
    """The $__timeFrom() / $__timeTo() in a query that are not cast to timestamptz."""
    for macro, marker in TIME_MACROS.items():
        raw_sql = raw_sql.replace(macro, f"'{marker}'")
    nodes = list(every_node(parsed(raw_sql)))
    cast = {id(node.arg) for node in nodes
            if isinstance(node, ast.TypeCast) and node.typeName.names[-1].sval == "timestamptz"}
    return [macro for node in nodes for macro, marker in TIME_MACROS.items()
            if is_text(node, marker) and id(node) not in cast]


def test_an_uncast_time_bound_is_noticed():
    """The check below is only worth something if it fails on these."""
    assert uncast_time_bounds("SELECT extract(epoch FROM $__timeTo()) FROM files") == ["$__timeTo()"]
    assert uncast_time_bounds(
        "SELECT 1 FROM livetime_daily WHERE day >= date_trunc('day', $__timeFrom(), 'UTC')") == ["$__timeFrom()"]
    assert uncast_time_bounds(
        "SELECT $__timeTo()::timestamptz - $__timeFrom() FROM files") == ["$__timeFrom()"]
    assert uncast_time_bounds(  # also inside a subquery, and a cast to another type does not count
        "SELECT (SELECT max(t_end) FROM files WHERE t_end < $__timeTo()::text)") == ["$__timeTo()"]
    assert uncast_time_bounds(
        "SELECT least($__timeTo()::timestamptz, max(t_end)), CAST($__timeFrom() AS timestamptz) FROM files") == []


@pytest.mark.parametrize("query", QUERIES, ids=QUERY_IDS)
def test_time_bounds_are_cast(query):
    """Every $__timeFrom() and $__timeTo() carries its own ::timestamptz, also
    where PostgreSQL could infer the type (t_end >= $__timeFrom()): one rule
    is easier to keep than a list of the places that happen to be safe."""
    assert uncast_time_bounds(query.raw) == []


def timestamp_columns() -> set[str]:
    """Names of the timestamptz columns of the tables in schema.sql.

    The views pass these columns on under the same names; `day` of view
    livetime_daily is a date_trunc of one of them.
    """
    by_type: dict[bool, set[str]] = {True: set(), False: set()}
    for raw in pglast.parse_sql((PROJECT / "src" / "poldq" / "schema.sql").read_text()):
        if isinstance(raw.stmt, ast.CreateStmt):
            for column in raw.stmt.tableElts:
                if isinstance(column, ast.ColumnDef):
                    by_type[column.typeName.names[-1].sval == "timestamptz"].add(column.colname)
    assert not by_type[True] & by_type[False], "a name is a time in one table and not in another"
    return by_type[True] | {"day"}


TIMESTAMP_COLUMNS = timestamp_columns()


@pytest.mark.parametrize("query", QUERIES, ids=QUERY_IDS)
def test_time_filter_is_applied_to_a_time_column(query):
    """In  col BETWEEN '...' AND '...'  the type of the strings comes from col."""
    for column in re.findall(r"\$__timeFilter\(([^)]*)\)", query.raw):
        assert column.split(".")[-1].strip() in TIMESTAMP_COLUMNS, f"$__timeFilter({column})"


# --- time buckets ------------------------------------------------------------------

BUCKETED = [(name, panel) for name, panel in PANELS if "$__timeGroup(" in panel["targets"][0]["rawSql"]]
BUCKETED_IDS = [f"{name}/{panel['title']}" for name, panel in BUCKETED]
EXAMPLE_CONFIG = tomllib.loads((PROJECT / "config" / "poldq.example.toml").read_text())
# Grafana's roundInterval (packages/grafana-data/src/datetime/rangeutil.ts, the
# same in 13.0.13 and 13.3.1), in milliseconds: an interval below the first
# number becomes the second. From the last entry on it becomes one year.
ROUND_INTERVAL = [
    (10, 1), (15, 10), (35, 20), (75, 50), (150, 100), (350, 200), (750, 500), (1500, 1000),
    (3500, 2000), (7500, 5000), (12500, 10000), (17500, 15000), (25000, 20000), (45000, 30000),
    (90000, 60000), (210000, 120000), (450000, 300000), (750000, 600000), (1050000, 900000),
    (1500000, 1200000), (2700000, 1800000), (5400000, 3600000), (9000000, 7200000),
    (16200000, 10800000), (32400000, 21600000), (86400000, 43200000), (604800000, 86400000),
    (1814400000, 604800000), (3628800000, 2592000000)]
DAY_MS = 86400 * 1000
YEAR_MS = 365 * DAY_MS


def interval_ms(interval: str) -> int:
    """A panel's "interval", for example '2m' -> 120000."""
    number, unit = re.fullmatch(r"(\d+)([smhd])", interval).groups()
    return int(number) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit] * 1000


def grafana_interval_ms(range_ms: float, max_data_points: int, min_interval_ms: int) -> int:
    """$__interval_ms for a time range (rangeutil.ts, calculateInterval)."""
    wanted = range_ms / max_data_points
    rounded = next((to for below, to in ROUND_INTERVAL if wanted < below), YEAR_MS)
    return max(rounded, min_interval_ms)


def most_buckets(max_data_points: int, min_interval_ms: int) -> tuple[int, float]:
    """The largest number of time buckets a query grouped by
    $__timeGroup(col, $__interval) can return, and the length in days of the
    time range that comes closest to it.

    Each line of ROUND_INTERVAL is one bucket length; the longest range that
    still gets it has the most buckets. A range touches up to
    range / interval + 2 buckets, because it need not start or end on one.
    Ranges that get one year per bucket are left out: they have one bucket
    per year of data, however long they are.
    """
    worst = (0, 0.0)
    for below, rounded in ROUND_INTERVAL:
        interval = max(rounded, min_interval_ms)
        longest_range = below * max_data_points  # the range is shorter than this
        worst = max(worst, (math.ceil(longest_range / interval) + 1, longest_range / DAY_MS))
    return worst


def test_most_buckets_agrees_with_grafanas_rounding():
    points, shortest = 300, interval_ms("2m")
    # A day in 300 points is 288 s per point, which becomes 5 minutes; an hour
    # would be 12 s and gets the min interval.
    assert grafana_interval_ms(DAY_MS, points, shortest) == 5 * 60 * 1000
    assert grafana_interval_ms(DAY_MS / 24, points, shortest) == shortest
    # The rounding also goes DOWN: just under 7 days per point becomes 1 day.
    assert grafana_interval_ms(2100 * DAY_MS - 1, points, shortest) == DAY_MS
    assert grafana_interval_ms(2100 * DAY_MS, points, shortest) == 7 * DAY_MS
    most, days = most_buckets(points, shortest)
    assert (most, days) == (2101, 2100.0)
    for range_days in (1 / 24, 1, 7, 30, 365, 2099.999, 2100, 5000, 12000):
        range_ms = range_days * DAY_MS
        interval = grafana_interval_ms(range_ms, points, shortest)
        if interval < YEAR_MS:
            assert math.floor(range_ms / interval) + 2 <= most, range_days
    # A long min interval takes over from the rounding.
    assert most_buckets(points, 7 * DAY_MS)[0] < 1000


@pytest.mark.parametrize(("name", "panel"), BUCKETED, ids=BUCKETED_IDS)
def test_time_buckets_are_filled_with_null(name, panel):
    """Without the third argument Grafana returns rows only for buckets that
    hold data. Then a line runs straight across a pause, and a heatmap cell
    or a bar takes its width from whatever two rows happen to be next to
    each other."""
    raw = panel["targets"][0]["rawSql"]
    (arguments,) = re.findall(r"\$__timeGroup\(([^)]*)\)", raw)
    assert [a.strip() for a in arguments.split(",")][2:] == ["NULL"]
    # Grafana fills only in the time_series format, and needs the rows in time order.
    assert panel["targets"][0]["format"] == "time_series"
    assert re.search(r"ORDER BY 1\b", raw)
    custom = panel["fieldConfig"]["defaults"].get("custom", {})
    if custom.get("drawStyle") == "line":
        assert custom["spanNulls"] is False, "the line must stop at a NULL"


@pytest.mark.parametrize(("name", "panel"), BUCKETED, ids=BUCKETED_IDS)
def test_time_buckets_are_never_shorter_than_two_chunks(name, panel):
    """A bucket shorter than the distance between two chunks is empty most of
    the time, and every empty bucket is drawn as a pause."""
    raw = panel["targets"][0]["rawSql"]
    if "$__interval" not in raw:
        return  # a fixed bucket, like the days of "Daily live time"
    assert "interval" in panel, "the panel sets no min interval"
    assert interval_ms(panel["interval"]) >= 2 * 1000 * EXAMPLE_CONFIG["metrics"]["chunk_s"]


def test_lines_and_bars_are_only_drawn_from_filled_buckets():
    """Without the NULL fill a line joins the points on both sides of a
    pause, and a bar is as wide as the distance to the nearest other bar."""
    for name, panel in PANELS:
        if panel["fieldConfig"]["defaults"].get("custom", {}).get("drawStyle") in ("line", "bars"):
            assert (name, panel) in BUCKETED, f"{name}/{panel['title']}"


def test_spectrogram_time_is_the_end_of_the_bucket():
    """The heatmap draws a cell to the LEFT of its time (heatmap/fields.ts names
    the field xMax), so the query must return the end of each bucket."""
    raw = panel_sql("signal", "Spectrogram")
    assert re.search(r'\$__timeGroup\([^)]*\) \+ \$__interval_ms / 1000\.0 AS "time"', raw)


def test_spectrogram_stays_under_grafanas_row_limit():
    """Grafana reads 1,000,000 rows of a query and drops the rest. The
    spectrogram has a row per time bucket and band, so the number of buckets
    must have a ceiling for every time range, also one of many years."""
    (panel,) = [p for p in DASHBOARDS["signal"]["panels"] if p["type"] == "heatmap"]
    bands = EXAMPLE_CONFIG["metrics"]["spectrogram_bands"]
    buckets, _days = most_buckets(panel["maxDataPoints"], interval_ms(panel["interval"]))
    assert buckets * bands < GRAFANA_ROW_LIMIT
    # Grafana leaves the NULL fill out when it would add more rows than this
    # (sqleng/sql_engine.go, maxFillPoints; the frame has time + one column per band).
    assert buckets + 1 <= GRAFANA_ROW_LIMIT // (bands + 1) * 10


def test_days_are_utc_days_in_the_view_and_in_the_panels():
    """date_trunc('day', x) cuts days in the time zone of the database session,
    which is the server's zone unless somebody sets it. The view and every
    query that compares with its `day` must name UTC themselves."""
    calls = []
    for raw in pglast.parse_sql((PROJECT / "src" / "poldq" / "schema.sql").read_text()):
        if isinstance(raw.stmt, ast.ViewStmt) and raw.stmt.view.relname == "livetime_daily":
            calls += [("view livetime_daily", n) for n in every_node(raw.stmt.query)]
    for query in QUERIES:
        calls += [(query.source, n) for n in every_node(parsed(query.raw))]
    calls = [(where, n) for where, n in calls
             if isinstance(n, ast.FuncCall) and n.funcname[-1].sval == "date_trunc"]
    assert {where for where, _ in calls} >= {"view livetime_daily"}
    assert any("Daily live time" in where for where, _ in calls)
    for where, call in calls:
        assert len(call.args) == 3 and is_text(call.args[2], "UTC"), where
    # The view also steps from one midnight to the next. "+ interval '1 day'"
    # is taken in the session's time zone as well: where the clocks change, it
    # is 23 or 25 hours and lands beside the next UTC midnight. Hours are exact.
    steps = re.findall(r"interval '([^']*)'", view_select("livetime_daily"))
    assert steps and set(steps) == {"24 hours"}


def test_resolver_understands_the_views():
    """The column resolver above is only useful if it reads schema.sql correctly."""
    assert SCHEMA["spectrogram_long"] == ["path", "run", "t", "band", "f_lo", "f_hi", "psd_db"]
    assert SCHEMA["spectra_long"] == ["path", "run", "t_start", "freq_hz", "psd"]
    assert SCHEMA["livetime_daily"] == ["run", "day", "n_files", "live_s", "good_live_s"]
    assert SCHEMA["unreadable_files"] == ["path", "run", "name", "size_bytes", "mtime", "error",
                                          "processed_at", "reason"]
    assert "ok" in SCHEMA["heartbeat"]
    assert SCHEMA["file_timeline"] == SCHEMA["files"] + ["gap_before_s", "segment", "flags", "verdict"]
    bad = pglast.parse_sql("SELECT t.nope, verdict FROM file_timeline t JOIN chunks c USING (path)"
                           " WHERE c.rms > 0 AND oops = 1")[0].stmt
    assert column_problems(bad, SCHEMA) == ["t.nope", "oops"]


# --- alert rules -------------------------------------------------------------------


def test_alert_file_names():
    assert RULES["apiVersion"] == 1
    (group,) = RULES["groups"]
    assert [group["name"], group["folder"]] == ["poldq", "POLONAISE"]
    assert [rule["uid"] for rule in ALERT_RULES] == ["poldq-heartbeat", "poldq-bad-file",
                                                     "poldq-no-new-file", "poldq-readout"]
    for rule in ALERT_RULES:
        # Routing belongs to the notification policy (NixOS module). A rule that
        # names a contact point which is not provisioned stops Grafana from
        # starting, so adding one here must be a decision made with that module.
        assert "notification_settings" not in rule, rule["uid"]
        assert rule["labels"]["service"] == "poldq"


MODULE_NIX = PROJECT / "nix" / "module.nix"


@pytest.mark.skipif(not MODULE_NIX.exists(), reason="the package is built without the folder nix")
def test_the_module_sends_every_alert_to_its_contact_point():
    """The NixOS module sets up a contact point for a Slack webhook, with a
    notification policy that has no matchers: every alert of that Grafana
    goes there."""
    module = MODULE_NIX.read_text()
    # The policy block: from its opening brace to the one that closes it.
    start = module.index("{", module.index("policies.settings = mkIf slack {"))
    depth, end = 1, start + 1
    while depth:
        depth += {"{": 1, "}": -1}.get(module[end], 0)
        end += 1
    policy = module[start:end]
    assert 'receiver = "poldq-slack";' in policy and "matchers" not in policy


def test_the_texts_say_where_the_alert_messages_go():
    """The rules name no contact point, and the module's policy has no
    matchers (the test above). The docstring of build.py and the walls' list
    of alerts say so."""
    assert ("a notification policy without matchers: every alert of that Grafana goes to the contact point"
            in " ".join(build.__doc__.split()))
    for wall in WALLS:
        assert "Where a contact point is set up, Grafana also sends their alert messages to it." in find_panel(
            wall, "Alerts")["description"]


@pytest.mark.parametrize("rule", ALERT_RULES, ids=[r["uid"] for r in ALERT_RULES])
def test_alert_rule_is_well_formed(rule):
    assert rule["noDataState"] in ("Alerting", "NoData", "OK", "KeepLast")
    assert rule["execErrState"] in ("Alerting", "Error", "OK", "KeepLast")
    assert re.fullmatch(r"\d+[smh]", rule["for"])
    # Grafana expands $NAME as an environment variable in these strings.
    for text in [rule["title"], *rule["labels"].values()]:
        assert "$" not in text

    by_ref = {node["refId"]: node for node in rule["data"]}
    assert len(by_ref) == len(rule["data"]) and rule["condition"] in by_ref

    query = by_ref["A"]
    window = query["relativeTimeRange"]
    # Grafana's YAML reader accepts whole seconds only, and needs from > to.
    assert type(window["from"]) is int and type(window["to"]) is int
    assert window["from"] > window["to"] >= 0
    model = query["model"]
    # Alert queries use the time-series format. One row, "time" and one
    # number, is a series with a single point.
    assert model["format"] == "time_series"
    select = parsed(model["rawSql"])
    columns = output_columns(select, SCHEMA)
    assert len(columns) == 2 and columns[0] == "time"
    assert not select.groupClause, "an aggregate without GROUP BY always returns one row"

    # A condition takes single numbers, not series: reduce first, then compare.
    reduce = by_ref["B"]
    assert reduce["datasourceUid"] == "__expr__"
    assert (reduce["model"]["type"], reduce["model"]["expression"], reduce["model"]["reducer"]) == (
        "reduce", "A", "last")
    condition = by_ref[rule["condition"]]
    assert condition["datasourceUid"] == "__expr__"
    assert condition["model"]["type"] == "threshold"
    assert condition["model"]["expression"] == "B"
    (cond,) = condition["model"]["conditions"]
    assert cond["evaluator"]["type"] == "gt" and len(cond["evaluator"]["params"]) == 1
    for node in rule["data"]:
        assert node["model"]["refId"] == node["refId"]


def test_alert_rules_say_what_they_do():
    """Query, threshold, window and the text of each rule agree."""
    def parts(uid: str) -> tuple[str, float, int, str]:
        rule = alert_rule(uid)
        by_ref = {node["refId"]: node for node in rule["data"]}
        return (by_ref["A"]["model"]["rawSql"],
                by_ref["C"]["model"]["conditions"][0]["evaluator"]["params"][0],
                by_ref["A"]["relativeTimeRange"]["from"],
                rule["annotations"]["description"])

    sql, above, _window, description = parts("poldq-heartbeat")
    assert above == 30 * 60
    assert "coalesce" in sql and re.search(r"\bok\b", sql)
    assert "failed" in description

    sql, above, window, description = parts("poldq-bad-file")
    # Both counts use the time the worker checked the file: the second for every
    # unreadable file, the first for bad files only (see below).
    assert window == 2 * 3600
    assert re.findall(r"\$__timeFilter\(([\w.]+)\)", sql) == ["f.processed_at", "processed_at"]
    assert "quality = 'bad'" in sql and "unreadable_files" in sql and above == 0
    # The window and the age of the data hold for a bad file; a failed copy
    # counts without the window, for 7 days of data; an unreadable file by its
    # time of modification.
    assert re.search(r"\(c\.status = 'failed' AND f\.t_end > now\(\) - interval '7 days'\)\s+"
                     r"OR \(f\.quality = 'bad'\s+AND f\.t_end > now\(\) - interval '6 hours'\s+"
                     r"AND \$__timeFilter\(f\.processed_at\)\)", sql)
    assert "mtime > now() - interval '24 hours'" in sql
    assert (build.NEW_DATA_S, build.NEW_UNREADABLE_S) == (6 * 3600, 24 * 3600)
    assert "until the copy is made" in description and "copies paused" in description
    assert "again every hour" in description and "keeps firing" in description and "7 days" in description
    assert "ended in the last 6 hours" in description and "modified in the last 24 hours" in description
    # When a bad file stops counting, and the files the age leaves out or counts again.
    assert "stops counting 2 hours after it was checked, or 6 hours after its data ended" in description
    assert "never counts, also when the files of an outage are checked late" in description
    assert "Checking the files of the last 6 hours again" in description
    readout = alert_rule("poldq-readout")["annotations"]["description"]
    assert "stops counting 2 hours after it was checked, or 6 hours after its data ended" in readout
    assert "never counts" in readout and "counts them again" in readout
    # A copy that failed counts too, and the text sends the reader to the table that lists them.
    assert "status = 'failed'" in sql
    assert "FLAC copy" in description and "'Skipped and failed compressions'" in description
    assert any(p["title"] == "Skipped and failed compressions" for p in DASHBOARDS["storage"]["panels"])
    assert "FLAC copy" in alert_rule("poldq-bad-file")["annotations"]["summary"]

    sql, above, _window, description = parts("poldq-no-new-file")
    # The age of the newest data over its limit, made by the SQL the tile "Newest data" uses too.
    assert sql.startswith(build.no_new_file_sql() + "\nSELECT\n") and above == 1
    assert "age_s / limit_s" in sql and "max(t_end)" in build.no_new_file_sql()
    # The text says what that number is, and sends the reader to the worker
    # first: with short files, a worker that stopped fires this rule before its own.
    assert "divided by its limit" in description and "First look at the tile 'Worker'" in description
    # The causes on the worker's side: it is behind, or the new run folder is
    # not in scope (which the worker passes over without a word).
    assert "'files pending'" in description
    assert "archive.runs" in description and "archive.ignore_file" in description
    assert {"runs", "ignore_file"} <= set(EXAMPLE_CONFIG["archive"])
    assert '"files pending"' in panel_sql("overview", "Worker")


def test_alert_texts_give_the_durations_the_rules_use(monkeypatch):
    """The summary and description of each rule give its threshold or window
    in words made from the same constant, so they change with it."""
    monkeypatch.setattr(build, "HEARTBEAT_MAX_AGE_S", 45 * 60)
    monkeypatch.setattr(build, "HEARTBEAT_WAIT_S", 10 * 60)
    monkeypatch.setattr(build, "BAD_FILE_WINDOW_S", 5 * 3600)
    # 2 x 20 + 5 + 12 minutes for 20-minute files that wait 5 minutes, not 50.
    monkeypatch.setattr(build, "NO_NEW_FILE_SLACK_S", 12 * 60)
    wanted = {"poldq-heartbeat": ("45 minutes", "30 minutes"),
              "poldq-bad-file": ("5 hours", "2 hours"),
              "poldq-no-new-file": ("57 minutes", "50 minutes"),
              "poldq-readout": ("5 hours", "2 hours")}
    (group,) = build.alert_rules()["groups"]
    for rule in group["rules"]:
        now, before = wanted[rule["uid"]]
        for text in rule["annotations"].values():
            assert now in text and before not in text, rule["uid"]
    # The rule on the worker fires once its condition has held for its wait;
    # the rule on new files says when that is.
    rules = {rule["uid"]: rule for rule in group["rules"]}
    assert rules["poldq-heartbeat"]["for"] == "600s"
    no_new_file = rules["poldq-no-new-file"]["annotations"]["description"]
    assert "once the heartbeat is 45 minutes old and has stayed so for 10 minutes: about 55 minutes" in no_new_file
    assert "35 minutes" not in no_new_file
    # The ages of the data that the bad-file and readout rules count, in their
    # descriptions and in that of the readout strip.
    monkeypatch.setattr(build, "NEW_DATA_S", 3 * 3600)
    monkeypatch.setattr(build, "NEW_UNREADABLE_S", 30 * 3600)
    rules = {rule["uid"]: rule for rule in build.alert_rules()["groups"][0]["rules"]}
    for uid in ("poldq-bad-file", "poldq-readout"):
        description = rules[uid]["annotations"]["description"]
        assert "ended in the last 3 hours" in description and "6 hours" not in description, uid
        assert "interval '3 hours'" in rules[uid]["data"][0]["model"]["rawSql"], uid
    assert "modified in the last 30 hours" in rules["poldq-bad-file"]["annotations"]["description"]
    assert "ended in the last 3 hours" in build.readout_timeline(w=4, narrow=True)["description"]


def test_bad_file_alert_window_outlasts_the_workers_retry():
    """The worker tries an unreadable file again after RETRY_FAILED_AFTER and
    stores a new processed_at. If the alert's window were not clearly longer,
    the file would drop out of it between two tries and the alert would end
    and start again every hour."""
    from poldq.worker import RETRY_FAILED_AFTER

    assert RETRY_FAILED_AFTER == timedelta(hours=1), "the alert text says 'every hour'"
    window_s = alert_rule("poldq-bad-file")["data"][0]["relativeTimeRange"]["from"]
    assert window_s >= 2 * RETRY_FAILED_AFTER.total_seconds()


# --- what some queries return --------------------------------------------------------
# There is no PostgreSQL where these tests normally run, so SQLite stands in
# for it. Its tables get the column names of schema.sql (no types) and times
# are ISO strings, which sort like times. That shows the LOGIC of a query
# (which rows it picks), not that PostgreSQL accepts it or computes the same.
# Each test pins down one thing a query must get right. If a query is later
# rewritten with syntax SQLite does not have, its test skips itself: check
# that query on a real database then.

# (dashboard, variable name, is multi-value, SQL), the boxes of the
# frequency window left out
VARIABLES = [(name, v["name"], v["multi"], v["query"]["rawSql"])
             for name, dash in DASHBOARDS.items() for v in dash["templating"]["list"] if v["type"] == "query"]
NOW = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
DAY = ("2026-11-25T15:00:00Z", "2026-11-26T15:00:00Z")  # "last 24 hours" at NOW
HOUR = 3600.0


def ago(**duration: float) -> str:
    """The time that long before NOW, as the tests write times: ago(hours=2)."""
    return (NOW - timedelta(**duration)).strftime("%Y-%m-%dT%H:%M:%SZ")


def at_now(sql: str) -> str:
    """Put NOW where PostgreSQL would use now(), in words SQLite understands."""
    sql = re.sub(r"now\(\) - interval '(\d+) (day|hour)s'",
                 lambda m: f"'{ago(**{m.group(2) + 's': int(m.group(1))})}'", sql)
    sql = re.sub(r"extract\(epoch FROM now\(\) - ([\w()]+)\)",
                 rf"(strftime('%s', '{ago()}') - strftime('%s', \1))", sql)
    return sql.replace("now()", f"'{ago()}'")


def find_panel(dashboard: str, title: str) -> dict:
    (panel,) = [p for p in DASHBOARDS[dashboard]["panels"] if p["title"] == title]
    return panel


def panel_sql(dashboard: str, title: str) -> str:
    return find_panel(dashboard, title)["targets"][0]["rawSql"]


def variable_sql(dashboard: str, name: str) -> str:
    (raw,) = [sql for d, v, _multi, sql in VARIABLES if (d, v) == (dashboard, name)]
    return raw


def alert_rule(uid: str) -> dict:
    (rule,) = [r for r in ALERT_RULES if r["uid"] == uid]
    return rule


def as_grafana_sends_it(raw: str, time_from: str, time_to: str, **variables: list[str]) -> str:
    """Replace the variables and time macros the way Grafana does.

    ${name:sqlstring} becomes 'a','b' (an EMPTY string for no values), with
    ' doubled and " written \\" (sqlStringFormatter of @grafana/scenes); the
    boxes of the frequency window and the clicked time are empty unless
    given. The time macros become quoted RFC 3339 strings (macros.go of the
    data source).
    $__timeGroup is replaced only where its interval is written out ('1d');
    its fill argument is not part of the SQL.
    """
    def time_group(m: re.Match) -> str:
        seconds = interval_ms(m.group(2)) // 1000
        return f"floor(extract(epoch from {m.group(1)})/{seconds})*{seconds}"

    def quoted(value: str) -> str:
        return "'" + value.replace("'", "''").replace('"', '\\"') + "'"

    variables = {box: [""] for box in [*WINDOW_BOXES, CLICKED, LINE]} | variables
    sql = re.sub(r"\$\{(\w+):sqlstring\}", lambda m: ",".join(map(quoted, variables[m.group(1)])), raw)
    sql = re.sub(r"\$__timeFilter\(([^)]*)\)", rf"\1 BETWEEN '{time_from}' AND '{time_to}'", sql)
    sql = re.sub(r"\$__timeGroup\(([\w.]+), '(\w+)'(?:, [\w.-]+)?\)", time_group, sql)
    return sql.replace("$__timeFrom()", f"'{time_from}'").replace("$__timeTo()", f"'{time_to}'")


class Median:
    """SQLite aggregate in place of percentile_cont(0.5): NULLs are left out,
    and no value at all gives NULL."""

    def __init__(self):
        self.values = []

    def step(self, value):
        if value is not None:
            self.values.append(value)

    def finalize(self):
        return statistics.median(self.values) if self.values else None


class MostCommon(Median):
    """SQLite aggregate in place of mode(): of several values that are equally
    common, the smallest."""

    def finalize(self):
        return min(self.values, key=lambda v: (-self.values.count(v), v)) if self.values else None


def utc_midnight(_unit, time, *_zone):
    """date_trunc('day', time, 'UTC') for the two ways the tests write a time:
    an ISO string, or seconds as a number."""
    return time[:10] + "T00:00:00Z" if isinstance(time, str) else time // 86400 * 86400


def lpad(text, length, fill):
    """PostgreSQL's lpad: `fill` on the left up to `length`; a longer text is CUT."""
    text = str(text)
    return text[:length] if len(text) >= length else (fill * length)[:length - len(text)] + text


# What turns the text of a view of schema.sql into SQL that SQLite takes, when
# times are seconds. Each line replaces one thing SQLite does not have by a
# function or table of the same meaning that stand_in() provides.
SQLITE_PORT = [
    (r"mode\(\) WITHIN GROUP \(ORDER BY ((?:[^()]|\([^()]*\))+)\)", r"most_common(\1)"),
    (r"percentile_cont\(0\.5\) WITHIN GROUP \(ORDER BY ([\w.]+)\)", r"median(\1)"),
    # A text[] becomes one string with the flags separated by blanks.
    (r"array_remove\(ARRAY\[(.*?)\], NULL\)", r"flags_of(\1)"),
    # One row per midnight from the first argument to the second: table
    # utc_days holds the midnights, a test fills it.
    (r"CROSS JOIN LATERAL generate_series\((date_trunc\([^()]*\)),\s*([\w.]+),\s*interval '24 hours'\)"
     r" AS d \(day\)", r"JOIN utc_days d ON d.day >= \1 AND d.day <= \2"),
    (r"interval '24 hours'", "86400"),
    (r"extract\(epoch FROM", "("),
    (r"::\w+", ""),
]


def view_select(name: str) -> str:
    """The SELECT of a view, as it is written in schema.sql."""
    text = SCHEMA_SQL.encode()
    for raw in pglast.parse_sql(SCHEMA_SQL):
        if isinstance(raw.stmt, ast.ViewStmt) and raw.stmt.view.relname == name:
            statement = text[raw.stmt_location: raw.stmt_location + raw.stmt_len].decode()
            return statement.split(f"CREATE VIEW {name} AS", 1)[1]
    raise AssertionError(f"no view {name} in schema.sql")


def stand_in(real_views: tuple[str, ...] = ()) -> sqlite3.Connection:
    """An empty SQLite database with the tables and views of schema.sql.

    Every view is a plain table that a test fills by hand, with two
    exceptions. unreadable_files is simple enough for SQLite to take as it
    is. The views named in `real_views` are made from their text in
    schema.sql (SQLITE_PORT); they need times written as seconds.
    """
    con = sqlite3.connect(":memory:")
    for raw in pglast.parse_sql(SCHEMA_SQL):
        stmt = raw.stmt
        if not isinstance(stmt, (ast.CreateStmt, ast.ViewStmt)):
            continue
        name = stmt.relation.relname if isinstance(stmt, ast.CreateStmt) else stmt.view.relname
        try:
            if name == "unreadable_files":
                con.execute("CREATE VIEW unreadable_files AS " + RawStream()(stmt.query))
            elif name in real_views:
                select = view_select(name)
                for pattern, replacement in SQLITE_PORT:
                    select = re.sub(pattern, replacement, select, flags=re.DOTALL)
                con.execute(f"CREATE VIEW {name} AS {select}")
            else:
                con.execute(f"CREATE TABLE {name} ({', '.join(SCHEMA[name])})")
        except sqlite3.Error as exc:  # string_agg(... ORDER BY ...) needs SQLite 3.44
            pytest.skip(f"SQLite {sqlite3.sqlite_version} cannot take view {name} ({exc})")
    con.execute("CREATE TABLE utc_days (day)")
    # PostgreSQL functions the queries and views use. least() and greatest()
    # get PostgreSQL's rule that a NULL argument is ignored.
    con.create_function("split_part", 3, lambda text, sep, n: (text.split(sep) + [""] * n)[n - 1])
    con.create_function("date_trunc", -1, utc_midnight)
    con.create_function("least", -1, lambda *a: min((x for x in a if x is not None), default=None))
    con.create_function("greatest", -1, lambda *a: max((x for x in a if x is not None), default=None))
    con.create_function("flags_of", -1, lambda *flags: " ".join(f for f in flags if f is not None))
    con.create_function("cardinality", 1, lambda flags: len(flags.split()))
    con.create_function("lpad", 3, lpad)
    # substring(text, pattern) of PostgreSQL: the part that matches, or NULL.
    # (SQLite's own substring takes a position.) to_timestamp: seconds since
    # 1970 as the tests write times.
    con.create_function("substring", 2, lambda text, pattern: None if text is None else next(
        (m.group(0) for m in [re.search(pattern, text)] if m), None))
    con.create_function("to_timestamp", 1, lambda seconds: None if seconds is None else datetime.fromtimestamp(
        seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    con.create_aggregate("median", 1, Median)
    con.create_aggregate("most_common", 1, MostCommon)
    return con


# build.local_time(column) -> the column itself, as the tests write times.
LOCAL_TIME = re.compile(r"to_char\(([\w.]+) AT TIME ZONE '[^']*', .*? END", re.DOTALL)


def rows(con: sqlite3.Connection, sql: str) -> list[tuple]:
    sql = LOCAL_TIME.sub(r"\1", sql)
    try:
        return con.execute(re.sub(r"::\w+", "", sql)).fetchall()  # SQLite has no ::casts
    except sqlite3.Error as exc:
        pytest.skip(f"SQLite cannot stand in for PostgreSQL for this query any more ({exc})")


@pytest.mark.parametrize(("dashboard", "variable", "raw"),
                         [(d, v, sql) for d, v, _multi, sql in VARIABLES],
                         ids=[f"{d}/{v}" for d, v, _multi, _sql in VARIABLES])
def test_variable_query_returns_a_row_from_an_empty_database(dashboard, variable, raw):
    """A variable query without rows puts the variable into an error state.

    The data source returns no fields when there are no rows
    (sqleng/sql_engine.go, processFrame) and Grafana's SQL variable code then
    throws 'at least one field expected for variable'
    (packages/grafana-sql/src/SQLVariableUtils.ts, 13.0.13 and 13.3.1). That
    would be every variable on a new database, and `file` whenever the time
    range holds no file. So each query adds a placeholder row. The spans of
    dashboard mode are a fixed list, read from no table.
    """
    values = {name: ["x"] for _d, name, _m, _s in VARIABLES}
    fixed = {("mode", "span"): len(build.span_choices())}
    assert len(rows(stand_in(), as_grafana_sends_it(raw, *DAY, **values))) == fixed.get((dashboard, variable), 1)


def test_an_empty_multi_value_variable_does_not_break_the_panels():
    """With 'All' selected and no options, ${run:sqlstring} expands to nothing
    (@grafana/scenes, MultiValueVariable.getValue and sqlStringFormatter), so a
    panel would send 'run IN ()', a PostgreSQL syntax error. Either no
    multi-value variable can be empty (the test above) or the panels' SQL must
    accept an empty list."""
    con = stand_in()
    values = {name: ["x"] for _d, name, _m, _s in VARIABLES}
    can_be_empty = {var for dash, var, multi, raw in VARIABLES
                    if multi and not rows(con, as_grafana_sends_it(raw, *DAY, **values))}
    broken = []
    for name, panel in PANELS:
        raw = panel["targets"][0]["rawSql"]
        emptied = re.sub(r"\$\{(%s):sqlstring\}" % "|".join(sorted(can_be_empty) or ["-"]), "", raw)
        if emptied == raw:
            continue
        try:
            pglast.parse_sql(sqlcheck.substitute(emptied))
        except ParseError:
            broken.append(f"{name}/{panel['title']}")
    assert not broken, f"{len(broken)} panels send invalid SQL while {sorted(can_be_empty)} are empty"


def test_variables_are_queried_again_on_every_refresh():
    """ "All" is the list of options from the last run of the variable query.
    With refresh 1 (on dashboard load) the placeholder row of a new database
    would stay, and a new run would not be shown, until someone reloads the page."""
    for name, dash in DASHBOARDS.items():
        for variable in dash["templating"]["list"]:
            if variable["type"] == "query":
                assert variable["refresh"] == 2, f"{name}/${variable['name']}"


def test_variables_offer_the_data_and_no_placeholder_once_there_is_data():
    con = stand_in()
    con.execute(
        "INSERT INTO files (path, run, name, mtime, t_start, t_end) VALUES"
        " ('Run00/old.tdms', 'Run00', 'old.tdms',"
        "  '2026-11-20T09:45:00Z', '2026-11-20T08:00:00Z', '2026-11-20T09:40:00Z'),"
        " ('Run01/early.tdms', 'Run01', 'early.tdms',"
        "  '2026-11-25T15:35:00Z', '2026-11-25T13:50:00Z', '2026-11-25T15:30:00Z'),"
        " ('Run01/late.tdms', 'Run01', 'late.tdms',"
        "  '2026-11-26T13:45:00Z', '2026-11-26T12:00:00Z', '2026-11-26T13:40:00Z')")
    con.execute("INSERT INTO mode_settings (name, f0_hz) VALUES ('mode2', 64.1875), ('mode1', NULL)")

    def options(name: str, **variables: list[str]) -> list[tuple]:
        return rows(con, as_grafana_sends_it(variable_sql("signal", name), *DAY, **variables))

    assert options("run") == [("Run01",), ("Run00",)]  # the run with the newest file first
    assert options("mode") == [("mode1",), ("mode2",)]  # also a mode whose f0 is not known yet
    # early.tdms started before the time range (15:00) and ends inside it: it is
    # offered too, or "Last 1 hour" would rarely have a file to offer.
    assert options("file", run=["Run00", "Run01"]) == [
        ("late.tdms", "Run01/late.tdms"), ("early.tdms", "Run01/early.tdms")]


def override_value(dashboard: str, title: str, column: str, property_id: str):
    """One property of the field overrides of `column` in a panel."""
    (panel,) = [p for p in DASHBOARDS[dashboard]["panels"] if p["title"] == title]
    (value,) = [p["value"] for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == column
                for p in o["properties"] if p["id"] == property_id]
    return value


def fires_above(uid: str) -> float:
    """The number an alert rule's value must exceed for the rule to fire."""
    (condition,) = [node["model"]["conditions"][0] for node in alert_rule(uid)["data"]
                    if node["refId"] == "C"]
    return condition["evaluator"]["params"][0]


def test_worker_tile_turns_red_when_the_last_pass_failed():
    """heartbeat.ok is false after a pass that failed as a whole. The tile
    must show that in red and in words, next to a heartbeat age that is green."""
    con = stand_in()
    con.execute("INSERT INTO heartbeat (worker, at, n_pending, ok) VALUES ('poldq', ?, NULL, 0)",
                (ago(minutes=2),))
    ((age, last_pass, pending),) = rows(con, at_now(panel_sql("overview", "Worker")))
    assert (age, last_pass, pending) == (120, 0, None)

    (mapping,) = override_value("overview", "Worker", "last pass", "mappings")
    assert mapping["type"] == "value"
    assert mapping["options"][str(last_pass)] == {"text": "failed", "color": "red", "index": 1}
    assert mapping["options"]["1"]["text"] == "ok" and mapping["options"]["1"]["color"] == "green"
    # The table below the tiles says it in words too.
    con.execute("UPDATE heartbeat SET message = 'pass failed: OSError: archive not mounted'")
    ((_at, word, message, _path, _version),) = rows(con, panel_sql("overview", "Worker status"))
    assert (word, message) == ("failed", "pass failed: OSError: archive not mounted")


def test_an_unknown_number_of_pending_files_is_not_shown_as_a_fault():
    """heartbeat.n_pending is NULL whenever the worker does not know the
    number, also after a clean stop. heartbeat.ok says whether a pass failed;
    the NULL must not be coloured as if it did. It still needs a text of its
    own, or the tile prints the panel's 'no heartbeat' beside a heartbeat age."""
    (mapping,) = override_value("overview", "Worker", "files pending", "mappings")
    assert (mapping["type"], mapping["options"]["match"]) == ("special", "null")
    assert mapping["options"]["result"]["text"] == "unknown"
    assert mapping["options"]["result"]["color"] not in ("red", "yellow", "orange", "green")


def test_heartbeat_alert_fires_for_an_old_a_missing_and_a_failed_heartbeat():
    """The rule's number is the heartbeat age in seconds. A missing heartbeat
    and one with ok = false must give a number above the threshold too."""
    limit = fires_above("poldq-heartbeat")
    assert limit == 30 * 60

    def number(*heartbeats: tuple[str, bool]) -> float:
        con = stand_in()
        for i, (at, ok) in enumerate(heartbeats):
            con.execute("INSERT INTO heartbeat (worker, at, ok) VALUES (?, ?, ?)", (f"worker {i}", at, ok))
        ((_time, value),) = rows(con, at_now(alert_rule("poldq-heartbeat")["data"][0]["model"]["rawSql"]))
        return value

    assert number((ago(minutes=2), True)) == 120
    assert number((ago(minutes=31), True)) > limit
    assert number() > limit  # no heartbeat at all
    assert number((ago(minutes=2), False)) > limit  # alive, but the pass failed
    assert number((ago(minutes=2), True), (ago(hours=5), False)) == 120  # the newest row decides
    assert number((ago(minutes=2), False), (ago(hours=5), True)) > limit


@pytest.mark.parametrize("dashboard", ["overview", *WALLS])
def test_overview_tiles_turn_red_where_the_alerts_fire(dashboard):
    """The heartbeat age in seconds, as the rule takes it. The age of the newest
    data in percent of the range from 0 to the limit, which the query gives as
    its first row (see the tests with a real database below): red at 100 %,
    where the rule's age over the limit passes 1."""
    def steps(title: str, column: str) -> dict:
        return override_value(dashboard, title, column, "thresholds")

    worker = steps("Worker", "heartbeat age")
    assert worker["mode"] == "absolute"
    assert [step["value"] for step in worker["steps"] if step["color"] == "red"] == [fires_above("poldq-heartbeat")]
    newest = steps("Newest data", "age of newest data")
    assert newest["mode"] == "percentage"
    assert [(step["color"], step["value"]) for step in newest["steps"]] == [
        ("green", None), ("yellow", 100 * build.NO_NEW_FILE_WARN_FRACTION),
        ("red", 100 * fires_above("poldq-no-new-file"))]
    assert override_value(dashboard, "Newest data", "age of newest data", "min") == 0
    # The limit is that of the rule: the same SQL begins both queries.
    assert panel_sql(dashboard, "Newest data").startswith(build.no_new_file_sql() + "\nSELECT ")


@pytest.mark.parametrize("wall_name", WALLS)
@pytest.mark.parametrize("title", ["Worker", "Newest data"])
def test_the_wall_shows_the_overview_tiles(title, wall_name):
    """The wall displays show the overview's tiles: the same query, the same
    colours and texts. Only the layout of the tile differs."""
    overview, wall = find_panel("overview", title), find_panel(wall_name, title)
    assert wall["targets"] == overview["targets"]
    # The Worker's last two overrides give shorter names on the wall (see test_the_wall_fits_its_screen).
    shorter = 2 if title == "Worker" else 0
    assert wall["fieldConfig"]["defaults"] == overview["fieldConfig"]["defaults"]
    assert wall["fieldConfig"]["overrides"][:len(wall["fieldConfig"]["overrides"]) - shorter] == \
        overview["fieldConfig"]["overrides"]
    assert wall["description"] == overview["description"]
    assert wall["options"]["wideLayout"] is False  # the name above the value, in a short wide tile


def live_time_fraction(files: list[tuple], t_from: float, t_to: float) -> tuple:
    """The two numbers of 'Live-time fraction' for run 'R', computed by SQLite.

    `files` are (run, t_start, t_end, verdict). Unlike everywhere else in this
    section, times are plain seconds here, so that SQLite can subtract them;
    extract(epoch FROM x) is then just (x).
    """
    con = stand_in()
    for file in files:
        con.execute("INSERT INTO files (run, t_start, t_end) VALUES (?, ?, ?)", file[:3])
        con.execute("INSERT INTO file_timeline (run, t_start, t_end, verdict) VALUES (?, ?, ?, ?)", file)
    sql = panel_sql("overview", "Live-time fraction")
    sql = sql.replace("$__timeFrom()", str(t_from)).replace("$__timeTo()", str(t_to))
    sql = sql.replace("extract(epoch FROM", "(").replace("${run:sqlstring}", "'R'")
    (row,) = rows(con, sql)
    return row


def test_live_time_fraction_of_a_gap_free_run_is_100_percent():
    """The newest processed data always ended 20 to 125 minutes ago (a 5 kHz
    file is 100 minutes long). Divided by the whole time range, a gap-free run
    read 91 to 99 % over 24 hours and 0 to 67 % over one hour. The fraction is
    therefore taken up to the end of the newest data."""
    day = (0.0, 24 * HOUR)
    # One-hour files from 2 hours before the range to 2 hours before its end.
    gap_free = [("R", h * HOUR, (h + 1) * HOUR, "good") for h in range(-2, 22)]
    assert live_time_fraction(gap_free, *day) == pytest.approx((1.0, 1.0))

    with_pause = [f for f in gap_free if f[1] not in (10 * HOUR, 11 * HOUR)]
    assert live_time_fraction(with_pause, *day) == pytest.approx((20 / 22, 20 / 22))

    one_warn = [("R", start, end, "warn" if start == 5 * HOUR else "good")
                for _run, start, end, _verdict in gap_free]
    assert live_time_fraction(one_warn, *day) == pytest.approx((1.0, 21 / 22))

    # A range that lies before the newest data is divided by its whole length,
    # and another run's files only move the end of the span.
    past = [("R", 0.0, 6 * HOUR, "bad"), ("other", 30 * HOUR, 31 * HOUR, "good")]
    assert live_time_fraction(past, *day) == pytest.approx((0.25, 0.0))

    # The worker accepts a file stamped up to an hour after its own clock, so
    # the newest data can end after "now". The span then ends with the range.
    ahead = [("R", 20 * HOUR, 25 * HOUR, "good")]
    assert live_time_fraction(ahead, *day) == pytest.approx((4 / 24, 4 / 24))


def test_live_time_fraction_without_data_is_empty_not_zero():
    day = (0.0, 24 * HOUR)
    assert live_time_fraction([], *day) == (None, None)
    # The whole range lies after the newest data: nothing is known about it yet.
    assert live_time_fraction([("R", -5 * HOUR, -3 * HOUR, "good")], *day) == (None, None)


# The state timelines of file_timeline; that of readout_state is checked on
# PostgreSQL (test_readout_and_band_panels_on_postgresql).
STATE_TIMELINES = [(name, panel) for name, panel in PANELS if panel["type"] == "state-timeline"
                   and "FROM file_timeline" in panel["targets"][0]["rawSql"]]


@pytest.mark.parametrize(("name", "panel"), STATE_TIMELINES,
                         ids=[f"{name}/{panel['title']}" for name, panel in STATE_TIMELINES])
def test_state_timeline_draws_the_file_that_is_running_when_the_range_starts(name, panel):
    """Picked by $__timeFilter(t_start), the file that straddles the start of
    the time range was left out and up to 100 minutes of data were drawn as a
    stretch without data."""
    con = stand_in()
    con.execute(
        "INSERT INTO file_timeline (path, run, t_start, t_end, segment, verdict) VALUES"
        " ('R/over.tdms', 'R', '2026-11-25T10:00:00Z', '2026-11-25T11:40:00Z', 1, 'good'),"
        " ('R/running.tdms', 'R', '2026-11-25T13:30:00Z', '2026-11-25T15:10:00Z', 2, 'good'),"
        " ('R/inside.tdms', 'R', '2026-11-25T15:10:01Z', '2026-11-25T16:50:00Z', 2, 'warn')")
    bars = rows(con, as_grafana_sends_it(panel["targets"][0]["rawSql"], *DAY, run=["R"]))
    assert bars[0][0] == "2026-11-25T13:30:00Z", "the first bar starts with running.tdms"
    assert all(end >= DAY[0] for _start, end, _state in bars), "over.tdms ended before the range"


def test_unreadable_files_says_why_each_file_is_there():
    """A file without a start time is in no timeline and in no other table.
    Two kinds exist. One could not be read: files.error says why. The other
    has an unusable time base (the DAQ clock was not set, so wf_start_time is
    1904): error is NULL and the reason is only in its bad 'time_base' check.
    Column `reason` of view unreadable_files covers both, and the table must
    show it, not `error`."""
    con = stand_in()
    # The rows 'poldq file' writes for such files (only the columns that matter here).
    con.execute("INSERT INTO files (path, run, name, size_bytes, mtime, quality, error) VALUES"
                " ('RunX/a.tdms', 'RunX', 'a.tdms', 1200162, '2026-11-26T12:00:00Z', 'bad', NULL),"
                " ('RunX/b.tdms', 'RunX', 'b.tdms', 77, '2026-11-26T13:00:00Z', 'bad',"
                "  'PermissionError: [Errno 13] Permission denied')")
    con.execute("INSERT INTO checks (path, name, quality, value, detail) VALUES"
                " ('RunX/a.tdms', 'time_base', 'bad', 5000.0,"
                "  'wf_start_time=1904-01-01T00:00:00+00:00 is before 2000 (clock not set)'),"
                " ('RunX/a.tdms', 'readable', 'good', NULL, NULL),"
                " ('RunX/b.tdms', 'readable', 'bad', NULL, 'PermissionError: [Errno 13] Permission denied')")
    shown = rows(con, as_grafana_sends_it(panel_sql("overview", "Unreadable files"), *DAY, run=["RunX"]))
    assert [(name, reason) for _mtime, _run, name, _size, reason in shown] == [
        ("b.tdms", "PermissionError: [Errno 13] Permission denied"),
        ("a.tdms", "time_base: wf_start_time=1904-01-01T00:00:00+00:00 is before 2000 (clock not set)")]
    # 'Failed checks' is for files that have a place in time.
    assert rows(con, as_grafana_sends_it(panel_sql("overview", "Failed checks"), *DAY, run=["RunX"])) == []


def test_daily_live_time_has_a_bar_for_each_day_the_range_touches():
    """livetime_daily.day is the midnight that STARTS a day, so
    $__timeFilter(day) dropped the day in which the time range begins: with
    'last 24 hours' only today's partial bar was left, and a range without a
    midnight in it showed nothing."""
    con = stand_in()
    for day in ("2026-11-24", "2026-11-25", "2026-11-26"):
        con.execute("INSERT INTO livetime_daily VALUES ('Run01', ?, 14, 84000, 84000)", (day + "T00:00:00Z",))

    def days(time_from: str, time_to: str) -> list[str]:
        raw = panel_sql("timeline", "Daily live time")
        # `day` already is the start of its one-day bucket, so for SQLite the
        # macro is simply the column.
        raw, n = re.subn(r"\$__timeGroup\(day, '1d', NULL\)", "day", raw)
        assert n == 1
        sql = as_grafana_sends_it(raw, time_from, time_to, run=["Run01"])
        return [row[0][:10] for row in rows(con, sql)]

    assert days(*DAY) == ["2026-11-25", "2026-11-26"]
    assert days("2026-11-26T09:00:00Z", "2026-11-26T15:00:00Z") == ["2026-11-26"]


def test_run_median_spectrum_is_taken_over_one_sample_rate():
    """5 kHz and 50 kHz files have different frequency grids, but the lowest
    bins are the same numbers on both (0.1 Hz, 0.2 Hz, ...). A median per
    frequency over all files of the run would mix the two rates there."""
    con = stand_in()
    files = [  # path, run, sample rate, PSD at 0.1 Hz
        ("R/chosen.tdms", "R", 5000.0, 1.0),
        ("R/same_rate.tdms", "R", 5000.0, 3.0),
        ("R/other_rate.tdms", "R", 50000.0, 100.0),
        ("S/other_run.tdms", "S", 5000.0, 1000.0),
    ]
    for path, run, fs_hz, psd in files:
        con.execute("INSERT INTO files (path, run, fs_hz, t_start) VALUES (?, ?, ?, ?)",
                    (path, run, fs_hz, ago(hours=3)))
        con.execute("INSERT INTO spectra_long (path, run, t_start, freq_hz, psd) VALUES (?, ?, ?, 0.1, ?)",
                    (path, run, ago(hours=3), psd))
    # frequency, this file, median of 1 and 3
    assert spectrum_rows(con, "R/chosen.tdms") == [(0.1, 1.0, pytest.approx(math.sqrt(2.0)))]


# The two amplitude spectra of dashboard signal: on a linear frequency axis
# with the modes marked, as on the wall, and every frequency on log axes.
LINEAR = "Amplitude spectrum of one file"
LOG_LOG = "Amplitude spectrum of one file, all frequencies (log-log)"


def spectrum_rows(con: sqlite3.Connection, file: str) -> list[tuple]:
    """What the log-log amplitude spectrum returns for `file` over the last 24 hours."""
    raw = panel_sql("signal", LOG_LOG)
    # SQLite has no percentile_cont; the aggregate `median` of stand_in() takes its place.
    raw, n = re.subn(r"percentile_cont\(0\.5\) WITHIN GROUP \(ORDER BY ([\w.]+)\)", r"median(\1)", raw)
    assert n == 1
    # Nor regexp_match: the boxes of the frequency window are empty.
    for box in WINDOW_BOXES:
        raw = raw.replace(build.box(box), "NULL")
    return rows(con, as_grafana_sends_it(raw, *DAY, file=[file], run=[file.split("/")[0]]))


def test_run_median_spectrum_reads_a_limited_number_of_files():
    """Every point of every spectrum that goes into the median is read and
    sorted: 1343 per file at 50 kHz, 144 files a day. Over all files of a
    time range that is 6 million values for 30 days and 70 million for a
    year, on every refresh. So the median is taken over the newest files
    only, and the panel says how many."""
    raw = panel_sql("signal", LOG_LOG)
    limit = int(re.search(r"\bnewest AS \(.*?\bLIMIT (\d+)", raw, flags=re.DOTALL).group(1))
    assert limit * 1343 < 300_000
    for title in LINEAR, LOG_LOG:
        assert f"newest {limit}" in find_panel("signal", title)["description"]

    con = stand_in()
    # Twice as many files as the limit, all in the time range: the older half
    # at level 9, the newer half at level 1.
    for i in range(2 * limit):
        path, started = f"R/{i:04d}.tdms", ago(minutes=3 * (2 * limit - i))
        assert started > DAY[0]
        con.execute("INSERT INTO files (path, run, fs_hz, t_start) VALUES (?, 'R', 5000.0, ?)", (path, started))
        con.execute("INSERT INTO spectra_long (path, run, t_start, freq_hz, psd) VALUES (?, 'R', ?, 0.1, ?)",
                    (path, started, 9.0 if i < limit else 1.0))
    newest = f"R/{2 * limit - 1:04d}.tdms"
    ((_freq, _this_file, median),) = spectrum_rows(con, newest)
    assert median == 1.0  # the root of the median; over all files in the range it would be 2.2
    # The limit counts files with the run and sample rate of the chosen file.
    # With more than half of the newer files at another rate, the newest
    # `limit` files at the chosen rate are mostly older ones.
    con.execute("UPDATE files SET fs_hz = 50000.0 WHERE path >= ? AND path < ?",
                (f"R/{limit:04d}.tdms", f"R/{limit + limit // 2 + 1:04d}.tdms"))
    ((_freq, _this_file, median),) = spectrum_rows(con, newest)
    assert median == 3.0


def test_bad_file_alert_counts_files_by_the_time_they_were_checked():
    """Counted by the time of the DATA, a bad file was never reported if the
    worker got to it more than 2 hours late, which is what happens after a
    short outage. Counted by processed_at alone, processing data again would
    report all their bad files again; hence the limit of 6 hours on the age
    of the data, which a catch-up after a longer outage does not pass.

    A file the worker could not read is tried again every hour. Each try
    stores a new processed_at, so the file stays in the 2 hour window and the
    alert keeps firing until the file can be read or was modified 24 hours ago."""
    con = stand_in()
    files = [
        # name, quality, data ended, file modified, checked by the worker
        ("late.tdms", "bad", ago(hours=5), ago(hours=5), ago(minutes=5)),  # counts
        ("known.tdms", "bad", ago(hours=5), ago(hours=5), ago(hours=3)),  # reported 3 hours ago
        ("caught_up.tdms", "bad", ago(hours=7), ago(hours=7), ago(minutes=5)),  # after a long outage
        ("processed_again.tdms", "bad", ago(days=3), ago(days=3), ago(minutes=5)),  # a new worker version
        ("fine.tdms", "good", ago(hours=1), ago(hours=1), ago(minutes=5)),
        ("garbage.tdms", "bad", None, ago(hours=5), ago(minutes=5)),  # unreadable: counts
        ("retried.tdms", "bad", None, ago(hours=23), ago(minutes=65)),  # last try an hour ago: counts
        ("old_garbage.tdms", "bad", None, ago(hours=25), ago(minutes=5)),  # still tried, too old to count
    ]
    for name, quality, t_end, mtime, processed_at in files:
        # A readable file gets a start time; which one does not matter here.
        con.execute("INSERT INTO files (path, run, name, quality, t_start, t_end, mtime, processed_at)"
                    " VALUES (?, 'R', ?, ?, ?, ?, ?, ?)",
                    (f"R/{name}", name, quality, t_end, t_end, mtime, processed_at))
    assert bad_file_alert_rows(con) == [(ago(), 3)]  # "time", number of files


def bad_file_alert_rows(con: sqlite3.Connection) -> list[tuple]:
    """What the query of rule poldq-bad-file returns at NOW."""
    query = alert_rule("poldq-bad-file")["data"][0]
    window_s = query["relativeTimeRange"]["from"]
    sql = as_grafana_sends_it(query["model"]["rawSql"], ago(seconds=window_s), ago())
    return rows(con, at_now(sql))


# run, name, quality, hours since the data started, minutes since the worker
# checked the file, state of its FLAC copy
COPIES = [
    ("R", "copied.tdms", "good", 3, 5, "done"),
    ("R", "small.tdms", "good", 3, 5, "skipped"),
    ("R", "disk_full.tdms", "good", 3, 5, "failed"),
    ("R", "bad_and_not_copied.tdms", "bad", 4, 50, "failed"),
    ("R", "old_run.tdms", "good", 30 * 24, 5, "failed"),
    ("S", "other_run.tdms", "good", 3, 5, "failed"),
    ("R", "no_compression_row.tdms", "good", 3, 5, None),
]


def with_copies() -> sqlite3.Connection:
    """The stand-in database holding the files of COPIES; each is 10 minutes long."""
    con = stand_in()
    for run, name, quality, started, checked, status in COPIES:
        t_start, t_end, processed_at = ago(hours=started), ago(hours=started, minutes=-10), ago(minutes=checked)
        con.execute("INSERT INTO files (path, run, name, quality, t_start, t_end, mtime, processed_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (f"{run}/{name}", run, name, quality, t_start, t_end, t_end, processed_at))
        if status:
            con.execute("INSERT INTO compression (path, status, at) VALUES (?, ?, ?)",
                        (f"{run}/{name}", status, processed_at))
    return con


def test_bad_file_alert_fires_when_flac_copies_fail():
    """With the output disk full or not writable every copy fails, while each
    file is stored as good and every pass of the worker succeeds. The
    heartbeat rule and the no-new-file rule stay quiet then, so this rule has
    to count the files that were not copied."""
    con = with_copies()
    # disk_full, bad_and_not_copied (one file, not two) and other_run. The
    # copy of old_run failed as well, but its data are a month old.
    assert bad_file_alert_rows(con) == [(ago(), 3)]
    # While the output disk is nearly full the worker does not read a file
    # again only to copy it, so the time it was checked gets old. The copy
    # is still missing, and the rule must not go quiet.
    con.execute("INSERT INTO files (path, run, name, quality, t_start, t_end, mtime, processed_at)"
                " VALUES ('R/waiting_for_room.tdms', 'R', 'waiting_for_room.tdms', 'good', ?, ?, ?, ?)",
                (ago(hours=30), ago(hours=29), ago(hours=29), ago(hours=28)))
    con.execute("INSERT INTO compression (path, status, at) VALUES ('R/waiting_for_room.tdms', 'failed', ?)",
                (ago(hours=28),))
    assert bad_file_alert_rows(con) == [(ago(), 4)]
    # The worker tries a failed copy again after an hour, or once there is
    # room. When it works, the row is replaced.
    con.execute("UPDATE compression SET status = 'done' WHERE status = 'failed'")
    # bad_and_not_copied is still bad, and was checked 50 minutes ago.
    assert bad_file_alert_rows(con) == [(ago(), 1)]
    # A bad file leaves the count two hours after it was checked.
    con.execute("UPDATE files SET processed_at = ? WHERE name = 'bad_and_not_copied.tdms'", (ago(hours=3),))
    assert bad_file_alert_rows(con) == [(ago(), 0)]


def test_overview_shows_that_flac_copies_failed():
    """Without this tile the shifter page gives no sign of it: 'Latest files'
    has the ratio of each file that was copied and an empty cell for the rest."""
    con = with_copies()
    sql = as_grafana_sends_it(panel_sql("overview", "FLAC copies"), *DAY, run=["R"])
    assert rows(con, sql) == [(2,)]  # disk_full and bad_and_not_copied; old_run is outside the range
    steps = override_value("overview", "FLAC copies", "failed", "thresholds")["steps"]
    assert [(step["color"], step["value"]) for step in steps] == [("text", None), ("red", 1)]
    assert override_value("overview", "FLAC copies", "failed", "color") == {"mode": "thresholds"}
    # The tile gives a number; the table it names gives the files and the reasons.
    description = find_panel("overview", "FLAC copies")["description"]
    assert "'Skipped and failed compressions'" in description and DASHBOARDS["storage"]["title"] in description
    listed = rows(con, as_grafana_sends_it(panel_sql("storage", "Skipped and failed compressions"), *DAY, run=["R"]))
    assert sorted((name, status) for _t_start, name, _fs, status, _verified, _reason, _size in listed) == [
        ("bad_and_not_copied.tdms", "failed"), ("disk_full.tdms", "failed"), ("small.tdms", "skipped")]


def test_flac_tiles_count_the_copies_that_were_read_back():
    """From 0.3.0 on every file makes the round trip through FLAC, and
    compression.verified is true for each file whose copy was read back equal
    to the raw data: the file's numbers come from that copy. A copy that is
    not kept (status skipped: copies off, a small file) or could not be kept
    (status failed: a full disk) made the trip in a scratch folder and counts
    as verified too. verified false: no copy read back equal, and the file
    has no numbers. NULL: stored by a worker older than 0.3.0. So the tiles
    count verified, not status 'done'; and failed is status 'failed', not
    every status but 'done'. The wall counts the verified files beside the
    failed copies; dashboard storage tells the three values apart."""
    con = with_copies()
    for path, status, verified in [("R/copied.tdms", "done", 1), ("R/small.tdms", "skipped", 1),
                                   ("R/disk_full.tdms", "failed", 1),
                                   ("R/bad_and_not_copied.tdms", "failed", 0)]:
        con.execute("UPDATE compression SET status = ?, verified = ? WHERE path = ?", (status, verified, path))
    add_copy(con, "no_copy_possible.tdms", "skipped", 0, hours=3)
    add_copy(con, "before_0_3.tdms", "done", None, hours=3)
    con.execute("UPDATE files SET from_copy = 1 WHERE path = 'R/copied.tdms'")
    # Read from the raw file: false, not NULL, and not counted.
    con.execute("UPDATE files SET from_copy = 0 WHERE path IN ('R/small.tdms', 'R/disk_full.tdms')")
    wall = as_grafana_sends_it(panel_sql("modes", "FLAC copies"), *DAY, run=["R"])
    # copied, small and disk_full; disk_full and bad_and_not_copied (old_run is outside the range)
    assert rows(con, wall) == [(3, 2)]
    storage = as_grafana_sends_it(panel_sql("storage", "FLAC copies read back"), *DAY, run=["R"])
    # the same three; bad_and_not_copied and no_copy_possible; before_0_3; copied, processed again
    assert rows(con, storage) == [(3, 2, 1, 1)]
    # Failed copies, and files left without numbers, turn red where failed
    # copies do on the overview.
    assert (override_value("modes", "FLAC copies", "failed", "thresholds")
            == override_value("overview", "FLAC copies", "failed", "thresholds")
            == override_value("storage", "FLAC copies read back", "not verified", "thresholds"))
    assert "'Skipped and failed compressions'" in find_panel("modes", "FLAC copies")["description"]


def add_copy(con: sqlite3.Connection, name: str, status: str, verified: int | None, *, hours: int) -> None:
    """A file of run R whose data started `hours` ago, with its compression row."""
    t_start, t_end = ago(hours=hours), ago(hours=hours, minutes=-10)
    con.execute("INSERT INTO files (path, run, name, quality, t_start, t_end, mtime, processed_at)"
                " VALUES (?, 'R', ?, 'good', ?, ?, ?, ?)",
                (f"R/{name}", name, t_start, t_end, t_end, ago(minutes=5)))
    con.execute("INSERT INTO compression (path, status, at, verified) VALUES (?, ?, ?, ?)",
                (f"R/{name}", status, ago(minutes=5), verified))


def test_the_table_of_copies_not_kept_shows_first_what_needs_a_look():
    """With copies off every file has a row 'skipped' in it, verified in a
    scratch folder. The tiles of failed copies name this table, so the
    failed copies and the files without numbers come first, newest first."""
    con = with_copies()
    for path, verified in [("R/small.tdms", 1), ("R/disk_full.tdms", 1), ("R/bad_and_not_copied.tdms", 0)]:
        con.execute("UPDATE compression SET verified = ? WHERE path = ?", (verified, path))
    add_copy(con, "copies_off.tdms", "skipped", 1, hours=1)
    add_copy(con, "no_copy_possible.tdms", "skipped", 0, hours=2)
    listed = rows(con, as_grafana_sends_it(panel_sql("storage", "Skipped and failed compressions"), *DAY,
                                           run=["R"]))
    assert [(name, status, verified) for _t_start, name, _fs, status, verified, _reason, _size in listed] == [
        ("no_copy_possible.tdms", "skipped", 0), ("disk_full.tdms", "failed", 1),
        ("bad_and_not_copied.tdms", "failed", 0),
        ("copies_off.tdms", "skipped", 1), ("small.tdms", "skipped", 1)]
    assert "flac_copy" in find_panel("storage", "Skipped and failed compressions")["description"]


@pytest.mark.parametrize("wall", WALLS)
def test_the_wall_names_the_runs_it_shows(wall):
    """The wall display has no room for a table of runs: one tile names the
    runs with data in the time range, newest first. A file that runs into
    the range counts; a run whose files all ended before it does not."""
    con = stand_in()
    for path, run, t_start, t_end in [
        ("A/new.tdms", "A", ago(hours=3), ago(hours=1)),
        ("B/runs_into_the_range.tdms", "B", ago(hours=25), ago(hours=23)),
        ("C/ended_before.tdms", "C", ago(hours=30), ago(hours=28)),
        ("D/not_chosen.tdms", "D", ago(hours=2), ago(minutes=30)),
    ]:
        con.execute("INSERT INTO files (path, run, t_start, t_end) VALUES (?, ?, ?, ?)",
                    (path, run, t_start, t_end))
    tile = find_panel(wall, "Runs shown")
    raw = tile["targets"][0]["rawSql"]
    assert rows(con, as_grafana_sends_it(raw, *DAY, run=["A", "B", "C"])) == [("A, B",)]
    # Without data the tile says so, instead of an empty text.
    assert rows(con, as_grafana_sends_it(raw, *DAY, run=["C"])) == [(None,)]
    assert tile["fieldConfig"]["defaults"]["noValue"] == "no data in range"
    assert tile["options"]["reduceOptions"]["fields"] == "/^runs$/"


# --- the SQUID readout and the wall display -------------------------------------------
# Nothing records whether the SQUID is locked. View readout_state infers a
# state per chunk from the signal; dashboards overview and modes draw it, the
# Signal dashboard shows the numbers behind it, and rule poldq-readout fires
# on 'out of lock'.


def readout_cases() -> str:
    """The text of view readout_state up to the end of its column state."""
    return view_select("readout_state").split("END AS state", 1)[0]


def texts_of(node, key: str | None = None) -> list[str]:
    """Every title, description, summary and value text in a panel or rule."""
    if isinstance(node, dict):
        return [text for k, v in node.items() for text in texts_of(v, k)]
    if isinstance(node, list):
        return [text for v in node for text in texts_of(v, key)]
    return [node] if isinstance(node, str) and key in ("title", "description", "summary", "text") else []


def test_readout_states_are_those_of_the_view():
    """The panels number the states of the view from best to worst and show
    the worst of each time bucket; a state they did not know would be drawn
    without its colour."""
    states = re.findall(r"(?:THEN|ELSE) '([^']*)'", readout_cases().split("CASE", 1)[1])
    assert set(states) == {state for state, _text, _color in build.READOUT_STATES}
    order = [state for state, _text, _color in build.READOUT_STATES]
    assert order[0] == "in lock" and order[-2:] == ["jump", "out of lock"]
    shown = {state: (text, color) for state, text, color in build.READOUT_STATES}
    assert [shown[s] for s in ("in lock", "jump", "out of lock")] == [
        ("in lock (inferred)", "green"), ("jump (inferred)", "yellow"), ("out of lock (inferred)", "red")]
    assert shown["no data"][1] == shown["unknown"][1] == build.VERDICT_COLORS["unknown"]
    # On the walls' narrow strip the tooltip names the state alone; the title says "inferred".
    # No bar shows a word: Grafana would cut it to the width of the bar.
    for dashboard in ("overview", *WALLS):
        panel = find_panel(dashboard, "SQUID readout (inferred)")
        assert panel["options"]["showValue"] == "never"
        (mapping,) = panel["fieldConfig"]["defaults"]["mappings"]
        assert {number: (m["text"], m["color"]) for number, m in mapping["options"].items()} == {
            str(n): (text if dashboard == "overview" else state, color)
            for n, (state, text, color) in enumerate(build.READOUT_STATES, 1)}
        for n, (state, _text, _color) in enumerate(build.READOUT_STATES, 1):
            assert f"WHEN '{state}' THEN {n}\n" in panel["targets"][0]["rawSql"]
    for wall in WALLS:
        assert panel_sql("overview", "SQUID readout (inferred)") == panel_sql(wall, "SQUID readout (inferred)")


def test_readout_thresholds_are_those_of_the_view_and_the_worker():
    """The Signal dashboard draws the limits of view readout_state as dashed
    lines, and the texts quote them: the numbers must be the view's."""
    flat_s, jumps, share = re.search(
        r"WHEN \(c\.flat_s >= ([\d.]+) AND NOT flat\.in_zeros\) OR c\.n_jumps >= (\d+) OR lf\.share < ([\d.]+)\s+"
        r"THEN 'out of lock'\s+WHEN c\.flat_s >= \1 THEN 'no data'",
        readout_cases()).groups()
    assert float(flat_s) == build.OUT_OF_LOCK_FLAT_S and int(jumps) == build.OUT_OF_LOCK_JUMPS
    assert float(share) == build.OUT_OF_LOCK_LF_SHARE
    assert re.search(r"WHEN c\.n_jumps >= 1\s+THEN 'jump'", readout_cases())
    (zeros_s,) = re.search(r"CASE WHEN f\.trailing_zeros / nullif\(f\.fs_hz, 0\) >= ([\d.]+)\s+THEN f\.t_end",
                           view_select("readout_state")).groups()
    assert float(zeros_s) == build.OUT_OF_LOCK_FLAT_S

    from poldq import metrics
    from poldq.config import Metrics

    assert build.JUMP_MIN_V == Metrics.jump_min_v == EXAMPLE_CONFIG["metrics"]["jump_min_v"]
    assert build.JUMP_LAG_MS == pytest.approx(metrics.JUMP_LAG_S * 1e3)
    assert build.JUMP_MERGE_MS == pytest.approx(metrics.JUMP_MERGE_S * 1e3)
    assert build.JUMP_APART_MS == pytest.approx((3 * metrics.JUMP_LAG_S + metrics.JUMP_MERGE_S) * 1e3)
    # The strip and the rule say what counts as a jump, in its numbers.
    assert "within about 0.5 ms, larger than about 0.1 V" in build.JUMP_RULE
    assert "less than about 2 ms apart are one jump" in build.JUMP_RULE
    assert "counts once per 3.5 ms" in build.JUMP_RULE
    for text in (find_panel("overview", "SQUID readout (inferred)")["description"],
                 alert_rule("poldq-readout")["annotations"]["description"]):
        assert build.JUMP_RULE in text

    def dashed_line(title: str) -> float:
        defaults = find_panel("signal", title)["fieldConfig"]["defaults"]
        assert defaults["custom"]["thresholdsStyle"]["mode"] == "dashed"
        return defaults["thresholds"]["steps"][-1]["value"]

    step = f"Readout: largest step in {build.JUMP_LAG_MS:g} ms"
    assert dashed_line(step) == build.JUMP_MIN_V
    assert dashed_line("Readout: jumps per chunk") == build.OUT_OF_LOCK_JUMPS
    assert dashed_line("Readout: longest flat run") == build.OUT_OF_LOCK_FLAT_S
    assert f"{build.JUMP_MIN_V:g} V" in find_panel("signal", step)["description"]
    assert f"The dashed line is {build.OUT_OF_LOCK_JUMPS}:" in find_panel(
        "signal", "Readout: jumps per chunk")["description"]
    assert f"The dashed line is {build.OUT_OF_LOCK_FLAT_S:g} s" in find_panel(
        "signal", "Readout: longest flat run")["description"]


def test_jumps_per_chunk_are_drawn_from_none_to_thousands():
    """A chunk holds 0 to about 17000 jumps: a linear axis would lay the line
    at 10 flat on zero, and a plain log axis cannot show 0."""
    panel = find_panel("signal", "Readout: jumps per chunk")
    defaults = panel["fieldConfig"]["defaults"]
    assert defaults["custom"]["scaleDistribution"] == {"type": "symlog", "log": 10, "linearThreshold": 1}
    assert defaults["min"] == 0
    assert "linear up to 1 and logarithmic above" in panel["description"]


def test_the_lock_is_always_said_to_be_inferred():
    """Wherever a title, description, value text or alert speaks of the lock,
    it says that the state is inferred; a state on the walls' narrow strip,
    by the title of its panel."""
    texts = [(text, panel["title"]) for dash in DASHBOARDS.values() for panel in dash["panels"]
             for text in texts_of(panel)]
    texts += [(text, "") for rule in ALERT_RULES for text in texts_of(rule)]
    speaking = [(text, title) for text, title in texts
                if re.search(r"\b(?:lock|locked|unlocked)\b", text, re.IGNORECASE)]
    assert len(speaking) > 10
    states = {state for state, _text, _color in build.READOUT_STATES}
    for text, title in speaking:
        assert "inferred" in text.lower() or (text in states and title.endswith("(inferred)")), text


@pytest.mark.parametrize(("wall", "plots", "fifth"), [
    ("modes", {"Mode amplitude (rms of the line, volts)", "Mode temperature (equipartition, kelvin)",
               "Force noise on each mode (aN/\u221aHz)"}, "FLAC copies"),
    ("precalibration", {"Mode amplitude (rms of the line, volts)", "Amplitude spectrum of the newest file"},
     "Calibration")])
def test_the_wall_fits_its_screen(wall, plots, fifth):
    """A wall display is a monitor of 1920 x 1200 in kiosk mode, read from a
    few metres, without scrolling. The rows add up to 29 grid units, under
    the row of the time picker and the variables (see modes() in build.py),
    each as wide as the screen. The strip at the top is the same on both
    walls but for its fifth tile."""
    panels = DASHBOARDS[wall]["panels"]
    rows_ = {}
    for panel in panels:
        grid = panel["gridPos"]
        rows_.setdefault((grid["y"], grid["h"]), []).append(grid["w"])
    assert [h for _y, h in sorted(rows_)] == [4, 9, 8, 8]
    assert max(p["gridPos"]["y"] + p["gridPos"]["h"] for p in panels) == 29
    assert all(sum(widths) == 24 for widths in rows_.values())
    strip = sorted((p for p in panels if p["gridPos"]["y"] == 0), key=lambda p: p["gridPos"]["x"])
    assert [(p["title"], p["gridPos"]["w"]) for p in strip] == [
        ("Runs shown", 3), ("SQUID readout (inferred)", 4), ("Newest data", 3), ("Worker", 4), (fifth, 3),
        ("Mode lines", 3), ("Alerts", 4)]
    # The names above the counts of its fifth tile are read across the room (see STRIP_COUNTS).
    assert strip[4]["options"]["text"] == build.STRIP_COUNTS
    # The Worker's values fit on one line in about 85 px each: short names, whole minutes.
    assert strip[3]["options"]["text"] == build.STRIP_WORKER
    assert strip[3]["fieldConfig"]["overrides"][-2:] == [
        build.override("heartbeat age", {"displayName": "heartbeat", "decimals": 0}),
        build.override("files pending", {"displayName": "pending"})]
    overview = find_panel("overview", "Worker")
    assert "text" not in overview["options"] and "displayName" not in json.dumps(overview)
    # The plots it is for keep their titles (the VM test reads them on the screen).
    assert plots <= {panel["title"] for panel in panels}
    # Every panel of the wall tells how to read it.
    assert all(len(panel["description"]) > 150 for panel in panels)


# The words of the pre-calibration wall, which shows them all day, pinned
# panel by panel: a change of them is a decision, not a side effect. After
# such a change, put the digests that the failing test prints here.
WALL_WORDS = {
    "Runs shown": "ca1c8aa26add9ef7",
    "SQUID readout (inferred)": "c59e049945ac4c0b",
    "Newest data": "8c150d17174835d6",
    "Worker": "bb4042333da6c602",
    "Calibration": "9176f1f8f24f04ae",
    "Mode lines": "55fe2eb6c037c665",
    "Alerts": "f88a3c228be9e6cc",
    "Mode amplitude (rms of the line, volts)": "a5115982ad4e9384",
    "Amplitude spectrum of the newest file": "fb78d8cc29293534",
    "Mode frequency, deviation from median": "f3fd22f45c8eb62a",
    "Mass-spring bands (rms in each band, volts)": "99b45dbb0d1eda74",
    "Low-frequency spectrum of the newest file": "101e9ba154712c24",
    "Spectrogram": "221e42281e861633",
    "Modes in the newest hour": "971814913d2b656b",
    "Q per mode (newest levitation that gives one)": "6828e514c447ae68",
}


def test_the_words_of_the_precalibration_wall_are_pinned():
    got = {panel["title"]: hashlib.sha256(panel["description"].encode()).hexdigest()[:16]
           for panel in DASHBOARDS["precalibration"]["panels"]}
    assert got == WALL_WORDS


@pytest.mark.parametrize("wall", WALLS)
def test_the_wall_and_the_readout_alert_hold_no_lab_details(wall):
    """The code repository is public. The texts of the wall displays and of
    rule poldq-readout are generic: no address, path, run name or person."""
    texts = [text for panel in DASHBOARDS[wall]["panels"] for text in texts_of(panel)]
    texts += texts_of(alert_rule("poldq-readout"))
    for text in texts:
        assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text), text  # an IP address
        assert not re.search(r"(?<![\w.])/\w", text), text  # a path
        assert not re.search(r"\bRun\d", text), text  # a run
        assert "@" not in text, text  # a mail address or a login


def test_the_walls_list_the_alerts_of_this_system():
    """Each wall, and no other dashboard, shows Grafana's list of alert rules
    (type alertlist, without a query; the same panel on both walls, see the
    pre-calibration tests): the rules that carry the labels every rule has,
    while they fire or are pending. Not the normal ones, which would take
    the room of the firing ones in the tile; the filters for error and no data act
    on instances only. The options are those of Grafana 13.3.2 (see
    ALERT_LIST in build.py)."""
    assert [name for name, _panel in ALERT_LISTS] == WALLS
    panel = find_panel("modes", "Alerts")
    assert panel["type"] == "alertlist" and "targets" not in panel and panel["pluginVersion"]
    options = panel["options"]
    assert (options["viewMode"], options["groupMode"], options["dashboardAlerts"]) == ("list", "default", False)
    assert options["stateFilter"] == {"firing": True, "pending": True, "recovering": True, "noData": False,
                                      "error": False, "normal": False}
    assert options["showInactiveAlerts"] is False and options["maxItems"] >= len(ALERT_RULES)
    matchers = dict(re.findall(r'(\w+)="([^"]*)"', options["alertInstanceLabelFilter"]))
    assert matchers == build.RULE_LABELS
    for rule in ALERT_RULES:
        assert matchers.items() <= rule["labels"].items(), rule["uid"]


def test_the_wall_table_gives_units_and_both_temperatures():
    """In thermal equilibrium the energy of a mode is spread like an
    exponential distribution, whose median is ln 2 = 0.69 of its mean: the
    table gives both. Each column names its unit. A mode has a row per
    levitation, which says which: the newest first, as on the other wall."""
    panel = find_panel("modes", "Modes over the time range")
    columns = output_columns(parsed(panel["targets"][0]["rawSql"]), SCHEMA)
    assert columns == ["mode", "levitation", "f (Hz)", "rms (V)", "rms (pm)", "T mean (K)", "T median (K)",
                       "T force (K)", "Force (aN/\u221aHz)", "Detection (pm/\u221aHz)", "SNR (dB)", "set by"]
    assert "ln 2 = 0.69" in panel["description"] and f"{math.log(2):.2f}" == "0.69"
    # A number beside its unit is never shortened: 3700 is not "3.7 K" in a column of kelvin.
    # The volts are the exception: they show their SI prefix ("1.23 mV").
    units = {o["matcher"]["options"]: {p["id"]: p["value"] for p in o["properties"]}.get("unit", "none")
             for o in panel["fieldConfig"]["overrides"] if o["matcher"]["id"] == "byName"}
    assert set(columns) - {"mode"} <= set(units) and units.pop("rms (V)") == "volt"
    assert panel_sql("modes", "Modes over the time range").rstrip().endswith(
        "ORDER BY since DESC, f0_hz NULLS LAST, name")
    _inner, widths = column_widths("modes", "Modes over the time range")
    assert len("f0 not known (mode9)") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths["mode"]
    assert len("levitation") * VERDICT_CHAR_PX + CELL_CHROME_PX <= widths["levitation"]
    assert set(units.values()) <= {"none", "sci"}


@pytest.mark.parametrize(("dashboard", "title"), [("modes", "Modes over the time range"),
                                                  ("precalibration", "Modes in the newest hour")])
def test_the_tables_of_the_walls_give_volts_with_three_digits(dashboard, title):
    """rms (V) in volts with an SI prefix, and no fixed decimals, so that
    Grafana shows three significant digits of the scaled value."""
    (rms,) = [o for o in find_panel(dashboard, title)["fieldConfig"]["overrides"]
              if o["matcher"]["options"] == "rms (V)"]
    config = {p["id"]: p["value"] for p in rms["properties"]}
    assert config["unit"] == "volt" and "decimals" not in config
    assert config == {**build.VOLTS, "custom.width": config["custom.width"]}


@pytest.mark.parametrize(("dashboard", "title", "needs"), [
    ("modes", "Mode temperature (equipartition, kelvin)", ("conv_per_v", "modal_mass")),
    ("modes", "Force noise on each mode (aN/\u221aHz)", ("conv_per_v", "modal_mass")),
    ("signal", "Detection noise beside each mode (pm/\u221aHz)", ("conv_per_v",))])
def test_a_plot_that_needs_a_calibration_says_so_when_it_is_empty(dashboard, title, needs):
    """Without a calibrated mode the query returns no rows (see the test on
    PostgreSQL), and the panel says what may be missing in place of 'No data':
    an empty time range looks the same, so it is a condition, not a cause. Its
    series drop that text, so that the tooltip in a gap does not show it.
    The table of the modes wall writes a dash in a cell that needs a calibration."""
    config = find_panel(dashboard, title)["fieldConfig"]
    # The settings in the words of the form that fills them in.
    labels = {element["id"]: element["title"] for element in the_form()["options"]["elements"]}
    words = {column: labels[column][0].lower() + labels[column][1:] for column in ("conv_per_v", "modal_mass")}
    text = config["defaults"]["noValue"]
    assert {column for column, word in words.items() if word in text} == set(needs), text
    assert len(needs) == 1 or f"both {words['conv_per_v']} and {words['modal_mass']}" in text
    assert "no chosen mode has " in text and "(dashboard Calibration)" in text
    assert "in the time range: no data, " in text
    assert build.NEEDS_CALIBRATION == "needs calibration, mass"
    width = override_value("mode", "The mode in each file", "T (K)", "custom.width")
    assert len(build.NEEDS_CALIBRATION) * LABEL_CHAR_PX + CELL_CHROME_PX <= width
    assert {"matcher": {"id": "byType", "options": "number"},
            "properties": [{"id": "noValue", "value": None}]} in config["overrides"]
    for column in ("rms (pm)", "T mean (K)", "T median (K)", "T force (K)", "Force (aN/\u221aHz)",
                   "Detection (pm/\u221aHz)"):
        assert override_value("modes", "Modes over the time range", column, "noValue") == "-"
    assert "A dash: no calibration." in find_panel("modes", "Modes over the time range")["description"]
    assert find_panel("overview", "Unreadable files")["fieldConfig"]["defaults"]["noValue"] == "none"


def readout_alert_rows(con: sqlite3.Connection) -> list[tuple]:
    """What the query of rule poldq-readout returns at NOW."""
    query = alert_rule("poldq-readout")["data"][0]
    window_s = query["relativeTimeRange"]["from"]
    sql = as_grafana_sends_it(query["model"]["rawSql"], ago(seconds=window_s), ago())
    # PostgreSQL's "= ANY (ARRAY(subquery))" is "IN (subquery)" in SQLite.
    sql = re.sub(r"= ANY \(ARRAY\((.*)\)\)", r"IN (\1)", sql, flags=re.DOTALL)
    return rows(con, at_now(sql))


def test_readout_alert_counts_files_out_of_lock_by_the_time_they_were_checked():
    """As the bad-file rule: a file counts for 2 hours after the worker
    checked it, if its data ended less than 6 hours ago."""
    assert alert_rule("poldq-readout")["title"] == build.READOUT_ALERT_TITLE
    assert fires_above("poldq-readout") == 0
    assert alert_rule("poldq-readout")["data"][0]["relativeTimeRange"]["from"] == build.BAD_FILE_WINDOW_S
    con = stand_in()
    files = [
        # name, data ended, checked by the worker, the states of its chunks
        ("lost.tdms", ago(hours=3), ago(minutes=5), ["in lock", "out of lock", "out of lock"]),  # one file
        ("jumpy.tdms", ago(hours=3), ago(minutes=5), ["jump", "in lock"]),
        ("known.tdms", ago(hours=5), ago(hours=3), ["out of lock"]),  # reported 3 hours ago
        ("processed_again.tdms", ago(days=3), ago(minutes=5), ["out of lock"]),  # a new worker version
        ("caught_up.tdms", ago(hours=7), ago(minutes=5), ["out of lock"]),  # after a long outage
        ("no_numbers.tdms", ago(hours=2), ago(minutes=5), ["unknown", "no data"]),
    ]
    for name, t_end, processed_at, states in files:
        con.execute("INSERT INTO files (path, run, name, t_end, processed_at) VALUES (?, 'R', ?, ?, ?)",
                    (f"R/{name}", name, t_end, processed_at))
        for minute, state in enumerate(states):
            con.execute("INSERT INTO readout_state (path, run, t, state) VALUES (?, 'R', ?, ?)",
                        (f"R/{name}", ago(hours=4, minutes=-minute), state))
    assert readout_alert_rows(con) == [(ago(), 1)]
    con.execute("UPDATE readout_state SET state = 'out of lock' WHERE path = 'R/jumpy.tdms'")
    assert readout_alert_rows(con) == [(ago(), 2)]
    con.execute("UPDATE files SET processed_at = ?", (ago(hours=3),))
    assert readout_alert_rows(con) == [(ago(), 0)]


# --- the pre-calibration wall ----------------------------------------------------------
# Dashboard precalibration is the wall for a run whose calibration is not
# known yet: everything on it is in volts and hertz.


@pytest.mark.parametrize(("dashboard", "title"), [
    ("modes", "Runs shown"), ("modes", "SQUID readout (inferred)"), ("modes", "Newest data"), ("modes", "Worker"),
    ("modes", "Mode lines"), ("modes", "Alerts"), ("modes", "Mode amplitude (rms of the line, volts)"),
    ("modes", "Mass-spring bands (rms in each band, volts)"), ("signal", "Spectrogram")])
def test_the_precalibration_wall_shows_the_panels_of_the_others(dashboard, title):
    """One definition each in build.py: the same query, colours and texts;
    only the place on the page differs."""
    def without_place(panel: dict) -> dict:
        return {key: value for key, value in panel.items() if key not in ("id", "gridPos")}

    def marks(wall: str) -> list[dict]:
        """The marks of a wall, without the panels they are on (see the test of the kicks)."""
        return [{key: value for key, value in mark.items() if key != "filter"}
                for mark in DASHBOARDS[wall]["annotations"]["list"]]

    assert without_place(find_panel("precalibration", title)) == without_place(find_panel(dashboard, title))
    assert marks("precalibration") == marks("modes")


def test_the_precalibration_spectra_are_those_of_the_signal_dashboard_for_the_newest_file():
    """The wall's spectra are Signal's queries with the newest file of the
    chosen runs in place of the file of the File variable; the curve of the
    file is named for it."""
    def the_file(raw: str) -> str:
        raw = re.sub(r"IN \(\n\s*SELECT n\.path\n.*?LIMIT 1\n\s*\)", "IN (the file)", raw, flags=re.DOTALL)
        raw = re.sub(r"IN \(\$\{file:sqlstring\}, \(\n\s*SELECT m\.path\n.*?LIMIT 1\n\s*\)\)", "IN (the file)", raw,
                     flags=re.DOTALL)
        return raw.replace('"newest file"', '"this file"')

    for wall, signal in [("Low-frequency spectrum of the newest file", "Low-frequency spectrum of one file"),
                         ("Amplitude spectrum of the newest file", LINEAR)]:
        on_wall, on_signal = find_panel("precalibration", wall), find_panel("signal", signal)
        assert len(on_wall["targets"]) == len(on_signal["targets"])
        for mine, theirs in zip(on_wall["targets"], on_signal["targets"]):
            assert "IN (the file)" in the_file(mine["rawSql"])
            assert the_file(mine["rawSql"]) == the_file(theirs["rawSql"])
        assert json.loads(the_file(json.dumps(on_wall["fieldConfig"]))) == on_signal["fieldConfig"]


def test_the_calibration_tile_counts_the_modes_of_the_newest_levitation():
    """A mode temperature needs conv_per_v and modal_mass. The tile counts the
    modes of the levitation of the newest file that starts in the time range,
    and those that have both, in the text colour: it is no verdict."""
    con = stand_in()
    for path, levitation, started in [("R/old.tdms", "L1", ago(hours=20)), ("R/new.tdms", "L2", ago(hours=3)),
                                      ("S/newer.tdms", "L3", ago(hours=1))]:
        con.execute("INSERT INTO files (path, run, t_start, levitation) VALUES (?, ?, ?, ?)",
                    (path, path.split("/")[0], started, levitation))
    con.executemany("INSERT INTO mode_settings (levitation, name, conv_per_v, modal_mass, q) VALUES (?, ?, ?, ?, ?)", [
        ("L1", "mode1", 1e-7, 1e-6, None), ("L1", "mode2", 1e-7, 1e-6, None),
        ("L2", "mode1", 1e-7, 1e-6, 1e6), ("L2", "mode2", 1e-7, None, None), ("L2", "mode3", None, None, 1e6)])
    tile = find_panel("precalibration", "Calibration")
    raw = tile["targets"][0]["rawSql"]
    assert rows(con, as_grafana_sends_it(raw, *DAY, run=["R"])) == [(3, 1)]
    assert rows(con, as_grafana_sends_it(raw, *DAY, run=["S"])) == [(0, 0)]  # a levitation without modes
    assert rows(con, as_grafana_sends_it(raw, *DAY, run=["T"])) == []  # no file: the tile's text instead
    assert tile["fieldConfig"]["defaults"]["noValue"] == "no file in range"
    assert tile["fieldConfig"]["defaults"]["color"] == build.fixed(build.NEUTRAL)
    assert {"thresholds", "mappings"}.isdisjoint(
        p["id"] for o in tile["fieldConfig"]["overrides"] for p in o["properties"])
    for needed in ("'calibration (m/V)'", "'mass (kg)'", "quality factor Q", "'Edit mode settings'",
                   DASHBOARDS["modes"]["title"]):
        assert needed in tile["description"]


def test_the_precalibration_table_needs_no_calibration():
    """Every column of the wall's table is in volts, hertz or decibels, and
    none comes from view mode_temperature or the calibration of a mode."""
    raw = panel_sql("precalibration", "Modes in the newest hour")
    assert output_columns(parsed(raw), SCHEMA) == ["mode", "levitation", "f (Hz)", "rms (V)", "SNR (dB)",
                                                   "P / quiet"]
    names = {node.relname for node in every_node(parsed(raw)) if isinstance(node, ast.RangeVar)}
    names |= {node.fields[-1].sval for node in every_node(parsed(raw))
              if isinstance(node, ast.ColumnRef) and isinstance(node.fields[-1], ast.String)}
    assert names.isdisjoint({"mode_temperature", "conv_per_v", "modal_mass", "q"})
    # One line per mode, as in the Q table beside it: the mode's name and the
    # headers 'levitation' and 'P / quiet' fit their columns.
    _inner, widths = column_widths("precalibration", "Modes in the newest hour")
    assert len("999.99 Hz (mode9)") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths["mode"]
    for header in ("levitation", "P / quiet"):
        assert len(header) * VERDICT_CHAR_PX + CELL_CHROME_PX <= widths[header], header


def test_the_precalibration_wall_uses_the_numbers_of_the_worker():
    """A line is there from MIN_STEP_SNR_DB on, where the worker takes the
    steps of the force noise; without any f0 the spectrum reaches to the top
    of the band in which the worker looks for lines."""
    from poldq import metrics
    from poldq.config import Metrics

    assert build.LINE_SNR_DB == metrics.MIN_STEP_SNR_DB
    assert f"AND m.snr_db >= {build.LINE_SNR_DB:g}\n" in panel_sql("precalibration",
                                                                  "Mode frequency, deviation from median")
    for dashboard, title in [("precalibration", "Mode frequency, deviation from median"),
                             ("precalibration", "Modes in the newest hour"),
                             ("modes", "Force noise on each mode (aN/\u221aHz)")]:
        assert f"{build.LINE_SNR_DB:g} dB" in find_panel(dashboard, title)["description"]
    assert build.SPECTRUM_TOP_HZ == Metrics.detect_band_hz[1] == EXAMPLE_CONFIG["metrics"]["detect_band_hz"][1]


# --- what the views return -------------------------------------------------------------
# The panels show what the views of schema.sql compute, so the rules of the
# views are checked here as well. SQLite stands in once more: stand_in() makes
# the views from their text in schema.sql. Times are plain seconds, so that
# SQLite can subtract them. As above, this shows the LOGIC of a view, not that
# PostgreSQL accepts it.

FILE_S = {5000.0: 6000.1, 50000.0: 600.1}  # length of an ordinary file at each sample rate
DAY_S = 86400.0


def file_rows(gaps: list[float], *, fs_hz: float = 50000.0, start: float = 0.0, run: str = "R",
              **columns) -> list[dict]:
    """Ordinary files of one run that follow each other with the given gaps in
    seconds: one file, then one more per gap. `columns` are set on all of them."""
    files, t = [], start
    for gap in [None, *gaps]:
        t += gap or 0.0
        files.append({"run": run, "t_start": t, "t_end": t + FILE_S[fs_hz], "fs_hz": fs_hz,
                      "n_samples": round(FILE_S[fs_hz] * fs_hz), "quality": "good",
                      "rms": 0.16, "adc_step": 20 / 65536, **columns})
        t += FILE_S[fs_hz]
    return files


def timeline_db(files: list[dict], days: int = 0) -> sqlite3.Connection:
    """The stand-in database with these rows in table files and the views
    run_reference, file_timeline and livetime_daily as schema.sql defines them.
    `days`: how many midnights, from time 0 on, livetime_daily can use."""
    con = stand_in(real_views=("run_reference", "file_timeline", "livetime_daily"))
    for i, file in enumerate(files):
        row = {"path": f"{file['run']}/{i:04d}.tdms", "name": f"{i:04d}.tdms", **file}
        con.execute(f"INSERT INTO files ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                    list(row.values()))
    con.executemany("INSERT INTO utc_days VALUES (?)", [(day * DAY_S,) for day in range(days)])
    return con


def timeline_rows(con: sqlite3.Connection) -> list[tuple]:
    """(segment, flags, verdict) of every file, in time order."""
    return rows(con, "SELECT segment, flags, verdict FROM file_timeline ORDER BY run, t_start")


def test_an_ordinary_file_change_does_not_end_a_segment():
    """A file change usually takes about a second, and some seconds when the
    recording computer is busy."""
    gaps = [0.6, 0.5, 1.0, 4.0, 1.5, 300.0, 1.0, 5.25, 1.0, -30.0, 1.0, -0.5]
    found = timeline_rows(timeline_db(file_rows(gaps)))
    assert [segment for segment, _flags, _verdict in found] == [1, 1, 1, 1, 1, 1, 2, 2, 3, 3, 4, 4, 4]
    # A file that starts well before the previous one ended is flagged and
    # starts a segment; half a second of overlap is neither.
    assert [flags for _segment, flags, _verdict in found] == [""] * 10 + ["OVERLAP", "", ""]
    assert [verdict for _segment, _flags, verdict in found] == ["good"] * 10 + ["warn", "good", "good"]
    # Segments are counted per run.
    two_runs = file_rows([0.6, 300.0]) + file_rows([0.6], run="S", start=5.0)
    assert [segment for segment, _flags, _verdict in timeline_rows(timeline_db(two_runs))] == [1, 1, 2, 1, 1]


def test_a_short_file_inside_a_long_one_makes_no_gap():
    """The gap is counted from the latest end of all files before."""
    long_, inside, after = file_rows([-3000.0, 2400.0 + 0.6], fs_hz=5000.0)
    inside.update(t_end=inside["t_start"] + 600.0)
    found = rows(timeline_db([long_, inside, after]),
                 "SELECT round(gap_before_s, 3), flags FROM file_timeline ORDER BY t_start")
    assert found[1][1] == "OVERLAP" and found[1][0] == -3000.0
    assert found[2][0] == pytest.approx(after["t_start"] - long_["t_end"], abs=1e-3)


def test_gap_panels_quote_the_tolerance_of_the_view():
    """The number is in view file_timeline. The dashed line of 'Gap before
    each file' and two descriptions repeat it."""
    (tolerance,) = [float(n) for n in re.findall(r"gap_before_s > ([\d.]+)", view_select("file_timeline"))]
    assert 3.0 < tolerance  # longer than an ordinary file change; see the test above
    gaps = find_panel("timeline", "Gap before each file")
    defaults = gaps["fieldConfig"]["defaults"]
    assert defaults["thresholds"]["steps"][-1]["value"] == tolerance
    assert defaults["custom"]["thresholdsStyle"]["mode"] == "dashed"
    assert f"The dashed line is {tolerance:g} s" in gaps["description"]
    assert "usually takes about a second" in gaps["description"]
    assert f"gaps of at most {tolerance:g} s" in find_panel("timeline", "Continuous segments")["description"]
    # OVERLAP has a limit of its own, which three descriptions quote.
    (overlap,) = set(re.findall(r"gap_before_s < -([\d.]+)", view_select("file_timeline")))
    for dashboard, title in (("overview", "Latest files"), ("timeline", "Files per flag"),
                             ("timeline", "Continuous segments")):
        assert f"more than {float(overlap):g} s" in find_panel(dashboard, title)["description"], title


def test_usual_length_and_rate_are_those_of_all_files_of_the_run():
    """A file is warn as soon as one tracked line is weak, and that limit is
    provisional, so a run can have few good files or none. Taken from the
    good files only, the reference is then missing and no file gets a flag,
    or, with only an odd file good, the odd one is the norm."""
    normal = file_rows([1.0] * 4, quality="warn")
    (odd,) = file_rows([], fs_hz=5000.0, start=normal[-1]["t_end"] + 1.0, quality="warn", n_samples=327_500)
    expected = [(1, "", "warn")] * 5 + [(1, "DUR!= FS!=", "warn")]

    con = timeline_db(normal + [odd])
    assert rows(con, "SELECT n_samples_mode, fs_mode FROM run_reference") == [(30_005_000, 50000.0)]
    assert timeline_rows(con) == expected

    con = timeline_db(normal + [{**odd, "quality": "good"}])
    assert rows(con, "SELECT n_samples_mode, fs_mode FROM run_reference") == [(30_005_000, 50000.0)]
    assert timeline_rows(con) == expected


def test_rms_and_adc_step_are_compared_with_the_files_that_are_not_bad():
    """Over good files only, a run of warn files would never get RMS_OUTLIER
    or ADC_STEP. A bad file must stay out: a constant signal has an RMS and
    no ADC step, and neither says anything about the run."""
    files = (file_rows([1.0] * 3, quality="warn")
             + file_rows([], start=3000.0, quality="warn", rms=1.0)             # six times the usual RMS
             + file_rows([], start=4000.0, quality="warn", adc_step=40 / 65536)  # another ADC range
             + file_rows([1.0] * 3, start=5000.0, quality="bad", rms=1.25, adc_step=None))
    con = timeline_db(files)
    ((n_files, rms_ref, adc_step_ref),) = rows(con, "SELECT n_files, rms_ref, adc_step_ref FROM run_reference")
    assert (n_files, rms_ref, adc_step_ref) == (6, 0.16, 20 / 65536)
    # With the four bad files the median RMS would be 0.58, and 1.0 no outlier.
    assert [(flags, verdict) for _segment, flags, verdict in timeline_rows(con)] == (
        [("", "warn")] * 4 + [("RMS_OUTLIER", "warn"), ("ADC_STEP", "warn")] + [("RMS_OUTLIER", "bad")] * 4)

    # A run with nothing but bad files has no reference; its files are bad anyway.
    con = timeline_db(file_rows([1.0] * 2, quality="bad", rms=1.25, adc_step=None))
    assert rows(con, "SELECT n_files, rms_ref, adc_step_ref FROM run_reference") == [(0, None, None)]
    assert [(flags, verdict) for _segment, flags, verdict in timeline_rows(con)] == [("", "bad")] * 3


def test_flag_descriptions_say_what_a_file_is_compared_with():
    """A flag turns a good file into warn, so the two panels that show flags
    must say what a file was compared with: all files of its run for length
    and rate, those that are not bad for RMS and ADC step."""
    reference = view_select("run_reference")
    assert "WHERE t_start IS NOT NULL" in reference and reference.count("quality IN ('good', 'warn')") == 5
    for dashboard, title in (("overview", "Latest files"), ("timeline", "Files per flag")):
        description = find_panel(dashboard, title)["description"]
        for flag in ("DUR!=", "FS!=", "OVERLAP", "RMS_OUTLIER", "ADC_STEP"):
            assert flag in description, (title, flag)
        assert "most common" in description and "median" in description and "not bad" in description, title
    # What follows from "most common" in a run that changed its sample rate.
    assert "two sample rates" in find_panel("overview", "Latest files")["description"]


def test_files_per_flag_names_every_flag_of_the_view_in_words_and_by_its_code():
    """The bars read in words; the code in brackets is the one of the
    other panels and of view file_timeline. A flag without words keeps its
    code."""
    con = timeline_db([])
    query = find_panel("timeline", "Files per flag")["targets"][0]["rawSql"]
    case = re.search(r"CASE u\.flag .*? END", query).group()
    assert set(re.findall(r"THEN '([A-Z_!=]+)'", view_select("file_timeline"))) == set(build.FLAG_WORDS)
    assert rows(con, f"SELECT {case} FROM (SELECT 'FS!=' AS flag UNION ALL SELECT 'NEW') AS u") == [
        ("sample rate not the run's usual (FS!=)",), ("NEW",)]


def daily(con: sqlite3.Connection, run: str = "R") -> dict[int, tuple]:
    """View livetime_daily for one run: {day number: (n_files, live_s, good_live_s)}."""
    return {int(day // DAY_S): (n_files, live_s, good_live_s) for day, n_files, live_s, good_live_s in rows(
        con, f"SELECT day, n_files, live_s, good_live_s FROM livetime_daily WHERE run = '{run}' ORDER BY day")}


def test_daily_live_time_of_a_run_without_pauses_is_just_under_24_hours():
    """A 5 kHz file is 6000.1 s long and the next starts 0.6 s later, so 14 or
    15 files start in a UTC day. With every file counted whole for the day it
    starts in, the days of such a run read 23.3 and 25.0 hours in turn: 40
    minutes of dead time that did not happen on one day, and more than a day
    on the next. The view therefore splits a file at midnight."""
    files = file_rows([0.6] * 60, fs_hz=5000.0, start=2.5 * HOUR)  # 02:30 on day 0 to 08:11 on day 4
    for file in files:
        if file["t_start"] < 2 * DAY_S < file["t_end"]:
            file["quality"] = "warn"  # the file that runs over the second midnight
            (before, after) = (2 * DAY_S - file["t_start"], file["t_end"] - 2 * DAY_S)
    days = daily(timeline_db(files, days=6))
    assert sorted(days) == [0, 1, 2, 3, 4]

    for day in (1, 2, 3):  # the days the run covers from midnight to midnight
        n_files, live_s, _good = days[day]
        assert n_files in (14, 15)
        assert DAY_S - 10 < live_s <= DAY_S, day  # all but 14 or 15 file changes of 0.6 s
    assert days[0][1] == pytest.approx(21.5 * HOUR, abs=10)  # from 02:30 on
    # Nothing is lost and nothing counted twice.
    assert sum(n_files for n_files, _live, _good in days.values()) == len(files)
    assert sum(live for _n, live, _good in days.values()) == pytest.approx(len(files) * FILE_S[5000.0])
    # The file that is not good is missing from both days it lies in, each with its part.
    assert before > 60 and after > 60
    assert days[1][1] - days[1][2] == pytest.approx(before)
    assert days[2][1] - days[2][2] == pytest.approx(after)
    assert days[3][1] == days[3][2]

    # The y axis of the panel ends at 24 hours; no day can be above it.
    assert find_panel("timeline", "Daily live time")["fieldConfig"]["defaults"]["max"] == 24


def test_daily_live_time_at_the_edges_of_a_day():
    """A file that ends exactly at midnight must not leave an empty row for
    the next day, and one that starts at midnight belongs to the new day."""
    one_file = {"quality": "good", "fs_hz": 5000.0, "n_samples": 1}
    files = [
        {**one_file, "run": "ends_at_midnight", "t_start": DAY_S - 600.0, "t_end": DAY_S},
        {**one_file, "run": "starts_at_midnight", "t_start": DAY_S, "t_end": DAY_S + 600.0},
        {**one_file, "run": "three_days", "t_start": DAY_S - 600.0, "t_end": 3 * DAY_S + 600.0},
    ]
    con = timeline_db(files, days=6)
    assert daily(con, "ends_at_midnight") == {0: (1, 600.0, 600.0)}  # and no empty row for day 1
    assert daily(con, "starts_at_midnight") == {1: (1, 600.0, 600.0)}
    # No file of this experiment is that long; the view still gives each day its own seconds.
    assert daily(con, "three_days") == {0: (1, 600.0, 600.0), 1: (0, DAY_S, DAY_S), 2: (0, DAY_S, DAY_S),
                                        3: (0, 600.0, 600.0)}



# --- times, sample rates, settings ----------------------------------------------------


TABLES = [(name, panel) for name, panel in PANELS if panel["type"] == "table"]
TABLE_IDS = [f"{name}/{panel['title']}" for name, panel in TABLES]


def plain_time_columns(raw_sql: str) -> list[str]:
    """Output columns of a query that are a timestamptz column as it is."""
    found = []
    for res in parsed(raw_sql).targetList:
        val = res.val
        while isinstance(val, ast.TypeCast):
            val = val.arg
        if isinstance(val, ast.ColumnRef) and val.fields[-1].sval in TIMESTAMP_COLUMNS:
            found.append(res.name or val.fields[-1].sval)
    return found


@pytest.mark.parametrize(("name", "panel"), TABLES, ids=TABLE_IDS)
def test_tables_show_times_as_central_european_text(name, panel):
    """A timestamptz in a table cell is shown in the browser's zone, without
    saying which. Tables show times as text with zone and offset instead."""
    raw = panel["targets"][0]["rawSql"]
    assert plain_time_columns(raw) == []
    for match in LOCAL_TIME.finditer(raw):
        assert match.group(0) == build.local_time(match.group(1))
        assert "Central European time" in panel["description"]


# Names of the database that tables and legends once showed as they are.
RAW_NAMES = {"heartbeat_at", "last_pass", "last_path", "t", "t_start", "name", "fs_hz", "duration_s", "gap_before_s",
             "check_name", "mtime", "size_bytes", "n_jumps", "max_step_v", "flat_s", "lf_share", "p2p", "bits_on_disk",
             "f0_hz", "half_width_hz", "check_snr", "conv_per_v", "modal_mass", "q", "source", "updated_by",
             "updated_at"}


def read_names(panel: dict) -> list[str]:
    """What a person reads of a panel's columns: a table's headers, the
    series of a plot's legend. Not the time, nor an xy chart's x column; nor
    the value of a query with column 'metric', whose values name the series."""
    if panel["type"] == "table":
        hidden = set()
    elif panel["type"] == "timeseries":
        hidden = {"time"}
    elif panel["type"] == "xychart":
        hidden = {series["x"]["matcher"]["options"] for series in panel["options"]["series"]}
    else:
        return []
    columns = [output_columns(parsed(query["rawSql"]), SCHEMA) for query in panel["targets"]]
    return [column for each in columns if "metric" not in each for column in each if column not in hidden]


@pytest.mark.parametrize("name", [*DASHBOARD_NAMES, *SETTINGS_PAGES])
def test_headers_and_legends_are_words(name):
    """Every header and legend entry is in words, as a physicist says it,
    not a column name of the database."""
    page = {**DASHBOARDS, **SETTINGS_PAGES}[name]
    for panel in page["panels"]:
        if panel["type"] == build.FORM_PANEL:
            continue
        for column in read_names(panel):
            assert "_" not in column and column not in RAW_NAMES, (panel["title"], column)


def test_local_time_names_the_zone():
    text = build.local_time("t")
    assert f"t AT TIME ZONE '{build.DISPLAY_TIMEZONE}'" in text
    assert "'YYYY-MM-DD HH24:MI:SS'" in text
    assert "' CET'" in text and "' CEST'" in text
    assert LOCAL_TIME.fullmatch(text)
    sqlcheck.check_query(sqlcheck.Query("test", f"SELECT {text} FROM heartbeat"), sqlcheck.schema_relations())


def test_daily_live_time_says_its_days_are_utc_days():
    description = find_panel("timeline", "Daily live time")["description"]
    assert "UTC midnight" in description and "Central European time" in description


@pytest.mark.parametrize(("dashboard", "title"), [
    ("overview", "Latest files"), ("overview", "Failed checks"),
    ("storage", "Skipped and failed compressions")])
def test_per_file_tables_show_the_sample_rate(dashboard, title):
    assert "sample rate" in output_columns(parsed(panel_sql(dashboard, title)), SCHEMA)
    assert override_value(dashboard, title, "sample rate", "unit") == "hertz"  # 5 kHz, 50 kHz


def test_sample_rate_tile_shows_the_usual_rate_of_the_newest_run():
    con = stand_in()
    files = [("R/a.tdms", "R", 5000.0, ago(hours=5)), ("R/b.tdms", "R", 50000.0, ago(hours=4)),
             ("R/c.tdms", "R", 5000.0, ago(hours=3)), ("S/d.tdms", "S", 50000.0, ago(hours=30))]
    con.executemany("INSERT INTO files (path, run, fs_hz, t_start) VALUES (?, ?, ?, ?)", files)
    con.execute("INSERT INTO run_reference (run, fs_mode) VALUES ('R', 5000.0), ('S', 50000.0)")
    sql = as_grafana_sends_it(panel_sql("overview", "Sample rate"), *DAY, run=["R", "S"])
    sql = sql.replace("round(", "(")  # SQLite rounds to an integer as well, but returns a float
    assert rows(con, sql) == [(5000.0, 1)]
    assert override_value("overview", "Sample rate", "sample rate", "unit") == "hertz"
    # S has no file in the time range.
    assert rows(con, as_grafana_sends_it(panel_sql("overview", "Sample rate"), *DAY, run=["S"])) == []


def test_detected_lines_panel():
    panel = find_panel("signal", "Detected lines")
    raw = panel["targets"][0]["rawSql"]
    assert "detected_lines" in raw and output_columns(parsed(raw), SCHEMA) == ["time", "metric", "f_hz"]
    assert panel["fieldConfig"]["defaults"]["unit"] == "hertz"
    # One series per rank, also when metrics.detect_lines is 100 or more.
    con = stand_in()
    con.execute("INSERT INTO files (path, run, t_start) VALUES ('R/a.tdms', 'R', ?)", (ago(hours=2),))
    ranks = [1, 2, 10, 99, 100, 101, 1000]
    con.executemany("INSERT INTO detected_lines (path, rank, f_hz) VALUES ('R/a.tdms', ?, ?)",
                    [(rank, float(rank)) for rank in ranks])
    found = rows(con, as_grafana_sends_it(raw, *DAY, run=["R"]))
    assert {f_hz: metric for _time, metric, f_hz in found} == {
        1.0: "rank 01", 2.0: "rank 02", 10.0: "rank 10", 99.0: "rank 99",
        100.0: "rank 100", 101.0: "rank 101", 1000.0: "rank 1000"}


# --- the colours of the modes ---------------------------------------------------------
# mode1 to mode6 have the colours of build.MODE_COLORS on every plot. Grafana
# names a series by the value of its column metric (the three-column form,
# see test_columns_named_in_the_panel_exist_in_its_query).


def shows_each_mode(panel: dict) -> bool:
    """Is the panel's column metric made from the mode's name: one series per mode?"""
    select = parsed(panel["targets"][0]["rawSql"])
    return any(isinstance(node, ast.ColumnRef) and getattr(node.fields[-1], "sval", None) == "mode"
               for res in select.targetList or () if res.name == "metric" for node in walk(res.val))


def test_every_plot_of_the_modes_has_the_mode_colours():
    per_mode = [(name, panel) for name, panel in PANELS if shows_each_mode(panel)]
    # One of each dashboard, so that the search is known to find them.
    assert {"Mode SNR", "Mode temperature (equipartition, kelvin)"} <= {p["title"] for _n, p in per_mode}
    for name, panel in per_mode:
        config = panel["fieldConfig"]
        assert config["defaults"]["color"] == build.BY_MODE, f"{name}/{panel['title']}"
        colours = [o for o in config["overrides"] if o["matcher"]["id"] != "byType"]  # see no_value
        assert colours == build.mode_colors(), f"{name}/{panel['title']}"


def test_a_mode_gets_its_colour_by_the_number_at_the_end_of_the_series_name():
    """Grafana makes a JavaScript RegExp of the text between the slashes and
    tests it on the series name: the mode's name on the Signal dashboard, its
    frequency and name on the wall (MODE_SERIES). A number after a digit or
    a point is not the mode's number. The colour is written as every fixed
    colour of the dashboards is (build.fixed)."""
    overrides = build.mode_colors()
    assert [o["properties"] for o in overrides] == [
        [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}] for color in build.MODE_COLORS]
    patterns = [o["matcher"]["options"] for o in overrides]
    assert {o["matcher"]["id"] for o in overrides} == {"byRegexp"}
    assert all(p.startswith("/") and p.endswith("/") for p in patterns)
    # Invented frequencies; to_char and lpad give 7 characters before " Hz".
    numbered = {"mode1": 1, "mode2": 2, "  45.25 Hz (mode2)": 2, "f0 not known (mode2)": 2,
                "1045.25 Hz (mode6)": 6, "mode 4": 4}
    names = [*numbered, "mode12", "mode21", "  45.25 Hz (mode12)", "45.2", "45.2 Hz", "median"]
    colours = [[n for n, p in enumerate(patterns, 1) if re.search(p[1:-1], name)] for name in names]
    assert colours == [[numbered[name]] if name in numbered else [] for name in names]
    if node_is_new_enough():
        # stringToJsRegex of Grafana's grafana-data package: "/source/flags".
        script = (f"const patterns = {json.dumps(patterns)}, names = {json.dumps(names)};\n"
                  "const tests = patterns.map(p => {\n"
                  "  const [, source, flags] = p.match(/^\\/(.*?)\\/(g?i?m?y?s?)$/);\n"
                  "  return new RegExp(source, flags);\n"
                  "});\n"
                  "console.log(JSON.stringify(names.map(name =>"
                  " tests.flatMap((t, i) => t.test(name) ? [i + 1] : []))));")
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == colours


def test_mode_colours_are_distinct_and_stand_out_from_the_panel():
    """Six colours, each with a contrast of 3:1 or more (WCAG 2, the least for
    graphics) against #181b1f, where Grafana's dark theme draws a panel."""
    def luminance(color: str) -> float:
        """WCAG 2 relative luminance of "#rrggbb"."""
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    assert len({color.lower() for color in build.MODE_COLORS}) == len(build.MODE_COLORS) == 6
    panel = luminance("#181b1f")
    for color in build.MODE_COLORS:
        assert re.fullmatch(r"#[0-9a-fA-F]{6}", color), color
        lighter, darker = sorted((luminance(color), panel), reverse=True)
        assert (lighter + 0.05) / (darker + 0.05) >= 3, color


# --- the forms -----------------------------------------------------------------------
# Four Business Forms panels write to the database. Their requests are SQL on
# the datasource poldq-settings (role poldq_settings: it may change
# mode_settings, add or move a levitation, and write the logbook); sqlcheck
# checks the writes separately. They are on pages of their own, in Grafana's
# organisation Settings, the only one with that datasource: every user of an
# organisation may query each of its datasources, and anonymous visitors are
# in the main one.

FORM_QUERIES = [q for path in ALL_FILES for q in sqlcheck.find_queries(path) if q.kind != sqlcheck.SELECT]


def the_form(title: str = "Edit mode settings") -> dict:
    assert [(name, panel["title"]) for name, panel in FORM_PANELS] == [
        ("settings", "Edit mode settings"), ("settings", "Begin a levitation"),
        ("logbook", "Write in the logbook"), ("logbook", "Cross out an entry")]
    return next(panel for _, panel in FORM_PANELS if panel["title"] == title)


def payload_keys(code: str) -> set[str]:
    """The keys of the object a getPayload function returns."""
    (body,) = re.findall(r"return \{(.*?)\};?\s*$", code, re.DOTALL)
    return (set(re.findall(r"^\s*(\w+)[:,]", body, re.MULTILINE))
            | {key.strip() for key in body.split(",") if re.fullmatch(r"\s*\w+\s*", key)})


FORM_TITLES = ["Edit mode settings", "Begin a levitation", "Write in the logbook", "Cross out an entry"]


@pytest.mark.parametrize("title", FORM_TITLES)
def test_form_panel_names(title):
    form = the_form(title)
    assert form["type"] == "volkovlabs-form-panel" and form["pluginVersion"] == build.FORM_PANEL_VERSION
    settings = {"type": "grafana-postgresql-datasource", "uid": "poldq-settings"}
    assert build.SETTINGS_DATASOURCE == settings
    assert form["datasource"] == settings
    assert [t["datasource"] for t in form["targets"]] == [settings]
    for request in ("initial", "update"):
        options = form["options"][request]
        assert options["method"] == "datasource" and options["datasource"] == "poldq-settings"
        assert options["payload"]["datasource"] == settings and options["payload"]["format"] == "table"
    assert form["options"]["sync"] is False  # a refresh must not overwrite what is typed


def test_form_queries_pass_sqlcheck():
    kinds = sorted(q.kind for q in FORM_QUERIES)
    assert kinds == [sqlcheck.FORM_READ] * 4 + [sqlcheck.FORM_UPDATE] * 4
    for query in FORM_QUERIES:
        sqlcheck.check_query(query, sqlcheck.schema_relations())
    # The panel's own query (the choices of the mode) is an ordinary SELECT.
    (own,) = [q for q in sqlcheck.find_queries(SETTINGS_FILE)
              if q.source.endswith("/Edit mode settings/A") and q.kind == sqlcheck.SELECT]
    assert "mode_settings" in own.raw


def test_form_update_sets_what_the_spec_says():
    form = the_form()
    raw = form["options"]["update"]["payload"]["rawSql"]
    update = pglast.parse_sql(sqlcheck.substitute(
        sqlcheck._PAYLOAD.sub("NULL", raw).replace(sqlcheck.USER_LOGIN, "'u'")))[0].stmt
    assert update.relation.relname == "mode_settings"
    assert {t.name for t in update.targetList} == set(sqlcheck.FORM_UPDATE_COLUMNS)
    assert sqlcheck.FORM_UPDATE_COLUMNS < set(SCHEMA["mode_settings"])
    assert "updated_at = now()" in raw
    assert f"updated_by = {sqlcheck.USER_LOGIN}" in raw
    # Empty f0 gives NULL and hands the mode back to the worker.
    assert "source = CASE WHEN ${payload.f0_hz} IS NULL THEN 'auto' ELSE 'manual' END" in raw
    assert "WHERE levitation = ${payload.levitation} AND name = ${payload.name}" in raw
    description = form["description"]
    assert "empty the f0 field" in description
    # Every ${payload.x} of both requests is a key the request's getPayload returns.
    for request in ("initial", "update"):
        options = form["options"][request]
        used = set(re.findall(r"\$\{payload\.(\w+)\}", options["payload"]["rawSql"]))
        assert used and used <= payload_keys(options["getPayload"]), request


def test_form_elements_match_the_columns():
    form = the_form()
    elements = form["options"]["elements"]
    ids = [e["id"] for e in elements]
    assert ids == ["key", "f0_hz", "half_width_hz", "check_snr", "conv_per_v", "modal_mass", "q"]
    assert len({e["uid"] for e in elements}) == len(elements)
    read = form["options"]["initial"]["payload"]["rawSql"]
    columns = output_columns(parsed(sqlcheck._PAYLOAD.sub("NULL", read)), SCHEMA)
    for element in elements:
        if "fieldName" in element:
            assert element["fieldName"] == element["id"] and element["id"] in columns
    # A number element turns an empty input into 0; these must be able to be empty.
    kinds = {e["id"]: e["type"] for e in elements}
    assert kinds["f0_hz"] == kinds["conv_per_v"] == kinds["modal_mass"] == kinds["q"] == "string"
    # A number element takes what is typed only when the field is left, so
    # that the first click on Save would go to that; a string one takes it at
    # once. Before a mode is chosen it is empty.
    assert kinds["half_width_hz"] == "string"
    assert [e["value"] for e in elements if e["id"] == "half_width_hz"] == [""]
    (name,) = [e for e in elements if e["id"] == "key"]
    assert name["optionsSource"] == "Query" and name["queryOptions"]["source"] == form["targets"][0]["refId"]


def form_code(form: dict) -> list[str]:
    """Every piece of a form's code: Business Forms runs each through
    Grafana's variable interpolation before it runs it."""
    options = form["options"]
    return [code for code in (options["initial"].get("code"), options["initial"]["getPayload"],
                              options["update"].get("code"), options["update"]["getPayload"],
                              options.get("elementValueChanged")) if code]


@pytest.mark.parametrize("title", FORM_TITLES)
def test_no_variable_is_named_in_a_forms_code_only_in_its_sql(title):
    """Interpolated, ${name} in code would put into a script what a link of
    anyone's says (var-about of the logbook): the code reads the address as
    data. Only the SQL names a variable: the payload, and the login."""
    form = the_form(title)
    for code in form_code(form):
        assert not re.search(r"\$\w|\$\{|\[\[", code), code
    for request in ("initial", "update"):
        named = set(re.findall(r"\$\{([^}]*)\}", form["options"][request]["payload"]["rawSql"]))
        assert {name for name in named if not name.startswith("payload.")} <= {"__user.login:sqlstring"}, named


def run_payload(code: str, **values) -> dict:
    """What a getPayload function returns for these form values, run by node."""
    script = (f"const elements = {json.dumps([{'id': k, 'value': v} for k, v in values.items()])};\n"
              "const context = { panel: { elements } };\n"
              f"console.log(JSON.stringify((function () {{\n{code}\n}})()));")
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def node_is_new_enough() -> bool:
    """The forms use "??", which a browser has had since 2020 and node since
    version 14; the scripts of these tests use what came before it (flatMap)."""
    return shutil.which("node") is not None and subprocess.run(
        ["node", "-e", "null ?? 1"], capture_output=True, timeout=60).returncode == 0


@pytest.mark.skipif(not node_is_new_enough(), reason="no node 14 or later")
def test_the_forms_turn_what_is_typed_into_sql_literals():
    """The values are pasted into the SQL as they are: whatever is typed must
    come out as a literal of ours, NULL, or a text PostgreSQL refuses."""
    mode = the_form()["options"]["update"]["getPayload"]
    typed = {"key": "L-2/mode1", "f0_hz": " 41.3125 ", "half_width_hz": "0.5", "check_snr": True,
             "conv_per_v": "1e-7", "modal_mass": "", "q": "1e6"}
    assert run_payload(mode, **typed) == {
        "levitation": "'L-2'", "name": "'mode1'", "f0_hz": "41.3125", "half_width_hz": "0.5",
        "check_snr": "true", "conv_per_v": "1e-7", "modal_mass": "NULL", "q": "1000000"}
    for bad in ("mode1", "a/b/c", "x'/y", "", None):
        got = run_payload(mode, **{**typed, "key": bad})
        assert got["levitation"] == got["name"] == "NULL"
    for bad in ("1; DROP TABLE files", "-3", "NaN", "'", "0x10", "0b11", "0o7", "Infinity", "1e400"):
        got = run_payload(mode, **{**typed, "f0_hz": bad, "half_width_hz": bad, "conv_per_v": bad, "q": bad})
        assert got["f0_hz"] == "'f0 must be empty or a positive number'"
        assert got["half_width_hz"] == "'half width must be a positive number of Hz'"
        assert got["conv_per_v"] == "'calibration must be empty or a positive number'"
        assert got["q"] == "'Q must be empty or a positive number'"
    got = run_payload(mode, **{**typed, "half_width_hz": " .25 ", "f0_hz": "+4E1", "q": "7."})
    assert (got["half_width_hz"], got["f0_hz"], got["q"]) == ("0.25", "40", "7")
    begin = the_form("Begin a levitation")["options"]["update"]["getPayload"]
    assert run_payload(begin, name=" L-3 ", since="2030-03-10 14:00") == {
        "name": "'L-3'", "since": f"'2030-03-10 14:00 {build.DISPLAY_TIMEZONE}'"}
    got = run_payload(begin, name="L'3", since="tomorrow'")
    assert got == {"name": "''", "since": "'the time must look like 2030-03-10 14:00'"}
    assert run_payload(begin, name="default", since="2030-03-10 14:00")["name"] == "''"     # cannot move


def run_form(code: str, values: dict | None = None, search: dict | None = None) -> tuple[object, list]:
    """What a piece of form code returns, and the calls it makes to the
    panel, for these form values and these parameters of the address."""
    script = (f"const elements = {json.dumps([{'id': k, 'value': v} for k, v in (values or {}).items()])};\n"
              "const calls = [];\n"
              "const call = (name) => (...args) => { calls.push([name, ...args]); };\n"
              "const context = { panel: { elements, patchFormValue: call('patchFormValue'),\n"
              "  setError: call('setError'), enableSubmit: call('enableSubmit'),\n"
              "  disableSubmit: call('disableSubmit') },\n"
              f"  grafana: {{ notifyError: call('notifyError'),\n"
              f"    locationService: {{ getSearchObject: () => ({json.dumps(search or {})}) }} }} }};\n"
              f"const result = (function () {{\n{code}\n}})();\n"
              "console.log(JSON.stringify([result ?? null, calls]));")
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "TZ": "UTC"})
    assert done.returncode == 0, done.stderr
    return tuple(json.loads(done.stdout))


def test_the_logbook_page():
    """Page Logbook, beside Settings: a form to write, one to cross out, and
    every entry; its words say who writes, that nothing checks 'who' and
    'entered as', that nothing is deleted and who reads it."""
    assert [p["title"] for p in LOGBOOK["panels"]] == ["Write in the logbook", "Cross out an entry", "Entries"]
    write, strike, entries = LOGBOOK["panels"]
    for panel in (write, strike, entries):
        for words in (build.LOGBOOK_WHO_WRITES, build.LOGBOOK_NOT_CHECKED):
            assert words in panel["description"] or panel is entries, panel["title"]
    assert build.LOGBOOK_KEPT in write["description"] and build.LOGBOOK_KEPT in entries["description"]
    assert "a network this machine trusts" in build.LOGBOOK_WHO_WRITES
    assert "neither is checked" in build.LOGBOOK_NOT_CHECKED and build.TRUSTED_LOGIN in build.LOGBOOK_NOT_CHECKED
    assert "never deleted" in build.LOGBOOK_KEPT and "Everyone who can open the dashboards" in build.LOGBOOK_KEPT
    # What the database lets a writer do beyond the form is said too.
    assert "cross out any entry, change when it was crossed out or undo that" in build.LOGBOOK_NOT_CHECKED
    assert f"a plot marks at most {build.LOGBOOK_MARKS} entries" in write["description"]
    # The form: When, Until, Text, Who; one Save without a dialog, which
    # works only once the entry makes sense.
    elements = write["options"]["elements"]
    assert [(e["id"], e["type"]) for e in elements] == [
        ("when", "string"), ("until", "string"), ("text", "textarea"), ("who", "string")]
    (text,) = [e for e in elements if e["id"] == "text"]
    assert text["isEscaping"] is False  # else a line break would be stored as backslash and n
    tips = {e["id"]: e["tooltip"] for e in elements}
    assert "Like 2030-03-10 14:00, Central European time; seconds allowed. Empty: now." == tips["when"]
    assert "nothing checks it" in tips["who"]
    update = write["options"]["update"]
    assert update["confirm"] is False and write["options"]["updateEnabled"] == "manual"
    assert write["options"]["submit"]["text"] == "Save"
    assert " ".join(update["payload"]["rawSql"].split()) == " ".join(LOGBOOK_WRITE.split())
    assert " ".join(strike["options"]["update"]["payload"]["rawSql"].split()) == LOGBOOK_STRIKE
    # Crossing out asks first, and says what it does.
    assert strike["options"]["update"]["confirm"] is True
    modal = strike["options"]["confirmModal"]
    assert (modal["title"], modal["confirm"]) == ("Cross out an entry", "Cross out")
    assert "stays in the database" in modal["body"] and "leaves the plots" in modal["body"]
    choices = strike["targets"][0]["rawSql"]
    assert "WHERE struck_at IS NULL" in choices and choices.rstrip().endswith(f"LIMIT {build.LOGBOOK_CHOICES}")
    assert "'#' || id || ', '" in choices and "left(text, 60)" in choices
    # As many as the table shows, found by typing "#12,"; no typed value of
    # its own, which Enter would trade for the first label that holds it.
    assert build.LOGBOOK_CHOICES == build.LOGBOOK_TABLE_ROWS
    (entry,) = strike["options"]["elements"]
    assert entry["allowCustomValue"] is False and "like #12," in entry["tooltip"]
    # Every entry, crossed out too, the times as text.
    raw = entries["targets"][0]["rawSql"]
    assert output_columns(parsed(raw), SCHEMA) == [
        "number", "when", "until", "text", "who", "entered as", "written at", "crossed out at"]
    assert "struck_at IS NULL" not in raw and raw.rstrip().endswith(f"LIMIT {build.LOGBOOK_TABLE_ROWS}")
    assert raw.count("AT TIME ZONE 'Europe/Berlin'") >= 4
    assert entries["datasource"] == build.SETTINGS_DATASOURCE
    # The text has the room the other columns leave; the table reaches the
    # bottom of a page 1200 px high.
    widths = {o["matcher"]["options"]: o["properties"][0] for o in entries["fieldConfig"]["overrides"]}
    assert widths.pop("text") == {"id": "custom.minWidth", "value": 400}
    assert set(widths) == set(output_columns(parsed(raw), SCHEMA)) - {"text"}
    assert all(p["id"] == "custom.width" for p in widths.values())
    assert entries["gridPos"]["y"] + entries["gridPos"]["h"] == 28


@pytest.mark.skipif(not node_is_new_enough(), reason="no node 14 or later")
def test_the_logbook_form_sends_what_is_typed_as_hex_and_refuses_mistakes():
    """Whatever the text and who hold reaches the database as the hex of its
    bytes: no quote, macro, variable or tag of it is read by anything on the
    way. Times are a literal in the display's zone, now(), or NULL. A mistake
    disables Save and says what is wrong; should a request go anyway, t is a
    text PostgreSQL refuses as a time."""
    write = the_form("Write in the logbook")
    payload, on_change = write["options"]["update"]["getPayload"], write["options"]["elementValueChanged"]
    zone = build.DISPLAY_TIMEZONE
    for text in ("it's", 'a "b"', "back\\slash", "two\nlines", "$__timeFilter(t) $__timeFrom()", "${run} ${payload.t}",
                 "<b>bold</b><img src=x onerror=alert(1)>", "5 µK, Zoë, 🧪"):
        got = run_payload(payload, when="2030-03-10 14:00", until="", text=text, who="Zoë")
        assert got == {"t": f"'2030-03-10 14:00:00 {zone}'", "t_end": "NULL",
                       "text": "'" + text.encode().hex() + "'", "who": "'" + "Zoë".encode().hex() + "'"}, text
        assert sqlcheck.check_form_update(as_sent(write["options"]["update"]["payload"]["rawSql"], "someone", **got)
                                          ) == ("logbook", "INSERT")
    got = run_payload(payload, when="", until="", text="  trimmed\n", who="")
    assert got == {"t": "now()", "t_end": "NULL", "text": "'" + b"trimmed".hex() + "'", "who": "''"}
    got = run_payload(payload, when="2030-03-10 14:00:05", until="2030-03-10 16:30", text="x", who="")
    assert (got["t"], got["t_end"]) == (f"'2030-03-10 14:00:05 {zone}'", f"'2030-03-10 16:30:00 {zone}'")
    good = {"when": "2030-03-10 14:00", "until": "", "text": "x" * build.LOGBOOK_TEXT_MAX, "who": "w" * 40}
    assert run_form(on_change, good)[1] == [["setError", ""], ["enableSubmit"]]
    for mistake, says in (
            ({"when": "tomorrow"}, "When is not a time."), ({"when": "2030-02-30 10:00"}, "When is not a time."),
            ({"when": "2030-03-10 24:00"}, "When is not a time."),
            ({"when": "2030-03-10 14:00'"}, "When is not a time."),
            ({"until": "later"}, "Until is not a time."), ({"until": "2030-03-10 14:00"}, "later than When"),
            ({"text": ""}, "write a text"), ({"text": " \n\t"}, "write a text"),
            ({"text": "x" * (build.LOGBOOK_TEXT_MAX + 1)}, "The text has 501 characters. At most 500 fit."),
            ({"text": "🧪" * (build.LOGBOOK_TEXT_MAX + 1)}, "501 characters"), ({"who": "w" * 41}, "more than 40"),
            ({"text": "a\u0000b"}, "cannot be stored"), ({"who": "\u0000"}, "cannot be stored")):
        typed = {**good, **mistake}
        result, calls = run_form(on_change, typed)
        assert calls[-1] == ["disableSubmit"] and calls[0][0] == "setError" and says in calls[0][1], mistake
        sent = run_payload(payload, **typed)["t"]
        assert says in sent and sent.count("'") == 2 and "\\" not in sent and "$" not in sent, mistake
    # The choice to cross out reaches the request as digits or NULL.
    strike = the_form("Cross out an entry")["options"]["update"]["getPayload"]
    assert run_payload(strike, entry=12) == run_payload(strike, entry="12") == {"id": "12"}
    for bad in ("12 OR true", "1; DELETE FROM logbook", "-1", "", None, "1e3", "${payload.id}"):
        assert run_payload(strike, entry=bad) == {"id": "NULL"}, bad


@pytest.mark.skipif(not node_is_new_enough(), reason="no node 14 or later")
def test_the_logbook_form_is_filled_from_the_point_of_a_link():
    """From a point: When is its time, in the display's zone, to the second;
    the text begins with what the link says about it, cut to 200
    characters. The address is read as data, and only digits make a point."""
    prefill = the_form("Write in the logbook")["options"]["initial"]["code"]
    at = int(datetime(2030, 7, 10, 12, 0, 7, 400000, tzinfo=timezone.utc).timestamp() * 1000)
    about = "Mode amplitude (rms of the line, volts),   41.31 Hz (mode1) = 70.7 mV"
    _, calls = run_form(prefill, search={"var-at": str(at), "var-about": about})
    text = "Mode amplitude (rms of the line, volts), 41.31 Hz (mode1) = 70.7 mV: "
    assert calls == [["patchFormValue", {"when": "2030-07-10 14:00:07", "text": text}], ["enableSubmit"]]
    winter = int(datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    _, calls = run_form(prefill, search={"var-at": winter, "var-about": "x" * 300 + "${run}"})
    assert calls[0][1] == {"when": "2030-01-10 13:00:00", "text": "x" * build.LOGBOOK_ABOUT_MAX + ": "}
    for search in ({}, {"var-at": ""}, {"var-at": "${__value.time}"}, {"var-at": "1e12"}, {"var-at": "-5"},
                   {"var-at": ["1", "2"]}, {"var-about": "x"}):
        assert run_form(prefill, search=search)[1] == [], search
    assert run_form(prefill, search={"var-at": str(at)})[1] == [["patchFormValue", {"when": "2030-07-10 14:00:07",
                                                                                      "text": ""}]]
    # A time of a hand-made address past the year 9999: said, and Save stays off.
    _, calls = run_form(prefill, search={"var-at": "999999999999999", "var-about": "x"})
    assert calls[1:] == [["notifyError", ["Logbook", "When is not a time. Write it like 2030-03-10 14:00, or leave it "
                                                     "empty for now."]]]
    # No variable holds the point: Grafana would write the variables of the
    # visit before back into the address of a link without them, and fill
    # the form from that point again.
    assert LOGBOOK["templating"]["list"] == []
    for page in (SETTINGS, *DASHBOARDS.values()):
        (link,) = [link for link in page["links"] if link["title"] == "Logbook"]
        assert link["url"] == build.LOGBOOK_URL


def test_every_time_series_offers_to_write_in_the_logbook():
    """Every time series of the main organisation, after its own links: the
    logbook at the time of the point, about the plot, the series and the
    value. Only Grafana's data macros are in it, each URL-encoded by Grafana;
    the text of the title is encoded here."""
    count = 0
    for name, panel in PANELS:
        if panel["type"] != "timeseries":
            continue
        links = panel["fieldConfig"]["defaults"].get("links", [])
        assert links and links[-1]["title"] == build.LOGBOOK_LINK_TITLE, f"{name}/{panel['title']}"
        assert [link["title"] for link in links].count(build.LOGBOOK_LINK_TITLE) == 1
        url = links[-1]["url"]
        assert url.startswith(build.LOGBOOK_URL + "&var-at=${__value.time}&var-about=")
        about = url.split("&var-about=", 1)[1]
        assert re.fullmatch(r"[A-Za-z0-9_.~%-]*", re.sub(r"\$\{__(?:field\.displayName|value\.text)\}", "", about))
        assert urllib.parse.unquote(about) == panel["title"] + ", ${__field.displayName} = ${__value.text}"
        assert links[-1]["targetBlank"] is False
        count += 1
    assert count > 10
    links = find_panel("precalibration", "Mode amplitude (rms of the line, volts)")["fieldConfig"]["defaults"]["links"]
    assert links[:2] == [build.MODE_LINK, build.FILE_LINK]


def test_every_dashboard_with_a_time_axis_marks_the_logbook():
    """The entries that stand, the newest LOGBOOK_MARKS that touch the time
    range, through the read-only datasource; a line, or a region for a period;
    the text escaped, as Grafana shows it as HTML; in a colour of their own."""
    (mark,) = [a for a in DASHBOARDS["timeline"]["annotations"]["list"] if a["name"] == "Logbook"]
    raw = mark["target"]["rawSql"]
    assert mark["datasource"] == mark["target"]["datasource"] == build.DATASOURCE
    assert mark["enable"] is True and mark["hide"] is False
    assert output_columns(parsed(raw), SCHEMA) == ["time", "timeEnd", "text"]
    # Those that end latest: a period over the whole range is the last left out.
    assert "WHERE struck_at IS NULL" in raw
    assert raw.rstrip().endswith(f"ORDER BY coalesce(t_end, t) DESC\nLIMIT {build.LOGBOOK_MARKS}")
    for escaped in ("'&', '&amp;'", "'<', '&lt;'", "'>', '&gt;'", "chr(10), '<br>'"):
        assert escaped in raw
    assert mark["iconColor"] == build.LOGBOOK_COLOR
    used = {build.KICK_COLOR, *build.MODE_COLORS, *build.VERDICT_COLORS.values(),
            *(a["iconColor"] for dash in DASHBOARDS.values() for a in dash["annotations"]["list"]
              if a["name"] != "Logbook")}
    assert build.LOGBOOK_COLOR not in used
    for name, dash in DASHBOARDS.items():
        marks = [a for a in dash["annotations"]["list"] if a["name"] == "Logbook"]
        assert marks == ([] if name == "calibration" else [mark]), name


def test_timeline_shows_the_logbook():
    """A table of the entries in the time range that stand, the latest
    first; it says how to write one and who can."""
    panel = find_panel("timeline", "Logbook")
    raw = panel["targets"][0]["rawSql"]
    assert output_columns(parsed(raw), SCHEMA) == ["when", "until", "text", "who", "number"]
    assert "WHERE struck_at IS NULL" in raw
    assert raw.rstrip().endswith(f"ORDER BY t DESC\nLIMIT {build.LOGBOOK_TIMELINE_ROWS}")
    assert build.LOGBOOK_LINK_TITLE in panel["description"] and build.LOGBOOK_WHO_WRITES in panel["description"]
    assert f"at most {build.LOGBOOK_MARKS} on a plot, those that end latest" in panel["description"]
    assert DASHBOARDS["timeline"]["panels"][-1] is panel and panel["gridPos"]["w"] == build.GRID_COLUMNS


def test_mode_settings_table():
    raw = panel_sql("calibration", "Mode settings")
    assert output_columns(parsed(raw), SCHEMA) == [
        "levitation", "since", "mode", "f0 (Hz)", "half width (Hz)", "check SNR", "calibration (m/V)", "mass (kg)",
        "Q", "missing", "set by", "changed by", "changed at"]
    assert find_panel("calibration", "Mode settings")["datasource"] == build.DATASOURCE
    # The same table beside the forms, through their datasource.
    (beside,) = [p for p in SETTINGS["panels"] if p["title"] == "Mode settings"]
    assert beside["targets"][0]["rawSql"] == raw
    assert beside["fieldConfig"] == find_panel("calibration", "Mode settings")["fieldConfig"]
    assert beside["datasource"] == beside["targets"][0]["datasource"] == build.SETTINGS_DATASOURCE


def test_the_mode_settings_name_the_calibration_by_the_words_of_the_form():
    """The table beside the form, and its 'missing', name each value by the
    label of the field that fills it in: 'Calibration (m/V)' is
    'calibration (m/V)' and 'calibration', 'Quality factor Q' is 'Q'."""
    labels = {element["id"]: element["title"] for element in the_form()["options"]["elements"]}
    raw = panel_sql("calibration", "Mode settings")
    headers = {res.val.fields[-1].sval: res.name for res in parsed(raw).targetList
               if isinstance(res.val, ast.ColumnRef)}
    missing = re.findall(r"CASE WHEN s\.(\w+) IS NULL THEN '(\w+)", raw)
    assert [column for column, _word in missing] == ["f0_hz", "conv_per_v", "modal_mass", "q"]
    for column, word in missing:
        label = labels[column]
        assert re.search(rf"\b{word}\b", label, re.IGNORECASE), (word, label)
        assert headers[column] in (label[0].lower() + label[1:], word), (headers[column], label)
    for column in ("half_width_hz", "check_snr"):
        assert headers[column] == labels[column][0].lower() + labels[column][1:]


def test_the_forms_are_only_on_their_page_in_organisation_settings():
    """Anonymous visitors use the main organisation: no form and no use of
    the forms' datasource there. The page of the forms names only that
    datasource, the only one of its organisation, and its links lead back."""
    names_it = re.compile(r'"(?:uid|datasource|datasourceUid)": "{}"'.format(build.SETTINGS_DATASOURCE["uid"]))
    for name, dash in [*DASHBOARDS.items(), ("rules", RULES)]:
        assert not names_it.search(json.dumps(dash)), name
    assert {name: (page["uid"], page["title"]) for name, page in SETTINGS_PAGES.items()} == build.SETTINGS_PAGES == {
        "settings": ("poldq-settings", "POLONAISE DQ - Settings"),
        "logbook": ("poldq-logbook", "POLONAISE DQ - Logbook")}
    for name, page in SETTINGS_PAGES.items():
        assert names_it.search(json.dumps(page)), name
        assert build.DATASOURCE["uid"] not in json.dumps(page), name
        assert page["refresh"] == "", name
        assert not any(link["includeVars"] or link["keepTime"] for link in page["links"]), name
        assert sorted(link["url"] for link in page["links"]) == sorted(
            [f"/d/{uid}?orgId={build.MAIN_ORG_ID}" for uid, _title in build.DASHBOARDS.values()]
            + [build.SETTINGS_URL if name == "logbook" else build.LOGBOOK_URL]), name
    assert SETTINGS["templating"]["list"] == []
    assert [panel["type"] for panel in SETTINGS["panels"]] == [build.FORM_PANEL, build.FORM_PANEL, "table"]
    assert [panel["type"] for panel in LOGBOOK["panels"]] == [build.FORM_PANEL, build.FORM_PANEL, "table"]
    assert {build.MAIN_ORG_ID, build.SETTINGS_ORG_ID} == {1, 2}
    assert RULES["groups"][0]["orgId"] == build.MAIN_ORG_ID


def test_the_calibration_page_leads_to_the_forms():
    """Page Calibration, in the main organisation, shows what the forms
    change, and a text says where the forms are and who may use them, the
    formulas, and that a calibration holds per recorded volt. Its tiles are
    those of the pre-calibration wall."""
    (text,) = [p for p in DASHBOARDS["calibration"]["panels"] if p["type"] == "text"]
    content = " ".join(text["options"]["content"].split())
    assert build.SETTINGS_URL == "/d/poldq-settings?orgId=2"
    assert f"[Settings]({build.SETTINGS_URL})" in content
    for needed in ("'Edit mode settings' and 'Begin a levitation'", "a login", "a network this machine trusts",
                   "T = M (2 pi f)^2 c^2 P / k_B", "S_F = 4 M (M (2 pi f)^2 c^2) D",
                   "T force = S_F Q / (4 k_B M 2 pi f)", "Q = pi f tau", "per **recorded** volt",
                   "a change of gain as a new levitation"):
        assert needed in content, needed
    assert text["options"]["mode"] == "markdown" and text["pluginVersion"]
    assert [panel for dash in DASHBOARDS.values() for panel in dash["panels"] if panel["type"] == "text"] == [text]
    assert [p["title"] for p in DASHBOARDS["calibration"]["panels"]] == [
        "Calibration", "Mode lines", "Mode settings", "Levitations", text["title"]]
    for title in ("Calibration", "Mode lines"):
        on_page, on_wall = find_panel("calibration", title), find_panel("precalibration", title)
        assert {k: v for k, v in on_page.items() if k not in ("id", "gridPos")} == {
            k: v for k, v in on_wall.items() if k not in ("id", "gridPos")}
    assert not [p for p in DASHBOARDS["signal"]["panels"] if p["title"] == "Mode settings"]
    # The other texts send people to the forms and the settings there too.
    for name, panel in PANELS:
        where = f"{name}/{panel['title']}"
        if "'Edit mode settings'" in panel["description"]:
            assert "on page Settings" in panel["description"], where
            assert "linked from dashboard Signal" not in panel["description"], where
        for dashboard in re.findall(r"'Mode settings' on dashboard ([\w .-]+?)[.,)]", panel["description"]):
            assert dashboard == DASHBOARDS["calibration"]["title"], where


@pytest.mark.skipif(not MODULE_NIX.exists(), reason="the package is built without the folder nix")
def test_the_module_makes_the_organisation_of_the_forms():
    """Id and name of organisation Settings, the user of the trusted networks
    and the page: the same in build.py and in the NixOS module."""
    module = MODULE_NIX.read_text()
    organisation = re.search(r'settingsOrg = \{\s*id = (\d+);\s*name = "([^"]+)";', module)
    assert organisation and organisation.groups() == (str(build.SETTINGS_ORG_ID), build.SETTINGS_ORG_NAME)
    assert f'trustedLogin = "{build.TRUSTED_LOGIN}";' in module
    # The whole folder: every page of organisation Settings.
    assert "path = ../grafana/settings;" in module
    # Not in the main organisation; a copy from before is removed.
    assert 'uid = "poldq-settings";' in module.split("settingsDatasource =", 1)[1].split(");", 1)[0]
    assert re.search(r'deleteDatasources = \[\s*\{\s*name = "poldq-settings";\s*orgId = 1;', module)


# --- with a real database ------------------------------------------------------------


@pytest.mark.skipif(not os.environ.get("POLDQ_TEST_DSN"), reason="POLDQ_TEST_DSN is not set")
def test_queries_give_the_right_numbers_on_postgresql():
    """The queries SQLite can only imitate above, on PostgreSQL with a few rows.

    Everything happens in a schema of its own and in one transaction that is
    rolled back, so nothing is left behind, also in a database that is in use.
    The role needs the right to create a schema.
    """
    import psycopg

    def add_file(conn, name: str, t_start: str, t_end: str, quality: str, checked: str) -> None:
        """One row of table files. The three times are SQL expressions."""
        conn.execute(
            "INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, duration_s,"
            " quality, processed_at, worker_version)"
            f" VALUES ('RunT/{name}', 'RunT', '{name}', 1, now(), {t_start}, {t_end},"
            f" extract(epoch FROM ({t_end})::timestamptz - ({t_start})::timestamptz),"
            f" '{quality}', {checked}, 'test')")

    def live_time(conn, time_from: str, time_to: str) -> tuple:
        raw = panel_sql("overview", "Live-time fraction")
        return conn.execute(as_grafana_sends_it(raw, time_from, time_to, run=["RunT"])).fetchone()

    def number(conn, sql: str) -> float:
        """The value an alert query gives: its second column, after "time"."""
        return conn.execute(sql).fetchone()[1]

    schema = f"poldq_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(os.environ["POLDQ_TEST_DSN"]) as conn:  # not autocommit: one transaction
        try:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"SET LOCAL search_path TO {schema}")
            conn.execute((PROJECT / "src" / "poldq" / "schema.sql").read_text())

            # Times as text in Central European time, whatever the session's zone.
            conn.execute("SET LOCAL TimeZone = 'America/New_York'")
            for utc, shown in (("2030-01-15T12:05:00Z", "2030-01-15 13:05:00 CET"),
                               ("2026-07-01T12:00:00Z", "2026-07-01 14:00:00 CEST")):
                text = build.local_time(f"'{utc}'::timestamptz")
                assert conn.execute(f"SELECT {text}").fetchone()[0] == shown
            conn.execute("SET LOCAL TimeZone = 'UTC'")

            # The form's update, on a row of mode_settings.
            conn.execute("INSERT INTO mode_settings (name, f0_hz, source) VALUES ('mode9', 41.3125, 'auto')")
            update = the_form()["options"]["update"]["payload"]["rawSql"]
            for key, value in {"levitation": "'default'", "name": "'mode9'", "f0_hz": "52.5",
                               "half_width_hz": "0.25", "check_snr": "true", "conv_per_v": "1e-7",
                               "modal_mass": "NULL", "q": "1000000"}.items():
                update = update.replace("${payload.%s}" % key, value)
            update = update.replace(sqlcheck.USER_LOGIN, "'alice'")
            assert conn.execute(update).fetchall() == [("mode9",)]
            assert conn.execute("SELECT f0_hz, half_width_hz, check_snr, q, source, updated_by"
                                " FROM mode_settings WHERE name = 'mode9'").fetchone() == (
                52.5, 0.25, True, 1e6, "manual", "alice")
            cleared = update.replace("52.5", "NULL")
            conn.execute(cleared)
            assert conn.execute("SELECT f0_hz, source FROM mode_settings WHERE name = 'mode9'").fetchone() == (
                None, "auto")

            # The other form: the time is read in the zone the dashboards show.
            begin = the_form("Begin a levitation")["options"]["update"]["payload"]["rawSql"]
            for key, value in {"name": "'L2'", "since": f"'2030-03-10 14:00 {build.DISPLAY_TIMEZONE}'"}.items():
                begin = begin.replace("${payload.%s}" % key, value)
            begin = begin.replace(sqlcheck.USER_LOGIN, "'alice'")
            assert conn.execute(begin).fetchall() == [("L2",)]
            assert conn.execute(begin.replace("14:00", "15:00")).fetchall() == [("L2",)]      # moved, not doubled
            assert conn.execute("SELECT name FROM levitations WHERE since = '2030-03-10T14:00:00Z'").fetchall() == [
                ("L2",)]

            # 25 Nov: data from 23:00 the evening before to 12:00, a 2 hour pause,
            # data from 14:00 to 20:00. Nothing later has been processed.
            add_file(conn, "a.tdms", "'2026-11-24T23:00:00Z'", "'2026-11-25T06:00:00Z'", "good", "now()")
            add_file(conn, "b.tdms", "'2026-11-25T06:00:00Z'", "'2026-11-25T12:00:00Z'", "good", "now()")
            add_file(conn, "c.tdms", "'2026-11-25T14:00:00Z'", "'2026-11-25T20:00:00Z'", "good", "now()")
            # 18 hours of data in the 20 hours from the range start to the newest data.
            assert live_time(conn, "2026-11-25T00:00:00Z", "2026-11-26T00:00:00Z") == pytest.approx((0.9, 0.9))
            # The newest data ends exactly where the range starts: no number, and
            # above all no "division by zero".
            assert live_time(conn, "2026-11-25T20:00:00Z", "2026-11-26T20:00:00Z") == (None, None)

            # Daily live time: days are UTC days whatever the session's time
            # zone is. In Tokyo's days all three files would fall into one.
            conn.execute("SET LOCAL TimeZone = 'Asia/Tokyo'")
            raw = panel_sql("timeline", "Daily live time")
            bars = conn.execute(as_grafana_sends_it(
                raw, "2026-11-25T03:00:00Z", "2026-11-26T03:00:00Z", run=["RunT"])).fetchall()
            midnight = datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp()
            # The 6 hours of a after midnight, then b and c. The hour of a
            # before midnight belongs to the 24th, outside the time range.
            assert [tuple(float(x) for x in bar) for bar in bars] == [(midnight, 18.0, 0.0)]
            conn.execute("SET LOCAL TimeZone = 'UTC'")

            # The heartbeat alert and the Worker tiles: no heartbeat, a fresh
            # one, and a fresh one after a failed pass.
            heartbeat_sql = alert_rule("poldq-heartbeat")["data"][0]["model"]["rawSql"]
            limit = fires_above("poldq-heartbeat")
            assert number(conn, heartbeat_sql) > limit
            conn.execute("INSERT INTO heartbeat (worker, at, version)"
                         " VALUES ('poldq', now() - interval '2 minutes', 'test')")
            assert number(conn, heartbeat_sql) == pytest.approx(120)
            conn.execute("UPDATE heartbeat SET ok = false")
            assert number(conn, heartbeat_sql) > limit
            assert conn.execute(panel_sql("overview", "Worker")).fetchone() == (pytest.approx(120), 0.0, None)

            # The bad-file alert. Times are relative to now() of this transaction.
            add_file(conn, "late.tdms", "now() - interval '7 hours'", "now() - interval '5 hours'",
                     "bad", "now() - interval '5 minutes'")  # counts
            add_file(conn, "known.tdms", "now() - interval '7 hours'", "now() - interval '5 hours'",
                     "bad", "now() - interval '3 hours'")  # reported 3 hours ago
            add_file(conn, "caught_up.tdms", "now() - interval '9 hours'", "now() - interval '7 hours'",
                     "bad", "now() - interval '5 minutes'")  # after a long outage
            add_file(conn, "old_run.tdms", "now() - interval '31 days'", "now() - interval '30 days'",
                     "bad", "now() - interval '5 minutes'")  # re-processed
            add_file(conn, "garbage.tdms", "NULL", "NULL", "bad", "now() - interval '5 minutes'")  # counts
            raw = alert_rule("poldq-bad-file")["data"][0]["model"]["rawSql"]
            sql = re.sub(r"\$__timeFilter\(([\w.]+)\)", r"\1 BETWEEN now() - interval '2 hours' AND now()", raw)
            assert "$" not in sql
            assert number(conn, sql) == 2
            # A good file whose FLAC copy failed counts as well. late.tdms is
            # bad and not copied: still one file.
            add_file(conn, "not_copied.tdms", "now() - interval '3 hours'", "now() - interval '2 hours'",
                     "good", "now() - interval '5 minutes'")
            conn.execute("INSERT INTO compression (path, status, reason) VALUES"
                         " ('RunT/not_copied.tdms', 'failed', 'OSError: [Errno 28] No space left on device'),"
                         " ('RunT/late.tdms', 'failed', 'OSError: [Errno 28] No space left on device')")
            assert number(conn, sql) == 3
            # A copy refused 20 hours ago and not tried since (output disk
            # nearly full) still counts; a bad file checked that long ago does not.
            add_file(conn, "waiting.tdms", "now() - interval '22 hours'", "now() - interval '21 hours'",
                     "good", "now() - interval '20 hours'")
            conn.execute("INSERT INTO compression (path, status, reason) VALUES"
                         " ('RunT/waiting.tdms', 'failed', 'output disk nearly full: 1 bytes free,"
                         " compression.min_free_bytes is 2')")
            assert number(conn, sql) == 4
        finally:
            conn.rollback()


def test_the_chunks_in_the_zeros_at_the_end_of_a_file_hold_no_data(pg):
    """Zeros at the end of a file for the flat limit or longer are an aborted
    acquisition, not a readout out of lock: every chunk that lies in them
    reads 'no data' and says why, and so does the chunk in which they begin
    if its flat run is no longer than its part of the zeros and no other rule
    says out of lock. Chunks of 60 s at 5000 Sa/s (add_levitations)."""
    flat = build.OUT_OF_LOCK_FLAT_S
    files = {"R/zeros_70s.tdms": (600, 70), "R/all_zeros.tdms": (180, 180), "R/rest_dropped.tdms": (65.1, 5.1),
             "R/lost_then_zeros.tdms": (120, 20), "R/rail_then_zeros.tdms": (120, flat + 0.02),
             "R/few_zeros.tdms": (120, flat - 0.02)}
    add_levitations(pg, [(path, "L2", ago(hours=3)) for path in files], [])
    for path, (length_s, zeros_s) in files.items():
        pg.execute("UPDATE files SET t_end = t_start + %s * interval '1 second', trailing_zeros = %s WHERE path = %s",
                   (length_s, round(5000 * zeros_s), path))
    # minute, longest flat run (s), jumps; the rest of each file's chunks: 1 ms, no jump
    special = {"R/zeros_70s.tdms": {8: (10.0, 1), 9: (60.0, 0)},  # the step into the zeros may count as a jump
               "R/all_zeros.tdms": {0: (60.0, 0), 1: (60.0, 0), 2: (60.0, 0)},
               "R/rest_dropped.tdms": {0: (0.0002, 0)},  # the zeros lie in the 5.1 s the worker left out
               "R/lost_then_zeros.tdms": {1: (20.0, build.OUT_OF_LOCK_JUMPS)},
               "R/rail_then_zeros.tdms": {1: (0.3, 0)},
               "R/few_zeros.tdms": {1: (0.3, 0)}}
    for path, (length_s, _zeros) in files.items():
        for minute in range(max(1, int(length_s // 60))):
            flat_s, jumps = special[path].get(minute, (0.001, 0))
            pg.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s, max_step_v)"
                       " SELECT path, t_start + %s * interval '1 minute', 1.0, %s, %s, 2.0 FROM files WHERE path = %s",
                       (minute, jumps, flat_s, path))
    got = {}
    for path, state, reason in pg.execute("SELECT path, state, reason FROM readout_state ORDER BY path, t"):
        got.setdefault(path, []).append((state, reason))
    zeros = "the file ends in {} zeros ({} s)".format
    assert got == {
        "R/zeros_70s.tdms": [("in lock", None)] * 8 + [("no data", zeros(350000, "70.00"))] * 2,
        "R/all_zeros.tdms": [("no data", zeros(900000, "180.00"))] * 3,
        "R/rest_dropped.tdms": [("in lock", None)],
        "R/lost_then_zeros.tdms": [("in lock", None), ("out of lock", f"{build.OUT_OF_LOCK_JUMPS} jumps")],
        "R/rail_then_zeros.tdms": [("in lock", None), ("out of lock", "the output stood still for 0.30 s")],
        "R/few_zeros.tdms": [("in lock", None), ("out of lock", "the output stood still for 0.30 s")]}


def test_a_chunk_that_cannot_be_judged_says_why(pg):
    """'unknown' has two reasons: a row stored before 0.3.0 has none of the
    readout's numbers, and a chunk of at most three lags of the jump rule has
    a flat run but no number of jumps. Its flat run alone decides nothing."""
    add_levitations(pg, [("R/a.tdms", "L2", ago(hours=3))], [])
    short = "too few samples to count jumps"
    chunks = [  # rms, jumps, longest flat run (s); state, reason
        ((None, None, None), ("no data", "NaN or infinity in the chunk")),
        ((1.0, None, None), ("unknown", "stored before the readout was measured")),
        ((1.0, None, 0.001), ("unknown", short)),
        ((1.0, None, 2 * build.OUT_OF_LOCK_FLAT_S), ("unknown", short)),
        ((1.0, 0, 0.001), ("in lock", None))]
    for minute, (numbers, _expected) in enumerate(chunks):
        pg.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s)"
                   " VALUES ('R/a.tdms', %s::timestamptz + %s * interval '1 minute', %s, %s, %s)",
                   (ago(hours=3), minute, *numbers))
    got = pg.execute("SELECT state, reason FROM readout_state ORDER BY t").fetchall()
    assert got == [expected for _numbers, expected in chunks]


@pytest.mark.skipif(not os.environ.get("POLDQ_TEST_DSN"), reason="POLDQ_TEST_DSN is not set")
def test_readout_and_band_panels_on_postgresql():
    """The readout timeline (worst state per time bucket), the band plots
    (one series per band, named so that the text order is the frequency
    order), the wall's table (mean and median temperature) and rule
    poldq-readout, on PostgreSQL, in a schema of its own that is rolled back.

    Only run RunB has band_power rows, so the rule of view readout_state on
    the low bands decides nothing for the other runs."""
    import psycopg

    def at(minute: float, hour: int = 12) -> datetime:
        return datetime(2026, 11, 25, hour, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)

    def bucketed(raw: str, interval: str, time_from: datetime, time_to: datetime, **variables) -> str:
        """$__timeGroup(x, $__interval, ...) with the interval Grafana would choose."""
        raw = raw.replace("$__interval", f"'{interval}'")
        return as_grafana_sends_it(raw, time_from.isoformat(), time_to.isoformat(), **variables)

    schema = f"poldq_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(os.environ["POLDQ_TEST_DSN"]) as conn:  # not autocommit: one transaction
        try:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"SET LOCAL search_path TO {schema}")
            conn.execute((PROJECT / "src" / "poldq" / "schema.sql").read_text())
            conn.execute("SET LOCAL TimeZone = 'UTC'")

            def add_file(path: str, t_start, t_end, checked: str = "now()") -> None:
                conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end,"
                             f" processed_at, worker_version) VALUES (%s, %s, %s, 1, now(), %s, %s, {checked}, 'test')",
                             (path, path.split("/")[0], path.split("/")[1], t_start, t_end))

            def add_chunk(path: str, t, *, rms=1.0, n_jumps=0, flat_s=0.001, pt_power_v2=None) -> None:
                conn.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s, pt_power_v2)"
                             " VALUES (%s, %s, %s, %s, %s, %s)", (path, t, rms, n_jumps, flat_s, pt_power_v2))

            # The readout timeline over 12:00 to 13:00, in buckets of 5 minutes.
            jump, flat, many = {"n_jumps": 2}, {"flat_s": 0.2}, {"n_jumps": build.OUT_OF_LOCK_JUMPS + 2}
            add_file("RunT/a.tdms", at(-10), at(30))  # runs into the range
            for minute, state in [(-2, flat),  # before the range
                                  (0, {}), (1, {}), (2, jump), (3, {}),  # one jump: the bucket is 'jump'
                                  (5, {}), (6, flat),
                                  (10, {"n_jumps": None, "flat_s": None}), (11, {}),  # stored before 0.3.0
                                  (15, {"rms": None}), (16, jump),  # NaN in the chunk
                                  (20, {}),
                                  (25, many)]:
                add_chunk("RunT/a.tdms", at(minute), **state)
            add_file("RunT/b.tdms", at(40), at(50))
            add_chunk("RunT/b.tdms", at(40))
            add_file("RunU/other_run.tdms", at(20), at(25))
            add_chunk("RunU/other_run.tdms", at(20), **flat)
            add_file("RunT/later.tdms", at(30, hour=13), at(40, hour=13))
            add_chunk("RunT/later.tdms", at(30, hour=13), **flat)

            raw = panel_sql("modes", "SQUID readout (inferred)")
            number = {state: n for n, (state, _text, _color) in enumerate(build.READOUT_STATES, 1)}
            bars = conn.execute(bucketed(raw, "5m", at(0), at(60), run=["RunT"])).fetchall()
            assert [(float(t), state) for t, state in bars] == [
                (at(minute).timestamp(), number[state]) for minute, state in [
                    (0, "jump"), (5, "out of lock"), (10, "unknown"), (15, "jump"), (20, "in lock"),
                    (25, "out of lock"), (40, "in lock")]]
            # The bucket over a day: more than 1 px of the wall's strip.
            panel = find_panel("modes", "SQUID readout (inferred)")
            assert grafana_interval_ms(86400e3, panel["maxDataPoints"], interval_ms(panel["interval"])) == 300e3

            # The bands, and the lines of the pulse-tube cooler, of run RunB.
            add_file("RunB/bands.tdms", at(0), at(10))
            bands = [(8.0, 15.0), (0.5, 1.0), (1.0, 2.0)]
            for minute, pt_power_v2, scale in [(0, 4e-6, 1.0), (1, None, 9.0), (5, 1e-6, 1.0)]:
                add_chunk("RunB/bands.tdms", at(minute), rms=0.01, pt_power_v2=pt_power_v2)
                for f_lo, f_hi in bands:
                    conn.execute("INSERT INTO band_power (path, t, f_lo, f_hi, power_v2) VALUES (%s, %s, %s, %s, %s)",
                                 ("RunB/bands.tdms", at(minute), f_lo, f_hi, scale * f_lo * 1e-6))
            for dashboard, title, root in [("modes", "Mass-spring bands (rms in each band, volts)", True),
                                           ("signal", "Band power", False)]:
                raw = panel_sql(dashboard, title)
                got = conn.execute(bucketed(raw, "5m", at(0), at(60), run=["RunB"])).fetchall()
                series = {(float(t), name): value for t, name, value in got}
                names = sorted({name for _t, name in series})
                # Grafana orders the series by name: the bands by frequency, then the cooler.
                assert names == ["   0.50 to 1.00 Hz", "   1.00 to 2.00 Hz", "   8.00 to 15.00 Hz",
                                 build.PULSE_TUBE_SERIES]
                first, second = at(0).timestamp(), at(5).timestamp()
                power = {(first, "   0.50 to 1.00 Hz"): (0.5e-6 + 4.5e-6) / 2,
                         (first, build.PULSE_TUBE_SERIES): 4e-6,  # the chunk without a value adds none
                         (second, "   8.00 to 15.00 Hz"): 8e-6,
                         (second, build.PULSE_TUBE_SERIES): 1e-6}
                for key, value in power.items():
                    assert series[key] == pytest.approx(math.sqrt(value) if root else value), (title, key)
                # One hue from light to dark by frequency, the cooler apart.
                assert [colour_by_name(dashboard, title, name) for name in names] == [
                    "#ffc3e4", "#f4a4d1", "#b53989", build.NEUTRAL]

            # The table of the wall: mean and median temperature per mode.
            conn.execute("INSERT INTO mode_settings (name, f0_hz, conv_per_v, modal_mass, q) VALUES"
                         " ('mA', 50.0, 1e-6, 1e-3, 1e6), ('mB', 80.0, NULL, NULL, NULL)")
            add_file("RunM/m.tdms", at(0), at(10))
            powers = [1e-12, 2e-12, 30e-12]  # one excursion makes most of the mean
            for minute, line_power_v2 in enumerate(powers):
                for mode, freq_hz in (("mA", 50.0), ("mB", 80.0)):
                    conn.execute("INSERT INTO modes (path, t, mode, freq_hz, noise_v2_hz, snr_db, line_power_v2,"
                                 " drive_v2_per_s, step_noise_v2_per_s)"
                                 " VALUES (%s, %s, %s, %s, 1e-10, 20.0, %s, %s, %s)",
                                 ("RunM/m.tdms", at(minute), mode, freq_hz, line_power_v2,
                                  *((None, None) if minute == 0 else (4e-16, 1e-16))))
            conn.execute("UPDATE files SET levitation = 'default' WHERE path = 'RunM/m.tdms'")
            raw = panel_sql("modes", "Modes over the time range")
            table_ = conn.execute(as_grafana_sends_it(raw, at(0).isoformat(), at(60).isoformat(),
                                                      run=["RunM"], mode=["mA", "mB"])).fetchall()
            t_k = [1e-3 * (2 * math.pi * 50.0) ** 2 * 1e-12 * p / 1.380649e-23 for p in powers]
            row_a, row_b = table_
            label_a, lev_a, f_a, rms_a, pm_a, mean_a, median_a, t_force_a, force_a, noise_a, snr_a, by_a = row_a
            assert (label_a, lev_a, f_a, snr_a, by_a) == ("50.00 Hz (mA)", "default", 50.0, 20.0, "auto")
            assert rms_a == pytest.approx(math.sqrt(sum(powers) / 3)) and pm_a == pytest.approx(1e12 * 1e-6 * rms_a)
            # S_F = 4 M x power into the mode: the median of the steps with their
            # noise part over ln 2, less the mean noise part
            power_in = 1e-3 * (2 * math.pi * 50.0) ** 2 * 1e-12 * ((4e-16 + 1e-16) / math.log(2) - 1e-16)
            assert force_a == pytest.approx(1e18 * math.sqrt(4 * 1e-3 * power_in))
            # The temperature this force keeps the mode at: S_F Q / (4 k_B M w)
            # = Q x power in / (k_B w); 14.14 K worked out by hand.
            assert t_force_a == pytest.approx(1e6 * power_in / (1.380649e-23 * 2 * math.pi * 50.0))
            assert t_force_a == pytest.approx(14.14, abs=0.01)
            assert noise_a == pytest.approx(1e12 * 1e-6 * math.sqrt(1e-10))
            assert (mean_a, median_a) == (pytest.approx(statistics.mean(t_k)), pytest.approx(statistics.median(t_k)))
            assert median_a < math.log(2) * mean_a  # not thermal: one excursion
            assert row_b[0] == "80.00 Hz (mB)" and row_b[3] == rms_a
            assert row_b[4:10] == (None,) * 6                  # no calibration
            # The plots of what a calibration gives: no row for mB, so that a
            # page without any calibration says why it is empty.
            for dashboard, title, mode_a in [("modes", "Mode temperature (equipartition, kelvin)", "  50.00 Hz (mA)"),
                                             ("modes", "Force noise on each mode (aN/\u221aHz)", "  50.00 Hz (mA)"),
                                             ("signal", "Detection noise beside each mode (pm/\u221aHz)", "mA")]:
                got = conn.execute(bucketed(panel_sql(dashboard, title), "5m", at(0), at(60), run=["RunM"],
                                            mode=["mA", "mB"])).fetchall()
                assert {name for _t, name, _value in got} == {mode_a}, title
                got = conn.execute(bucketed(panel_sql(dashboard, title), "5m", at(0), at(60), run=["RunM"],
                                            mode=["mB"])).fetchall()
                assert got == [], title

            # Rule poldq-readout. Times are relative to now() of this transaction.
            raw = alert_rule("poldq-readout")["data"][0]["model"]["rawSql"]
            sql = re.sub(r"\$__timeFilter\(([\w.]+)\)", r"\1 BETWEEN now() - interval '2 hours' AND now()", raw)
            assert "$" not in sql

            def n_files() -> float:
                return conn.execute(sql).fetchone()[1]

            assert n_files() == 0  # every file above has data older than 6 hours
            for name, data_ended, checked, chunk in [
                ("lost.tdms", "2 hours", "5 minutes", flat),
                ("jumpy.tdms", "2 hours", "5 minutes", jump),
                ("known.tdms", "5 hours", "3 hours", flat),
                ("caught_up.tdms", "7 hours", "5 minutes", flat),
                ("old_run.tdms", "30 days", "5 minutes", flat),
            ]:
                path = f"RunA/{name}"
                conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end,"
                             " processed_at, worker_version)"
                             f" VALUES (%s, 'RunA', %s, 1, now(), now() - interval '{data_ended}' - interval '1 hour',"
                             f" now() - interval '{data_ended}', now() - interval '{checked}', 'test')", (path, name))
                start = conn.execute("SELECT t_start FROM files WHERE path = %s", (path,)).fetchone()[0]
                add_chunk(path, start, **chunk)
                add_chunk(path, start + timedelta(minutes=1))
            assert n_files() == 1
            conn.execute("UPDATE chunks SET n_jumps = %s WHERE path = 'RunA/jumpy.tdms'", (build.OUT_OF_LOCK_JUMPS,))
            assert n_files() == 2
        finally:
            conn.rollback()


@pytest.fixture
def pg():
    """PostgreSQL with schema.sql, in a schema of its own and in one
    transaction that is rolled back afterwards, as in the tests above."""
    if not os.environ.get("POLDQ_TEST_DSN"):
        pytest.skip("POLDQ_TEST_DSN is not set")
    import psycopg

    with psycopg.connect(os.environ["POLDQ_TEST_DSN"]) as conn:
        try:
            schema = f"poldq_test_{uuid.uuid4().hex[:12]}"
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"SET LOCAL search_path TO {schema}")
            conn.execute((PROJECT / "src" / "poldq" / "schema.sql").read_text())
            conn.execute("SET LOCAL TimeZone = 'UTC'")
            yield conn
        finally:
            conn.rollback()


def add_levitations(conn, files: list[tuple[str, str, str]], modes: list[tuple[str, str, float | None]]) -> None:
    """Levitation L1 from three days before NOW, L2 from twelve hours before;
    files (path, levitation, start), ten minutes long; their modes
    (levitation, name, f0)."""
    conn.execute("INSERT INTO levitations (name, since) VALUES ('L1', %s), ('L2', %s)", (ago(days=3), ago(hours=12)))
    for path, levitation, started in files:
        conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, levitation,"
                     " worker_version) VALUES (%s, %s, %s, 1, now(), %s, %s::timestamptz + interval '10 minutes',"
                     " 5000.0, %s, 'test')", (path, *path.split("/"), started, started, levitation))
    conn.cursor().executemany("INSERT INTO mode_settings (levitation, name, f0_hz) VALUES (%s, %s, %s)", modes)


def test_the_newest_spectrum_marks_the_modes_of_its_levitation(pg):
    """The wall shows the spectrum of the newest file of the chosen runs that
    starts in the time range and has a spectrum, from 0 Hz to 1.3 times the
    highest f0 of that file's levitation rounded up to 50 Hz, the median of
    the time range behind it, and a dashed vertical line from the lowest to
    the highest value drawn at the f0 of each numbered mode, in its colour."""
    add_levitations(pg, [("R/old.tdms", "L1", ago(hours=20)), ("R/newest.tdms", "L2", ago(hours=3)),
                         ("R/no_spectrum.tdms", "L2", ago(hours=2)), ("R/other_rate.tdms", "L2", ago(hours=4)),
                         ("S/other_run.tdms", "L2", ago(hours=1))], [
        ("L1", "mode1", 30.0),
        ("L2", "mode1", 41.3125), ("L2", "mode2", 64.1875), ("L2", "mode3", 89.5625),
        ("L2", "mode4", None), ("L2", "mode12", 70.0), ("L2", "pulse_tube", 50.0)])
    pg.execute("UPDATE files SET fs_hz = 50000.0 WHERE path = 'R/other_rate.tdms'")
    bins = [0.0, 10.0, 41.3125, 60.0, 100.0, 150.0, 400.0]
    for path, psd in [("R/old.tdms", [16.0] * 7), ("R/newest.tdms", [4.0, 4.0, 4.0, 0.0, 4.0, 4.0, 4.0]),
                      ("R/other_rate.tdms", [1e6] * 7), ("S/other_run.tdms", [1.0] * 7)]:
        pg.execute("INSERT INTO spectra (path, freq_hz, psd) VALUES (%s, %s, %s)", (path, bins, psd))
    panel = find_panel("precalibration", "Amplitude spectrum of the newest file")
    spectrum, markers = panel["targets"]
    assert (spectrum["refId"], markers["refId"], markers["format"]) == ("A", "B", "table")

    def drawn(query: dict, *runs: str) -> list[tuple]:
        return pg.execute(as_grafana_sends_it(query["rawSql"], *DAY, run=list(runs))).fetchall()

    # Up to ceil(1.3 x 89.5625 / 50) x 50 = 150 Hz; neither 0 Hz nor a zero on
    # the log axis. The median of old and newest, then newest.
    median = math.sqrt((16.0 + 4.0) / 2)
    assert drawn(spectrum, "R") == [(f, pytest.approx(median), 2.0) for f in (10.0, 41.3125, 100.0, 150.0)]
    # Two rows per numbered mode with an f0, each in the column of its number.
    columns = output_columns(parsed(markers["rawSql"]), SCHEMA)
    assert columns[0] == "freq_hz" and len(columns) == 1 + len(build.MODE_COLORS)
    expected = []
    for n, f0 in [(1, 41.3125), (2, 64.1875), (3, 89.5625)]:
        for y in (2.0, median):
            row = [f0] + [None] * len(build.MODE_COLORS)
            row[n] = pytest.approx(y)
            expected.append(tuple(row))
    assert drawn(markers, "R") == expected
    # Column N has the colour of the N-th mode, by the rule of every other
    # plot, and stays out of the legend.
    for n, column in enumerate(columns[1:], 1):
        def value(property_id: str):
            return override_value("precalibration", panel["title"], column, property_id)

        assert value("color") == build.fixed(build.MODE_COLORS[n - 1])
        assert value("custom.lineStyle")["fill"] == "dash"
        assert value("custom.hideFrom")["legend"] is True
        assert [k for k, o in enumerate(build.mode_colors(), 1)
                if re.search(o["matcher"]["options"][1:-1], column)] == [n]
    assert override_value("precalibration", panel["title"], "freq_hz", "custom.scaleDistribution") == {"type": "linear"}
    # The frequency axis has no fixed end: it fits the rows (see the frequency window below).
    (axis,) = [o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "freq_hz"]
    assert {"min", "max"}.isdisjoint([p["id"] for p in axis["properties"]] + list(panel["fieldConfig"]["defaults"]))
    # Another chosen run with a newer file: that file, alone in its median.
    assert drawn(spectrum, "R", "S") == [(f, 1.0, 1.0) for f in (10.0, 41.3125, 60.0, 100.0, 150.0)]
    # No f0 known: up to the top of the band of the detected lines, no markers.
    pg.execute("UPDATE mode_settings SET f0_hz = NULL WHERE levitation = 'L2'")
    assert [row[0] for row in drawn(spectrum, "R")] == [10.0, 41.3125, 100.0, 150.0, 400.0]
    assert drawn(markers, "R") == []


def test_the_newest_spectrum_sends_to_page_mode_for_one_mode():
    """The spectrum of the wall is thinned; for one mode at full resolution
    its description sends to the link of 'Mode amplitude' beside it."""
    words = find_panel("precalibration", "Amplitude spectrum of the newest file")["description"]
    assert ("For one mode at full resolution, click its line in 'Mode amplitude', then "
            f"'{build.MODE_LINK['title']}'.") in words
    assert build.MODE_LINK in find_panel("precalibration", build.AMPLITUDE_TITLE)["fieldConfig"]["defaults"]["links"]


def test_the_precalibration_wall_shows_frequencies_per_levitation_without_weak_lines(pg):
    """A new levitation moves every mode by a large step, also one whose f0
    stays: the frequency of a mode is drawn as its deviation from the median
    of its own levitation. A chunk whose line is weak holds the noise of the
    search window and is left out. The table shows the newest hour of each
    levitation, the newest levitation first, then by frequency."""
    add_levitations(pg, [("R/a0.tdms", "L1", ago(hours=23)), ("R/a.tdms", "L1", ago(hours=20)),
                         ("R/b.tdms", "L2", ago(hours=3))], [
        ("L1", "mode1", 41.3125), ("L2", "mode1", 41.3125), ("L2", "mode2", 20.0)])
    snr = build.LINE_SNR_DB
    chunks = [("R/a0.tdms", "mode1", 40.0, 30.0), ("R/a0.tdms", "mode1", 40.5, 30.0),  # before L1's newest hour
              ("R/a.tdms", "mode1", 41.0, snr), ("R/a.tdms", "mode1", 41.25, snr + 5),
              ("R/a.tdms", "mode1", 41.5, 30.0),
              ("R/b.tdms", "mode1", 41.25, 20.0), ("R/b.tdms", "mode1", 41.5, 20.0),
              ("R/b.tdms", "mode1", 44.0, snr - 0.5),  # a weak line: the noise of the window
              ("R/b.tdms", "mode2", 20.0, 20.0)]
    for i, (path, mode, freq_hz, snr_db) in enumerate(chunks):
        pg.execute("INSERT INTO modes (path, t, mode, freq_hz, snr_db, line_power_v2)"
                   " SELECT path, t_start + %s * interval '1 minute', %s, %s, %s, 4e-6 FROM files WHERE path = %s",
                   (i, mode, freq_hz, snr_db, path))
    pg.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s) SELECT DISTINCT path, t, 1.0, 0, 0.001 FROM modes")
    raw = panel_sql("precalibration", "Mode frequency, deviation from median").replace("$__interval", "'1m'")
    got = pg.execute(as_grafana_sends_it(raw, *DAY, run=["R"], mode=["mode1", "mode2"])).fetchall()
    # L1 around its median 41.0, L2 around 41.375 (a median over both: 41.25).
    assert sorted((name, round(deviation, 6)) for _t, name, deviation in got) == [
        ("  20.00 Hz (mode2)", 0.0),
        *(("  41.31 Hz (mode1)", d) for d in (-1.0, -0.5, -0.125, 0.0, 0.125, 0.25, 0.5))]
    raw = panel_sql("precalibration", "Modes in the newest hour")
    table_ = pg.execute(as_grafana_sends_it(raw, *DAY, run=["R"], mode=["mode1", "mode2"])).fetchall()
    # L1 without its first file (over the whole range: 41.0); L2 with its weak line.
    assert [(mode, levitation, f_hz) for mode, levitation, f_hz, *_ in table_] == [
        ("20.00 Hz (mode2)", "L2", 20.0), ("41.31 Hz (mode1)", "L2", 41.5), ("41.31 Hz (mode1)", "L1", 41.25)]
    assert [rms for _m, _l, _f, rms, *_ in table_] == [pytest.approx(2e-3)] * 3


@pytest.mark.parametrize(("dashboard", "title", "words", "cells"), [
    ("signal", "Q per mode over the time range", f"No chosen mode has {build.Q_MIN_STEPS} steps in lock",
     ["f (Hz)", "tau (s)", "Q", "Q (means)", "time in lock / tau", "P median / mean", "step isotropy"]),
    ("precalibration", "Q per mode (newest levitation that gives one)",
     f"No chosen mode has {build.Q_MIN_STEPS} steps in lock", ["tau (s)", "Q"]),
    ("storage", "Skipped and failed compressions", "none", ["sample rate", "verified", "reason"])])
def test_an_empty_table_says_so_and_an_empty_cell_is_a_dash(dashboard, title, words, cells):
    """An empty table names why in place of 'No data'; the words are the
    panel's noValue, so each column that can be NULL keeps a dash of its own."""
    panel = find_panel(dashboard, title)
    assert panel["fieldConfig"]["defaults"]["noValue"].startswith(words)
    for column in cells:
        # By its name, or as a number (byType).
        dashes = [p["value"] for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] in (column, "number")
                  for p in o["properties"] if p["id"] == "noValue"]
        assert dashes and set(dashes) == {"-"}, column


def test_the_file_of_a_spectrum_is_drawn_in_the_colour_of_the_text():
    """The spectrum of one file is the text colour on every page, as on the
    walls: blue is mode 1's colour, and a line of this file at mode 1's
    frequency would read as mode 1's."""
    spectra = [(name, panel["title"]) for name, dash in DASHBOARDS.items() for panel in dash["panels"]
               if panel["type"] == "xychart" and any(o["matcher"]["options"] in ("this file", "newest file")
                                                     for o in panel["fieldConfig"]["overrides"])]
    assert len(spectra) >= 6, spectra
    for dashboard, title in spectra:
        for series in ("this file", "newest file"):
            assert colour_by_name(dashboard, title, series) in (None, build.NEUTRAL), (dashboard, title)
    # So are the detected lines, in shades, and the readout's min and max, min dashed.
    lines = find_panel("signal", "Detected lines")["fieldConfig"]["defaults"]["color"]
    assert lines == {"mode": "shades", "fixedColor": build.NEUTRAL}
    extremes = find_panel("signal", "Readout: min and max")["fieldConfig"]
    assert extremes["defaults"]["color"] == build.fixed(build.NEUTRAL)
    assert override_value("signal", "Readout: min and max", "min", "custom.lineStyle") == build.DASHED


def colour_by_name(dashboard: str, title: str, name: str) -> str:
    """The fixed colour of series `name`: the last override that matches it
    and sets one, by name or by a pattern as Grafana reads it (/.../)."""
    found = None
    for o in find_panel(dashboard, title)["fieldConfig"]["overrides"]:
        option, kind = o["matcher"]["options"], o["matcher"]["id"]
        if (kind == "byName" and option == name) or (kind == "byRegexp" and re.search(option.strip("/"), name)):
            found = next((p["value"]["fixedColor"] for p in o["properties"] if p["id"] == "color"), found)
    return found


@pytest.mark.parametrize(("dashboard", "title"), [("modes", "Mass-spring bands (rms in each band, volts)"),
                                                  ("precalibration", "Mass-spring bands (rms in each band, volts)"),
                                                  ("signal", "Band power")])
def test_the_bands_go_from_light_to_dark_in_a_hue_of_their_own(dashboard, title):
    """Each band has the shade of the octave of its lower edge, one hue from
    light to dark, which is none of the colours of the modes or the
    verdicts; the pulse-tube lines are a neutral, dashed."""
    names = ["   0.25 to 0.50 Hz", "   0.50 to 1.00 Hz", "   1.00 to 2.00 Hz", "   2.00 to 3.00 Hz",
             "   3.00 to 4.00 Hz", "   4.00 to 8.00 Hz", "   7.50 to 8.00 Hz", "   8.00 to 15.00 Hz",
             "  15.00 to 30.00 Hz", " 120.00 to 240.00 Hz"]
    shades = [colour_by_name(dashboard, title, name) for name in names]
    assert shades == ["#ffc3e4", "#ffc3e4", "#f4a4d1", "#e779bb", "#e779bb", "#d153a2", "#d153a2",
                      "#b53989", "#b53989", "#b53989"]
    assert [color for _edge, color in build.BAND_SHADES] == list(dict.fromkeys(shades))
    lightness = [sum(int(c[i:i + 2], 16) for i in (1, 3, 5)) for _e, c in build.BAND_SHADES]
    assert lightness == sorted(lightness, reverse=True)
    others = {*build.MODE_COLORS, *build.VERDICT_COLORS.values(), build.SERIES_COLOR}
    assert not others & set(shades)
    assert colour_by_name(dashboard, title, build.PULSE_TUBE_SERIES) == build.NEUTRAL
    assert override_value(dashboard, title, build.PULSE_TUBE_SERIES, "custom.lineStyle")["fill"] == "dash"


def test_the_frequency_deviation_leaves_out_chunks_out_of_lock(pg):
    """A readout out of lock (inferred) can put a line far from the mode for
    hours, which would set the axis: such chunks, and chunks without data,
    are left out of 'Mode frequency, deviation from median'. A chunk with a
    jump stays."""
    add_levitations(pg, [("R/a.tdms", "L2", ago(hours=3))], [("L2", "mode1", 41.3125)])
    chunks = [(41.0, {}), (41.5, {}), (41.25, {"n_jumps": 2}),
              (41.07, {"flat_s": 0.2}), (45.0, {"n_jumps": build.OUT_OF_LOCK_JUMPS}), (44.0, {"rms": None})]
    for i, (freq_hz, readout) in enumerate(chunks):
        chunk = {"rms": 1.0, "n_jumps": 0, "flat_s": 0.001, **readout}
        pg.execute("INSERT INTO chunks (path, t, rms, n_jumps, flat_s)"
                   " SELECT path, t_start + %s * interval '1 minute', %s, %s, %s FROM files",
                   (i, chunk["rms"], chunk["n_jumps"], chunk["flat_s"]))
        pg.execute("INSERT INTO modes (path, t, mode, freq_hz, snr_db, line_power_v2)"
                   " SELECT path, t_start + %s * interval '1 minute', 'mode1', %s, 30.0, 4e-6 FROM files",
                   (i, freq_hz))
    assert [state for (state,) in pg.execute("SELECT state FROM readout_state ORDER BY t")] == [
        "in lock", "in lock", "jump", "out of lock", "out of lock", "no data"]
    raw = panel_sql("precalibration", "Mode frequency, deviation from median").replace("$__interval", "'1m'")
    got = pg.execute(as_grafana_sends_it(raw, *DAY, run=["R"], mode=["mode1"])).fetchall()
    assert sorted(round(deviation, 6) for _t, _name, deviation in got) == [-0.25, 0.0, 0.25]  # median 41.25
    # The states are taken once per chunk, not for every row of a mode.
    assert re.search(r"kept AS MATERIALIZED \(\s+SELECT r\.path, r\.t\s+FROM readout_state r\s+WHERE", raw)
    assert raw.count("readout_state") == 1 and "(m.path, m.t) IN (SELECT path, t FROM kept)" in raw
    # With every chunk out of lock there is no row, and the panel says why in words.
    pg.execute("UPDATE chunks SET n_jumps = %s", (build.OUT_OF_LOCK_JUMPS,))
    assert pg.execute(as_grafana_sends_it(raw, *DAY, run=["R"], mode=["mode1"])).fetchall() == []
    words = find_panel("precalibration", "Mode frequency, deviation from median")["fieldConfig"]["defaults"]["noValue"]
    assert "in lock (inferred)" in words and "'SQUID readout (inferred)'" in words


def test_the_newest_hour_says_how_quiet_the_modes_are(pg):
    """'P / quiet': the mean line power of the newest hour over that of the
    quietest of the 2-hour windows of the last day, counted back from the
    newest chunk. A window whose chunks span less than an hour does not
    count, nor does one whose line is not clear (the noise of its search
    window) or a chunk more than a day before the newest; a mode without
    such a window shows a dash."""
    add_levitations(pg, [("R/old.tdms", "L2", ago(hours=29)), ("R/now.tdms", "L2", ago(hours=11, minutes=30))],
                    [("L2", "mode1", 41.3125), ("L2", "mode2", 64.1875)])
    chunks = [("R/old.tdms", "mode1", ago(hours=h), 1e-12, 30) for h in (29, 28)]  # a day and more before
    chunks.append(("R/now.tdms", "mode1", ago(hours=11, minutes=30), 1e-9, 30))   # alone in its window
    for minutes in range(0, 480, 10):  # every 10 minutes from 7 h 50 min before NOW to NOW
        power = 3e-6 if minutes < 60 else 5e-6 if minutes < 120 else 1e-6 if minutes < 240 else 4e-6
        chunks.append(("R/now.tdms", "mode1", ago(minutes=minutes), power, 30))
    # From 10 to 8 hours before NOW the line was lost: what is left is the noise of its window.
    chunks += [("R/now.tdms", "mode1", ago(minutes=minutes), 1e-9, 8) for minutes in range(480, 600, 10)]
    chunks += [("R/now.tdms", "mode2", ago(minutes=minutes), 2e-6, 30) for minutes in (0, 10, 20, 30)]
    for path, mode, t, power, snr_db in chunks:
        pg.execute("INSERT INTO modes (path, t, mode, freq_hz, snr_db, line_power_v2) VALUES (%s, %s, %s, 41.3, %s, %s)",
                   (path, t, mode, snr_db, power))
    raw = panel_sql("precalibration", "Modes in the newest hour")
    got = pg.execute(as_grafana_sends_it(raw, ago(days=2), ago(), run=["R"], mode=["mode1", "mode2"])).fetchall()
    # The newest hour of mode1 at 3e-6 over its quietest window, (2 h, 4 h] before NOW, at 1e-6.
    assert [(mode, rms, quiet) for mode, _l, _f, rms, _snr, quiet in got] == [
        ("41.31 Hz (mode1)", pytest.approx(math.sqrt(3e-6)), pytest.approx(3.0)),
        ("64.19 Hz (mode2)", pytest.approx(math.sqrt(2e-6)), None)]
    assert override_value("precalibration", "Modes in the newest hour", "P / quiet", "noValue") == "-"
    description = find_panel("precalibration", "Modes in the newest hour")["description"]
    for needed in (f"quietest {build.QUIET_HOURS} hours of the last day", "ratio of the temperatures",
                   f"its line is clear (median SNR of {build.LINE_SNR_DB:g} dB or more)", "A dash"):
        assert needed in description, needed


def test_the_mode_lines_tile_says_when_the_lines_have_moved(pg):
    """In the newest file with a spectrum (the file of the wall's spectra),
    a mode with an f0 is in place when the median SNR of its chunks reaches
    LINE_SNR_DB. When at least half are not, the strongest detected line
    within LINE_MOVE_HZ of the f0 of each, outside every search window of
    the levitation, is where it has moved: the tile reads 'moved:' with
    those frequencies, in red."""
    add_levitations(pg, [("R/older.tdms", "L2", ago(hours=3)), ("R/newest.tdms", "L2", ago(hours=1)),
                         ("R/no_spectrum.tdms", "L2", ago(minutes=30))], [
        ("L2", "mode1", 20.0), ("L2", "mode2", 40.0), ("L2", "mode3", 60.0), ("L2", "mode4", None),
        ("L2", "mode5", 43.0)])
    pg.execute("UPDATE mode_settings SET half_width_hz = 1.5 WHERE name = 'mode5'")  # 41.5 to 44.5 Hz
    for path in ("R/older.tdms", "R/newest.tdms"):
        pg.execute("INSERT INTO spectra (path, freq_hz, psd) VALUES (%s, '{1.0, 2.0}', '{1.0, 1.0}')", (path,))

    def snr(**modes: list[float]) -> None:
        pg.execute("DELETE FROM modes")
        for mode, values in modes.items():
            for i, value in enumerate(values):
                pg.execute("INSERT INTO modes (path, t, mode, snr_db) SELECT path, t_start + %s * interval '1 minute',"
                           " %s, %s FROM files WHERE path = 'R/newest.tdms'", (i, mode, value))

    def tile(*runs: str) -> list[tuple]:
        raw = panel_sql("precalibration", "Mode lines")
        return pg.execute(as_grafana_sends_it(raw, *DAY, run=list(runs))).fetchall()

    line = build.LINE_SNR_DB
    snr(mode1=[30.0], mode2=[line, line + 1, 8.0], mode3=[30.0], mode5=[30.0])
    assert tile("R") == [("4 of 4 in place",)]
    # The newest file of these lines: one gone beside another line is not reported.
    pg.cursor().executemany("INSERT INTO detected_lines (path, rank, f_hz, snr_db)"
                            " VALUES ('R/newest.tdms', %s, %s, 20)", [
        (1, 39.8),   # in the window of mode2: its own line, though too weak in the chunks
        (2, 41.9),   # within 2 Hz of mode2, but in the window of mode5
        (3, 61.7),   # mode3 has moved here
        (4, 41.2),   # mode2 has moved here
        (5, 58.4),   # weaker than 61.7
        (6, 62.5)])  # more than 2 Hz from mode3
    snr(mode1=[30.0], mode2=[8.0], mode3=[30.0], mode5=[30.0])
    assert tile("R") == [("3 of 4 in place",)]
    # Half of them gone: moved, in the order of their f0. mode3 has no rows at all.
    snr(mode1=[30.0], mode2=[8.0, 9.0, line + 5], mode5=[30.0])
    assert tile("R") == [("moved: 41.20, 61.70 Hz",)]
    # Gone without a line near them: only how many are in place.
    pg.execute("DELETE FROM detected_lines WHERE rank IN (3, 4, 5)")
    assert tile("R") == [("2 of 4 in place",)]
    # No file in the range of the chosen runs: no row, the tile's own words.
    assert tile("S") == []
    # No mode with an f0: the worker has yet to fill them in.
    pg.execute("UPDATE mode_settings SET f0_hz = NULL")
    assert tile("R") == [("no tracked mode",)]

    panel = find_panel("precalibration", "Mode lines")
    assert panel["options"]["reduceOptions"]["fields"] == "/^lines$/"
    assert panel["fieldConfig"]["defaults"]["noValue"] == "no file in range"
    assert panel["fieldConfig"]["defaults"]["color"] == build.fixed(build.NEUTRAL)
    (mapping,) = override_value("precalibration", "Mode lines", "lines", "mappings")
    assert mapping == {"type": "regex", "options": {"pattern": "/^moved/", "result": {
        "color": build.VERDICT_COLORS["bad"], "index": 0}}}  # no text: the text stays
    assert re.fullmatch(mapping["options"]["pattern"][1:-1] + ".*", "moved: 41.20 Hz")
    assert not re.match(mapping["options"]["pattern"][1:-1], "4 of 4 in place")
    for needed in (f"{build.LINE_SNR_DB:g} dB", f"within {build.LINE_MOVE_HZ:g} Hz", "at least half",
                   "outside every search window", "'Begin a levitation' on page Settings", "'no tracked mode'"):
        assert needed in panel["description"], needed


def test_gaps_between_files_are_marked_on_the_time_axes(pg):
    """A grey region from the end of a file to the start of the next of its
    run, where that gap is longer than GAP_TOLERANCE_S (view file_timeline),
    for the chosen runs, when the region reaches into the time range, the
    newest MARKS; on every dashboard with a time axis."""
    def file(path: str, start: datetime, seconds: float) -> datetime:
        pg.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, worker_version)"
                   " VALUES (%s, %s, %s, 1, now(), %s, %s, 5000.0, 'test')",
                   (path, *path.split("/"), start, start + timedelta(seconds=seconds)))
        return start + timedelta(seconds=seconds)

    end = file("R/a0.tdms", NOW - timedelta(hours=30), 600)                    # its gap ends before the range
    end = file("R/a.tdms", NOW - timedelta(hours=26), 600)
    end = file("R/b.tdms", NOW - timedelta(hours=23), 600)                     # 2 h 50 min after a
    end = file("R/c.tdms", end + timedelta(seconds=3), 600)                    # 3 s: no mark
    c_end = end
    end = file("R/d.tdms", end + timedelta(seconds=90), 600)
    d_end = end
    file("R/e.tdms", end + timedelta(minutes=30), 600)
    file("S/x.tdms", NOW - timedelta(hours=5), 600)
    file("S/y.tdms", NOW - timedelta(hours=2), 600)                            # another run: not chosen
    (gaps,) = [a for a in DASHBOARDS["modes"]["annotations"]["list"] if a["name"] == "Gaps"]
    got = pg.execute(as_grafana_sends_it(gaps["target"]["rawSql"], *DAY, run=["R"])).fetchall()
    assert got == [
        (d_end, d_end + timedelta(minutes=30), "no data for 30 min"),
        (c_end, c_end + timedelta(seconds=90), "no data for 90 s"),
        (NOW - timedelta(hours=25, minutes=50), NOW - timedelta(hours=23), "no data for 2.8 h")]
    assert gaps["target"]["rawSql"].rstrip().endswith(f"ORDER BY 1 DESC\nLIMIT {build.MARKS}")
    assert output_columns(parsed(gaps["target"]["rawSql"]), SCHEMA) == ["time", "timeEnd", "text"]
    assert f"gap_before_s > {build.GAP_TOLERANCE_S:g}\n" in gaps["target"]["rawSql"]
    assert gaps["iconColor"] == build.VERDICT_COLORS["unknown"] and gaps["enable"] is True
    # The same marks on every dashboard with a time axis; the Calibration page has none.
    for name, dash in DASHBOARDS.items():
        marks = [a for a in dash["annotations"]["list"] if a["name"] == "Gaps"]
        assert marks == ([] if name == "calibration" else [gaps]), name


def test_the_logbook_marks_the_entries_that_stand_and_touch_the_range(pg):
    """A line for a moment, a region for a period that reaches into the
    range; nothing crossed out; the text as HTML that shows what was typed."""
    entry = ("INSERT INTO logbook (t, t_end, text, who, entered_as, struck_at)"
             " VALUES (%s, %s, %s, %s, '', %s) RETURNING id")

    def add(t, t_end, text, who="", struck=None) -> int:
        return pg.execute(entry, (t, t_end, text, who, struck)).fetchone()[0]

    moment = add(NOW - timedelta(hours=2), None, "fill <b>He</b> & go\nnext", "AB")
    period = add(NOW - timedelta(hours=30), NOW - timedelta(hours=20), "pump service")       # begins before the range
    add(NOW - timedelta(hours=3), None, "a mistake", struck=NOW)
    add(NOW - timedelta(hours=30), NOW - timedelta(hours=25), "before the range")
    add(NOW + timedelta(hours=1), None, "after the range")
    (mark,) = [a for a in DASHBOARDS["modes"]["annotations"]["list"] if a["name"] == "Logbook"]
    got = pg.execute(as_grafana_sends_it(mark["target"]["rawSql"], *DAY)).fetchall()
    assert got == [
        (NOW - timedelta(hours=2), None, f"fill &lt;b&gt;He&lt;/b&gt; &amp; go<br>next - AB (#{moment})"),
        (NOW - timedelta(hours=30), NOW - timedelta(hours=20), f"pump service (#{period})")]
    # More than a plot asks for: those that end latest, so a period over the whole range stays.
    whole = add(NOW - timedelta(hours=30), NOW + timedelta(hours=1), "over the whole range")
    for i in range(build.LOGBOOK_MARKS):
        add(NOW - timedelta(hours=1, seconds=i), None, f"moment {i}")
    got = pg.execute(as_grafana_sends_it(mark["target"]["rawSql"], *DAY)).fetchall()
    assert len(got) == build.LOGBOOK_MARKS and got[0][2] == f"over the whole range (#{whole})"


@pytest.mark.parametrize(("wall", "plots"), [
    ("modes", ["Mode temperature (equipartition, kelvin)", "Mode amplitude (rms of the line, volts)"]),
    ("precalibration", ["Mode amplitude (rms of the line, volts)"])])
def test_kicks_are_marked_on_the_plots_that_hold_their_energy(wall, plots):
    """A busy day has hundreds of kicks. They are marked, the newest MARKS
    as the gaps, only on the plots of the modes' amplitude and temperature,
    in a colour that no mode has, and those plots say so."""
    (kicks,) = [a for a in DASHBOARDS[wall]["annotations"]["list"] if a["name"] == "Kicks"]
    assert kicks["target"]["rawSql"].rstrip().endswith(f"ORDER BY t DESC\nLIMIT {build.MARKS}")
    assert kicks["filter"]["exclude"] is False
    assert [find_by_id(wall, i)["title"] for i in kicks["filter"]["ids"]] == plots
    color = kicks["iconColor"]
    assert color == build.KICK_COLOR and color.startswith("rgba(")
    assert color not in [*build.MODE_COLORS, *build.VERDICT_COLORS.values()]
    for title in plots:
        assert build.KICK_WORDS in find_panel(wall, title)["description"]
    assert f"the newest {build.MARKS}" in build.KICK_WORDS and "White marks" in build.KICK_WORDS


def find_by_id(dashboard: str, panel_id: int) -> dict:
    (panel,) = [p for p in DASHBOARDS[dashboard]["panels"] if p["id"] == panel_id]
    return panel


def test_the_calibration_page_says_what_a_temperature_needs(pg):
    """Per levitation and mode the settings, who changed them and when, and
    what is missing for a temperature; per levitation its files and how many
    of its modes are calibrated."""
    add_levitations(pg, [("R/a.tdms", "L1", ago(hours=20)), ("R/b.tdms", "L2", ago(hours=3)),
                         ("S/c.tdms", "L2", ago(hours=2))], [
        ("L1", "mode1", 30.0), ("L2", "mode1", 41.3125), ("L2", "mode2", None), ("L2", "mode3", 89.5625)])
    pg.execute("UPDATE mode_settings SET conv_per_v = 1e-7, modal_mass = 1e-6, q = 1e6, updated_by = 'someone',"
               " updated_at = %s WHERE levitation = 'L2' AND name = 'mode1'", (ago(hours=1),))
    pg.execute("UPDATE mode_settings SET conv_per_v = 1e-7 WHERE levitation = 'L2' AND name = 'mode3'")
    raw = panel_sql("calibration", "Mode settings")
    rows_ = pg.execute(as_grafana_sends_it(raw, *DAY)).fetchall()
    columns = output_columns(parsed(raw), SCHEMA)
    got = [dict(zip(columns, row)) for row in rows_]
    assert [(r["levitation"], r["mode"], r["missing"]) for r in got] == [
        ("L2", "mode1", "nothing"),
        ("L2", "mode3", "mass, Q (for T force)"),
        ("L2", "mode2", "f0, calibration, mass, Q (for T force)"),
        ("L1", "mode1", "calibration, mass, Q (for T force)")]
    # An hour before NOW, 14:00 UTC, is 15:00 in Central European time.
    assert (got[0]["changed by"], got[0]["changed at"]) == ("someone", "2026-11-26 15:00:00 CET")
    raw = panel_sql("calibration", "Levitations")
    assert pg.execute(as_grafana_sends_it(raw, *DAY)).fetchall() == [
        ("L2", "2026-11-26 04:00:00 CET", 2, "2026-11-26 14:00:00 CET", 3, 1, None, None),
        ("L1", "2026-11-23 16:00:00 CET", 1, "2026-11-25 20:00:00 CET", 1, 0, None, None),
        ("default", "from the start", 0, "no file", 0, 0, "config",
         "all data before the first levitation")]
    # 'default' began before all data, at a time that means nothing.
    pg.execute("INSERT INTO mode_settings (levitation, name) VALUES ('default', 'mode1')")
    rows_ = pg.execute(as_grafana_sends_it(panel_sql("calibration", "Mode settings"), *DAY)).fetchall()
    assert [row[:2] for row in rows_][-1] == ("default", "from the start")


# --- the frequency window ----------------------------------------------------------------
# The boxes 'f min (Hz)' and 'f max (Hz)' of signal and precalibration narrow
# the spectra and the spectrogram to a frequency window (WINDOW_SQL of
# build.py). With empty boxes each panel returns what it returned before the
# boxes came: BEFORE holds those queries as they were then. All values are
# invented.

BEFORE_SPECTRUM = """
    WITH chosen AS (
        SELECT run, round(fs_hz) AS fs FROM files WHERE path IN ({paths})
    ),
    sel AS (
        SELECT freq_hz, psd FROM spectra_long WHERE path IN ({paths})
    ),
    newest AS (
        SELECT f.path
        FROM files f
        JOIN chosen ON chosen.run = f.run AND chosen.fs = round(f.fs_hz)
        WHERE $__timeFilter(f.t_start)
        ORDER BY f.t_start DESC
        LIMIT 200
    ),
    med AS (
        SELECT s.freq_hz, percentile_cont(0.5) WITHIN GROUP (ORDER BY s.psd) AS psd
        FROM newest
        JOIN spectra_long s USING (path)
        GROUP BY s.freq_hz
    )
"""
BEFORE_NEWEST = BEFORE_SPECTRUM + """,
    top AS (
        SELECT coalesce(ceil(1.3 * max(s.f0_hz) / 50) * 50, 500) AS f_hz
        FROM files f
        JOIN mode_settings s ON s.levitation = f.levitation
        WHERE f.path IN ({paths})
    ),
    drawn AS (
        SELECT
            sel.freq_hz,
            sqrt(nullif(med.psd, 0)) AS "median of the time range",
            sqrt(sel.psd) AS "newest file"
        FROM sel
        CROSS JOIN top
        LEFT JOIN med USING (freq_hz)
        WHERE sel.freq_hz > 0 AND sel.freq_hz <= top.f_hz AND sel.psd > 0
    )
"""
BEFORE_LOW = """
    WITH chosen AS (
        SELECT f.run, round(f.fs_hz) AS fs, l.df_hz, l.psd
        FROM files f
        JOIN spectra_low l USING (path)
        WHERE f.path IN ({paths})
    ),
    newest AS (
        SELECT l.psd
        FROM files f
        JOIN spectra_low l USING (path)
        JOIN chosen c ON c.run = f.run AND c.fs = round(f.fs_hz) AND c.df_hz = l.df_hz
        WHERE $__timeFilter(f.t_start)
        ORDER BY f.t_start DESC
        LIMIT 100
    ),
    med AS (
        SELECT u.i, percentile_cont(0.5) WITHIN GROUP (ORDER BY u.psd) AS psd
        FROM newest n
        CROSS JOIN LATERAL unnest(n.psd) WITH ORDINALITY AS u (psd, i)
        GROUP BY u.i
    )
    SELECT
        (u.i - 1) * c.df_hz AS freq_hz,
        sqrt(nullif(u.psd, 0)) AS "this file",
        sqrt(nullif(med.psd, 0)) AS "run median"
    FROM chosen c
    CROSS JOIN LATERAL unnest(c.psd) WITH ORDINALITY AS u (psd, i)
    LEFT JOIN med USING (i)
    WHERE (u.i - 1) * c.df_hz >= 0.2
    ORDER BY u.i
"""
BEFORE_SPECTROGRAM = """
    SELECT
        $__timeGroup(t, $__interval, NULL) + $__interval_ms / 1000.0 AS "time",
        f_lo::text AS metric,
        avg(psd_db) AS psd_db
    FROM spectrogram_long
    WHERE $__timeFilter(t)
      AND run IN (${run:sqlstring})
    GROUP BY 1, 2
    ORDER BY 1
"""
# The linear spectrum of signal is new: with the file chosen, it returns what
# the wall's spectrum returned before the boxes came for its newest file.
BEFORE_LINEAR = [("precalibration", "Amplitude spectrum of the newest file", build.NEWEST_FILE.paths),
                 ("signal", LINEAR, "${file:sqlstring}")]
# (dashboard, title, number of the query) -> what it was before the boxes came
BEFORE = {
    ("signal", "Spectrogram", 0): BEFORE_SPECTROGRAM,
    ("signal", LOG_LOG, 0): BEFORE_SPECTRUM.format(paths="${file:sqlstring}") + """
        SELECT sel.freq_hz, sqrt(sel.psd) AS "this file", sqrt(nullif(med.psd, 0)) AS "run median"
        FROM sel
        LEFT JOIN med USING (freq_hz)
        WHERE sel.freq_hz > 0 AND sel.psd > 0
        ORDER BY sel.freq_hz
    """,
    ("signal", "Low-frequency spectrum of one file", 0): BEFORE_LOW.format(paths="${file:sqlstring}"),
    ("precalibration", "Spectrogram", 0): BEFORE_SPECTROGRAM,
    **{(name, title, 0): BEFORE_NEWEST.format(paths=paths) + """
        SELECT freq_hz, "median of the time range", "newest file" FROM drawn ORDER BY freq_hz
    """ for name, title, paths in BEFORE_LINEAR},
    **{(name, title, 1): (BEFORE_NEWEST + """,
    ends AS (
        SELECT min(least("median of the time range", "newest file")) AS y FROM drawn
        UNION ALL
        SELECT max(greatest("median of the time range", "newest file")) FROM drawn
    ),
    marks AS (
        SELECT DISTINCT ON (n) s.f0_hz, right(s.name, 1)::int AS n
        FROM files f
        JOIN mode_settings s ON s.levitation = f.levitation
        WHERE f.path IN ({paths})
          AND s.f0_hz IS NOT NULL
          AND s.name ~ '(^|[^0-9.])[1-6]$'
        ORDER BY n, s.name
    )
    SELECT m.f0_hz AS freq_hz, {columns}
    FROM marks m
    CROSS JOIN ends e
    ORDER BY m.n, m.f0_hz, e.y
    """).format(paths=paths, columns=", ".join(f'CASE m.n WHEN {n} THEN e.y END AS "f0 of mode {n}"'
                                              for n in range(1, 7)))
       for name, title, paths in BEFORE_LINEAR},
    ("precalibration", "Low-frequency spectrum of the newest file", 0): BEFORE_LOW.format(
        paths=build.NEWEST_FILE.paths),
}
# Each panel of the made-up data below with empty boxes: its frequencies,
# and the lower edges of the bands of the spectrogram.
ALL_SPECTRUM = [10.0, 16.1, 41.3125, 64.1875, 100.0, 150.0, 400.3]
ALL_NEWEST = ALL_SPECTRUM[:-1]  # up to ceil(1.3 x 89.5625 / 50) x 50 = 150 Hz
ALL_LOW = [0.25 * i for i in range(1, 41)]
ALL_BANDS = ["5", "10", "20", "40", "80"]


def add_window_data(conn) -> None:
    """Two files of run R: the newest (L2, three hours ago) and an older one.
    The bins of the spectra, one at 0 Hz and one with a zero, the bands of
    the spectrogram and a low-frequency spectrum of 0.25 Hz bins up to 10 Hz.
    Stored as real, the bin at 16.1 Hz lies a little above 16.1 and the one
    at 400.3 Hz a little below 400.3."""
    add_levitations(conn, [("R/old.tdms", "L1", ago(hours=20)), ("R/newest.tdms", "L2", ago(hours=3))], [
        ("L2", "mode1", 41.3125), ("L2", "mode2", 64.1875), ("L2", "mode3", 89.5625)])
    bins = [0.0, 10.0, 16.1, 41.3125, 60.0, 64.1875, 100.0, 150.0, 400.3]
    newest = [4.0, 1.0, 4.0, 16.0, 0.0, 64.0, 4.0, 4.0, 4.0]
    for path, psd, low in [("R/old.tdms", [16.0] * 9, [4.0] * 41),
                           ("R/newest.tdms", newest, [float(i) for i in range(1, 42)])]:
        conn.execute("INSERT INTO spectra (path, freq_hz, psd) VALUES (%s, %s, %s)", (path, bins, psd))
        conn.execute("INSERT INTO spectra_low (path, df_hz, psd) VALUES (%s, 0.25, %s)", (path, low))
        conn.execute("INSERT INTO spectrogram (path, t, psd_db) SELECT path, t_start + interval '1 minute', %s"
                     " FROM files WHERE path = %s", ([-100.0, -90.0, -80.0, -70.0, -60.0], path))
    conn.cursor().executemany("INSERT INTO spectrogram_bands (band, f_lo, f_hi) VALUES (%s, %s, %s)",
                              [(1, 5.0, 10.0), (2, 10.0, 20.0), (3, 20.0, 40.0), (4, 40.0, 80.0), (5, 80.0, 160.0)])


def window_rows(conn, raw: str, fmin: str = "", fmax: str = "") -> list[tuple]:
    """What a query returns for run R, file R/newest.tdms, the last 24 hours,
    buckets of an hour and what the boxes hold."""
    raw = raw.replace("$__interval_ms", "3600000").replace("$__interval", "'1h'")
    return conn.execute(as_grafana_sends_it(raw, *DAY, run=["R"], file=["R/newest.tdms"],
                                            fmin=[fmin], fmax=[fmax])).fetchall()


WINDOWED_QUERIES = [(name, panel["title"], i) for name, panel in PANELS for i, query in enumerate(panel["targets"])
                    if "${fmin:sqlstring}" in query["rawSql"]]


def test_every_query_that_follows_the_boxes_parses_them_in_the_shared_sql():
    assert sorted(WINDOWED_QUERIES) == sorted(BEFORE)
    for name, title, i in WINDOWED_QUERIES:
        raw = find_panel(name, title)["targets"][i]["rawSql"]
        for box in WINDOW_BOXES:
            assert raw.count(build.box(box)) == raw.count("${%s:sqlstring}" % box) == 1, (name, title, box)
        assert raw.count("asked AS (") == raw.count("shown AS (") == 1


@pytest.mark.parametrize(("name", "title", "i"), list(BEFORE), ids=[f"{n}/{t}/{i}" for n, t, i in BEFORE])
def test_with_empty_boxes_a_panel_returns_what_it_did_before(pg, name, title, i):
    add_window_data(pg)
    raw = find_panel(name, title)["targets"][i]["rawSql"]
    before = window_rows(pg, BEFORE[(name, title, i)])
    assert before and window_rows(pg, raw) == before


def test_the_boxes_start_empty_after_the_other_variables():
    """Grafana takes the value of a text box from "query" while "current" is
    empty; without "query" the value would be missing and the SQL broken."""
    for name in WINDOWED:
        variables = DASHBOARDS[name]["templating"]["list"]
        assert variables[-2:] == [
            {"name": box, "label": f"f {box[1:]} (Hz)", "type": "textbox", "query": "",
             "current": {"text": "", "value": ""}, "hide": 0} for box in WINDOW_BOXES]


def frequency_axis_is_log(panel: dict) -> bool:
    if panel["type"] != "xychart":
        return False
    (axis,) = [o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "freq_hz"]
    scale = {p["id"]: p["value"] for p in axis["properties"]}.get(
        "custom.scaleDistribution", panel["fieldConfig"]["defaults"]["custom"]["scaleDistribution"])
    return scale["type"] == "log"


def test_each_panel_that_follows_the_boxes_says_so():
    for name, title, _i in WINDOWED_QUERIES:
        panel = find_panel(name, title)
        words = build.window_words(bands=panel["type"] == "heatmap", log_x=frequency_axis_is_log(panel))
        assert panel["description"].endswith(" " + words), title
    for words in build.window_words(), build.window_words(bands=True), build.window_words(log_x=True):
        assert "such as 15 or 12,5" in words and "anything but such a number, leaves its end as it is" in words
        assert "nothing in it is ignored" in words
    assert "few rows" in build.window_words(bands=True) and "few rows" not in build.window_words()
    # On the linear spectra only the amplitude axis is on a log scale; on
    # the log-log one, of signal alone, both are.
    assert "(the amplitude axis, on a log scale, to whole powers of ten)" in build.window_words()
    assert "(both axes, on a log scale, to whole powers of ten)" in build.window_words(log_x=True)
    assert [(name, title) for name, title, _i in WINDOWED_QUERIES
            if frequency_axis_is_log(find_panel(name, title))] == [("signal", LOG_LOG)]


# Junk in a box sets no limit on that side, and is never an error in
# PostgreSQL: no unit, no minus sign, no exponent, at most 9 digits on each
# side of the point.
NOT_A_NUMBER = ["abc", "15 Hz", "-5", "1e3", "'", '"', "\\'", "123456789012345678901234567890", "1.5.5", "NaN", " "]
# (f min, f max) -> what each panel shows (None: as with empty boxes): the
# log-log spectrum of one file, the linear spectra (the wall's and the one of
# signal, of the same file), the bands, the low end.
WINDOW_CASES = {
    "a plain window": (("15", "70"), [16.1, 41.3125, 64.1875], [16.1, 41.3125, 64.1875], ["10", "20", "40"], None),
    "a decimal comma": (("41,3", "64,2"), [41.3125, 64.1875], [41.3125, 64.1875], ["40"], None),
    "blanks and a tab": (("\t41.3 ", "  64.2"), [41.3125, 64.1875], [41.3125, 64.1875], ["40"], None),
    "a trailing point": (("41.", "65."), [41.3125, 64.1875], [41.3125, 64.1875], ["40"], None),
    "the wrong order": (("70", "15"), [16.1, 41.3125, 64.1875], [16.1, 41.3125, 64.1875], ["10", "20", "40"], None),
    "f min alone": (("100", ""), [100.0, 150.0, 400.3], [100.0, 150.0], ["80"], None),
    "f max alone": (("", "15"), [10.0], [10.0], ["5", "10"], None),
    # A typed end keeps the point it names, though that is stored as real.
    "f max on a point": (("15", "16.1"), [16.1], [16.1], ["10"], None),
    "f min on a point": (("400.3", ""), [400.3], [400.3], None, None),
    "the low end": (("1", "2"), None, None, None, [1.0, 1.25, 1.5, 1.75, 2.0]),
    "f max alone at the low end": (("", ",5"), None, None, None, [0.25, 0.5]),
    "below the low end": (("", "0,1"), None, None, None, None),
    "inside one band": (("25", "30"), None, None, ["20"], None),
    "between two points": (("11", "15"), None, None, ["10"], None),
    "nothing in the window": (("170", "390"), None, None, None, None),
    "above the top of the wall": (("100", "450"), [100.0, 150.0, 400.3], [100.0, 150.0, 400.3], ["80"], None),
    # On the wall f min alone takes the place of 0 Hz below the top; at the
    # top or above it, f min shows all from there up.
    "f min alone at the top of the wall": (("150", ""), [150.0, 400.3], [150.0, 400.3], ["80"], None),
    "f min alone above the top of the wall": (("200", ""), [400.3], [400.3], None, None),
    **{f"{junk!r} in both": ((junk, junk), None, None, None, None) for junk in NOT_A_NUMBER},
    **{f"{junk!r} as f max": (("15", junk), ALL_SPECTRUM[1:], ALL_NEWEST[1:], ALL_BANDS[1:], None)
       for junk in NOT_A_NUMBER},
}


@pytest.mark.parametrize(("boxes", "spectrum", "newest", "bands", "low"), list(WINDOW_CASES.values()),
                         ids=list(WINDOW_CASES))
def test_the_window_narrows_each_panel_and_a_window_with_nothing_in_it_is_ignored(
        pg, boxes, spectrum, newest, bands, low):
    add_window_data(pg)

    def shown(title: str, dashboard: str = "signal") -> list:
        rows_ = window_rows(pg, panel_sql(dashboard, title), *boxes)
        return [freq for freq, *_ in rows_] if "spectrum" in title else sorted({b for _t, b, _v in rows_}, key=float)

    assert shown(LOG_LOG) == pytest.approx(spectrum or ALL_SPECTRUM)
    assert shown("Amplitude spectrum of the newest file", "precalibration") == pytest.approx(newest or ALL_NEWEST)
    assert shown(LINEAR) == pytest.approx(newest or ALL_NEWEST)
    assert shown("Spectrogram") == (bands or ALL_BANDS)
    assert shown("Low-frequency spectrum of one file") == pytest.approx(low or ALL_LOW)


@pytest.mark.parametrize(("dashboard", "title"), [("precalibration", "Amplitude spectrum of the newest file"),
                                                  ("signal", LINEAR)])
def test_the_wall_marks_only_the_modes_in_the_window_from_the_lowest_to_the_highest_point_drawn(pg, dashboard, title):
    """Of the values drawn, the newest file has the lowest at 10 Hz (1) and
    the highest at 64.1875 Hz (8); 2 at 16.1, 100 and 150 Hz, and 4 at 41.3125
    Hz. The medians lie between. On signal, the newest file is the one chosen."""
    add_window_data(pg)
    (_spectrum, markers) = find_panel(dashboard, title)["targets"]

    def marks(fmin: str = "", fmax: str = "") -> list[tuple]:
        return [(f0, n, pytest.approx(y)) for f0, *ys in window_rows(pg, markers["rawSql"], fmin, fmax)
                for n, y in enumerate(ys, 1) if y is not None]

    def lines(ends: tuple[float, float], *modes: tuple[int, float]) -> list[tuple]:
        return [(f0, n, pytest.approx(y)) for n, f0 in modes for y in ends]

    every = [(1, 41.3125), (2, 64.1875), (3, 89.5625)]
    assert marks() == lines((1.0, 8.0), *every)
    assert marks("60", "100") == lines((2.0, 8.0), *every[1:])
    assert marks("15", "50") == lines((2.0, 4.0), every[0])
    assert marks("100", "400") == []
    assert marks("170", "390") == marks()  # nothing in the window: ignored


def test_the_linear_spectrum_of_signal_follows_the_file_variable(pg):
    """Signal's linear spectrum is the wall's for the file chosen: up to 1.3
    times the highest f0 of that file's levitation, with a line at each mode;
    for a file of a levitation without modes, up to 500 Hz and no line."""
    add_window_data(pg)
    spectrum, markers = find_panel("signal", LINEAR)["targets"]

    def drawn(query: dict, file: str) -> list[tuple]:
        return pg.execute(as_grafana_sends_it(query["rawSql"], *DAY, run=["R"], file=[file])).fetchall()

    old = drawn(spectrum, "R/old.tdms")
    assert [f for f, _median, _file in old] == pytest.approx([10.0, 16.1, 41.3125, 60.0, 64.1875, 100.0, 150.0, 400.3])
    assert [file for _f, _median, file in old] == [4.0] * 8
    assert drawn(markers, "R/old.tdms") == []
    assert [f for f, _median, _file in drawn(spectrum, "R/newest.tdms")] == pytest.approx(ALL_NEWEST)
    assert sorted({f0 for f0, *_ in drawn(markers, "R/newest.tdms")}) == [41.3125, 64.1875, 89.5625]


def test_each_spectrum_of_signal_says_when_to_use_the_other():
    """The linear one for the modes, the log-log one for every frequency at once."""
    linear, log_log = (find_panel("signal", title)["description"] for title in (LINEAR, LOG_LOG))
    assert f"Use this panel for the modes; '{LOG_LOG}' beside it shows every frequency at once." in linear
    assert f"For the modes themselves use '{LINEAR}' on the left" in log_log


# --- from a point of a mode to its file ----------------------------------------------------
# Each point of a plot with one line per mode links to dashboard signal,
# which then shows the file of the point (build.FILE_LINK, clicked_file).
# All times and names are invented.

PER_MODE = [(name, panel) for name, panel in PANELS if shows_each_mode(panel)]


def test_each_point_of_a_plot_of_the_modes_links_to_its_mode_and_to_its_file():
    """Data links of the field, not one click: a click holds the tooltip,
    which offers the links. Each opens in the same tab and keeps the time
    range and the runs; the time of the point goes to the hidden variable
    `clicked` and to the File variable. The first opens dashboard mode with
    the name of the point's series in the hidden variable `line` and in the
    Mode variable `focus`, the second dashboard signal with the page's modes.
    Variables the links read exist where the panel is, those they set exist
    where they lead."""
    assert sorted((name, panel["title"]) for name, panel in PER_MODE) == [
        ("modes", "Force noise on each mode (aN/√Hz)"), ("modes", "Mode amplitude (rms of the line, volts)"),
        ("modes", "Mode temperature (equipartition, kelvin)"),
        ("precalibration", "Mode amplitude (rms of the line, volts)"),
        ("precalibration", "Mode frequency, deviation from median"),
        ("signal", "Detection noise beside each mode (pm/√Hz)"),
        ("signal", "Mode SNR"), ("signal", "Mode frequency, deviation from median")]
    signal, mode = ({v["name"]: v for v in DASHBOARDS[d]["templating"]["list"]} for d in ("signal", "mode"))
    for name, panel in PANELS:
        # Without the logbook's, on every time series (see
        # test_every_time_series_offers_to_write_in_the_logbook).
        links = [link for link in panel["fieldConfig"]["defaults"].get("links", [])
                 if link["title"] != build.LOGBOOK_LINK_TITLE]
        if (name, panel) not in PER_MODE:
            assert links == [], f"{name}/{panel['title']}"
            continue
        to_mode, to_signal = links
        assert [to_mode["title"], to_signal["title"]] == [
            "Open this mode in the file of this point on Mode", "Open the file of this point on Signal"]
        for link, target, variables in [
                (to_mode, "mode", ["${__url_time_range}", "${run:queryparam}", "var-clicked=${__value.time}",
                                   "var-file=${__value.time}", "var-line=${__field.name}",
                                   "var-focus=${__field.name}"]),
                (to_signal, "signal", ["${__url_time_range}", "${run:queryparam}", "${mode:queryparam}",
                                       "var-clicked=${__value.time}", "var-file=${__value.time}"])]:
            assert link["targetBlank"] is False and "oneClick" not in link
            address, query = link["url"].split("?")
            assert address == "/d/" + DASHBOARDS[target]["uid"] and query.split("&") == variables
        here = {v["name"] for v in DASHBOARDS[name]["templating"]["list"]}
        assert {"run", "mode"} <= here & set(signal) and {CLICKED, "file"} <= set(signal)
        assert "run" in here & set(mode) and {CLICKED, "file", LINE, "focus"} <= set(mode)
    for page, hidden in [(signal, [CLICKED]), (mode, [CLICKED, LINE])]:
        for name in hidden:
            assert (page[name]["type"], page[name]["hide"]) == ("textbox", 2)  # no box: set by the URL alone
    # Dashboard mode has no variable `mode`: its links back would give one mode to the walls.
    assert "mode" not in mode


# The File variable as it was before the link came.
FILE_BEFORE = """
    SELECT
        coalesce(f.name, '(no file in this time range)') AS __text,
        coalesce(f.path, '(no file in this time range)') AS __value
    FROM (SELECT 1) AS one
    LEFT JOIN (
        SELECT name, path, t_start
        FROM files
        WHERE t_end >= $__timeFrom()::timestamptz
          AND t_start <= $__timeTo()::timestamptz
          AND run IN (${run:sqlstring})
        ORDER BY t_start DESC
        LIMIT 1000
    ) AS f ON true
    ORDER BY f.t_start DESC
"""
# Run R: a and b one after the other, a pause of an hour, then c; a file
# before the time range and one after it (as when the range ends before
# now). Run S: d, over the pause, its chunks five minutes after those of R,
# and e, short, inside c. Each file has a row of mode1 at the start of each
# chunk, ten minutes apart. Run S is written first: of two rows at one time,
# PostgreSQL then meets the one of S first, unless it orders them by path.
CLICK_FILES = [("S/d.tdms", ago(hours=8, minutes=55), ago(hours=3, minutes=55)),
               ("S/e.tdms", ago(hours=3, minutes=20), ago(hours=3, minutes=10)),
               ("R/a.tdms", ago(hours=10), ago(hours=8)), ("R/b.tdms", ago(hours=8), ago(hours=6)),
               ("R/c.tdms", ago(hours=5), ago(hours=3)), ("R/early.tdms", ago(hours=27), ago(hours=25)),
               ("R/later.tdms", ago(hours=-2), ago(hours=-4))]
CHUNK = timedelta(minutes=10)
# Where a click lands -> (its time, the file of the point among run R, among
# R and S; None: no file, as without a click)
CLICKS = {
    "inside a file": (ago(hours=9, minutes=3), "R/a.tdms", "R/a.tdms"),
    "at the start of a file, the end of the one before": (ago(hours=8), "R/b.tdms", "R/b.tdms"),
    "in the last chunk of a file": (ago(hours=8, minutes=3), "R/b.tdms", "R/b.tdms"),
    "in a pause": (ago(hours=5, minutes=30), "R/c.tdms", "S/d.tdms"),
    "before the first file": (ago(hours=12), "R/a.tdms", "R/a.tdms"),
    "before the time range": (ago(hours=30), "R/a.tdms", "R/a.tdms"),
    "in a long file, before a short one of another run": (ago(hours=3, minutes=30), "R/c.tdms", "R/c.tdms"),
    "before two files with a row at one time": (ago(hours=3, minutes=25), "R/c.tdms", "R/c.tdms"),
    "after the last file": (ago(hours=1), None, None),
    "at the end of the last file": (ago(hours=3), None, None),
}


def chunk_starts(started: str, ended: str) -> list[datetime]:
    """The start of each chunk of a file of CLICK_FILES."""
    start, end = (datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) for t in (started, ended))
    return [start + i * CHUNK for i in range(int((end - start) / CHUNK))]


def add_click_files(conn) -> None:
    """CLICK_FILES, each of the run its path starts with, and their rows of mode1."""
    for path, started, ended in CLICK_FILES:
        conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, worker_version)"
                     " VALUES (%s, %s, %s, 1, now(), %s, %s, 5000.0, 'test')", (path, *path.split("/"), started, ended))
        conn.cursor().executemany("INSERT INTO modes (path, t, mode, snr_db) VALUES (%s, %s, 'mode1', 20.0)",
                                  [(path, t) for t in chunk_starts(started, ended)])


def ms(time: str) -> str:
    """A time as the link gives it: milliseconds since 1970."""
    return str(int(datetime.strptime(time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) * 1000)


def file_options(conn, raw: str | None = None, **variables: list[str]) -> list[tuple]:
    """The options (text, value) of the File variable over the last 24 hours."""
    return conn.execute(as_grafana_sends_it(raw or variable_sql("signal", "file"), *DAY, **variables)).fetchall()


@pytest.mark.parametrize(("clicked", "in_r", "in_r_and_s"), list(CLICKS.values()), ids=list(CLICKS))
def test_the_file_of_the_clicked_time_comes_first_under_that_time(pg, clicked, in_r, in_r_and_s):
    """So it is the default, and the link, which gives the File variable the
    time as well, chooses it: also on a dashboard that Grafana keeps open
    with an older choice. The other files follow as before. Without a file
    for the time, the files are offered as without a click."""
    add_click_files(pg)
    for runs, chosen in [(["R"], in_r), (["R", "S"], in_r_and_s)]:
        offered = file_options(pg, run=runs)
        assert file_options(pg, clicked=[ms(clicked)], run=runs) == (offered if chosen is None else [
            (chosen.split("/")[1], ms(clicked)), *(option for option in offered if option[1] != chosen)])


@pytest.mark.parametrize("runs", [["R"], ["R", "S"]])
def test_each_point_of_a_plot_of_the_modes_opens_a_file_with_rows_in_that_point(pg, runs):
    """A point of a plot of the modes is made of the rows of a time bucket,
    and its time is the start of the bucket. With buckets of 8 and 13
    minutes some begin in the last chunk of a file and hold only rows of
    the next file: the clicked time lies in a file that has no row in the
    point. The file of the click has rows in the point all the same."""
    add_click_files(pg)
    rows_of = {path: chunk_starts(started, ended) for path, started, ended in CLICK_FILES if path.split("/")[0] in runs}
    path_of = {path.split("/")[1]: path for path in rows_of}
    begins_elsewhere = 0
    for bucket in ("8m", "13m"):
        raw = panel_sql("signal", "Mode SNR").replace("$__interval", f"'{bucket}'")
        for start, _mode, _snr in pg.execute(as_grafana_sends_it(raw, *DAY, run=runs, mode=["mode1"])).fetchall():
            clicked = str(int(start) * 1000)
            begin = datetime.fromtimestamp(int(start), timezone.utc)
            end = begin + timedelta(milliseconds=interval_ms(bucket))
            in_point = {path for path, starts in rows_of.items() if any(begin <= t < end for t in starts)}
            (name, value), *_others = file_options(pg, clicked=[clicked], run=runs)
            assert value == clicked and path_of[name] in in_point, (bucket, begin)
            begins_elsewhere += any(starts[0] <= begin < starts[-1] + CHUNK and path not in in_point
                                    for path, starts in rows_of.items())
    assert begins_elsewhere


@pytest.mark.parametrize("clicked", ["", "12.5", "1234567890123456", *NOT_A_NUMBER])
def test_without_a_click_the_file_variable_offers_what_it_did_before(pg, clicked):
    """Nothing clicked, or anything but a whole number of milliseconds: the
    files newest first, by their paths, and the placeholder without files."""
    add_click_files(pg)
    for runs in (["R"], ["R", "S"], ["T"]):
        before = file_options(pg, FILE_BEFORE, run=runs)
        assert before and file_options(pg, clicked=[clicked], run=runs) == before
    assert file_options(pg, clicked=[ms(ago(hours=9))], run=["T"]) == [("(no file in this time range)",) * 2]


def test_the_file_of_a_click_is_offered_among_more_than_a_thousand_files(pg):
    """The list holds the newest 1000 files of the time range, and the file
    of a click, the oldest here, comes first in it."""
    pg.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, worker_version)"
               " SELECT 'R/' || i || '.tdms', 'R', i || '.tdms', 1, now(), %s::timestamptz + i * interval '1 minute',"
               " %s::timestamptz + (i + 1) * interval '1 minute', 5000.0, 'test' FROM generate_series(0, 1100) AS i",
               (ago(hours=20), ago(hours=20)))
    pg.execute("INSERT INTO modes (path, t, mode) SELECT path, t_start, 'mode1' FROM files")
    clicked = ms(ago(hours=20))
    options = file_options(pg, clicked=[clicked], run=["R"])
    assert options[0] == ("0.tdms", clicked) and options[1] == ("1100.tdms", "R/1100.tdms") and len(options) == 1000


def test_the_spectra_of_signal_show_the_file_of_the_clicked_time(pg):
    """The File variable holds the time of the click; each panel that shows
    the chosen file turns it into the file the variable names for it, and
    shows nothing where it names none. A file picked afterwards is the only
    one shown, while `clicked` still holds the time."""
    add_click_files(pg)
    for level, (path, *_times) in enumerate(CLICK_FILES, 1):
        pg.execute("INSERT INTO spectra (path, freq_hz, psd) VALUES (%s, %s, %s)",
                   (path, [10.0, 20.0], [float(level)] * 2))
        pg.execute("INSERT INTO spectra_low (path, df_hz, psd) VALUES (%s, 0.25, %s)", (path, [float(level)] * 3))
    spectra = [panel for panel in DASHBOARDS["signal"]["panels"]
               if "${file:sqlstring}" in json.dumps(panel.get("targets", []))]
    assert sorted(panel["title"] for panel in spectra) == [LINEAR, LOG_LOG, "Low-frequency spectrum of one file"]

    def shown(query: dict, runs: list[str], file: str, clicked: str = "") -> list[tuple]:
        return pg.execute(as_grafana_sends_it(query["rawSql"], *DAY, run=runs, file=[file],
                                              clicked=[clicked])).fetchall()

    for clicked, in_r, in_r_and_s in CLICKS.values():
        for runs, chosen in [(["R"], in_r), (["R", "S"], in_r_and_s)]:
            for panel in spectra:
                for i, query in enumerate(panel["targets"]):
                    wanted = shown(query, runs, chosen) if chosen else []
                    assert shown(query, runs, ms(clicked)) == wanted, (clicked, panel["title"], i)
                    assert wanted or i > 0 or not chosen  # the markers: no modes here
                    assert shown(query, runs, "R/b.tdms", ms(clicked)) == shown(query, runs, "R/b.tdms")


# --- dashboard mode: one mode at full resolution ----------------------------------------
# Three files of run R in levitation L1, ten minutes each: A, the newest,
# and B with fine spectra of one stretch (bins 1/64 Hz apart), C stored
# before the fine spectrum, with its Welch spectrum only. The chunks of each
# put mode1 at 41 Hz (its f0 is 41.02 Hz, its window +-0.5 Hz), with a floor
# of FLOOR. A has a line on bin 41 Hz and a stronger right neighbour, wings
# 10 times FLOOR on bins 9 to 12 away and FLOOR elsewhere; B its line one
# bin higher and 10 times FLOOR elsewhere. So the ring of the floor of the
# fine spectrum, 1 to 3 Hz from the line, is flat. All values are invented.

FINE_DF = 1 / 64
FLOOR = 1e-6
MODE_FILES = {"R/A.tdms": ago(hours=2), "R/B.tdms": ago(hours=5), "R/C.tdms": ago(hours=8)}
LINE_BIN = 41 * 64


def fine_db(path: str, k: int) -> int:
    """The stored value (1000 log10 PSD) of bin k of A or B."""
    if path == "R/B.tdms":
        return -3000 if k == LINE_BIN + 1 else -5000
    j = k - LINE_BIN
    return {0: -2000, -1: -3000, 1: -2500}.get(j, -5000 if 9 <= abs(j) <= 12 else -6000)


def fine_floor(level: float, stretches: int = 1) -> float:
    """The floor of a fine spectrum whose ring is flat at `level`: that over
    the median of the mean of `stretches` exponential draws of mean 1."""
    from scipy import stats
    return level / (stats.gamma.median(stretches) / stretches)


def significance_of(x: float, stretches: int, searched: int) -> float:
    """The significance of a strongest bin x times the floor: the chance
    that noise alone puts one of the bins searched that high, as standard
    deviations of a normal distribution; 0 from a chance of a half."""
    from scipy import special
    terms = [j * math.log(stretches * x) - math.lgamma(j + 1) for j in range(stretches)]
    top = max(terms)
    chance = top - stretches * x + math.log(sum(math.exp(t - top) for t in terms))
    ln_p = min(0.0, math.log(searched) + chance)
    return -float(special.ndtri_exp(ln_p)) if ln_p < math.log(0.5) else 0.0


def upper_limit_of(excess: float, stretches: int) -> float:
    """The upper limit on a line's part of its 5 bins, in floors: the U for
    which a line of U reads its excess over 5 floors, `excess`, or less in 5 %
    of the files, U = excess + z sigma(U), the noise of the 5 bins growing
    with the line."""
    excess, a = max(excess, 0.0), build.UPPER_LIMIT_Z ** 2 / stretches
    c, s0 = build.LINE_CROSS, build.LINE_NOISE_STD
    return excess + c * a + math.sqrt(a * (s0 ** 2 + 2 * c * excess + c * c * a))


# The window of mode1 in the files below, in bins of FINE_DF: 41 Hz +- 0.5 Hz.
WINDOW_BINS = 65


def add_mode_file(conn, path: str, started: str, *, clear: bool = True, db=None, stretches: int = 1,
                  rows: range = range(30, 50)) -> None:
    """A file of levitation L1 with ten chunks of mode1, nine of them at
    41 Hz with the line standing out if `clear`, and with db(k) at bin k of
    a fine spectrum over the rows (whole hertz) `rows` if `db` is given."""
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, levitation,"
                 " worker_version) VALUES (%s, 'R', %s, 1, now(), %s, %s::timestamptz + interval '10 minutes',"
                 " 1000.0, 'L1', 'test')", (path, path.split("/")[1], started, started))
    conn.cursor().executemany(
        "INSERT INTO modes (path, t, mode, freq_hz, snr_db, line_power_v2, noise_v2_hz)"
        " VALUES (%s, %s::timestamptz + %s * interval '1 minute', 'mode1', %s, %s, %s, %s)",
        [(path, started, i, 41.0 if i < 9 else 45.0, 20.0 if clear and i < 9 else 5.0, 0.01, FLOOR)
         for i in range(10)])
    conn.execute("INSERT INTO spectra_low (path, df_hz, psd) VALUES (%s, 0.1, %s)", (path, [1.0] * 3))
    if db:
        conn.cursor().executemany(
            "INSERT INTO spectra_fine (path, hz, f_hz, df_hz, stretches, db) VALUES (%s, %s, %s, %s, %s, %s)",
            [(path, hz, float(hz), FINE_DF, stretches, [db(hz * 64 + i) for i in range(64)]) for hz in rows])


def add_mode_files(conn, *, calibrated: bool = False) -> None:
    conn.execute("INSERT INTO levitations (name, since) VALUES ('L1', %s)", (ago(days=3),))
    conn.execute("INSERT INTO mode_settings (levitation, name, f0_hz, half_width_hz, conv_per_v, modal_mass)"
                 " VALUES ('L1', 'mode1', 41.02, 0.5, %s, %s), ('L1', 'mode2', 41.5, 0.5, NULL, NULL),"
                 " ('L1', 'mode3', NULL, 0.5, NULL, NULL)", (1e-6, 1e-3) if calibrated else (None, None))
    for path, started in MODE_FILES.items():
        add_mode_file(conn, path, started,
                      db=None if path == "R/C.tdms" else lambda k, path=path: fine_db(path, k))
    conn.execute("INSERT INTO spectra (path, freq_hz, psd) VALUES ('R/C.tdms', %s, %s)",
                 ([39.0, 40.0, 40.5, 41.0, 41.5, 42.0, 43.0, 44.0], [8.0, 1.0, 2.0, 30.0, 4.0, 5.0, 6.0, 7.0]))


def mode_panel(conn, title: str, ref: int = 0, *, interval_ms: int = 3600 * 1000, **variables) -> list[dict]:
    """The rows of a query of dashboard mode over the last 24 hours, as {column: value}."""
    variables = {"run": ["R"], "focus": ["mode1"], "span": ["1Hz"], "file": ["R/A.tdms"]} | variables
    raw = find_panel("mode", title)["targets"][ref]["rawSql"].replace("$__interval_ms", str(interval_ms))
    cursor = conn.execute(as_grafana_sends_it(raw, *DAY, **variables))
    return [dict(zip([c.name for c in cursor.description], row)) for row in cursor.fetchall()]


def mode_options(conn, line: str) -> list[tuple]:
    return conn.execute(as_grafana_sends_it(variable_sql("mode", "focus"), *DAY, line=[line])).fetchall()


SPECTRUM = "Spectrum around the mode in this file"
FORCE_NOISE = "Force noise: spectrum x offset^2"
RING, RING_ABOVE = build.RING_SERIES, build.RING_ABOVE_SERIES
FLOOR_LINE, WINGS = build.FLOOR_SERIES, build.WINGS_SERIES
LIMIT = build.UPPER_LIMIT


def test_the_mode_variable_offers_the_mode_of_a_click_first_under_the_name_of_its_series(pg):
    """The link gives the Mode variable the name of the clicked series, the
    mode's name on Signal, its frequency and name on the walls; the mode is
    offered under that name, so the variable keeps it. Anything else, an
    unknown mode or nothing, leaves the modes as they are."""
    assert mode_options(pg, "") == [("(no modes)", "(no modes)")]
    add_mode_files(pg)
    plain = [("mode1", "mode1"), ("mode2", "mode2"), ("mode3", "mode3")]
    assert mode_options(pg, "") == plain
    for line in ("mode2", "  41.50 Hz (mode2)", "f0 not known (mode2)"):
        assert mode_options(pg, line) == [("mode2", line), ("mode1", "mode1"), ("mode3", "mode3")]
    for line in ("mode9", "  41.50 Hz (mode9)", "(mode2) x", "mode2'", "(mode2') "):
        assert mode_options(pg, line) == plain
    # Each panel reads the mode out of the name of its series.
    for name in ("mode1", " 41.02 Hz (mode1)"):
        assert mode_panel(pg, SPECTRUM, focus=[name]) == mode_panel(pg, SPECTRUM)


def test_the_spectrum_around_the_mode_shows_each_bin_of_the_span_around_the_line(pg):
    """Around where the chunks put the line, not f0: each fine bin, the
    median of the files of the time range per bin, the floor and five times
    the floor, and the bins of the ring of the floor; a dashed line at the
    f0 of each numbered mode in the span. A file without a fine spectrum
    shows its Welch points that reach into the span, and the median of
    those. A file shorter than one stretch is left out of the median."""
    add_mode_files(pg)
    rows = mode_panel(pg, SPECTRUM)
    assert [r["freq_hz"] for r in rows] == pytest.approx([40 + k * FINE_DF for k in range(129)])
    psd = {path: [10 ** (fine_db(path, 40 * 64 + k) / 1000) for k in range(129)] for path in ("R/A.tdms", "R/B.tdms")}
    assert [r["this file"] for r in rows] == pytest.approx([math.sqrt(p) for p in psd["R/A.tdms"]])
    assert [r["median of the time range"] for r in rows] == pytest.approx(
        [math.sqrt((a + b) / 2) for a, b in zip(psd["R/A.tdms"], psd["R/B.tdms"])])
    floor = fine_floor(FLOOR)
    assert [(r[FLOOR_LINE], r[WINGS]) for r in rows] == [
        (pytest.approx(math.sqrt(floor)), pytest.approx(math.sqrt(5 * floor)))] * 129
    # The ring, 1 Hz to 1 Hz + 170 bins from the line on each side, reaches into this span at its ends.
    assert [(r[RING], r[RING_ABOVE]) for r in rows] == [(pytest.approx(math.sqrt(floor)), None)] + [
        (None, None)] * 127 + [(None, pytest.approx(math.sqrt(floor)))]
    wide = mode_panel(pg, SPECTRUM, span=["10%"])
    for column, side in [(RING, -1), (RING_ABOVE, 1)]:
        assert [round((r["freq_hz"] - 41) * 64) for r in wide if r[column] is not None] == [
            side * j for j in sorted(range(64, 64 + build.FLOOR_RING_MIN_BINS + 1), key=lambda j: side * j)]
    # The other spans.
    assert [span for _text, span in build.span_choices()] == ["10%", "1Hz", "0.25Hz", "0.1Hz", "0.05Hz"]
    assert len(mode_panel(pg, SPECTRUM, span=["0.25Hz"])) == 2 * 16 + 1
    assert len(mode_panel(pg, SPECTRUM, span=["0.1Hz"])) == 2 * 6 + 1  # 0.1 Hz holds 6.4 bins
    assert len(mode_panel(pg, SPECTRUM, span=["0.05Hz"])) == 2 * 3 + 1
    assert [r["freq_hz"] for r in wide][::64] == pytest.approx(
        [math.ceil(36.9 * 64) * FINE_DF + i for i in range(9)])  # 41 Hz +- 4.1 Hz
    markers = mode_panel(pg, SPECTRUM, 1)
    assert [(m["freq_hz"], m["f0 of mode 1"], m["f0 of mode 2"]) for m in markers] == [
        (41.02, pytest.approx(1e-3), None), (41.02, pytest.approx(0.1), None),
        (41.5, None, pytest.approx(1e-3)), (41.5, None, pytest.approx(0.1))]
    # C: the points of 39 to 43 Hz, from the nearest one below 40 Hz to the nearest above 42 Hz.
    welch = mode_panel(pg, SPECTRUM, file=["R/C.tdms"])
    assert [(r["freq_hz"], r["this file"], r["median of the time range"]) for r in welch] == [
        (f, pytest.approx(math.sqrt(p)), pytest.approx(math.sqrt(p)))
        for f, p in [(39.0, 8.0), (40.0, 1.0), (40.5, 2.0), (41.0, 30.0), (41.5, 4.0), (42.0, 5.0), (43.0, 6.0)]]
    # Its floor is that of its chunks, whose ring is elsewhere.
    assert [(r[FLOOR_LINE], r[RING], r[RING_ABOVE]) for r in welch] == [
        (pytest.approx(math.sqrt(FLOOR)), None, None)] * 7
    # A mode without a frequency and without a line has nothing to show.
    assert mode_panel(pg, SPECTRUM, focus=["mode3"]) == [] and mode_panel(pg, SPECTRUM, 1, focus=["mode3"]) == []
    pg.execute("UPDATE spectra_fine SET stretches = 0 WHERE path = 'R/B.tdms'")
    assert [r["median of the time range"] for r in mode_panel(pg, SPECTRUM)] == pytest.approx(
        [math.sqrt(a) for a in psd["R/A.tdms"]])


def test_the_force_noise_panel_multiplies_by_the_offset_from_each_files_own_line(pg):
    """PSD x offset^2, the offset from the line of each file: its strongest
    bin in the mode's window, and where between the bins it lies; for the
    file, and for the mean of the files with a whole stretch, at their mean
    offset. The bins next to the line are drawn again in grey."""
    add_mode_files(pg)
    r = math.sqrt(10 ** -2.5 / 1e-2)
    between = (2 * r - 1) / (r + 1)                      # A; B has no neighbour above half its line
    rows = mode_panel(pg, FORCE_NOISE)
    offsets = [j for j in range(-64, 65) if j]
    assert [r["offset_hz"] for r in rows] == pytest.approx([(j - between) * FINE_DF for j in offsets])
    own = [10 ** (fine_db("R/A.tdms", LINE_BIN + j) / 1000) * ((j - between) * FINE_DF) ** 2 for j in offsets]
    other = [10 ** (fine_db("R/B.tdms", LINE_BIN + 1 + j) / 1000) * (j * FINE_DF) ** 2 for j in offsets]
    for j, row, a in zip(offsets, rows, own):
        assert row["this file"] == pytest.approx(a)
        assert row[build.NEAR_SERIES] == (pytest.approx(a) if abs(j) <= build.LINE_NEAR_BINS else None)
        assert row[build.FLOOR_OFFSET_SERIES] == pytest.approx(fine_floor(FLOOR) * row["offset_hz"] ** 2)
    mean = mode_panel(pg, FORCE_NOISE, 1)
    assert [m["offset_hz"] for m in mean] == pytest.approx([(j - between / 2) * FINE_DF for j in offsets])
    assert [m["mean of the time range"] for m in mean] == pytest.approx([(a + b) / 2 for a, b in zip(own, other)])
    assert mode_panel(pg, FORCE_NOISE, file=["R/C.tdms"]) == []
    # A file of half a stretch, padded with zeros: its line twice as wide, twice the bins in grey.
    pg.execute("UPDATE files SET n_samples = 32 * 1000 WHERE path = 'R/A.tdms'")
    pg.execute("UPDATE spectra_fine SET stretches = 0 WHERE path = 'R/A.tdms'")
    grey = [j for j, row in zip(offsets, mode_panel(pg, FORCE_NOISE)) if row[build.NEAR_SERIES] is not None]
    assert grey == [j for j in offsets if abs(j) <= 2 * build.LINE_NEAR_BINS]
    pg.execute("UPDATE spectra_fine SET stretches = 1 WHERE path = 'R/A.tdms'")
    # A file shorter than one stretch is left out of the mean.
    pg.execute("UPDATE spectra_fine SET stretches = 0 WHERE path = 'R/B.tdms'")
    assert [m["mean of the time range"] for m in mode_panel(pg, FORCE_NOISE, 1)] == pytest.approx(own)


def test_the_spectrogram_around_the_mode_has_a_column_per_bucket_and_a_row_per_bin(pg):
    """Every bucket of the time range and every row of the span, NULL where
    no file has data; a bucket shows the newest file in it, a file without
    a fine spectrum its Welch points, each up to the next."""
    add_mode_files(pg)
    rows = mode_panel(pg, "Spectrogram around the mode")
    assert [r["time"] for r in rows] == sorted(r["time"] for r in rows)
    by_end = {}
    for r in sorted(rows, key=lambda r: (r["time"], float(r["metric"]))):
        by_end.setdefault(r["time"], []).append((r["metric"], r["psd_db"]))
    assert len(by_end) == 24 and len(rows) == 24 * 128
    # The lower edge of each row, rounded as PostgreSQL rounds a numeric, to
    # the hundredths that rows of 1/64 Hz need.
    edges = [str(decimal.Decimal(40 + g * FINE_DF).quantize(decimal.Decimal("0.01"), decimal.ROUND_HALF_UP))
             for g in range(128)]
    for cells in by_end.values():
        assert [metric for metric, _db in cells] == edges
    by_end = {end: [db for _metric, db in cells] for end, cells in by_end.items()}
    hours_ago = {path: (NOW - datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))
                 for path, t in MODE_FILES.items()}
    for end, values in by_end.items():
        holds = [path for path, before in hours_ago.items() if NOW - before < end <= NOW - before + timedelta(hours=1)]
        if not holds:
            assert values == [None] * 128
        elif holds == ["R/C.tdms"]:
            assert values == pytest.approx([10 * math.log10(p) for p in [1.0] * 32 + [2.0] * 32 + [30.0] * 32
                                            + [4.0] * 32])
        else:
            assert values == pytest.approx([fine_db(holds[0], 40 * 64 + g) / 100 for g in range(128)])
    # A span wider than the rows: each row the strongest bin of its group, here
    # of two bins, so the line of A hides its right neighbour (-25 dB). The
    # Welch points of C are above 0 dB.
    wide = mode_panel(pg, "Spectrogram around the mode", span=["10%"])
    assert len({r["metric"] for r in wide}) <= build.MODE_SPECTROGRAM_ROWS
    fine = {r["psd_db"] for r in wide if r["psd_db"] is not None and r["psd_db"] < 0}
    assert max(fine) == -20.0 and -25.0 not in fine


@pytest.mark.parametrize("df", [FINE_DF, 1 / 600])
def test_the_rows_of_the_spectrogram_around_the_mode_read_apart_at_every_span(pg, df):
    """Each row is labelled by its lower edge in hertz with the fewest
    decimals that are finer than the height of a row, so that no two rows
    read the same, at every span, for bins of 1/64 Hz and of 1/600 Hz (the
    default). The panel shows the labels as written: no unit or decimals
    of its own, the unit on the axis label."""
    yaxis = find_panel("mode", "Spectrogram around the mode")["options"]["yAxis"]
    assert "unit" not in yaxis and "decimals" not in yaxis and yaxis["axisLabel"] == "frequency (Hz)"
    add_mode_files(pg)
    pg.execute("UPDATE spectra_fine SET df_hz = %s", (df,))
    for _text, span in build.span_choices():
        rows = mode_panel(pg, "Spectrogram around the mode", span=[span])
        column = [r["metric"] for r in rows if r["time"] == rows[0]["time"]]
        assert len(set(column)) == len(column) > 1, span
        edges = sorted(map(float, column))
        height = (edges[-1] - edges[0]) / (len(edges) - 1)
        (decimals,) = {len(m.partition(".")[2]) for m in column}
        assert 10 ** -decimals <= height * (1 + 1e-9) < 10 ** (1 - decimals), span


def table_rows(conn, **variables) -> dict[str, dict]:
    return {r["file"]: r for r in mode_panel(conn, "The mode in each file", **variables)}


def test_the_table_of_the_mode_measures_the_line_in_each_file(pg):
    """The line from its strongest bin in the window and the two beside it,
    its power with the floor's part of its 5 bins taken off, its error and
    upper limit, the floor from the ring of the fine spectrum, how unlikely
    noise alone gives such a strongest bin among the bins of the window, the
    bins of the wings above 5 times the floor, the jumps of the readout; a
    file without a fine spectrum from its chunks. With a Q, the power is
    over the share of a Lorentzian line in its 5 bins."""
    add_mode_files(pg)
    pg.cursor().executemany(
        "INSERT INTO chunks (path, t, n_jumps) VALUES ('R/A.tdms', %s::timestamptz + %s * interval '1 minute', %s)",
        [(MODE_FILES["R/A.tdms"], 0, 2), (MODE_FILES["R/A.tdms"], 1, 1)])
    rows = table_rows(pg)
    assert list(rows) == ["R/A.tdms", "R/B.tdms", "R/C.tdms"]
    a = rows["R/A.tdms"]
    top, below, above = 1e-2, 1e-3, 10 ** -2.5
    r = math.sqrt(above / top)
    floor = fine_floor(FLOOR)
    excess = (top + below + above + 2 * FLOOR) / floor - 5          # in floors
    rms = math.sqrt(excess * floor * FINE_DF)
    assert a["spectrum"] == "64 s"
    assert a["f (Hz)"] == pytest.approx((LINE_BIN + (2 * r - 1) / (r + 1)) * FINE_DF)
    assert a["rms"] == pytest.approx(rms)
    error = math.sqrt(build.LINE_NOISE_STD ** 2 + 2 * build.LINE_CROSS * excess) * floor * FINE_DF / (2 * rms)
    assert a["±"] == pytest.approx(error, rel=1e-5)
    assert a[LIMIT] == pytest.approx(math.sqrt(upper_limit_of(excess, 1) * floor * FINE_DF), rel=1e-5)
    assert a["floor"] == pytest.approx(math.sqrt(floor))
    assert a["significance"] == pytest.approx(significance_of(top / floor, 1, WINDOW_BINS), abs=1e-3)
    chance = 48 * math.exp(-5)
    assert (a["N"], a["N by chance"]) == (8, f"{chance:.1f} ± {build.N_SPREAD * math.sqrt(chance):.1f}")
    assert (a["T (K)"], a["jumps"], rows["R/B.tdms"]["jumps"]) == (build.NEEDS_CALIBRATION, 3, None)
    # B: its line one bin higher, no neighbour above half the line: on its bin.
    assert rows["R/B.tdms"]["f (Hz)"] == pytest.approx((LINE_BIN + 1) * FINE_DF)
    assert rows["R/B.tdms"]["floor"] == pytest.approx(math.sqrt(fine_floor(10 * FLOOR)))
    # C: from its ten chunks of 10 s (spectra_low), 9 with the line, and their floor; no error, no limit.
    c = rows["R/C.tdms"]
    assert (c["spectrum"], c["f (Hz)"], c["significance"], c["N"]) == ("10 chunks of 10 s", 41.0, None, None)
    assert (c["rms"], c["±"], c[LIMIT]) == (pytest.approx(math.sqrt(0.01 - 5 * 0.1 * FLOOR)), None, None)
    assert c["floor"] == pytest.approx(math.sqrt(FLOOR))
    # A Q of 2000 at about 41 Hz: a Lorentzian of half width 10 mHz, of which 5 bins of 1/64 Hz hold 84 %.
    pg.execute("UPDATE mode_settings SET q = 2000 WHERE name = 'mode1'")
    share = 2 / math.pi * math.atan(5 * 2000 * FINE_DF / a["f (Hz)"])
    assert share == pytest.approx(0.84, abs=0.005)
    with_q = table_rows(pg)
    for column in ("rms", "±", LIMIT):
        assert with_q["R/A.tdms"][column] == pytest.approx(a[column] / math.sqrt(share)), column
    share_c = 2 / math.pi * math.atan(5 * 2000 * 0.1 / 41.0)
    assert with_q["R/C.tdms"]["rms"] == pytest.approx(c["rms"] / math.sqrt(share_c))


def test_the_table_of_the_mode_shows_the_file_of_the_plots_first(pg):
    """The file of the File variable, a path or the time of a clicked point,
    comes first, its start marked, then the others newest first; also a
    file older than the time range, and one of another run."""
    add_mode_files(pg)
    shown = ", " + build.SHOWN_ABOVE
    for file, first in [("R/A.tdms", "R/A.tdms"), ("R/C.tdms", "R/C.tdms"),
                        (ms(MODE_FILES["R/B.tdms"]), "R/B.tdms")]:
        rows = mode_panel(pg, "The mode in each file", file=[file])
        assert [r["file"] for r in rows] == [first] + [p for p in MODE_FILES if p != first]
        assert [r["start"].endswith(shown) for r in rows] == [True, False, False]
    pg.execute("UPDATE files SET t_start = t_start - interval '3 days', t_end = t_end - interval '3 days', run = 'S'"
               " WHERE path = 'R/C.tdms'")
    rows = mode_panel(pg, "The mode in each file", file=["R/C.tdms"])
    assert [r["file"] for r in rows] == ["R/C.tdms", "R/A.tdms", "R/B.tdms"]
    assert [r["file"] for r in mode_panel(pg, "The mode in each file")] == ["R/A.tdms", "R/B.tdms"]
    # The mark fits its column, in a time of summer: a cut 'shown ab' would not say which row it is.
    width = override_value("mode", "The mode in each file", "start", "custom.width")
    assert len(f"2026-07-15 13:05:00 CEST{shown}") * LABEL_CHAR_PX + CELL_CHROME_PX <= width


def test_the_table_of_the_mode_names_the_colour_of_its_jumps():
    """The text says from how many jumps on the number has which colour."""
    steps = override_value("mode", "The mode in each file", "jumps", "thresholds")["steps"]
    assert steps == [{"color": build.NEUTRAL, "value": None}, {"color": "yellow", "value": 1}]
    assert "(chunks.n_jumps; yellow from one)" in find_panel("mode", "The mode in each file")["description"]


def test_the_table_of_the_mode_keeps_the_file_of_the_plots_among_more_files_than_it_shows(pg, monkeypatch):
    """The file of the plots is taken before the limit of rows, so that a
    file older than the newest MODE_TABLE_FILES still comes first."""
    add_mode_files(pg)
    monkeypatch.setattr(build, "MODE_TABLE_FILES", 2)
    raw = build.mode_files(w=build.GRID_COLUMNS)["targets"][0]["rawSql"]
    oldest = min(MODE_FILES, key=MODE_FILES.get)
    cursor = pg.execute(as_grafana_sends_it(raw, *DAY, run=["R"], focus=["mode1"], span=["1Hz"], file=[oldest]))
    files = [row[1] for row in cursor.fetchall()]
    assert files == [oldest, max(MODE_FILES, key=MODE_FILES.get)]


def test_with_a_q_a_line_at_0_hz_counts_as_wholly_in_its_5_bins(pg):
    """There a Lorentzian of the mode's Q has no width: its share of the 5
    bins is 1, the limit as f goes to 0, and the table shows the file as
    without a Q, rather than failing on a division by zero."""
    def share(f: float) -> float:
        return pg.execute(f"SELECT {build.line_share('%(df)s::float8', '2000', '%(f)s::float8')}",
                          {"df": FINE_DF, "f": f}).fetchone()[0]
    assert share(0.0) == share(-1.0) == 1 and share(1e-9) == pytest.approx(1)
    add_mode_files(pg)
    pg.execute("UPDATE mode_settings SET q = 2000 WHERE name = 'mode1'")
    pg.execute("UPDATE modes SET freq_hz = 0 WHERE path = 'R/C.tdms'")
    c = table_rows(pg)["R/C.tdms"]
    assert (c["f (Hz)"], c["rms"]) == (0.0, pytest.approx(math.sqrt(0.01 - 5 * 0.1 * FLOOR)))


@pytest.mark.parametrize("off", [5, 10, -10])
def test_a_line_off_where_the_chunks_put_it_is_found_and_a_line_in_the_ring_leaves_the_floor(pg, off):
    """The whole window is searched: with the chunks of A 5 or 10 bins away
    from its line, the line is found as before, among as many bins. A line
    in the ring of the floor does not lift it (the median, not the mean)."""
    add_mode_files(pg)
    before = table_rows(pg)["R/A.tdms"]
    pg.execute("UPDATE modes SET freq_hz = freq_hz + %s WHERE path = 'R/A.tdms'", (off * FINE_DF,))
    pg.execute("UPDATE spectra_fine SET db[33] = -1000 WHERE path = 'R/A.tdms' AND hz = 39")  # 39.5 Hz
    assert table_rows(pg)["R/A.tdms"] == before


def test_with_three_stretches_the_chances_are_those_of_the_mean_of_three(pg):
    """Each bin of noise alone is then the mean of three exponential draws:
    the floor is the median of the ring over the median of such a mean, and
    the significance and 'N by chance' take its tail; the noise of the 5
    bins, and with it the error and the limit, falls as 1/sqrt(3)."""
    add_mode_files(pg)
    pg.execute("UPDATE spectra_fine SET stretches = 3 WHERE path = 'R/A.tdms'")
    a = table_rows(pg)["R/A.tdms"]
    floor = a["floor"] ** 2
    assert floor == pytest.approx(fine_floor(FLOOR, 3), rel=5e-3)
    assert a["spectrum"] == "3 x 64 s"
    assert a["significance"] == pytest.approx(significance_of(1e-2 / floor, 3, WINDOW_BINS), abs=1e-3)
    chance = 48 * sum(math.exp(-15) * 15 ** j / math.factorial(j) for j in range(3))
    assert (a["N"], a["N by chance"]) == (8, f"{chance:.1f} ± {build.N_SPREAD * math.sqrt(chance):.1f}")
    excess = (1e-2 + 1e-3 + 10 ** -2.5 + 2 * FLOOR) / floor - 5
    error = math.sqrt((build.LINE_NOISE_STD ** 2 + 2 * build.LINE_CROSS * excess) / 3) * floor * FINE_DF
    assert a["±"] == pytest.approx(error / (2 * a["rms"]), rel=1e-5)
    assert a[LIMIT] == pytest.approx(math.sqrt(upper_limit_of(excess, 3) * floor * FINE_DF), rel=1e-5)


def test_a_file_shorter_than_one_stretch_is_measured_from_its_chunks(pg):
    """Its fine spectrum is padded, so its line spreads over more bins than
    the 5 summed: its numbers and floor come from its chunks, while the
    plots still show its fine spectrum."""
    add_mode_files(pg)
    pg.execute("UPDATE spectra_fine SET stretches = 0 WHERE path = 'R/A.tdms'")
    a = table_rows(pg)["R/A.tdms"]
    assert (a["spectrum"], a["f (Hz)"], a["significance"], a["N"], a[LIMIT]) == (
        "10 chunks of 10 s", 41.0, None, None, None)
    assert a["rms"] == pytest.approx(math.sqrt(0.01 - 5 * 0.1 * FLOOR))
    assert a["floor"] == pytest.approx(math.sqrt(FLOOR))
    rows = mode_panel(pg, SPECTRUM)
    assert len(rows) == 129 and rows[0][FLOOR_LINE] == pytest.approx(math.sqrt(FLOOR))


def test_a_file_whose_chunks_see_no_line_is_searched_where_an_earlier_file_saw_it(pg):
    """D, between A and B, has no chunk in which its line stands out, and
    its line lies 39 bins below the bin of f0, outside the window around f0.
    Searched where the chunks of B, the newest earlier file in which they
    see it, put it, D's line is found. With no such file within
    LINE_CENTRE_HOURS the search is at f0, where D has no line: no f, no
    rms, and the upper limit of no excess."""
    add_mode_files(pg)
    line = round(40.4 * 64)
    assert round(41.02 / FINE_DF) - line == 39 > (WINDOW_BINS - 1) // 2
    pg.execute("UPDATE modes SET freq_hz = %s WHERE path = 'R/B.tdms' AND snr_db > 15", (line * FINE_DF,))
    add_mode_file(pg, "R/D.tdms", ago(hours=3), clear=False, db=lambda k: -2000 if k == line else -6000)
    d = table_rows(pg)["R/D.tdms"]
    assert d["f (Hz)"] == pytest.approx(line * FINE_DF) and d["significance"] > 50
    pg.execute("UPDATE files SET t_start = t_start - interval '1 day', t_end = t_end - interval '1 day'"
               " WHERE path IN ('R/B.tdms', 'R/C.tdms')")
    d = table_rows(pg)["R/D.tdms"]
    assert (d["f (Hz)"], d["rms"], d["±"], d["significance"]) == (None, None, None, 0)
    assert d[LIMIT] == pytest.approx(math.sqrt(upper_limit_of(0, 1) * fine_floor(FLOOR) * FINE_DF), rel=1e-5)


def test_a_line_that_does_not_stand_out_gives_an_upper_limit_and_a_calibration_a_temperature(pg):
    """Below SIGNIFICANCE_MIN no frequency, no rms, and the temperature as
    its 95 % upper limit, marked '<'; above, the temperature with its error."""
    add_mode_files(pg, calibrated=True)
    pg.execute("UPDATE spectra_fine SET db = array_fill(-6000::smallint, ARRAY[64]) WHERE path = 'R/A.tdms'")
    a = table_rows(pg)["R/A.tdms"]
    limit = upper_limit_of(0, 1) * fine_floor(FLOOR) * FINE_DF            # V^2
    assert upper_limit_of(0, 1) == pytest.approx(12.42, abs=0.01)
    assert (a["significance"], a["f (Hz)"], a["rms"], a["±"]) == (0, None, None, None)
    assert a[LIMIT] == pytest.approx(math.sqrt(limit), rel=1e-5)
    assert a["T (K)"].startswith("< ")
    per_v2 = 1e-3 * 1e-12 / 1.380649e-23 * 4 * math.pi ** 2
    assert float(a["T (K)"].removeprefix("< ")) == pytest.approx(per_v2 * 41.0 ** 2 * limit, rel=5e-3)
    b = table_rows(pg)["R/B.tdms"]
    floor = fine_floor(10 * FLOOR)
    excess = (1e-3 + 4 * 1e-5) / floor - 5
    t, error = b["T (K)"].split(" ± ")
    assert float(t) == pytest.approx(per_v2 * b["f (Hz)"] ** 2 * excess * floor * FINE_DF, rel=5e-3)
    assert float(error) == pytest.approx(per_v2 * b["f (Hz)"] ** 2 * floor * FINE_DF * math.sqrt(
        build.LINE_NOISE_STD ** 2 + 2 * build.LINE_CROSS * excess), rel=5e-2)
    # A mode without a frequency and without chunks: no numbers, and no zero.
    assert {(r["f (Hz)"], r["rms"], r["T (K)"]) for r in table_rows(pg, focus=["mode3"]).values()} == {
        (None, None, build.NEEDS_CALIBRATION)}


@pytest.mark.parametrize("calibrated", [False, True])
def test_where_the_chunks_see_no_line_there_is_no_rms_and_the_table_says_why_there_is_no_temperature(pg, calibrated):
    """A file without a fine spectrum whose chunks see no line: no
    frequency, no rms (the 5 bins around the strongest bin of noise are no
    line); 'needs calibration, mass' only where the mode lacks them."""
    add_mode_files(pg, calibrated=calibrated)
    pg.execute("UPDATE modes SET snr_db = 5 WHERE path = 'R/C.tdms'")
    c = table_rows(pg)["R/C.tdms"]
    assert (c["spectrum"], c["f (Hz)"], c["rms"], c["significance"]) == ("10 chunks of 10 s", None, None, None)
    assert c["T (K)"] == (None if calibrated else build.NEEDS_CALIBRATION)


def test_the_mode_page_says_what_is_missing_instead_of_an_empty_cell():
    """An empty cell of the table shows '-' (why T is missing, the query
    says). A plot without rows says why, in place of "No data"."""
    panel = find_panel("mode", "The mode in each file")
    assert panel["fieldConfig"]["defaults"]["noValue"] == "-"
    assert find_panel("mode", "Force noise: spectrum x offset^2")["fieldConfig"]["defaults"]["noValue"].startswith(
        "No fine spectrum of the chosen file")
    for title in ["Spectrum around the mode in this file", "Spectrogram around the mode"]:
        assert find_panel("mode", title)["fieldConfig"]["defaults"]["noValue"] == build.NO_MODE_IN_FILE


def test_the_table_of_the_mode_shows_a_significance_from_30_as_more_than_30():
    """The query gives the number, so the column sorts by it; from 30 on a
    range mapping (from 30, no end: Grafana's getValueMappingResult takes a
    missing end as infinity) shows '> 30', below it one decimal."""
    title = "The mode in each file"
    (mapping,) = override_value("mode", title, "significance", "mappings")
    assert mapping == {"type": "range", "options": {
        "from": build.SIGNIFICANCE_SHOWN, "to": None, "result": {"text": "> 30", "index": 0}}}
    assert build.SIGNIFICANCE_SHOWN == 30 and override_value("mode", title, "significance", "decimals") == 1


def test_the_table_of_the_mode_gives_volts_as_numbers_with_a_prefix():
    """rms, its error, the upper limit and the floor are numbers, so that a
    click on the header sorts them by size, shown in volts with an SI prefix
    and no fixed decimals: Grafana then gives each value 3 significant digits."""
    panel = find_panel("mode", "The mode in each file")
    units = {o["matcher"]["options"]: {p["id"]: p["value"] for p in o["properties"]}
             for o in panel["fieldConfig"]["overrides"]}
    for column, unit in [("rms", "volt"), ("\u00b1", "volt"), (build.UPPER_LIMIT, "volt"), ("floor", "si:V/\u221aHz")]:
        assert units[column]["unit"] == unit and "decimals" not in units[column], column


@pytest.mark.parametrize("title", [SPECTRUM, FORCE_NOISE])
def test_the_series_of_a_plot_of_the_mode_can_be_told_apart_in_its_legend(title):
    """Grafana's XY chart shows a series in the legend by its colour alone:
    series of one colour differ in their look on the plot and name it in
    brackets; the legend shows a colour at full opacity. 'this file' is in
    the colour of the text, as on the walls, not in that of a mode; only
    the f0 markers have the colours of modes."""
    def opaque(colour: str) -> str:
        rgba = re.fullmatch(r"rgba\((\d+), (\d+), (\d+), [\d.]+\)", colour)
        return "#" + "".join(f"{int(c):02x}" for c in rgba.groups()) if rgba else colour

    panel = find_panel("mode", title)
    looks = {}
    for o in panel["fieldConfig"]["overrides"]:
        props = {p["id"]: p["value"] for p in o["properties"]}
        if "color" in props and not props.get("custom.hideFrom", {}).get("legend"):
            looks[o["matcher"]["options"]] = (opaque(props["color"]["fixedColor"]),
                                             json.dumps(props.get("custom.lineStyle")),
                                             props.get("custom.show"), props.get("custom.lineWidth"))
    assert looks["this file"][0] == build.NEUTRAL
    modes = {*build.MODE_COLORS, "blue", "orange", "green", "red", "purple", "brown"}
    assert not {colour for colour, *_ in looks.values()} & modes
    for colour in {colour for colour, *_ in looks.values()}:
        same = [name for name, look in looks.items() if look[0] == colour]
        assert len({looks[name] for name in same}) == len(same), same
        assert sum(not re.search(r"\([a-z]+\)$", name) for name in same) <= 1, same


def test_a_file_of_the_table_shows_that_file_and_keeps_the_rest():
    """The cell shows the name of the file and links to dashboard mode with
    its path, the time range, the runs, the mode and the span; it empties
    `clicked`, so that File keeps the path."""
    panel = find_panel("mode", "The mode in each file")
    (mapping,) = override_value("mode", panel["title"], "file", "mappings")
    pattern = mapping["options"]["pattern"]
    assert re.sub(pattern[1:-1].replace("\\/", "/"), mapping["options"]["result"]["text"].replace("$1", r"\1"),
                  "Run01_2026_April/TDMS_20260401_100000.tdms") == "TDMS_20260401_100000.tdms"
    (link,) = override_value("mode", panel["title"], "file", "links")
    address, query = link["url"].split("?")
    assert address == "/d/poldq-mode" and link["targetBlank"] is False
    assert query.split("&") == ["${__url_time_range}", "${run:queryparam}", "${focus:queryparam}",
                                "${line:queryparam}", "${span:queryparam}", "var-clicked=",
                                "var-file=${__value.raw}"]


def test_the_noise_of_the_5_bins_of_a_line_is_line_noise_std_times_the_floor():
    """The sum of 5 neighbouring bins of the periodogram of white noise
    through the worker's Hann window scatters by LINE_NOISE_STD times the
    mean of one bin."""
    import numpy as np
    from scipy.signal import get_window
    from poldq import metrics
    n = 1 << 20
    psd = metrics.periodogram(np.random.default_rng(5).normal(size=n), 1000.0, get_window("hann", n))[8:-8]
    sums = psd[:psd.size // 5 * 5].reshape(-1, 5).sum(axis=1)
    assert sums.std() / psd.mean() == pytest.approx(build.LINE_NOISE_STD, rel=0.02)




def test_the_significance_is_the_chance_of_noise_alone_in_standard_deviations(pg):
    """build.significance() against the exact sum of the tail, on both sides
    of where it takes the last term alone (kx = 700), for windows of 5 to
    601 bins; nothing without x."""
    cases = [(x, k, n) for k in (1, 2, 3, 10, 100) for x in (0.01, 0.5, 1, 2, 3, 5, 8, 10, 15, 30, 100, 1e4)
             for n in (5, 65, 601)]
    cases += [(699.9, 1, 5), (700.0, 1, 5), (6.99, 100, 601), (7.0, 100, 601)]
    xs, ks, ns = zip(*cases)
    got = pg.execute(f"SELECT t.x, t.k, t.n, {build.significance('t.x', 't.k', 't.n')} AS z"
                     " FROM unnest(%s::float8[], %s::int[], %s::int[]) AS t (x, k, n)",
                     (list(map(float, xs)), list(ks), list(ns))).fetchall()
    for x, k, n, z in got:
        assert z == pytest.approx(significance_of(x, k, n), abs=1e-3), (x, k, n)
    assert pg.execute(f"SELECT {build.significance('NULL::float8', '1', '5')}").fetchone() == (None,)


# --- many simulated files, measured as the table measures them -----------------------------
# Bin by bin, the fine spectrum of white noise through the worker's Hann
# window is X_k/2 - (X_k-1 + X_k+1)/4 for complex normal X (scaled here to a
# mean of 1, the floor), and a steady line of mean square q floors x bin
# width at v bins from a bin adds sqrt(2q/3) sinc(v) / (1 - v^2) there, its
# sign alternating from bin to bin. as_the_table_measures() does what the
# table's SQL does with such a spectrum; a test below checks it against the
# SQL on stored files.

def simulated_files(rng, files: int, stretches: int, half: int, power: float = 0.0, at: float = 0.0):
    """Fine spectra of `files` files, the mean of `stretches` stretches, in
    floors, bins -half .. half: white noise and, with `power`, a line at
    `at` bins plus a random place in its bin, of a random phase."""
    import numpy as np
    j = np.arange(-half, half + 1)
    v = j - at - rng.uniform(-0.5, 0.5, size=(files, 1))
    line = np.sqrt(2 * power / 3) * (-1.0) ** j * np.sinc(v) / (1 - v * v) * np.exp(
        2j * np.pi * rng.uniform(size=(files, 1)))
    psd = np.zeros((files, j.size))
    for _ in range(stretches):
        x = rng.normal(size=(files, j.size + 2)) + 1j * rng.normal(size=(files, j.size + 2))
        psd += np.abs(line + (x[:, 1:-1] / 2 - (x[:, :-2] + x[:, 2:]) / 4) / math.sqrt(0.75)) ** 2 / stretches
    return psd


def ring_reach(half_width: int) -> int:
    """How far the ring of the floor reaches, in bins, for a window of
    `half_width` bins a side (build.ring_far())."""
    near, far = build.FLOOR_RING
    return max(far * half_width, near * half_width + build.FLOOR_RING_MIN_BINS)


def as_the_table_measures(psd, j, stretches: int, half_width: int) -> dict:
    """Per file (row of `psd`, its bins at `j` bins from where the chunks put
    the line): the floor, the strongest bin of the window, its PSD and those
    of its neighbours over the floor, the excess of its 5 bins over 5 floors
    in floors, and how many bins the window holds."""
    import numpy as np
    near = build.FLOOR_RING[0] * half_width
    ring = (np.abs(j) >= near) & (np.abs(j) <= ring_reach(half_width))
    median = math.log(2.0) if stretches == 1 else (1 - 1 / (9.0 * stretches)) ** 3
    floor = np.median(psd[:, ring], axis=1) / median
    window = np.abs(j) <= half_width
    peak = np.flatnonzero(window)[0] + psd[:, window].argmax(axis=1)
    rows = np.arange(len(psd))
    over = {d: psd[rows, peak + d] / floor for d in range(-2, 3)}
    return {"floor": floor, "peak": j[peak], "x": over[0], "below": over[-1], "above": over[1],
            "excess": sum(over.values()) - 5, "searched": int(window.sum())}


def sql_of_each(conn, expression: str, **columns) -> list:
    """`expression` of build.py for each row of the arrays `columns`, through PostgreSQL."""
    names = ", ".join(columns)
    arrays = ", ".join("%s::float8[]" for _ in columns)
    (values,) = conn.execute(f"SELECT array_agg({expression} ORDER BY t.i) FROM unnest({arrays})"
                             f" WITH ORDINALITY AS t ({names}, i)", [list(map(float, c)) for c in columns.values()]
                             ).fetchone()
    return values


@pytest.mark.parametrize(("stretches", "half_width"), [(1, 6), (1, 42), (3, 42)])
def test_noise_alone_passes_the_significance_of_a_line_as_often_as_a_normal_distribution(pg, stretches, half_width):
    """Files of white noise alone, the floor from the ring, the strongest bin
    of the whole window: through the table's SQL they pass SIGNIFICANCE_MIN
    about as often as a normal distribution goes 3 standard deviations up
    (0.135 %), a little more as the floor scatters. In a window of 6 bins a
    side a ring of 4 half widths, 24 bins, would let 0.6 % pass: it holds
    FLOOR_RING_MIN_BINS."""
    import numpy as np
    rng = np.random.default_rng(stretches * half_width)
    half = ring_reach(half_width)
    j = np.arange(-half, half + 1)
    x = np.concatenate([as_the_table_measures(simulated_files(rng, 5000, stretches, half), j, stretches,
                                              half_width)["x"] for _ in range(40)])
    z = sql_of_each(pg, build.significance("t.x", str(stretches), str(2 * half_width + 1)), x=x)
    passed = np.mean(np.array(z) >= build.SIGNIFICANCE_MIN)
    assert 0.0014 < passed < 0.0024


def test_n_is_about_n_by_chance_in_a_file_with_a_line_and_scatters_by_n_spread_times_its_root(pg):
    """One stretch, a window of 42 bins a side, a strong line in its middle:
    the bins of the wings above WING_FLOOR_FACTOR floors, N, number 'N by
    chance' and up to 12 % more (the floor scatters), and scatter by about
    N_SPREAD times its root (neighbouring bins share their fluctuations)."""
    import numpy as np
    rng = np.random.default_rng(42)
    half_width, half = 42, ring_reach(42)
    j = np.arange(-half, half + 1)
    window = np.abs(j) <= half_width
    counts = []
    for _ in range(20):
        psd = simulated_files(rng, 5000, 1, half, power=1000.0)
        m = as_the_table_measures(psd, j, 1, half_width)
        wing = window & (np.abs(j[None, :] - m["peak"][:, None]) > build.LINE_NEAR_BINS)
        counts.extend((wing & (psd > build.WING_FLOOR_FACTOR * m["floor"][:, None])).sum(axis=1))
        assert set(wing.sum(axis=1)) == {2 * half_width + 1 - (2 * build.LINE_NEAR_BINS + 1)}
    (chance,) = pg.execute(f"SELECT 68 * exp({build.gamma_tail_ln('1', f'{build.WING_FLOOR_FACTOR}::float8')})"
                           ).fetchone()
    assert 1.0 < np.mean(counts) / chance < 1.12
    assert np.std(counts) / math.sqrt(chance) == pytest.approx(build.N_SPREAD, rel=0.1)


# Files made through the worker's own fine spectrum (metrics.fine_spectrum):
# stretches of 64 s at 256 Hz, so bins of FINE_DF, white noise of FLOOR,
# and mode1's window 2 Hz wide on each side of 41 Hz, where the chunks put
# the line; its ring of the floor reaches from 4 to 12 Hz from it.
LINE_SIM_FS = 256.0
LINE_SIM_HALF_WIDTH_HZ = 2.0
LINE_SIM_ROWS = range(28, 55)


def add_simulated_line_files(conn, rng, make, *, files: int = 100, stretches: int = 1) -> list[dict]:
    """`files` files of levitation L1 whose samples are make(t) plus the
    noise; per file the stored fine spectrum in floors, the bins at j bins
    from 41 Hz, and what as_the_table_measures() makes of it."""
    import numpy as np
    from poldq import metrics
    from poldq.config import Metrics
    conn.execute("INSERT INTO levitations (name, since) VALUES ('L1', %s)", (ago(days=3),))
    conn.execute("INSERT INTO mode_settings (levitation, name, f0_hz, half_width_hz) VALUES ('L1', 'mode1', 41.0, %s)",
                 (LINE_SIM_HALF_WIDTH_HZ,))
    cfg = Metrics(fine_top_hz=LINE_SIM_ROWS.stop, fine_stretch_s=1 / FINE_DF)
    n = round(stretches * LINE_SIM_FS / FINE_DF)
    t = np.arange(n) / LINE_SIM_FS
    sigma = math.sqrt(FLOOR * LINE_SIM_FS / 2)          # a one-sided PSD of FLOOR
    first = LINE_SIM_ROWS.start * 64
    j = np.arange(first, LINE_SIM_ROWS.stop * 64) - LINE_BIN
    made = []
    for i in range(files):
        rows = {row["hz"]: row["db"] for row in metrics.fine_spectrum(make(t) + rng.normal(scale=sigma, size=n),
                                                                      LINE_SIM_FS, cfg)}
        db = np.concatenate([rows[hz] for hz in LINE_SIM_ROWS])
        path = f"R/S{i:03d}.tdms"
        add_mode_file(conn, path, ago(minutes=10 * i + 5), stretches=stretches, rows=LINE_SIM_ROWS,
                      db=lambda k, db=db: int(db[k - first]))
        psd = 10 ** (db / 1000) / FLOOR
        measured = as_the_table_measures(psd[None, :], j, stretches, round(LINE_SIM_HALF_WIDTH_HZ * 64))
        m = {key: value[0] if np.ndim(value) else value for key, value in measured.items()}
        made.append({"path": path, "psd": psd, "j": j, **m})
    return made


def clear_of_line(d, sum5: float):
    """Whether a bin `d` bins from the strongest bin lies beyond the line's
    own shape, as build.clear_of_line() describes it: more than
    LINE_NEAR_BINS away, and where a steady line of the PSD `sum5` in its 5
    bins could put less than LEAK_SHARE of the floor (1 here)."""
    v = d - build.LINE_BINS / 2
    return (d > build.LINE_NEAR_BINS) & (
        math.pi ** 2 * v ** 2 * (v ** 2 - 1) ** 2 * build.LEAK_SHARE * build.HANN_SPREAD >= sum5)


def wing_bins(file: dict) -> "np.ndarray":
    """The bins of the window that N counts."""
    import numpy as np
    window = np.abs(file["j"]) <= round(LINE_SIM_HALF_WIDTH_HZ * 64)
    return window & clear_of_line(np.abs(file["j"] - file["peak"]), file["excess"] + 5)


def n_and_chance(conn, made: list[dict], stretches: int) -> tuple[int, float]:
    """N and 'N by chance' summed over the files, from the table; each
    file's 'N by chance' checked against the bins wing_bins() counts."""
    rows = table_rows(conn)
    tail = sum(math.exp(-5 * stretches) * (5 * stretches) ** j / math.factorial(j) for j in range(stretches))
    total_n, total_chance = 0, 0.0
    for file in made:
        row = rows[file["path"]]
        chance = float(row["N by chance"].split(" ± ")[0])
        assert chance == pytest.approx(wing_bins(file).sum() * tail, abs=0.051), file["path"]
        total_n += row["N"]
        total_chance += wing_bins(file).sum() * tail
    return total_n, total_chance


@pytest.mark.parametrize(("height", "at", "stretches"), [
    (1e4, 0.0, 1), (1e4, 0.5, 1), (1e7, 0.0, 1), (1e7, 0.5, 1), (1e10, 0.0, 1), (1e10, 0.5, 1), (1e10, 0.5, 3)])
def test_n_leaves_out_the_bins_that_a_steady_line_leaks_into(pg, height, at, stretches):
    """A steady sine in white noise, its peak PSD (centred on a bin) `height`
    floors, on a bin or halfway between bins, of a random phase in each of
    100 files: through the table's SQL, N is 'N by chance' (up to 12 % more,
    as the floor scatters) within three times its spread. Of a line halfway
    between bins the Hann window puts more than a floor into the bins
    beyond LINE_NEAR_BINS from about 4e6 floors on: counted from there, N
    would hold the window's response, twenty times 'N by chance' for 1e10.
    The force noise greys the bins that N leaves out."""
    import numpy as np
    rng = np.random.default_rng(round(math.log10(height)) * 10 + round(2 * at) + stretches)
    amplitude = math.sqrt(2 * build.HANN_SPREAD * FINE_DF * height * FLOOR)

    def sine(t):
        return amplitude * np.sin(2 * np.pi * (LINE_BIN + at) * FINE_DF * t + rng.uniform(0, 2 * np.pi))

    made = add_simulated_line_files(pg, rng, sine, stretches=stretches)
    n, chance = n_and_chance(pg, made, stretches)
    spread = 3 * build.N_SPREAD * math.sqrt(chance)
    assert chance - spread <= n <= 1.12 * chance + spread, (n, chance)
    old = sum(int(np.sum((np.abs(f["j"]) <= 128) & (np.abs(f["j"] - f["peak"]) > build.LINE_NEAR_BINS)
                         & (f["psd"] > build.WING_FLOOR_FACTOR * f["floor"]))) for f in made)
    if height == 1e10 and at == 0.5:
        assert old > 10 * (chance + spread)
    first = made[0]
    left_out = sum(not clear_of_line(d, first["excess"] + 5) for d in range(1, 256))
    force = mode_panel(pg, FORCE_NOISE, file=[first["path"]], span=["10%"])
    grey = [r[build.NEAR_SERIES] is not None for r in force]
    assert sum(grey) == 2 * left_out


def test_n_still_counts_the_wings_of_a_line_driven_by_force_noise(pg):
    """A mode under a white force that rings down in 1000 s, halfway between
    bins: in a stretch of 64 s a nearly steady line, about 1e7 times the
    floor, with wings that fall off as 1/offset^2, a Lorentzian of half width
    f / 2Q, and stand 5 floors high 1.5 Hz from the line. N leaves out more
    than LINE_NEAR_BINS bins next to the line and counts the wings beyond
    as often as they pass 5 floors: each bin is an exponential draw whose
    mean is the Lorentzian plus the floor."""
    import numpy as np
    from scipy.signal import lfilter
    rng = np.random.default_rng(77)
    tau = 1000.0                                        # s
    gamma = 1 / (2 * math.pi * tau)                     # Hz, the half width at half maximum
    power = 5 * FLOOR * math.pi * 1.5 ** 2 / gamma      # V^2: 5 floors at 1.5 Hz
    rho = math.exp(-1 / (LINE_SIM_FS * tau))

    def thermal(t):
        kicks = (rng.normal(size=t.size) + 1j * rng.normal(size=t.size)) * math.sqrt((1 - rho ** 2) / 2)
        kicks[0] = (rng.normal() + 1j * rng.normal()) / math.sqrt(2)
        return math.sqrt(2 * power) * np.real(lfilter([1.0], [1.0, -rho], kicks)
                                               * np.exp(2j * np.pi * (LINE_BIN + 0.5) * FINE_DF * t))

    made = add_simulated_line_files(pg, rng, thermal, files=30)
    n, chance = n_and_chance(pg, made, 1)
    expected = 0.0
    for f in made:
        wings = power * gamma / math.pi / (gamma ** 2 + ((f["j"] - 0.5) * FINE_DF) ** 2) / FLOOR
        expected += np.sum(np.exp(-build.WING_FLOOR_FACTOR * f["floor"] / (wings + 1))[wing_bins(f)])
    left_out = [sum(not clear_of_line(d, f["excess"] + 5) for d in range(1, 256)) for f in made]
    assert np.median(left_out) > build.LINE_NEAR_BINS + 4
    assert n == pytest.approx(expected, rel=0.05) and n > 30 * chance


@pytest.mark.parametrize("stretches", [1, 3])
def test_the_upper_limit_lies_below_a_line_in_at_most_5_percent_of_the_files(pg, stretches):
    """Files of white noise and a steady line of q floors x bin width, in a
    window of 12 bins a side, the upper limit through the table's SQL for
    every file: for every q at most 5 % of the files have a limit below the
    line, and for a strong line nearly 5 % (it is not far too high). The
    excess of a strong line scatters by the table's error,
    sqrt((LINE_NOISE_STD^2 + 2 LINE_CROSS q) / k) floors."""
    import numpy as np
    rng = np.random.default_rng(10 + stretches)
    half_width, half = 12, ring_reach(12)
    j = np.arange(-half, half + 1)
    below = {}
    for q in (5, 10, 15, 20, 30, 60, 200):
        m = as_the_table_measures(simulated_files(rng, 10_000, stretches, half, power=q), j, stretches, half_width)
        limit = np.array(sql_of_each(pg, build.upper_limit("greatest(t.e, 0)", str(stretches)), e=m["excess"]))
        below[q] = np.mean(limit * m["floor"] < q)
    assert all(share < 0.055 for share in below.values()) and below[200] > 0.035
    assert np.std(m["excess"] * m["floor"]) == pytest.approx(
        math.sqrt((build.LINE_NOISE_STD ** 2 + 2 * build.LINE_CROSS * 200) / stretches), rel=0.05)


def test_the_table_measures_simulated_files_as_the_tests_above_do(pg):
    """Simulated fine spectra of 1/64 Hz from 30 to 50 Hz, the chunks' line
    at 41 Hz, stored as the worker stores them: noise alone, lines of 10 to
    300 floors x bin width, in the middle of the window or 5 or 10 bins
    away, one stretch or three. The table's numbers are those of
    as_the_table_measures() and of the formulas of these tests, so that what
    the simulations above find holds for the table."""
    import numpy as np
    add_mode_files(pg)
    rng = np.random.default_rng(64)
    half = LINE_BIN - 30 * 64
    j = np.arange(-half, 50 * 64 - LINE_BIN)
    files = {"R/E1.tdms": (1, 0, 0), "R/E2.tdms": (1, 30, 0), "R/E3.tdms": (1, 300, 10), "R/E4.tdms": (3, 30, 0),
             "R/E5.tdms": (1, 10, -5)}
    want = {}
    for n, (path, (stretches, power, at)) in enumerate(files.items()):
        psd = simulated_files(rng, 1, stretches, half, power=power, at=at)[:, :j.size]
        db = np.round(1000 * np.log10(psd[0] * FLOOR)).astype(int)
        add_mode_file(pg, path, ago(hours=10, minutes=10 * n), stretches=stretches,
                      db=lambda k, db=db: int(db[k - 30 * 64]))
        stored = 10 ** (db / 1000) / FLOOR
        m = {key: value[0] if np.ndim(value) else value
             for key, value in as_the_table_measures(stored[None, :], j, stretches, 32).items()}
        assert m["searched"] == WINDOW_BINS
        window = stored[np.abs(j) <= 32]
        assert np.sum(window == window.max()) == 1                              # one strongest bin
        r = math.sqrt(max(m["below"], m["above"]) / m["x"])
        between = min(0.5, max(0.0, (2 * r - 1) / (r + 1))) * (1 if m["above"] >= m["below"] else -1)
        floor = m["floor"] * FLOOR
        power = max(m["excess"], 0) * floor * FINE_DF
        noise = math.sqrt((build.LINE_NOISE_STD ** 2 + 2 * build.LINE_CROSS * max(m["excess"], 0)) / stretches)
        want[path] = {
            "floor": math.sqrt(floor), "significance": significance_of(m["x"], stretches, WINDOW_BINS),
            "f": (LINE_BIN + m["peak"] + between) * FINE_DF, "rms": math.sqrt(power),
            "error": noise * floor * FINE_DF / (2 * math.sqrt(power)) if power else None,
            "limit": math.sqrt(upper_limit_of(m["excess"], stretches) * floor * FINE_DF)}
    rows = table_rows(pg)
    for path, w in want.items():
        got = rows[path]
        counted = w["significance"] >= build.SIGNIFICANCE_MIN
        assert got["floor"] == pytest.approx(w["floor"], rel=1e-9), path
        assert got["significance"] == pytest.approx(w["significance"], abs=1e-3), path
        assert got[LIMIT] == pytest.approx(w["limit"], rel=1e-5), path
        assert (got["f (Hz)"], got["rms"], got["±"]) == ((
            pytest.approx(w["f"]), pytest.approx(w["rms"]), pytest.approx(w["error"], rel=1e-5))
            if counted else (None, None, None)), path
    # Noise alone does not count; the lines of 30 floors and more do, wherever they are in the window.
    assert [rows[path]["significance"] >= build.SIGNIFICANCE_MIN for path in files] == [False, True, True, True, False]


def test_with_a_q_the_5_bins_of_a_thermal_line_give_its_mean_square(pg):
    """A mode of quality factor Q at f under white force noise: a complex
    Ornstein-Uhlenbeck envelope whose amplitude rings down in tau = Q / (pi f),
    a Lorentzian line of half width at half maximum f / 2Q. Through the
    worker's fine spectrum, its 5 bins over the share that build.line_share()
    gives them, (2/pi) atan(5 Q df / f), hold its mean square over many files
    within 6 %; without that share they hold 44 and 73 % of it, and with the
    full width taken for the half width 85 and 25 % more."""
    import numpy as np
    from scipy.signal import lfilter
    from poldq import metrics
    from poldq.config import Metrics
    fs, seconds, f = 16.0, 600.0, 4.0 + 0.3 / 600
    n = int(fs * seconds)
    cfg = Metrics(fine_top_hz=fs / 2, fine_stretch_s=seconds)
    rng = np.random.default_rng(8)
    t = np.arange(n) / fs
    for tau, without in [(30.0, 0.44), (100.0, 0.73)]:
        q = math.pi * f * tau
        rho = math.exp(-1 / (fs * tau))
        sums, squares = [], []
        for _ in range(300):
            kicks = (rng.normal(size=n) + 1j * rng.normal(size=n)) * math.sqrt((1 - rho ** 2) / 2)
            kicks[0] = (rng.normal() + 1j * rng.normal()) / math.sqrt(2)
            x = np.real(lfilter([1.0], [1.0, -rho], kicks) * np.exp(2j * np.pi * f * t))
            psd = 10 ** (np.array([v for row in metrics.fine_spectrum(x, fs, cfg) for v in row["db"]]) / 1000)
            peak = int(np.argmax(psd))
            sums.append(psd[peak - 2:peak + 3].sum() / seconds)
            squares.append(np.mean(x ** 2))
        (share,) = pg.execute(f"SELECT {build.line_share('%(df)s::float8', '%(q)s::float8', '%(f)s::float8')}",
                              {"df": 1 / seconds, "q": q, "f": f}).fetchone()
        assert np.mean(sums) / share / np.mean(squares) == pytest.approx(1, abs=0.06), tau
        assert np.mean(sums) / np.mean(squares) == pytest.approx(without, abs=0.03), tau
        full_width = 2 / math.pi * math.atan(2.5 * q / seconds / f)
        assert np.mean(sums) / full_width / np.mean(squares) > 1.2, tau


# --- Q per mode, from the volts alone --------------------------------------------------
# Both Q tables are Q_SQL of build.py with another scope. Rows made up for
# the edges of each gate, then a record simulated through the worker's own
# code (metrics.compute). All values are invented.

Q_TABLES = {"signal": "Q per mode over the time range",
            "precalibration": "Q per mode (newest levitation that gives one)"}
WALL_Q_COLUMNS = ("mode", "levitation", "Q", "tau (s)", "verdict")
Q_CHUNK_S = 60.0  # the chunks of the made-up rows; their spectra_low.df_hz is 1 / Q_CHUNK_S
LN2 = math.log(2)


def fmt(moment: datetime) -> str:
    """A time as Grafana sends it."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def q_table(conn, dashboard: str, time_range: tuple[str, str] = DAY, runs: tuple[str, ...] = ("R",),
            modes: tuple[str, ...] = ("mode1",)) -> list[dict]:
    """The rows of the Q table of `dashboard`, as {column: value}."""
    raw = panel_sql(dashboard, Q_TABLES[dashboard])
    cursor = conn.execute(as_grafana_sends_it(raw, *time_range, run=list(runs), mode=list(modes)))
    return [dict(zip([c.name for c in cursor.description], row)) for row in cursor.fetchall()]


def q_rows(chunks: int, steps: int, *, ring_downs: float, isotropy: float = 1.0,
           noise_share: float = 0.0) -> list[tuple]:
    """Rows (line power, noise PSD, drive, its noise part) of `chunks` chunks
    that give the Q table these numbers. The rms of the line alternates
    between 1 + e and 1 - e volts, so that every radial part of a step is
    (2 e)^2 and the median line power 1 + e^2. The last `steps` chunks have
    the drive d and the noise part noise_share * d, the others none (as the
    first chunk of a file). e and d follow from the definitions in Q_SQL."""
    assert chunks % 2 == 0  # the median of the line power is that of (1 - e)^2 and (1 + e)^2
    c = isotropy * build.RADIAL_STEP_S * build.CHI_SQUARE_1_MEDIAN * (1 + noise_share) / (4 * LN2)  # e^2 / d
    d = ring_downs / (chunks * Q_CHUNK_S / 2 * (1 + noise_share - noise_share * LN2) - ring_downs * c)
    e = math.sqrt(c * d)
    return [((1 + (-1) ** i * e) ** 2, None, *((d, noise_share * d) if i >= chunks - steps else (None, None)))
            for i in range(chunks)]


def q_expected(rows: list[tuple], f_hz: float) -> dict:
    """tau, Q, Q (means) and P median / mean of `rows` (see q_rows) by the
    definitions of the panel descriptions, in plain Python."""
    p = [power - build.LINE_BINS * (noise or 0.0) / Q_CHUNK_S for power, noise, _d, _n in rows]
    stepped = [(drive, noise) for _p, _psd, drive, noise in rows if drive is not None]
    drive = (statistics.median(d + n for d, n in stepped) / LN2 - statistics.median(n for _d, n in stepped))
    tau = 2 * statistics.median(p) / LN2 / drive
    return {"tau (s)": tau, "Q": math.pi * f_hz * tau,
            "Q (means)": 2 * math.pi * f_hz * statistics.fmean(p) / statistics.fmean(d for d, _n in stepped),
            "P median / mean": statistics.median(p) / statistics.fmean(p)}


def add_q_file(conn, path: str, levitation: str, start: datetime, rows: list[tuple], *,
               mode: str = "mode1", f_hz: float = 3.0, every_s: float = Q_CHUNK_S) -> None:
    """A file of chunks of Q_CHUNK_S, one every `every_s` from `start`, all in
    lock, with `rows` (see q_rows) of `mode` at f_hz."""
    times = [start + timedelta(seconds=every_s * i) for i in range(len(rows))]
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, levitation,"
                 " worker_version) VALUES (%s, %s, %s, 1, now(), %s, %s, 20.0, %s, 'test')",
                 (path, *path.split("/"), start, times[-1] + timedelta(seconds=Q_CHUNK_S), levitation))
    conn.execute("INSERT INTO spectra_low (path, df_hz, psd) VALUES (%s, %s, '{0}')", (path, 1 / Q_CHUNK_S))
    cursor = conn.cursor()
    cursor.executemany("INSERT INTO chunks (path, t, rms, n_jumps, flat_s) VALUES (%s, %s, 1.0, 0, 0.0)",
                       [(path, t) for t in times])
    cursor.executemany("INSERT INTO modes (path, t, mode, freq_hz, line_power_v2, noise_v2_hz, drive_v2_per_s,"
                       " step_noise_v2_per_s) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                       [(path, t, mode, f_hz, *row) for t, row in zip(times, rows)])


def add_bare_file(conn, path: str, levitation: str, at: datetime) -> None:
    """A file of one chunk without modes, from `at`: the first file of a
    levitation, at its lift-off, or a file that ends one."""
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, levitation,"
                 " worker_version) VALUES (%s, %s, %s, 1, now(), %s, %s, 20.0, %s, 'test')",
                 (path, *path.split("/"), at, at + timedelta(seconds=Q_CHUNK_S), levitation))


def add_q_levitations(conn, *levitations: tuple[str, datetime, float]) -> None:
    """Levitations (name, since, f0 of its mode1)."""
    for name, since, f0 in levitations:
        conn.execute("INSERT INTO levitations (name, since) VALUES (%s, %s)", (name, since))
        conn.execute("INSERT INTO mode_settings (levitation, name, f0_hz) VALUES (%s, 'mode1', %s)", (name, f0))


# The rows of a mode that passes every gate (see q_rows), and the cases
# below, each a change of it: one gate a little inside or outside its limit.
# The limits are written out, so that a change of a gate shows here.
Q_PASSES = {"chunks": 200, "steps": 199, "ring_downs": 20.0, "isotropy": 1.0, "noise_share": 0.1}
NOT_RANDOM, TOO_WEAK = "steps not a random force", "line too weak for steps"
# name: (change, the verdict; None for no row)
Q_GATE_CASES = {
    "ok": ({}, "ok"),
    "short": ({"ring_downs": 9.6}, "9.6 tau in lock, 10 needed"),
    # Rounded, 9.97 would read as the 10 it is short of.
    "just short": ({"ring_downs": 9.97}, "9.9 tau in lock, 10 needed"),
    "just long enough": ({"ring_downs": 10.4}, "ok"),
    "radial part too small": ({"isotropy": 0.77}, NOT_RANDOM),
    "radial part just large enough": ({"isotropy": 0.83}, "ok"),
    "radial part just small enough": ({"isotropy": 1.2}, "ok"),
    "radial part too large": ({"isotropy": 1.3}, NOT_RANDOM),
    "too few chunks with a step": ({"steps": 96}, TOO_WEAK),
    "just enough chunks with a step": ({"steps": 104}, "ok"),
    "noise just small enough": ({"noise_share": 0.29}, "ok"),
    "noise too large": ({"noise_share": 0.31}, TOO_WEAK),
    "too few steps": ({"chunks": 100, "steps": 59}, None),
    "just enough steps": ({"chunks": 100, "steps": 60}, "ok"),
}


@pytest.mark.parametrize(("change", "verdict"), list(Q_GATE_CASES.values()), ids=list(Q_GATE_CASES))
def test_q_is_shown_only_where_every_gate_holds(pg, change, verdict):
    """Q and tau are shown where the time in lock holds Q_MIN_RING_DOWNS
    ring-down times, the steps are those of a random force and the line is
    strong enough for steps; otherwise the verdict says why not. Fewer than
    Q_MIN_STEPS steps give no row. Both tables judge alike (the levitation
    began two days before, so the wall counts these chunks too, and it is
    the only one: the wall shows its row, whether it gives a Q or not)."""
    numbers = {**Q_PASSES, **change}
    add_q_levitations(pg, ("L", NOW - timedelta(days=2), 3.0))
    add_bare_file(pg, "R/lift_off.tdms", "L", NOW - timedelta(days=2))
    rows = q_rows(**numbers)
    add_q_file(pg, "R/a.tdms", "L", NOW - timedelta(hours=6), rows)
    shown = q_table(pg, "signal")
    if verdict is None:
        assert shown == [] and q_table(pg, "precalibration") == []
        return
    (row,) = shown
    assert (row["levitation"], row["mode"], row["f (Hz)"]) == ("L", "3.00 Hz (mode1)", 3.0)
    assert row["verdict"] == verdict and row["steps"] == numbers["steps"]
    assert row["time in lock / tau"] == pytest.approx(numbers["ring_downs"], rel=1e-9)
    assert row["step isotropy"] == pytest.approx(numbers["isotropy"], rel=1e-9)
    assert row["P median / mean"] == pytest.approx(1.0)
    expected = q_expected(rows, 3.0)
    assert expected["tau (s)"] == pytest.approx(numbers["chunks"] * Q_CHUNK_S / numbers["ring_downs"])
    for column in ("tau (s)", "Q", "Q (means)"):
        assert row[column] == (pytest.approx(expected[column], rel=1e-9) if verdict == "ok" else None)
    assert q_table(pg, "precalibration") == [{key: row[key] for key in WALL_Q_COLUMNS}]


def test_q_needs_neighbouring_chunks_in_lock(pg):
    """Only chunks whose readout is in lock (inferred) count. The radial part
    of a step needs the chunk before it: without neighbours the steps cannot
    be judged, and Q is withheld (shown as a dash)."""
    add_q_levitations(pg, ("L", NOW - timedelta(days=1), 3.0))
    rows = q_rows(**Q_PASSES)
    start = NOW - timedelta(hours=6)
    # Fifty chunks more, with a line and steps a hundred times larger, out of lock.
    add_q_file(pg, "R/a.tdms", "L", start, rows + [(100 * power, None, 100 * drive, 0.0)
                                                   for power, _psd, drive, _n in rows[-50:]])
    pg.execute("UPDATE chunks SET flat_s = %s WHERE t >= %s",
               (build.OUT_OF_LOCK_FLAT_S, start + timedelta(seconds=Q_CHUNK_S * len(rows))))
    (row,) = q_table(pg, "signal")
    assert row["steps"] == Q_PASSES["steps"] and row["verdict"] == "ok"
    assert row["Q"] == pytest.approx(q_expected(rows, 3.0)["Q"], rel=1e-9)
    add_q_file(pg, "R/b.tdms", "L", NOW - timedelta(hours=20), rows, mode="mode2", every_s=2 * Q_CHUNK_S)
    pg.execute("INSERT INTO mode_settings (levitation, name, f0_hz) VALUES ('L', 'mode2', 3.0)")
    (row,) = q_table(pg, "signal", modes=("mode2",))
    assert (row["step isotropy"], row["Q"], row["verdict"]) == (None, None, "steps cannot be judged")


def test_without_the_length_of_the_chunks_the_time_in_lock_is_not_known(pg):
    """The time in lock is the number of chunks over the frequency step of
    their spectra (table spectra_low). Without it the number of ring-down
    times is not known, and Q is withheld."""
    add_q_levitations(pg, ("L", NOW - timedelta(days=2), 3.0))
    add_bare_file(pg, "R/lift_off.tdms", "L", NOW - timedelta(days=2))
    add_q_file(pg, "R/a.tdms", "L", NOW - timedelta(hours=6), q_rows(**Q_PASSES))
    pg.execute("DELETE FROM spectra_low")
    (row,) = q_table(pg, "signal")
    assert (row["time in lock / tau"], row["Q"], row["verdict"]) == (None, None, "time in lock not known")
    assert q_table(pg, "precalibration") == [{key: row[key] for key in WALL_Q_COLUMNS}]


def test_a_mode_whose_steps_lie_within_the_detection_noise_has_no_row(pg):
    """Where the median step is not above the median of the detection
    noise's part of it, there is no drive to work out tau from: no row, in
    either table."""
    add_q_levitations(pg, ("L", NOW - timedelta(days=2), 3.0))
    add_bare_file(pg, "R/lift_off.tdms", "L", NOW - timedelta(days=2))
    # The worker takes the noise's expected part off each step, so a step
    # within the noise leaves a drive below 0.
    add_q_file(pg, "R/a.tdms", "L", NOW - timedelta(hours=6),
               [(power, psd, drive and -0.4 * noise, noise) for power, psd, drive, noise in q_rows(**Q_PASSES)])
    assert q_table(pg, "signal") == [] and q_table(pg, "precalibration") == []


PUSHED = "pushes: Q may be 2x off"


def with_pushes(every: int) -> list[tuple]:
    """Rows (see q_rows) of 400 chunks, one in `every` pushed to 30 times the
    line power, with a drive 30 times larger; noise in the line's bins of a
    twentieth of the median line power, and step noise that differs from
    chunk to chunk."""
    return [(power * (30 if i % every == every - 1 else 1), 0.05 * Q_CHUNK_S / build.LINE_BINS,
             drive and drive * (30 if i % every == every - 1 else 1), noise and noise * (1 + (i % 7) / 3))
            for i, (power, _psd, drive, noise) in enumerate(q_rows(400, 399, ring_downs=30.0, noise_share=0.1))]


@pytest.mark.parametrize(("every", "verdict"), [(5, PUSHED), (15, PUSHED), (20, "ok")])
def test_q_comes_from_medians_less_the_detection_noise(pg, every, verdict):
    """Medians over ln 2 for the means, so that pushes, which carry much
    energy in few chunks, move Q little; the detection noise in the line's
    bins and in the steps is taken off. 'P median / mean' below 0.5 says
    that pushes carry energy: Q is still shown, with that warning."""
    add_q_levitations(pg, ("L", NOW - timedelta(days=1), 3.0))
    rows = with_pushes(every)
    add_q_file(pg, "R/a.tdms", "L", NOW - timedelta(hours=10), rows)
    (row,) = q_table(pg, "signal")
    expected = q_expected(rows, 3.0)
    assert row["verdict"] == verdict
    assert row["P median / mean"] == pytest.approx(expected["P median / mean"], rel=1e-9)
    assert (row["P median / mean"] < 0.5) == (verdict == PUSHED)
    for column in ("tau (s)", "Q", "Q (means)"):
        assert row[column] == pytest.approx(expected[column], rel=1e-9)


def pushed(rows: list[tuple], times: float) -> list[tuple]:
    """`rows` (see q_rows) with every step `times` as large: a short tau."""
    return [(power, psd, drive and times * drive, noise and times * noise) for power, psd, drive, noise in rows]


def drifting(rows: list[tuple], first: float, last: float) -> list[tuple]:
    """`rows` (see q_rows) with the line power times `first` at the first
    chunk, times `last` at the last and in between in proportion, so that
    the medians change with every chunk left out or added."""
    return [(power * (first + (last - first) * i / (len(rows) - 1)), *rest) for i, (power, *rest) in enumerate(rows)]


def add_q_modes(conn, levitation: str, **f0: float | None) -> None:
    """Modes of a levitation, by name, with their f0 (Hz; None: not known)."""
    conn.cursor().executemany("INSERT INTO mode_settings (levitation, name, f0_hz) VALUES (%s, %s, %s)",
                              [(levitation, name, f0_hz) for name, f0_hz in f0.items()])


# Changes of Q_PASSES (see q_rows) that withhold Q, and their verdicts.
SHORT, SHORT_VERDICT = {"ring_downs": 5.0}, "5.0 tau in lock, 10 needed"
NOT_ISOTROPIC = {"isotropy": 1.3}
WEAK = {"steps": 96}
# Time ranges the wall's Q table does not follow: the last day, a day long
# before the data, and all of it.
TIME_RANGES = [DAY, ("2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z"),
               (fmt(NOW - timedelta(days=60)), fmt(NOW))]


def wall_row(mode: str, levitation: str, rows: list[tuple] | None, verdict: str, f0: float) -> dict:
    """The row the wall's Q table shows for `rows` (see q_rows) of a mode at
    f0, measured at f0; `rows` None for a row whose Q is withheld."""
    expected = q_expected(rows, f0) if rows else {"Q": None, "tau (s)": None}
    return {"mode": f"{f0:.2f} Hz ({mode})", "levitation": levitation,
            "Q": expected["Q"] and pytest.approx(expected["Q"], rel=1e-9),
            "tau (s)": expected["tau (s)"] and pytest.approx(expected["tau (s)"], rel=1e-9), "verdict": verdict}


def test_the_wall_shows_each_mode_from_the_newest_levitation_that_gives_its_q(pg):
    """One row per mode: of the newest 3 levitations that have a file of the
    chosen runs with times, the newest that gives a Q for the mode, else the
    newest that has a row for it, whose verdict says why Q is withheld;
    'levitation' says which. A Q with the verdict on pushes is a Q. A
    fourth levitation is not looked at. A levitation without a file of the
    chosen runs with times takes no place among the three. One younger than
    36 hours takes one, but none of its chunks count yet. Newest is by
    `since`, not by name. The time range does not matter."""
    f0 = {"mode1": 3.0, "mode2": 4.0, "mode3": 5.0, "mode4": 6.0, "mode5": 7.0, "mode6": 8.0}
    # Rows that give a Q, different for each levitation, so that Q tells
    # which levitation it is from.
    gives = {name: q_rows(200, 199, ring_downs=ring_downs)
             for name, ring_downs in [("L5", 40.0), ("L4", 30.0), ("L3", 25.0), ("L2", 20.0), ("L1", 15.0)]}
    withheld = {"short": q_rows(**{**Q_PASSES, **SHORT}), "not isotropic": q_rows(**{**Q_PASSES, **NOT_ISOTROPIC}),
                "weak": q_rows(**{**Q_PASSES, **WEAK})}
    pushes = with_pushes(5)
    # Per levitation, the newest first, so that the order of their names is
    # not that of time: days since it began, its run, and the rows of each
    # mode (none: no row).
    levitations = {
        # Only run S has a file with times here; run R has one without.
        "L1": (5, "S", {mode: gives["L1"] for mode in f0}),
        "L2": (10, "R", {"mode1": gives["L2"], "mode2": withheld["short"], "mode3": withheld["weak"],
                         "mode6": pushes}),
        "L3": (20, "R", {"mode1": gives["L3"], "mode2": withheld["not isotropic"], "mode3": withheld["short"],
                         "mode4": gives["L3"], "mode6": gives["L3"]}),
        "L4": (30, "R", {"mode1": gives["L4"], "mode2": gives["L4"], "mode3": withheld["not isotropic"],
                         "mode4": gives["L4"]}),
        "L5": (40, "R", {"mode3": gives["L5"], "mode5": gives["L5"]}),
    }
    for name, (days, run, modes) in levitations.items():
        since = NOW - timedelta(days=days)
        pg.execute("INSERT INTO levitations (name, since) VALUES (%s, %s)", (name, since))
        add_q_modes(pg, name, **f0)
        add_bare_file(pg, f"{run}/{name}_lift_off.tdms", name, since)
        # The chunks begin two days after the lift-off, after its first 36
        # hours, and end long before the levitation's last 6 hours.
        for mode, rows in modes.items():
            add_q_file(pg, f"{run}/{name}_{mode}.tdms", name, since + timedelta(days=2), rows, mode=mode,
                       f_hz=f0[mode])
        add_bare_file(pg, f"{run}/{name}_end.tdms", name, since + timedelta(days=3))
    pg.execute("INSERT INTO files (path, run, name, size_bytes, mtime, levitation, worker_version)"
               " VALUES ('R/no_times.tdms', 'R', 'no_times.tdms', 1, %s, 'L1', 'test')", (NOW,))
    modes = tuple(f0)

    expected = [
        wall_row("mode1", "L2", gives["L2"], "ok", f0["mode1"]),  # the newest gives Q
        wall_row("mode2", "L4", gives["L4"], "ok", f0["mode2"]),  # the third newest gives Q
        wall_row("mode3", "L2", None, TOO_WEAK, f0["mode3"]),  # only the fourth newest gives Q
        wall_row("mode4", "L3", gives["L3"], "ok", f0["mode4"]),  # no row in the newest
        # mode5: only the fourth newest has a row
        wall_row("mode6", "L2", pushes, PUSHED, f0["mode6"]),  # the newest gives Q, with pushes
    ]
    for time_range in TIME_RANGES:
        assert q_table(pg, "precalibration", time_range, modes=modes) == expected
    # Run S alone: its only levitation, L1.
    assert q_table(pg, "precalibration", runs=("S",), modes=modes) == [
        wall_row(mode, "L1", gives["L1"], "ok", f0[mode]) for mode in modes]

    # A levitation that began 12 hours ago: it is one of the newest three, so
    # L4 is no longer looked at, but its chunks do not count yet.
    young = NOW - timedelta(hours=12)
    pg.execute("INSERT INTO levitations (name, since) VALUES ('L0', %s)", (young,))
    add_q_modes(pg, "L0", **f0)
    add_bare_file(pg, "R/L0_lift_off.tdms", "L0", young)
    for mode in modes:
        add_q_file(pg, f"R/L0_{mode}.tdms", "L0", young + timedelta(hours=1), gives["L2"], mode=mode, f_hz=f0[mode])
    for time_range in TIME_RANGES:
        assert q_table(pg, "precalibration", time_range, modes=modes) == [
            expected[0], wall_row("mode2", "L2", None, SHORT_VERDICT, f0["mode2"]), *expected[2:]]


def test_the_wall_counts_the_days_and_hours_of_each_levitation_from_its_own_files(pg):
    """Of each levitation the wall counts the chunks of the chosen runs from 7
    days before the end of its own newest file of those runs, but none of
    the first 36 hours after the start of its own first file of any run (the
    lift-off, not the time the levitation was set up) and, once a newer
    levitation exists, none of the last 6 hours before the end of that
    newest file, whatever the time range: the Q that Signal's table gives
    over exactly that span."""
    days, settle_hours, end_hours = 7, 36, 6  # Q_SPAN_DAYS, Q_SETTLE_HOURS and Q_END_HOURS, written out
    # LA began long before the 7 days of its newest file of run R, and has
    # ended: LB began after it. A file of run S ends a day after that file,
    # and moves nothing; another lies within the span, with modes, and does
    # not count.
    a_since, a_end = NOW - timedelta(days=30), NOW - timedelta(days=12)
    a_until = a_end - timedelta(hours=end_hours)
    # LB began less than 7 days and 36 hours ago. It was set up six hours
    # before its lift-off, which is a file of run S. Its modes ring down
    # towards their level until just before the 36 hours are over, then rise
    # slowly; it is the newest levitation, so its last hours count.
    b_lift_off = NOW - timedelta(days=4)
    b_settled = b_lift_off + timedelta(hours=settle_hours)
    pg.execute("INSERT INTO levitations (name, since) VALUES ('LA', %s), ('LB', %s)",
               (a_since, b_lift_off - timedelta(hours=6)))
    add_q_modes(pg, "LA", mode1=3.0)
    add_q_modes(pg, "LB", mode2=4.0)
    add_bare_file(pg, "R/a_lift_off.tdms", "LA", a_since)
    add_q_file(pg, "R/a_too_early.tdms", "LA", a_end - timedelta(days=days, minutes=200),
               q_rows(200, 199, ring_downs=12.0, isotropy=0.9))
    add_q_file(pg, "R/a_in_span.tdms", "LA", a_end - timedelta(days=days),
               drifting(q_rows(200, 199, ring_downs=20.0), 1.4, 1.0))
    add_q_file(pg, "S/a_other_run.tdms", "LA", a_end - timedelta(days=3), q_rows(200, 199, ring_downs=40.0))
    # The newest file of LA: 7 hours, ending at a_end, in which the line
    # grows threefold.
    add_q_file(pg, "R/a_newest.tdms", "LA", a_end - timedelta(hours=7),
               drifting(q_rows(420, 419, ring_downs=30.0), 1.0, 3.0))
    add_bare_file(pg, "S/a_later.tdms", "LA", a_end + timedelta(days=1))
    add_bare_file(pg, "S/b_lift_off.tdms", "LB", b_lift_off)
    add_q_file(pg, "R/b_settling.tdms", "LB", b_settled - timedelta(minutes=200),
               drifting(pushed(q_rows(200, 199, ring_downs=30.0), 5), 4.0, 1.0), mode="mode2", f_hz=4.0)
    add_q_file(pg, "R/b_settled.tdms", "LB", b_settled, drifting(q_rows(200, 199, ring_downs=30.0), 1.0, 1.1),
               mode="mode2", f_hz=4.0)
    modes = ("mode1", "mode2")
    second = timedelta(seconds=1)  # Signal's time range includes its end, the wall's span does not

    def signal(levitation: str, time_from: datetime, time_to: datetime = NOW) -> dict:
        (row,) = [row for row in q_table(pg, "signal", (fmt(time_from), fmt(time_to)), modes=modes)
                  if row["levitation"] == levitation]
        return row

    in_span, settled = signal("LA", a_end - timedelta(days=days), a_until - second), signal("LB", b_settled)
    assert (in_span["verdict"], in_span["steps"], settled["verdict"], settled["steps"]) == (
        "ok", 199 + 59, "ok", 199)
    # Moving the start or the end of either span moves Q.
    for time_from in (a_end - timedelta(days=days, minutes=100), a_end - timedelta(days=days) + timedelta(hours=1)):
        assert signal("LA", time_from, a_until - second)["Q"] != pytest.approx(in_span["Q"], rel=1e-6)
    for time_to in (a_until - timedelta(hours=1), a_until + timedelta(hours=1), a_end):
        assert signal("LA", a_end - timedelta(days=days), time_to)["Q"] != pytest.approx(in_span["Q"], rel=1e-6)
    for time_from in (b_settled - timedelta(hours=1), b_settled + timedelta(hours=1)):
        assert signal("LB", time_from)["Q"] != pytest.approx(settled["Q"], rel=1e-6)
    for time_range in TIME_RANGES:
        assert q_table(pg, "precalibration", time_range, modes=modes) == [
            {key: row[key] if key in ("mode", "levitation", "verdict") else pytest.approx(row[key], rel=1e-9)
             for key in WALL_Q_COLUMNS} for row in (in_span, settled)]


def test_the_wall_orders_its_rows_by_the_frequency_of_each_rows_levitation(pg):
    """The rows come in the order of the frequency setting f0 each row's own
    levitation gives its mode, modes without one last, then by name."""
    pg.execute("INSERT INTO levitations (name, since) VALUES ('L1', %s), ('L2', %s)",
               (NOW - timedelta(days=20), NOW - timedelta(days=10)))
    add_q_modes(pg, "L1", mode6=4.0)
    add_q_modes(pg, "L2", mode1=5.0, mode2=3.0, mode3=None, mode4=3.0, mode6=1.0)
    add_bare_file(pg, "R/L1_lift_off.tdms", "L1", NOW - timedelta(days=20))
    add_bare_file(pg, "R/L1_end.tdms", "L1", NOW - timedelta(days=17))
    add_bare_file(pg, "R/L2_lift_off.tdms", "L2", NOW - timedelta(days=10))
    rows = q_rows(**Q_PASSES)
    # mode6 gives no Q in L2, so its row is that of L1, at the f0 of L1.
    add_q_file(pg, "R/L1_mode6.tdms", "L1", NOW - timedelta(days=18), rows, mode="mode6", f_hz=4.0)
    for mode, f_hz in [("mode1", 5.0), ("mode3", 2.0), ("mode4", 3.0), ("mode2", 3.0), ("mode6", 1.0)]:
        add_q_file(pg, f"R/L2_{mode}.tdms", "L2", NOW - timedelta(days=8),
                   q_rows(**{**Q_PASSES, **SHORT}) if mode == "mode6" else rows, mode=mode, f_hz=f_hz)
    shown = q_table(pg, "precalibration", modes=("mode1", "mode2", "mode3", "mode4", "mode6"))
    assert [(row["mode"], row["levitation"]) for row in shown] == [
        ("3.00 Hz (mode2)", "L2"), ("3.00 Hz (mode4)", "L2"), ("4.00 Hz (mode6)", "L1"),
        ("5.00 Hz (mode1)", "L2"), ("f0 not known (mode3)", "L2")]


# Grafana 13.3.2 on the wall's screen, 1920 px wide: a grid unit is
# (1920 - 2 x 16 px of page padding - 23 x 8 px of gaps) / 24 = 71 px, and a
# table is 2 x 8 px of padding and a 2 px border narrower than its panel. A
# column without a width of its own gets an even share of the rest, but at
# least COLUMN.DEFAULT_WIDTH (computeColWidths in TableNG/utils.ts; the
# content-aware widths of feature toggle table.autoColumnWidths are off by
# default). A cell takes 13 px of padding and border (CELL_HORIZONTAL_CHROME),
# a character of the verdicts 7.0 to 7.2 px in Grafana's font (Inter, 14 px),
# and one of a mode's name, mostly digits, up to 7.9 px, measured.
SCREEN_PX, PAGE_PADDING_PX, GRID_GAP_PX, PANEL_CHROME_PX = 1920, 16, 8, 18
AUTO_COLUMN_PX, CELL_CHROME_PX, VERDICT_CHAR_PX, LABEL_CHAR_PX = 150, 13, 7.5, 8.0
# In a browser, not in kiosk, Grafana docks its menu by default: at 1920 px a
# panel across the page then holds a table of 1494 px, not 1870 (measured in
# the UI rig), as on a screen this much narrower.
DOCKED_MENU_PX = 376
WALL_TABLES = [(wall, panel["title"]) for wall in WALLS for panel in DASHBOARDS[wall]["panels"]
               if panel["type"] == "table"]


def column_widths(dashboard: str, title: str, screen_px: float = SCREEN_PX) -> tuple[float, dict[str, float]]:
    """The width of the table of a panel on a screen of `screen_px`, the
    wall's by default, and of each of its columns (px)."""
    (panel,) = [p for p in (SETTINGS if dashboard == "settings" else DASHBOARDS[dashboard])["panels"]
                if p["title"] == title]
    unit = (screen_px - 2 * PAGE_PADDING_PX - (build.GRID_COLUMNS - 1) * GRID_GAP_PX) / build.GRID_COLUMNS
    w = panel["gridPos"]["w"]
    inner = w * unit + (w - 1) * GRID_GAP_PX - PANEL_CHROME_PX
    fixed = {override["matcher"]["options"]: prop["value"] for override in panel["fieldConfig"]["overrides"]
             for prop in override["properties"] if prop["id"] == "custom.width"}
    least = panel["fieldConfig"]["defaults"].get("custom", {}).get("minWidth", AUTO_COLUMN_PX)
    columns = output_columns(parsed(panel["targets"][0]["rawSql"]), SCHEMA)
    auto = [column for column in columns if column not in fixed]
    share = (inner - sum(fixed.get(column, 0) for column in columns)) / max(len(auto), 1)
    return inner, {column: fixed.get(column, max(least, share)) for column in columns}


@pytest.mark.parametrize(("wall", "title"), WALL_TABLES, ids=[f"{wall}/{title}" for wall, title in WALL_TABLES])
def test_the_columns_of_a_wall_table_fit_its_panel(wall, title):
    """Nobody scrolls a wall sideways: a table's columns, as wide as Grafana
    makes them, fit its panel."""
    inner, widths = column_widths(wall, title)
    assert sum(widths.values()) <= inner, widths


@pytest.mark.parametrize(("dashboard", "title"), [("overview", "Failed checks"),
                                                  ("signal", "Readout: chunks not in lock (inferred)")])
def test_a_table_of_files_shows_their_names_whole(dashboard, title):
    inner, widths = column_widths(dashboard, title)
    assert sum(widths.values()) <= inner, widths
    assert len("TDMS_20260715_130500.tdms") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths["file"]
    if "state" in widths:
        assert max(len(text) for _state, text, _color in build.READOUT_STATES) * LABEL_CHAR_PX \
            + CELL_CHROME_PX <= widths["state"]


def test_the_mode_settings_on_calibration_show_what_is_missing_and_the_times_whole():
    inner, widths = column_widths("calibration", "Mode settings")
    assert sum(widths.values()) <= inner, widths
    assert len("f0, calibration, mass, Q (for T force)") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths["missing"]
    for column in ("since", "changed at"):
        assert len("2026-07-15 13:05:00 CEST") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths[column]


@pytest.mark.parametrize(("dashboard", "title"), [("settings", "Mode settings"), ("calibration", "Mode settings"),
                                                  ("overview", "Failed checks")])
def test_with_the_menu_docked_every_header_is_whole_where_the_table_shows_it(dashboard, title):
    """People open these pages in a browser, where the menu takes room: each
    header fits its column, as far as the panel shows the column."""
    inner, widths = column_widths(dashboard, title, SCREEN_PX - DOCKED_MENU_PX)
    left = 0.0
    for column, width in widths.items():
        assert len(column) * VERDICT_CHAR_PX + CELL_CHROME_PX <= min(width, inner - left), (column, widths)
        left += width


def test_signals_mode_summary_shows_six_modes_and_all_its_columns_under_plain_names():
    """At 1920 px its columns fit, and its panel holds a header and six
    rows: 34 px and 36 px each (TABLE.HEADER_HEIGHT and cellHeight "sm" of
    TableNG), and a 2 px border, in a panel 50 px higher than its table
    (getContentStyle of PanelChrome.tsx) and 30 px a grid unit, 8 px apart."""
    inner, widths = column_widths("signal", "Mode summary")
    assert sum(widths.values()) <= inner, widths
    assert list(widths) == ["mode", "f median (Hz)", "spread (Hz)", "SNR median (dB)"]
    h = find_panel("signal", "Mode summary")["gridPos"]["h"]
    assert 34 + 6 * 36 + 2 <= 30 * h + 8 * (h - 1) - 50


# A verdict fits its line with room for this many characters more: the width
# of a character differs a little from text to text and between browsers.
VERDICT_SPARE_CHARS = 2


def test_every_verdict_fits_one_line_of_the_wall():
    """Nor is a cell cut: on the wall a verdict takes one line, so that six
    modes fit without scrolling, and the longest fits its column with room
    to spare; so do the mode's name and the header 'levitation' in theirs.
    The verdicts are those of Signal's table too."""
    title = Q_TABLES["precalibration"]
    _inner, widths = column_widths("precalibration", title)
    case = panel_sql("precalibration", title).split("END AS verdict")[0].rsplit("CASE WHEN NOT strong", 1)[1]
    assert case in panel_sql("signal", Q_TABLES["signal"])
    # %s is a number of ring-down times below Q_MIN_RING_DOWNS, to one
    # decimal: at most as long as Q_MIN_RING_DOWNS itself so written.
    verdicts = [text.replace("%s", f"{build.Q_MIN_RING_DOWNS:.1f}") for text in re.findall(r"'([^']*)'", case)]
    assert len(verdicts) == 7 and "ok" in verdicts and "time in lock not known" in verdicts
    longest = max(map(len, verdicts)) + VERDICT_SPARE_CHARS
    assert longest * VERDICT_CHAR_PX + CELL_CHROME_PX <= widths["verdict"], verdicts
    assert len("999.99 Hz (mode9)") * LABEL_CHAR_PX + CELL_CHROME_PX <= widths["mode"]
    assert len("levitation") * VERDICT_CHAR_PX + CELL_CHROME_PX <= widths["levitation"]


def test_both_q_tables_share_one_template():
    """One SQL template, Q_SQL, with the scope as its parameter: on dashboard
    signal the time range; on the wall the newest levitations, whatever the
    time range. Q and tau in two digits, as 1.1e+6, a dash where withheld; a
    verdict may take more than one line on Signal. On the wall the spans of
    the levitations bound the time twice, the second time in a form the
    planner can use where it reads table modes. The wall's table stands
    right of the newest hour, as wide as it, and says why it is empty."""
    for dashboard, scope in [("signal", build.Q_TIME_RANGE), ("precalibration", build.Q_NEWEST_LEVITATIONS)]:
        title = Q_TABLES[dashboard]
        assert panel_sql(dashboard, title).startswith(build.q_per_mode(scope) + "\nSELECT\n")
        for column in ("Q", "tau (s)"):
            assert override_value(dashboard, title, column, "unit") == "sci"
            assert override_value(dashboard, title, column, "decimals") == 1
            assert override_value(dashboard, title, column, "noValue") == "-"
    assert override_value("signal", Q_TABLES["signal"], "verdict", "custom.wrapText") is True
    assert "$__time" not in build.Q_NEWEST_LEVITATIONS
    wall = " ".join(panel_sql("precalibration", Q_TABLES["precalibration"]).split())
    spans = " ".join(build.Q_SPANS.split())
    assert wall.count(spans) == 2 and f"AND m.t >= (SELECT min(since) FROM ( {spans} ) AS spans)" in wall
    assert output_columns(parsed(panel_sql("signal", Q_TABLES["signal"])), SCHEMA) == [
        "levitation", "mode", "f (Hz)", "tau (s)", "Q", "Q (means)", "verdict", "time in lock / tau",
        "P median / mean", "step isotropy", "steps"]
    assert output_columns(parsed(panel_sql("precalibration", Q_TABLES["precalibration"])), SCHEMA) == list(
        WALL_Q_COLUMNS)
    bottom = sorted((p for p in DASHBOARDS["precalibration"]["panels"] if p["gridPos"]["y"] == 21),
                    key=lambda p: p["gridPos"]["x"])
    assert [(p["title"], p["gridPos"]["w"]) for p in bottom] == [
        ("Spectrogram", 8), ("Modes in the newest hour", 8), (Q_TABLES["precalibration"], 8)]
    no_q = find_panel("precalibration", Q_TABLES["precalibration"])["fieldConfig"]["defaults"]["noValue"]
    for needed in ("No chosen mode", f"{build.Q_MIN_STEPS} steps in lock", "in the chunks counted",
                   "description"):
        assert needed in no_q, needed


def test_the_q_tables_say_what_q_is_and_when_it_is_shown():
    """Both descriptions say how Q is worked out, that it is inferred, when it
    is shown and where it can still be wrong; the wall's, what a row is,
    which levitations and chunks it looks at and why (the end of a
    levitation too), and that it does not follow the time range. Nothing in
    them about a lab."""
    low, high = build.Q_ISOTROPY
    for dashboard, title in Q_TABLES.items():
        panel = find_panel(dashboard, title)
        for needed in ("volts alone", "tau = 2 <P> / <drive>", "Q = pi f tau", "INFERRED", "no feedback",
                       f"{build.Q_MIN_RING_DOWNS} ring-down times", "of the tau found here",
                       f"step isotropy {low:g} to {high:g}", f"{100 * build.Q_MIN_STEP_SHARE:g} % of its chunks",
                       f"below {build.Q_MAX_NOISE_SHARE:g} of the drive", f"fewer than {build.Q_MIN_STEPS} steps",
                       "'verdict' says why", "lift-off", "ring-down after a push", "several times too high",
                       "far too low", "2 times or more", "clean ring-down"):
            assert needed in panel["description"], (title, needed)
        for text in texts_of(panel):
            assert not re.search(r"(?<![\w.])/\w|\bRun\d|@|\b\d{1,3}(?:\.\d{1,3}){3}\b", text), text
    wall = find_panel("precalibration", Q_TABLES["precalibration"])["description"]
    for needed in ("One row per mode", "'levitation' says which levitation", "not today's",
                   f"newest {build.Q_LEVITATIONS} levitations", "with a start and an end time",
                   f"last {build.Q_SPAN_DAYS} days", "keeps the query fast", f"first {build.Q_SETTLE_HOURS} hours",
                   "far from equilibrium", "has ended", f"last {build.Q_END_HOURS} hours",
                   "does NOT follow the time range", "'Q per mode over the time range'"):
        assert needed in wall, needed


def test_the_numbers_of_q_are_those_of_the_worker():
    """The line power holds the noise of 2 LINE_HALF_BINS + 1 bins; a chunk
    of the default length follows the one before it within NEIGHBOUR_S;
    CHI_SQUARE_1_MEDIAN is the median of the square of a normal variable.
    RADIAL_STEP_S is a little below half the time over which the line power
    sees a small random force, for the step the worker takes (STEP_TIME):
    the simulated modes below pin it."""
    from poldq import metrics
    from poldq.config import Metrics

    assert build.LINE_BINS == 2 * metrics.LINE_HALF_BINS + 1
    assert build.NEIGHBOUR_S == Metrics.chunk_s + 1
    assert build.CHI_SQUARE_1_MEDIAN == pytest.approx(statistics.NormalDist().inv_cdf(0.75) ** 2, abs=1e-4)
    assert metrics.STEP_TIME == pytest.approx(2 * (1 / 3 + 5 / (8 * math.pi ** 2)))
    radial_s = (1 / 3 + 245 / (288 * math.pi ** 2)) * Metrics.chunk_s
    assert 0.95 * radial_s < build.RADIAL_STEP_S < radial_s


# A record simulated through the worker's own code: SIM_FILES files of ten
# minutes at SIM_FS of seven modes under white force noise, in equilibrium
# from the start (driven_oscillator and at_rest of test_metrics.py), and
# white detection noise. The worker's settings are its defaults but for the
# search windows of the modes.
SIM_FS, SIM_FILE_S, SIM_FILES = 20.0, 600, 150
# 50 chunks: from about here on the step isotropy of a thermal mode is 1
# (see RADIAL_STEP_S). The record holds 30 ring-down times.
SIM_TAU_S = 3000.0
SIM_LINE_V2 = 1e-4  # the mean line power of a strong mode
SIM_NOISE_DB = 40.0  # a strong line over the detection noise in one bin
SIM_MODULATION_S = 100.0
# (name, f (Hz), the line over the detection noise in one bin (dB), depth of
# a modulation of its amplitude)
SIM_MODES = [
    ("mode1", 2.2969, SIM_NOISE_DB, 0.0), ("mode2", 3.3187, SIM_NOISE_DB, 0.0),
    ("mode3", 4.4906, SIM_NOISE_DB, 0.0), ("mode4", 5.6214, SIM_NOISE_DB, 0.0),
    ("mode5", 7.6771, SIM_NOISE_DB, 0.2),  # 20 % up and down every SIM_MODULATION_S
    ("mode6", 8.5043, 16.0, 0.0),  # a weak line: 10 to 30 % of the chunks have a step
    ("mode7", 9.3328, 5.0, 0.0),  # hardly a line: (almost) no step
]
THERMAL = ["mode1", "mode2", "mode3", "mode4"]
# Thermal modes simulated through the worker's code give Q to about
# 1/sqrt(n) for n ring-down times in lock: +-30 % at 10, +-18 % at 30, +-8 %
# at 100 (one standard deviation). Over 48 seeds of the thermal modes above,
# Q / the Q put in of one mode was 0.82 to 1.23 (16 to 84 %; 0.59 to 1.75 at
# the extremes), its mean over the four 0.95 to 1.11 (0.82 to 1.24); the
# step isotropy of one mode 0.94 to 1.06 (0.82 to 1.13), its mean over the
# four 0.97 to 1.03 (0.91 to 1.08). Hence the tolerances below, which each
# of the 48 seeds meets; with them the mean step isotropy pins RADIAL_STEP_S
# to the worker's step to about 10 %, well inside the gate Q_ISOTROPY.
Q_RATIO = (0.5, 2.0)
Q_MEAN_TOLERANCE = 0.3
ISOTROPY_TOLERANCE = 0.2
ISOTROPY_MEAN_TOLERANCE = 0.1
SIM_END = NOW - timedelta(hours=1)


def add_simulated_record(conn, seed: int) -> datetime:
    """The record above, through metrics.compute, stored as the worker
    stores it (but no band power: every chunk is in lock). Its levitation
    began Q_SETTLE_HOURS before it, with a file without modes, so that the
    wall counts all of it. Returns its start."""
    import numpy as np
    from poldq import metrics, store
    from poldq.config import Metrics, Mode
    from test_metrics import CONV, MASS, at_rest, driven_oscillator

    rng = np.random.default_rng(seed)
    seconds = SIM_FILES * SIM_FILE_S
    t = np.arange(round(seconds * SIM_FS)) / SIM_FS
    noise_v2_hz = SIM_LINE_V2 / 10 ** (SIM_NOISE_DB / 10) * Metrics.chunk_s  # one-sided PSD
    x = rng.normal(size=t.size) * math.sqrt(noise_v2_hz * SIM_FS / 2)
    for _name, f_hz, db, depth in SIM_MODES:
        # The force noise that gives the line power wanted: <P> = S_F tau / (8 M^2 w^2).
        line_v2 = noise_v2_hz / Metrics.chunk_s * 10 ** (db / 10)
        force = line_v2 * 8 * (MASS * 2 * math.pi * f_hz * CONV) ** 2 / SIM_TAU_S
        mode = driven_oscillator(force, f0=f_hz, tau=SIM_TAU_S, mass=MASS, fs=SIM_FS, seconds=seconds, rng=rng,
                                 start=at_rest(force, f_hz, SIM_TAU_S, rng)) / CONV
        x += mode * (1 + depth * np.sin(2 * math.pi * t / SIM_MODULATION_S))

    start = SIM_END - timedelta(seconds=seconds)
    lift_off = start - timedelta(hours=build.Q_SETTLE_HOURS)
    conn.execute("INSERT INTO levitations (name, since) VALUES ('L', %s)", (lift_off,))
    add_bare_file(conn, "R/lift_off.tdms", "L", lift_off)
    conn.cursor().executemany("INSERT INTO mode_settings (levitation, name, f0_hz) VALUES ('L', %s, %s)",
                              [(name, round(f_hz, 2)) for name, f_hz, *_ in SIM_MODES])
    cfg = Metrics(modes=tuple(Mode(name, round(f_hz, 2), 0.1) for name, f_hz, *_ in SIM_MODES))
    n = round(SIM_FILE_S * SIM_FS)
    cursor = conn.cursor()
    for k in range(SIM_FILES):
        path, t_start = f"R/sim{k:03d}.tdms", start + timedelta(seconds=k * SIM_FILE_S)
        m = metrics.compute(x[k * n:(k + 1) * n], SIM_FS, t_start, cfg)
        cursor.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, fs_hz, levitation,"
                       " worker_version) VALUES (%s, 'R', %s, 1, now(), %s, %s, %s, 'L', 'test')",
                       (path, path[2:], t_start, t_start + timedelta(seconds=SIM_FILE_S), SIM_FS))
        for table, rows_ in [("chunks", m.chunks), ("modes", m.modes),
                             ("spectra_low", [{"df_hz": m.spectrum_low_df_hz, "psd": m.spectrum_low_psd}])]:
            cursor.executemany(store.insert_sql(table),
                               [list(store.prepare(table, {"path": path, **row}).values()) for row in rows_])
    return start


def test_q_of_simulated_modes(pg):
    """Thermal modes simulated through the worker's code give back their Q,
    and a step isotropy near 1: this pins RADIAL_STEP_S to the step the
    worker takes. A modulated and a weak line are withheld, with the reason;
    a line without steps has no row. The wall gives the same, whatever the
    time range. 90 minutes are too few ring-down times; 50 minutes too few
    steps."""
    start = add_simulated_record(pg, seed=1)
    names = [name for name, *_ in SIM_MODES]
    label = {name: f"{round(f_hz, 2):.2f} Hz ({name})" for name, f_hz, *_ in SIM_MODES}
    shown = {row["mode"]: row for row in q_table(pg, "signal", (fmt(start), fmt(SIM_END)), modes=names)}
    assert list(shown) == [label[name] for name in names[:-1]]
    ratios, isotropies = [], []
    for name, f_hz, *_ in [mode for mode in SIM_MODES if mode[0] in THERMAL]:
        row = shown[label[name]]
        assert row["verdict"] == "ok" and row["f (Hz)"] == pytest.approx(f_hz, abs=1e-3)
        assert row["tau (s)"] == pytest.approx(row["Q"] / (math.pi * row["f (Hz)"]), rel=1e-12)
        ratios.append(row["Q"] / (math.pi * f_hz * SIM_TAU_S))
        isotropies.append(row["step isotropy"])
    assert all(Q_RATIO[0] < ratio < Q_RATIO[1] for ratio in ratios), ratios
    assert statistics.fmean(ratios) == pytest.approx(1.0, abs=Q_MEAN_TOLERANCE)
    assert isotropies == [pytest.approx(1.0, abs=ISOTROPY_TOLERANCE)] * len(THERMAL)
    assert statistics.fmean(isotropies) == pytest.approx(1.0, abs=ISOTROPY_MEAN_TOLERANCE)
    modulated, weak = shown[label["mode5"]], shown[label["mode6"]]
    assert modulated["verdict"] == NOT_RANDOM
    assert modulated["step isotropy"] > build.Q_ISOTROPY[1]
    assert weak["verdict"] == TOO_WEAK
    assert modulated["Q"] is None and weak["Q"] is None

    assert q_table(pg, "precalibration", ("2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z"), modes=names) == [
        {key: row[key] for key in WALL_Q_COLUMNS} for row in shown.values()]
    last = q_table(pg, "signal", (fmt(SIM_END - timedelta(minutes=90)), fmt(SIM_END)), modes=names)
    assert all(row["Q"] is None for row in last)
    for row in [row for row in last if row["mode"] in {label[name] for name in THERMAL}]:
        assert re.fullmatch(rf"\d\.\d tau in lock, {build.Q_MIN_RING_DOWNS} needed", row["verdict"])
    assert q_table(pg, "signal", (fmt(SIM_END - timedelta(minutes=50)), fmt(SIM_END)), modes=names) == []


# --- the newest data: tile and rule agree ----------------------------------------------
# Rule poldq-no-new-file fires when the newest data is older than a limit read
# from the newest files, and the tile "Newest data" turns yellow and red by the
# same limit. Both queries run on PostgreSQL; the tile's colour is worked out
# from its rows as Grafana 13.3.2 does it.

MINUTE = 60.0
# Files the worker could not read, which have no times: more of them than the
# limit is taken over, because ORDER BY t_end DESC puts them first.
UNREADABLE = ("INSERT INTO files (path, run, name, size_bytes, mtime, processed_at, worker_version, error)"
              " SELECT 'R/broken' || i || '.tdms', 'R', 'broken' || i || '.tdms', 1, now(), now(), 'test',"
              f" 'not a TDMS file' FROM generate_series(0, {build.NO_NEW_FILE_FILES}) AS i")


def add_file(conn, name: str, *, end_s: float, length_s: float, delay_s: float) -> None:
    """A file of run R that ends `end_s` before now() and is processed
    `delay_s` after its end."""
    conn.execute("INSERT INTO files (path, run, name, size_bytes, mtime, t_start, t_end, processed_at,"
                 " worker_version) VALUES (%s, 'R', %s, 1, now(), now() - make_interval(secs => %s),"
                 " now() - make_interval(secs => %s), now() - make_interval(secs => %s), 'test')",
                 (f"R/{name}", name, end_s + length_s, end_s, end_s - delay_s))


def add_files(conn, files: list[tuple[float, float]], *, age_s: float, prefix: str = "f") -> None:
    """Files back to back, newest first, as (length, delay) in seconds: the
    newest ends `age_s` before now(), each ends where the one after it
    starts, and each is processed `delay` after its end."""
    end_s = age_s
    for i, (length_s, delay_s) in enumerate(files):
        add_file(conn, f"{prefix}{i}.tdms", end_s=end_s, length_s=length_s, delay_s=delay_s)
        end_s += length_s


@pytest.mark.parametrize("dashboard", ["overview", *WALLS])
def test_the_newest_data_tile_shows_the_last_row(dashboard):
    """The tile's query gives the limit, then the age: the tile reduces its
    rows to the last value that is not null, the age, as tile_colour()
    below reads them."""
    reduce = find_panel(dashboard, "Newest data")["options"]["reduceOptions"]
    assert reduce["calcs"] == ["lastNotNull"] and reduce["values"] is False


def tile_colour(rows: list[tuple]) -> str:
    """The colour of the tile "Newest data" for the rows of its query, as
    Grafana 13.3.2 finds it: the tile shows the last value (lastNotNull);
    thresholds in percent are of the field's range, from its min to its
    largest value (calculateRange in fieldOverrides.ts, getScaleCalculator in
    scale.ts); the colour is that of the last step the value reaches
    (getActiveThreshold in thresholds.ts). Without a value, the tile's text."""
    config = find_panel("overview", "Newest data")["fieldConfig"]
    # The range ends at the largest value only while the field has no max of its own.
    assert "max" not in {*config["defaults"], *(prop["id"] for o in config["overrides"] for prop in o["properties"])}
    values = [value for (value,) in rows if value is not None]
    if not values:
        return config["defaults"]["noValue"]
    low = override_value("overview", "Newest data", "age of newest data", "min")
    percent = 100 * (values[-1] - low) / (max(values) - low)
    base, *steps = override_value("overview", "Newest data", "age of newest data", "thresholds")["steps"]
    return [base, *(step for step in steps if percent >= step["value"])][-1]["color"]


def no_new_file_number(conn) -> float:
    """The number of rule poldq-no-new-file now."""
    ((_time, number),) = conn.execute(alert_rule("poldq-no-new-file")["data"][0]["model"]["rawSql"]).fetchall()
    return number


TEN, TWENTY, SIXTY, HUNDRED = 10 * MINUTE, 20 * MINUTE, 60 * MINUTE, 100 * MINUTE  # file lengths
# Ages of the newest data around a limit of 29 minutes: below 80 % of it, between, above.
AROUND_29 = [(22 * MINUTE, "green", False), (24 * MINUTE, "yellow", False), (30 * MINUTE, "red", True)]
# (files newest first as (length, delay), SQL run after adding them, the limit,
#  [(age of the newest data, colour of the tile, whether the rule fires)])
NEWEST_DATA_CASES = {
    # The examples of the texts: 2 x 20 + 5 + 5 minutes, 2 x 60 + 15 + 5.
    "20-minute files": ([(TWENTY, 5 * MINUTE)] * 20, "", 50 * MINUTE,
                        [(39 * MINUTE, "green", False), (41 * MINUTE, "yellow", False), (51 * MINUTE, "red", True)]),
    "60-minute files": ([(SIXTY, 15 * MINUTE)] * 20, "", 140 * MINUTE,
                        [(110 * MINUTE, "green", False), (115 * MINUTE, "yellow", False),
                         (145 * MINUTE, "red", True)]),
    # 2 x 10 + 4 + 5 minutes, 2 x 10 + 15 + 5.
    "10-minute files": ([(TEN, 4 * MINUTE)] * 20, "", 29 * MINUTE, AROUND_29),
    "15 minutes late": ([(TEN, 15 * MINUTE)] * 20, "", 40 * MINUTE,
                        [(31 * MINUTE, "green", False), (35 * MINUTE, "yellow", False), (41 * MINUTE, "red", True)]),
    # All but the newest processed again 5 minutes ago: their delays are long,
    # the newest one shows the worker's pace.
    "reprocessed": ([(TEN, 4 * MINUTE)] * 20,
                    "UPDATE files SET processed_at = now() - interval '5 minutes' WHERE name <> 'f0.tdms'",
                    29 * MINUTE, AROUND_29),
    # The newest processed again just now: its delay is long, and the others
    # show the worker's pace. The delay is the SMALLEST, not the newest file's.
    "the newest reprocessed": ([(TEN, 4 * MINUTE)] * 20,
                               "UPDATE files SET processed_at = now() WHERE name = 'f0.tdms'",
                               29 * MINUTE, AROUND_29),
    # The newest 20 processed a minute ago, after an outage, the older ones on
    # time: the delay is that of the newest 20, and counts up to an hour.
    "a backlog": ([(TEN, 0)] * 20 + [(TEN, 4 * MINUTE)] * 5,
                  "UPDATE files SET processed_at = now() - interval '1 minute'"
                  f" WHERE substring(name FROM '[0-9]+')::int < {build.NO_NEW_FILE_FILES}",
                  (20 + 60 + 5) * MINUTE, [(70 * MINUTE, "yellow", False), (90 * MINUTE, "red", True)]),
    # The median of the newest 20 files only: 14 of 10 minutes and 6 of 100.
    "the newest 20": ([(TEN, 4 * MINUTE)] * 14 + [(HUNDRED, 4 * MINUTE)] * 36, "", 29 * MINUTE, AROUND_29),
    "fewer than 20": ([(TEN, 4 * MINUTE), (3 * TEN, 4 * MINUTE)] * 2 + [(TEN, 4 * MINUTE)], "", 29 * MINUTE,
                      AROUND_29),
    # The last file of a run, cut short, does not count ...
    "a short last file": ([(MINUTE, 4 * MINUTE)] + [(TEN, 4 * MINUTE)] * 19, "", 29 * MINUTE, AROUND_29),
    # ... but the first of longer files does at once: the next one comes that
    # much later (2 x 100 + 4 + 5 minutes).
    "longer files": ([(HUNDRED, 4 * MINUTE)] + [(TEN, 4 * MINUTE)] * 19, "", 209 * MINUTE,
                     [(160 * MINUTE, "green", False), (170 * MINUTE, "yellow", False), (210 * MINUTE, "red", True)]),
    # Beside files the worker could not read, which have no times.
    "one file": ([(TEN, 4 * MINUTE)], UNREADABLE, 29 * MINUTE, AROUND_29),
    # The DAQ's clock ahead: the data end in the future and are processed now.
    "clock ahead": ([(TEN, -10 * MINUTE)] * 20, "", (20 + 0 + 5) * MINUTE, [(-10 * MINUTE, "green", False)]),
}


@pytest.mark.parametrize(("files", "then", "limit_s", "ages"), list(NEWEST_DATA_CASES.values()),
                         ids=list(NEWEST_DATA_CASES))
def test_the_newest_data_tile_turns_red_where_the_rule_fires(pg, files, then, limit_s, ages):
    """The tile's query gives the limit, then the age; the rule's number is
    the age over the limit and fires above 1. The tile is green, yellow from
    80 % of the limit, and red where the rule fires."""
    for age_s, colour, fires in ages:
        pg.execute("DELETE FROM files")
        add_files(pg, files, age_s=age_s)
        if then:
            pg.execute(then)
        rows = pg.execute(panel_sql("overview", "Newest data")).fetchall()
        assert rows == [(pytest.approx(limit_s),), (pytest.approx(age_s),)]
        number = no_new_file_number(pg)
        assert number == pytest.approx(age_s / limit_s)
        assert (tile_colour(rows), number > fires_above("poldq-no-new-file")) == (colour, fires), age_s


def test_without_data_the_tile_says_so_and_the_rule_fires(pg):
    """No file with times at all: the tile's query gives no row, so the tile
    shows its text, and the rule fires ("no file has ever arrived" is also
    "no new file")."""
    pg.execute(UNREADABLE)
    rows = pg.execute(panel_sql("overview", "Newest data")).fetchall()
    assert rows == [] and tile_colour(rows) == "no data yet"
    assert no_new_file_number(pg) > fires_above("poldq-no-new-file")


# Two files that end at the same time, (length, delay) in seconds, the longer
# first, with the files that end later and earlier (as in NEWEST_DATA_CASES),
# and the limit.
TIES = {
    # The newest two: the longer starts first, so it is the newest file, and
    # its length counts (2 x 100 + 4 + 5 minutes).
    "the newest": ([], [(HUNDRED, 4 * MINUTE), (TEN, 4 * MINUTE)], [(TEN, 4 * MINUTE)] * 18, 209 * MINUTE),
    # The 20th and 21st newest: the longer starts first, so it is among the
    # newest 20, and its delay counts (2 x 10 + 1 + 5 minutes).
    "the 20th": ([(TEN, 4 * MINUTE)] * 19, [(TWENTY, MINUTE), (TEN, 4 * MINUTE)], [(TEN, 4 * MINUTE)] * 5,
                 26 * MINUTE),
}


def test_both_places_that_sort_the_newest_files_sort_them_alike():
    """Among the newest files and for the newest file of all, files are sorted
    by their end, then by their start, then by path, the same way in both
    places. PostgreSQL hands the newest files to the second sort in the
    order of the first, so the test below passes without the second
    tie-break: only the text of the query shows it."""
    orders = re.findall(r"ORDER BY (t_end DESC[^)\n]*)", build.no_new_file_sql())
    assert orders == ["t_end DESC, t_start, path"] * 2


@pytest.mark.parametrize("longer_first", [True, False], ids=["longer stored first", "longer stored last"])
@pytest.mark.parametrize("case", list(TIES))
def test_of_files_that_end_together_the_one_that_starts_first_is_the_newer(pg, case, longer_first):
    """Files that end at the same time are sorted by their start, in both
    places that sort them: among the newest files, and for the newest file
    of all. So the limit does not depend on the order they were stored in."""
    newer, pair, older, limit_s = TIES[case]
    age_s = 5 * MINUTE
    add_files(pg, newer, age_s=age_s)
    end_s = age_s + sum(length_s for length_s, _delay_s in newer)
    for name, (length_s, delay_s) in (zip(["longer", "shorter"], pair) if longer_first
                                      else reversed(list(zip(["longer", "shorter"], pair)))):
        add_file(pg, f"{name}.tdms", end_s=end_s, length_s=length_s, delay_s=delay_s)
    add_files(pg, older, age_s=end_s + pair[0][0], prefix="older")
    rows = pg.execute(panel_sql("overview", "Newest data")).fetchall()
    assert rows == [(pytest.approx(limit_s),), (pytest.approx(age_s),)]
    assert no_new_file_number(pg) == pytest.approx(age_s / limit_s)


def test_the_texts_give_the_limits_of_the_cases_above():
    """Tile and rule say in words what the cases '20-minute files' and
    '60-minute files' above show."""
    tile = find_panel("overview", "Newest data")["description"]
    rule = alert_rule("poldq-no-new-file")["annotations"]
    examples = ["50 minutes for 20-minute files processed 5 minutes after they end",
                "2 hours 20 minutes for 60-minute files processed 15 minutes after they end"]
    assert examples[0] in rule["summary"]
    for text in (tile, rule["description"]):
        assert all(example in text for example in examples), text
    assert "Yellow from 80 % of its limit; red from the limit, which is when the alert fires." in tile


@pytest.mark.skipif(not os.environ.get("POLDQ_TEST_DSN"), reason="POLDQ_TEST_DSN is not set")
def test_queries_execute_against_database():
    """Apply schema.sql (it is idempotent) and run every query read-only."""
    import psycopg

    dsn = os.environ["POLDQ_TEST_DSN"]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((PROJECT / "src" / "poldq" / "schema.sql").read_text())
    arguments = ["--dsn", dsn, "--var", "run=Run01_2026_April", "--var", "mode=mode1,mode2",
                 "--var", "file=Run01_2026_April/TDMS_20260401_100000.tdms", "--var", "fmin=", "--var", "fmax="]
    assert sqlcheck.main(arguments + [str(p) for p in ALL_FILES]) == 0


def test_the_wall_takes_its_low_frequency_spectrum_from_the_newest_file_that_has_one():
    # A file shorter than one chunk has a spectrum and no low-frequency one.
    query = panel_sql("precalibration", "Low-frequency spectrum of the newest file")
    chosen = query[:query.index("LIMIT 1")]
    assert "JOIN spectra_low USING (path)" in chosen and "JOIN spectra USING (path)" not in chosen
