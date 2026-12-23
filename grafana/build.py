#!/usr/bin/env python3
"""Generate every Grafana file of poldq: eight dashboards, the page of the
forms and the alert rules.

    python grafana/build.py           write the files
    python grafana/build.py --check   exit 1 if the committed files are stale

Output (committed; never edit by hand, edit this file and re-run):

    grafana/dashboards/overview.json   uid poldq-overview   the shifter page
    grafana/dashboards/signal.json     uid poldq-signal     RMS, readout, bands, modes, spectrum
    grafana/dashboards/mode.json       uid poldq-mode       one mode at full resolution
    grafana/dashboards/timeline.json   uid poldq-timeline   gaps, segments, live time, flags
    grafana/dashboards/storage.json    uid poldq-storage    compression
    grafana/dashboards/modes.json      uid poldq-modes      the wall display: modes, readout
    grafana/dashboards/precalibration.json  uid poldq-precalibration
                                       the wall display before a calibration
    grafana/dashboards/calibration.json  uid poldq-calibration
                                       the settings of the modes, what a
                                       temperature still needs
    grafana/alerting/rules.json        four alert rules, group "poldq"
    grafana/settings/settings.json     uid poldq-settings   the two forms, in organisation
                                       Settings (see SETTINGS_ORG_ID)

Standard library only. All table and column names come from
src/poldq/schema.sql. Check the SQL with:
    python -m poldq.sqlcheck grafana/dashboards grafana/alerting grafana/settings

How to read this file: each dashboard is one function near the bottom. It is
a list of `d.row(height, panel, panel, ...)` calls. Panels are made by seven
helpers (stat, timeseries, table, state_timeline, heatmap, xychart, barchart)
plus form() for the two plugin panels, alerts_panel() for Grafana's list of
alerts and calibration_notes() for the one text, and each panel carries its
SQL as a multi-line string right next to it. `Dashboard.row` gives out panel
ids and grid positions, so two panels can never share an id or overlap.

Grafana rules the code depends on, read in the sources of Grafana (13.3.1,
13.0.13) and of the PostgreSQL datasource plugin:
  * Every panel carries "pluginVersion": the XY chart migrates options whose
    pluginVersion is empty or below 11.1 as if they were the old format.
  * $__timeFrom() and $__timeTo() become untyped strings, so cast them:
    $__timeFrom()::timestamptz.
  * TRAP 1: $__timeGroup(...) directly followed by a comma becomes
    "... AS time"; so GROUP BY 1, 2, never GROUP BY $__timeGroup(...), x.
    TRAP 2: macro arguments end at the first ")", so an argument is a plain
    column, never a function call. poldq.sqlcheck reads macros the same way.
  * A variable query without rows is an error, and "All" of a variable
    without options sends "run IN ()". So every variable query returns a
    placeholder row; see variable().
  * Heatmap: options.filterValues.le defaults to 1e-9 and hides every cell
    at or below it; decibels are negative. Grafana reads at most 1,000,000
    rows of a query, and the spectrogram returns one per time bucket and
    band; see SPECTROGRAM_BUCKETS.
  * Alerts: a condition takes single numbers, so node B reduces the one
    point of query A and node C compares B. A rule that names a contact
    point which does not exist stops Grafana from starting, so the rules
    name none. When a Slack webhook is set (services.poldq.slackWebhookFile),
    the NixOS module adds a contact point and a notification policy without
    matchers: every alert of that Grafana goes to the contact point, not only
    those with the label service=poldq.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import textwrap
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
DASHBOARD_DIR = HERE / "dashboards"
ALERTING_DIR = HERE / "alerting"
# Not provisioned with the dashboards: the NixOS module puts it into another
# organisation (SETTINGS_ORG_ID below).
SETTINGS_DIR = HERE / "settings"

# --- names shared with the NixOS module ----------------------------------------
# Read-only datasource (PostgreSQL role grafana): every variable and alert,
# and every panel but the two forms.
DATASOURCE = {"type": "grafana-postgresql-datasource", "uid": "poldq-pg"}
# Datasource of the two forms, the only panels that write (PostgreSQL role
# poldq_settings: it may change mode_settings and add or move a levitation).
# Only the organisation of the forms has it (SETTINGS_ORG_ID below).
SETTINGS_DATASOURCE = {"type": "grafana-postgresql-datasource", "uid": "poldq-settings"}
# Business Forms panel plugin; the NixOS module pins this version.
FORM_PANEL = "volkovlabs-form-panel"
FORM_PANEL_VERSION = "6.3.6"
FOLDER = "POLONAISE"
RULE_GROUP = "poldq"
# Labels of every alert rule: what a notification policy can match on, and
# how the wall displays' list of alerts finds the rules of this system.
RULE_LABELS = {"service": "poldq"}
# file name -> (uid, title). The order is the order of the header links,
# after the wall displays.
DASHBOARDS = {
    "overview": ("poldq-overview", "POLONAISE DQ - Overview"),
    "signal": ("poldq-signal", "POLONAISE DQ - Signal"),
    "mode": ("poldq-mode", "POLONAISE DQ - Mode"),
    "timeline": ("poldq-timeline", "POLONAISE DQ - Timeline"),
    "storage": ("poldq-storage", "POLONAISE DQ - Storage"),
    "modes": ("poldq-modes", "POLONAISE DQ - Modes"),
    "precalibration": ("poldq-precalibration", "POLONAISE DQ - Pre-calibration"),
    "calibration": ("poldq-calibration", "POLONAISE DQ - Calibration"),
}
# The wall displays: modes, and precalibration for a run without
# calibration. Their links come first in the row of links, marked, so that
# whoever followed a link away from the wall finds the way back at once:
# that row does not wrap, and a wide one loses its last links.
WALL_DISPLAYS = ("precalibration", "modes")
# Grafana lets every user of an organisation, an anonymous one too, send any
# query to any datasource of that organisation (permissions per datasource
# are Grafana Enterprise's). So the forms and their datasource live in an
# organisation of their own. Its members reach it: people the admin made
# members, after logging in, and visitors from a trusted network (or the
# machine itself, if it trusts itself), as the Grafana user TRUSTED_LOGIN
# without logging in. Anonymous visitors, the wall display among them unless
# the machine trusts itself, stay in the main organisation, which has the
# read-only datasource alone. The NixOS module (nix/module.nix) makes that
# organisation with this id and name, and puts the datasource and the page
# into it.
MAIN_ORG_ID = 1
SETTINGS_ORG_ID = 2
SETTINGS_ORG_NAME = "Settings"
TRUSTED_LOGIN = "trusted-network"
# The page of the forms, the only dashboard of that organisation.
SETTINGS_PAGE = {"settings": ("poldq-settings", "POLONAISE DQ - Settings")}
SETTINGS_URL = f"/d/{SETTINGS_PAGE['settings'][0]}?orgId={SETTINGS_ORG_ID}"
SETTINGS_TITLE = SETTINGS_PAGE["settings"][1].split(" - ")[-1]
# Where a text sends people to the forms: dashboard Calibration links to them.
FORMS_AT = f"on page {SETTINGS_TITLE} (linked from dashboard {DASHBOARDS['calibration'][1].split(' - ')[-1]})"

# --- Grafana facts (see the module docstring) --------------------------------
# The version of the classic dashboard JSON that Grafana 13 writes.
SCHEMA_VERSION = 42
# Any version >= 11.1, so that no panel migration rewrites our options. 13.3.1
# is the release the Grafana sources were read at.
PLUGIN_VERSION = "13.3.1"
GRID_COLUMNS = 24
# The quick ranges of the time picker, on every dashboard: Grafana's own list
# (options.ts of grafana-ui, 13.3.2), in its order and words, without its six
# fiscal ranges. A fiscal year means nothing for these data, and Grafana's
# starts in January, so "This fiscal year" would only be "This year" again
# under another name.
# Grafana shows this list in place of its own because each dashboard gives
# it (timepicker.quick_ranges).
QUICK_RANGES = [
    ("Last 5 minutes", "now-5m", "now"),
    ("Last 15 minutes", "now-15m", "now"),
    ("Last 30 minutes", "now-30m", "now"),
    ("Last 1 hour", "now-1h", "now"),
    ("Last 3 hours", "now-3h", "now"),
    ("Last 6 hours", "now-6h", "now"),
    ("Last 12 hours", "now-12h", "now"),
    ("Last 24 hours", "now-24h", "now"),
    ("Last 2 days", "now-2d", "now"),
    ("Last 7 days", "now-7d", "now"),
    ("Last 30 days", "now-30d", "now"),
    ("Last 90 days", "now-90d", "now"),
    ("Last 6 months", "now-6M", "now"),
    ("Last 1 year", "now-1y", "now"),
    ("Last 2 years", "now-2y", "now"),
    ("Last 5 years", "now-5y", "now"),
    ("Yesterday", "now-1d/d", "now-1d/d"),
    ("Day before yesterday", "now-2d/d", "now-2d/d"),
    ("This day last week", "now-7d/d", "now-7d/d"),
    ("Previous week", "now-1w/w", "now-1w/w"),
    ("Previous month", "now-1M/M", "now-1M/M"),
    ("Previous year", "now-1y/y", "now-1y/y"),
    ("Today", "now/d", "now/d"),
    ("Today so far", "now/d", "now"),
    ("This week", "now/w", "now/w"),
    ("This week so far", "now/w", "now"),
    ("This month", "now/M", "now/M"),
    ("This month so far", "now/M", "now"),
    ("This year", "now/y", "now/y"),
    ("This year so far", "now/y", "now"),
]

# --- time zone ------------------------------------------------------------------
# The database stores UTC. Dashboards show Central European time: time axes
# through the dashboard's "timezone", times in tables as text made in SQL by
# local_time(). The daily live-time bars stay cut at UTC midnight.
DISPLAY_TIMEZONE = "Europe/Berlin"

# --- alert thresholds ---------------------------------------------------------
# The age of the heartbeat is also where the tile "Worker" turns red, and the
# limit of rule poldq-no-new-file is where the tile "Newest data" does (tests
# check that tile and alert agree).
HEARTBEAT_MAX_AGE_S = 30 * 60
# Rule poldq-heartbeat fires once its condition has held this long, so that a
# restart of the database pages nobody.
HEARTBEAT_WAIT_S = 5 * 60
# Rule poldq-no-new-file fires when the newest data ended longer ago than a
# limit that is read from the newest files, because the worker's settings are
# not in the database (NO_NEW_FILE_SQL). In a healthy run the newest data is
# at most one file length plus the worker's delay old: then the next file
# ends and is stored. The limit waits for one more file, and the slack covers
# the worker's scan interval (5 minutes by default), which leaves a margin of
# about one file length: thin for files of a few minutes. It is taken over
# this many of the newest files:
NO_NEW_FILE_FILES = 20
# ... and is this many times their usual length (the median, or the length of
# the newest file if that is longer) ...
NO_NEW_FILE_LENGTHS = 2
# ... plus their usual delay: the shortest time from the end of one of them
# to its processing, from 0 up to this many seconds ...
NO_NEW_FILE_MAX_DELAY_S = 3600
# ... plus this many seconds.
NO_NEW_FILE_SLACK_S = 5 * 60
# The tile "Newest data" turns yellow at this fraction of the limit.
NO_NEW_FILE_WARN_FRACTION = 0.8
# Files (length, delay in seconds) for which the texts give the limit.
NO_NEW_FILE_EXAMPLES = ((20 * 60, 5 * 60), (60 * 60, 15 * 60))
# The bad-file alert counts bad and unreadable files the worker checked in
# this window (a failed FLAC copy counts without it, see the rule). It is
# twice the hour after which the worker tries an unreadable file again
# (RETRY_FAILED_AFTER in src/poldq/worker.py), so such a file is still in
# the window when its next try is stored.
BAD_FILE_WINDOW_S = 2 * 3600

# --- two numbers of src/poldq/schema.sql ---------------------------------------
# View file_timeline starts a new segment after a gap longer than the first,
# and flags a file OVERLAP that starts more than the second before the
# previous one ended. The view decides; here the numbers only draw a line and
# are quoted in descriptions (a test compares them with the view).
GAP_TOLERANCE_S = 5.0
OVERLAP_TOLERANCE_S = 1.0

# --- time buckets -------------------------------------------------------------
# Smallest bucket of every panel that groups chunks by time: twice the default
# [metrics] chunk_s. A bucket inside a file then always holds a chunk, so an
# empty bucket is a real pause. Raise it together with chunk_s.
MIN_BUCKET = "2m"
# Number of time buckets the spectrogram asks for. Its query returns a row per
# bucket and band, and Grafana reads at most 1,000,000 rows. Grafana rounds
# the bucket length, at worst down from just under 7 days to 1 day, so a time
# range can get about 7 times this many buckets; a test checks the worst case.
SPECTROGRAM_BUCKETS = 300
# The "run median" spectrum is taken over at most this many files, the newest
# in the time range. A spectrum has up to 1343 points (50 kHz with the default
# [metrics]; 1153 at 5 kHz), so the database sorts at most 270,000 values
# whatever the time range. Without a limit a year at 50 kHz is 70 million.
MEDIAN_SPECTRUM_FILES = 200
# The spectrum on the pre-calibration wall reaches from 0 Hz to 1.3 times the
# highest f0 of the levitation, rounded up to a multiple of 50 Hz, so that
# every mode stands well inside it. Without any f0 it reaches to the top of
# the band the worker looks for lines in (metrics.detect_band_hz, 500 Hz by
# default; a test compares them).
SPECTRUM_HEADROOM = 1.3
SPECTRUM_STEP_HZ = 50
SPECTRUM_TOP_HZ = 500

# Status colours are used for a verdict (on a file, on the worker's last pass,
# on FLAC copies that failed) and nothing else. Ordinary series are blue so
# that a green line is never read as "good".
VERDICT_COLORS = {"good": "green", "warn": "yellow", "bad": "red", "unknown": "#808080"}
SERIES_COLOR = "blue"
NEUTRAL = "text"  # Grafana's name for the theme's text colour

# One line per mode: numbered modes have fixed colours, the same on every
# dashboard. The hues are the first six of matplotlib's default cycle (blue,
# orange, green, red, purple, brown), so that a mode looks as in figures
# made with it. The shades are picked for the dark panels: neighbours in
# the list stay apart for red-green colour-blind readers too (a distance in
# OKLab of 8 or more under protanopia and deuteranopia, of 15 or more in
# normal vision), and each stands out from the panel by 3:1 or more. Lines
# cross, and not every pair is that far apart: brown is close to orange and
# to red. Green and red are modes here, not verdicts.
MODE_COLORS = ["#2e75a3", "#f87004", "#29ae49", "#d71712", "#9169c4", "#b26c4d"]
# Any other mode: a colour of Grafana's palette, by its name.
BY_MODE = {"mode": "palette-classic-by-name"}

# --- the SQUID readout (view readout_state of src/poldq/schema.sql) -------------
# Nothing records whether the SQUID is locked: the view INFERS a state per
# chunk from the signal, and every title, text and description that shows
# one says "inferred". The view decides; the numbers below only draw dashed
# lines and are quoted in descriptions (tests compare them with the view and
# with config/poldq.example.toml).
# A chunk is out of lock when its output stood still this long (chunks.flat_s) ...
OUT_OF_LOCK_FLAT_S = 0.1
# ... or when it holds this many jumps or more (chunks.n_jumps); fewer make it 'jump' ...
OUT_OF_LOCK_JUMPS = 10
# ... or when the low bands and the pulse-tube lines hold less than this
# share of its variance (column lf_share of the view).
OUT_OF_LOCK_LF_SHARE = 0.1
# The default of metrics.jump_min_v: the smallest change in volts that counts as a jump.
JUMP_MIN_V = 0.1
# The worker looks for jumps in the change of the signal over this time
# (JUMP_LAG_S of src/poldq/metrics.py), in milliseconds.
JUMP_LAG_MS = 0.5
# Title of the alert rule on the readout; descriptions on the dashboards name it.
READOUT_ALERT_TITLE = "poldq readout out of lock (inferred)"
# The states of the view from best to worst: (state, text shown, colour).
# A panel that groups chunks into time buckets shows the worst state of each
# bucket: the number of a state is its place in this list, counted from 1,
# and the bucket gets the highest. A bucket is green only if every chunk in
# it was in lock; 'no data' (NaN or infinity in a chunk) and 'unknown'
# (stored before the readout was measured) say that a chunk could not be judged.
READOUT_STATES = [
    ("in lock", "in lock (inferred)", VERDICT_COLORS["good"]),
    ("unknown", "unknown", VERDICT_COLORS["unknown"]),
    ("no data", "no data", VERDICT_COLORS["unknown"]),
    ("jump", "jump (inferred)", VERDICT_COLORS["warn"]),
    ("out of lock", "out of lock (inferred)", VERDICT_COLORS["bad"]),
]
# Most time buckets a readout timeline asks for (maxDataPoints). A state much
# shorter than a pixel does not show: one 60 s chunk out of lock in a day
# drawn 320 px wide (the wall's strip) is 0.2 px. A bucket of about 1/300 of
# the time range (5 minutes in a day) is more than 1 px there.
READOUT_BUCKETS = 300


# --- force noise and kicks ------------------------------------------------------
# Smallest bucket of the force noise: a median over about 27 chunks, which
# scatters by about 14 % in aN/rtHz (16 to 84 % of simulated buckets: 0.87
# to 1.14 times the true value).
FORCE_BUCKET = "30m"
# A chunk in which the force on a mode did this many times the usual work is
# marked as a kick. By chance that happens to one chunk in 5e8.
KICK_RATIO = 20
# The mark of a kick names every mode that did this many times its usual
# work in the same minute: by chance one chunk in 150 does. A knock moves
# several modes, but not all of them far.
KICK_ALSO = 5
# A line stands clearly above the noise from this SNR on (modes.snr_db, the
# peak over the median PSD of its search window; pure noise reads about 8
# dB): below it the strongest bin of the window can be noise. The worker
# takes no step of the force there (MIN_STEP_SNR_DB of src/poldq/metrics.py,
# a test compares them), and the pre-calibration wall draws no frequency.
LINE_SNR_DB = 15.0
# "The lines have moved" (lines_tile()): a mode whose line is below
# LINE_SNR_DB in the newest file has moved to a line that the worker found in
# that file (table detected_lines) within LINE_MOVE_HZ of its f0, outside every
# search window of its levitation. The tile says so only when at least half
# of the modes are gone: one weak mode beside some other line is common.
LINE_MOVE_HZ = 2.0
# "Quiet or not": the line power of the newest hour against that of the
# quietest QUIET_HOURS of the last day, in windows counted back from the
# newest chunk; a window counts when its chunks span half of it or more and
# its line is clear (median SNR of LINE_SNR_DB or more): a window without
# the line holds only the noise of the search window, far below any line.
QUIET_HOURS = 2


# --- Q per mode, from the volts alone (Q_SQL) -----------------------------------------
# For a free mode in equilibrium with a random force, the power the force
# feeds in per second (modes.drive_v2_per_s) balances what the damping takes
# out: <P> = <drive> tau / 2, tau the ring-down time of the amplitude. So
# tau = 2 <P> / <drive> and Q = pi f tau, without a calibration. Modes
# simulated through metrics.compute show what the gates below catch (see
# tests/test_dashboards.py).
# Q needs this many steps (chunks with a drive); with fewer a mode has no row.
Q_MIN_STEPS = 60
# Q is shown only for a time in lock of this many ring-down times or more: a
# thermal mode renews its energy about once per ring-down time, so Q from n
# of them scatters by about 1/sqrt(n) (simulated: +-30 % at 10, +-18 % at
# 30, +-8 % at 100).
Q_MIN_RING_DOWNS = 10
# ... only for the steps of a random force: their step isotropy (see
# RADIAL_STEP_S) within these bounds. A line modulated in amplitude, or a
# second line near it, adds radial steps, phase noise steps across; either
# adds to the drive, and Q reads low ...
Q_ISOTROPY = (0.8, 1.25)
# ... and only for a line strong enough for steps: at least this share of its
# chunks has one (the worker takes none below MIN_STEP_SNR_DB, so the steps
# left of a weak line are a biased sample) ...
Q_MIN_STEP_SHARE = 0.5
# ... and the detection noise's part of the steps is less than this share of
# the drive: the worker takes off its expected part, and where that part is
# large, what is left is uncertain.
Q_MAX_NOISE_SHARE = 0.3
# Below this "P median / mean" pushes carry much of the energy (a thermal
# mode has ln 2 = 0.69). Then the medians, which leave the pushes out of the
# steps but not all of their energy out of P, read Q high: simulated, about 2
# times where pushes carry most of the energy, up to 9 times for frequent
# ones. A lift-off in the time range can make it far too low instead.
Q_PUSHES_BELOW = 0.5
# The line power is the PSD summed over the strongest bin and two on each
# side (metrics.LINE_HALF_BINS): it holds the detection noise of this many bins.
LINE_BINS = 5
# The median of an exponential distribution over its mean, in SQL. The line
# power of a thermal mode and its steps are spread so; a median over ln 2 is
# their mean without the rare large values of pushes.
EXPONENTIAL_MEDIAN = "ln(2.0::float8)"
# The median of a chi-square distribution with one degree of freedom: of the
# square of a normal variable, over its variance.
CHI_SQUARE_1_MEDIAN = 0.4549
# A random force moves the complex amplitude of a mode equally in every
# direction. Its radial part, the change of the line's rms amplitude
# sqrt(line_power_v2) between neighbouring chunks, squared, is then half the
# mean square of the whole step. In seconds: (median radial part /
# CHI_SQUARE_1_MEDIAN) / (median whole step per second / ln 2). The worker
# divides a whole step by the time two neighbouring chunks see the force
# through the Hann window, metrics.STEP_TIME = 2 (1/3 + 5/(8 pi^2)) = 0.793
# chunk lengths. The line power sees it through the square of the window, for
# 2 (1/3 + 245/(288 pi^2)) = 0.839 chunk lengths. Half of that, 25.2 s for
# chunks of 60 s (the default metrics.chunk_s), holds for small steps; in
# equilibrium the amplitude also rings down within a step, and thermal modes
# simulated through metrics.compute give medians of about 23 s for a
# ring-down time of 20 chunks, 24.6 s for 50 and 25.4 s for 100. The step
# isotropy is the ratio to this value. Simulated thermal modes pin it to the
# worker's step to about 10 % (tests/test_dashboards.py), well inside the
# gate Q_ISOTROPY.
RADIAL_STEP_S = 24.6
# A chunk follows the one before it when it starts less than this many
# seconds later: one chunk of 60 s and a second.
NEIGHBOUR_S = 61
# The Q table of the pre-calibration wall gives each mode from one of the
# newest this many levitations. A mode needs a time in lock of many ring-down
# times, often days, so the newest levitation may not give its Q yet; an
# older one tells at least what Q was. More would bring back the Q of a
# time long gone, and make the query slower.
Q_LEVITATIONS = 3
# Of each of them it counts the chunks of this many days before the end of
# its newest file, which keeps the query fast ...
Q_SPAN_DAYS = 7
# ... but none of the first this many hours after its first file. A lift-off
# moves every mode far from its level (most far above it, some still rising
# from rest), and a mode whose ring-down time is hours needs a day or more
# to come back to equilibrium. Until then the medians give a tau far too
# short or too long, and the gate on ring-down times, counted in that same
# tau, is passed with it: Q reads many times too low or too high ...
Q_SETTLE_HOURS = 36
# ... and, of a levitation that has ended (a newer one exists), none of the
# last this many hours before the end of its newest file. A levitation ends
# when the particle is lost or let down, and the hours before are often out
# of equilibrium too: lines that fade, or pushes.
Q_END_HOURS = 6


def sql(text: str) -> str:
    """Remove the Python indentation from a query written as a ''' block."""
    return textwrap.dedent(text).strip()


def local_time(column: str) -> str:
    """SQL: a timestamptz as text in DISPLAY_TIMEZONE with zone and offset,
    e.g. '2026-12-15 13:05:00 CET (UTC+01:00)', whatever the session's time
    zone. Europe/Berlin has been UTC+1 (CET) or UTC+2 (CEST) since 1980."""
    local = f"{column} AT TIME ZONE '{DISPLAY_TIMEZONE}'"
    return (f"to_char({local}, 'YYYY-MM-DD HH24:MI:SS')"
            f" || CASE WHEN {local} - ({column} AT TIME ZONE 'UTC') = interval '2 hours'"
            " THEN ' CEST (UTC+02:00)' ELSE ' CET (UTC+01:00)' END")


def in_words(seconds: float) -> str:
    """A duration as the texts give it, to the minute: '50 minutes', '1 hour',
    '2 hours 20 minutes'."""
    hours, minutes = divmod(round(seconds / 60), 60)
    return " ".join(f"{n} {unit}{'' if n == 1 else 's'}"
                    for n, unit in ((hours, "hour"), (minutes, "minute")) if n) or "0 minutes"


# =============================================================================
# Small building blocks
# =============================================================================


def target(query: str, fmt: str, ref_id: str = "A") -> dict:
    """One query. `fmt` is "table" or "time_series" (never left to default)."""
    assert fmt in ("table", "time_series")
    return {
        "refId": ref_id,
        "datasource": DATASOURCE,
        "editorMode": "code",
        "rawQuery": True,
        "format": fmt,
        "rawSql": sql(query),
    }


def override(field: str, properties: dict) -> dict:
    """Field-config override for the result column called `field`."""
    return {
        "matcher": {"id": "byName", "options": field},
        "properties": [{"id": key, "value": value} for key, value in properties.items()],
    }


def thresholds(*steps: tuple[str, float | None], mode: str = "absolute") -> dict:
    """thresholds(("green", None), ("red", 10)): green below 10, red from 10.
    With mode "percentage" the values are percent of the field's range."""
    return {"mode": mode, "steps": [{"color": c, "value": v} for c, v in steps]}


def fixed(color: str) -> dict:
    return {"mode": "fixed", "fixedColor": color}


def mode_colors() -> list[dict]:
    """Overrides for a panel with one series per mode: the mode whose name
    ends in the number N has the N-th of MODE_COLORS. The series is named by
    the mode ("mode2") or by its frequency with the mode in brackets
    ("45.25 Hz (mode2)"). A number after a digit or a point does not count
    ("mode12" and "45.2" are not mode 2)."""
    return [{"matcher": {"id": "byRegexp", "options": rf"/(^|[^0-9.]){n}\)?$/"},
             "properties": [{"id": "color", "value": fixed(color)}]}
            for n, color in enumerate(MODE_COLORS, 1)]


def from_one(color: str) -> dict:
    """Properties of a count: in the text colour, `color` from 1."""
    return {"color": {"mode": "thresholds"}, "thresholds": thresholds((NEUTRAL, None), (color, 1))}


def value_mappings(values: dict[str, tuple[str, str]]) -> list[dict]:
    """Value mapping: value as text -> (text to show, colour)."""
    options = {
        value: {"text": text, "color": color, "index": i}
        for i, (value, (text, color)) in enumerate(values.items())
    }
    return [{"type": "value", "options": options}]


def verdict_mappings() -> list[dict]:
    """Value mapping good/warn/bad/unknown -> status colour (text unchanged)."""
    return value_mappings({name: (name, color) for name, color in VERDICT_COLORS.items()})


def colored_cell(mappings: list[dict]) -> dict:
    """Override properties: a table cell filled with the colour of its mapping."""
    return {
        "mappings": mappings,
        "custom.cellOptions": {"type": "color-background", "mode": "basic"},
    }


VERDICT_CELL = colored_cell(verdict_mappings())
# heartbeat.ok, shown as a word. The colours are those of good and bad.
LAST_PASS = {True: ("ok", VERDICT_COLORS["good"]), False: ("failed", VERDICT_COLORS["bad"])}
LEGEND_OFF = {"showLegend": False, "displayMode": "list", "placement": "bottom", "calcs": []}
LEGEND_ON = {"showLegend": True, "displayMode": "list", "placement": "bottom", "calcs": []}


def panel(kind: str, title: str, description: str, w: int, query: str, fmt: str,
          defaults: dict, overrides: list[dict], options: dict, **extra) -> dict:
    """Common part of every panel. `w` is taken off again by Dashboard.row."""
    return {
        "w": w,
        "type": kind,
        "title": title,
        "description": description,
        "datasource": DATASOURCE,
        "pluginVersion": PLUGIN_VERSION,
        "targets": [target(query, fmt)],
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "options": options,
        **extra,
    }


# =============================================================================
# The seven panel helpers
# =============================================================================


def stat(title: str, query: str, *, w: int, description: str,
         overrides: list[dict], no_value: str = "no data",
         text_mode: str = "value_and_name", wide_layout: bool = True,
         fields: str = "") -> dict:
    """Big numbers: one tile per numeric column of a one-row table query.

    Units and colours differ per tile, so they are given as overrides.
    `text_mode` "value" leaves out the column name. `fields` "/^x$/" shows
    column x instead of the numeric columns, also when x is text.
    `wide_layout` False: in a tile more than 2.5 times as wide as high
    Grafana otherwise puts the name beside the value and gives the value a
    third of the width (BigValueLayout, WideNoChartLayout); the strip of
    short tiles on the wall needs the name above the value.
    """
    defaults = {"color": fixed(NEUTRAL), "noValue": no_value}
    options = {
        "reduceOptions": {"calcs": ["lastNotNull"], "fields": fields, "values": False},
        "textMode": text_mode,
        "colorMode": "value",
        "graphMode": "none",
        "justifyMode": "auto",
        "orientation": "auto",
        "wideLayout": wide_layout,
    }
    return panel("stat", title, description, w, query, "table", defaults, overrides, options)


def timeseries(title: str, query: str, *, w: int, description: str, unit: str,
               style: str = "points", log_y: bool = False, axis_label: str = "",
               y_min: float | None = None, y_max: float | None = None,
               color: dict | None = None, line_at: float | None = None,
               min_interval: str | None = None, legend: bool = True,
               overrides: list[dict] | None = None, per_mode: bool = False) -> dict:
    """Values over time. `style` is one of

    "points"        One point per row. For queries with one row per file:
                    the data has pauses, and a line would be drawn straight
                    across a pause as if there were data in it.
    "line"          Points joined by a thin line that stops at a NULL. Only
                    for queries that group with $__timeGroup(..., NULL):
                    Grafana then puts a NULL into every bucket without
                    data, so a pause is a gap in the line.
    "stacked_bars"  One bar from each time stamp to the next.

    `min_interval` is the smallest $__interval the panel asks for.
    `legend` False leaves the legend out.
    `per_mode` True: one line per mode (column metric made from the mode's
    name), in the colours of the modes (mode_colors()), and each point links
    to its mode on dashboard Mode (MODE_LINK) and to its file on dashboard
    Signal (FILE_LINK).
    """
    if style == "points":
        custom = {"drawStyle": "points", "pointSize": 3, "showPoints": "always"}
    elif style == "line":
        custom = {"drawStyle": "line", "lineInterpolation": "linear", "lineWidth": 1,
                  "spanNulls": False, "pointSize": 3, "showPoints": "always"}
    elif style == "stacked_bars":
        custom = {
            "drawStyle": "bars",
            "fillOpacity": 80,
            "lineWidth": 0,
            "barAlignment": 1,  # bar starts at its time stamp (a day starts at midnight)
            "stacking": {"mode": "normal", "group": "A"},
        }
    else:
        raise ValueError(f"unknown style {style!r}")
    custom["axisLabel"] = axis_label
    if log_y:
        custom["scaleDistribution"] = {"type": "log", "log": 10}
    defaults: dict = {"unit": unit, "custom": custom,
                      "color": BY_MODE if per_mode else color or fixed(SERIES_COLOR)}
    if y_min is not None:
        defaults["min"] = y_min
    if y_max is not None:
        defaults["max"] = y_max
    if line_at is not None:
        # One dashed reference line. The base step is transparent on purpose.
        defaults["thresholds"] = thresholds(("transparent", None), (NEUTRAL, line_at))
        custom["thresholdsStyle"] = {"mode": "dashed"}
    if per_mode:
        defaults["links"] = [MODE_LINK, FILE_LINK]
    options = {"legend": LEGEND_ON if legend else LEGEND_OFF, "tooltip": {"mode": "multi", "sort": "none"}}
    extra = {"interval": min_interval} if min_interval else {}
    return panel("timeseries", title, description, w, query, "time_series",
                 defaults, (overrides or []) + (mode_colors() if per_mode else []), options, **extra)


def table(title: str, query: str, *, w: int, description: str,
          overrides: list[dict] | None = None, no_value: str | None = None) -> dict:
    """Rows as they come from the query (sort and LIMIT in SQL). `no_value`
    is shown instead of an empty table, and in every empty cell of a column
    whose override sets no noValue of its own."""
    defaults: dict = {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}}
    if no_value is not None:
        defaults["noValue"] = no_value
    options = {"showHeader": True, "cellHeight": "sm"}
    return panel("table", title, description, w, query, "table", defaults, overrides or [], options)


def state_timeline(title: str, query: str, *, w: int, description: str,
                   mappings: list[dict] | None = None, show_value: str = "auto",
                   legend: bool = True, line_width: int = 0,
                   buckets: int | None = None) -> dict:
    """Coloured bars over time, in one of two forms.

    Without `buckets`, a table query returns "time" (state start), a second
    time column (state end), then one text column with the state.
    With `buckets`, the query groups by $__timeGroup(..., $__interval, NULL)
    and returns "time" and one number per time bucket, which `mappings`
    turn into text and colour: a state lasts from its bucket to the next,
    and a bucket without data is a gap. `buckets` is the most buckets the
    panel asks for (maxDataPoints); the smallest bucket is MIN_BUCKET.
    """
    defaults = {
        "color": fixed(SERIES_COLOR),  # used for states that have no mapping
        "mappings": mappings or [],
        "custom": {"lineWidth": line_width, "fillOpacity": 80},
    }
    options = {
        "mergeValues": True,
        "showValue": show_value,
        "alignValue": "center",
        "rowHeight": 0.9,
        "legend": LEGEND_ON if legend else LEGEND_OFF,
        "tooltip": {"mode": "single", "sort": "none"},
    }
    if buckets is None:
        return panel("state-timeline", title, description, w, query, "table", defaults, [], options)
    return panel("state-timeline", title, description, w, query, "time_series", defaults, [],
                 options, interval=MIN_BUCKET, maxDataPoints=buckets)


def heatmap(title: str, query: str, *, w: int, description: str,
            y_unit: str, cell_unit: str, value_name: str) -> dict:
    """Pre-bucketed heatmap. The query returns long rows (time, metric, value).
    Grafana makes each metric one y bucket, all of the same height, sorted by
    the metric read as a number: metric is the lower edge of the band as text."""
    options = {
        "calculate": False,
        "rowsFrame": {"layout": "ge", "value": value_name},
        "yAxis": {"axisPlacement": "left", "unit": y_unit, "reverse": False},
        "cellValues": {"unit": cell_unit},
        # One hue, low values fade into the background. Blue, because green,
        # yellow, orange and red mean a verdict on these dashboards.
        "color": {"mode": "scheme", "scheme": "Blues", "fill": "dark-orange",
                  "scale": "exponential", "exponent": 0.5, "steps": 64, "reverse": False},
        # The default (1e-9) hides every cell <= 1e-9. Decibels are negative.
        "filterValues": {"le": -1e9},
        "cellGap": 0,
        "showValue": "never",
        "legend": {"show": True},
        "tooltip": {"mode": "single", "yHistogram": False, "showColorScale": True},
        "exemplars": {"color": "rgba(255,0,255,0.7)"},
    }
    # interval = smallest $__interval, maxDataPoints = range / $__interval
    # before Grafana rounds it.
    return panel("heatmap", title, description, w, query, "time_series", {}, [], options,
                 interval=MIN_BUCKET, maxDataPoints=SPECTROGRAM_BUCKETS)


def xychart(title: str, query: str, *, w: int, description: str, x: str,
            x_unit: str, x_label: str, y_unit: str, y_label: str,
            colors: dict[str, str], log_x: bool = True) -> dict:
    """Lines of y against x, y on a log axis. Table query, one row per point;
    column `x` is the x axis, every other numeric column is one line.
    `colors` gives the colour of each y column.

    No axis has a fixed end: each fits the rows the query returns, so the
    frequency window (WINDOW_SQL) narrows the x axis. A log axis ends at whole
    powers of ten (rangeLog of uPlot 1.6.32, as Grafana's UPlotScaleBuilder
    calls it). A linear axis of values >= 0 still starts at 0 when its
    lowest value lies closer to 0 than about a tenth of the range (the soft
    minimum 0 of UPlotScaleBuilder, and rangeNum of uPlot)."""
    defaults = {
        "unit": y_unit,  # the y columns share one axis because they share a unit
        "custom": {
            "show": "lines",
            "lineWidth": 1,
            "axisLabel": y_label,
            "scaleDistribution": {"type": "log", "log": 10},
        },
    }
    overrides = [override(x, {"unit": x_unit, "custom.axisLabel": x_label, **(
        {} if log_x else {"custom.scaleDistribution": {"type": "linear"}})})]
    overrides += [override(column, {"color": fixed(color)}) for column, color in colors.items()]
    options = {
        "mapping": "auto",
        "series": [{"x": {"matcher": {"id": "byName", "options": x}}}],
        "legend": LEGEND_ON,
        "tooltip": {"mode": "single", "sort": "none"},
    }
    return panel("xychart", title, description, w, query, "table", defaults, overrides, options)


def barchart(title: str, query: str, *, w: int, description: str, x: str) -> dict:
    """One horizontal bar per row of a table query; column `x` is the label."""
    defaults = {"unit": "none", "color": fixed(SERIES_COLOR),
                "custom": {"fillOpacity": 80, "lineWidth": 0}}
    options = {
        "xField": x,
        "orientation": "horizontal",
        "showValue": "always",
        "stacking": "none",
        "barWidth": 0.8,
        "groupWidth": 0.7,
        "legend": LEGEND_OFF,
        "tooltip": {"mode": "single", "sort": "none"},
    }
    return panel("barchart", title, description, w, query, "table", defaults, [], options)


# =============================================================================
# The forms that edit tables mode_settings and levitations (Business Forms)
# =============================================================================
# Read from the plugin's source at tag v6.3.6 (github.com/grafana/business-forms:
# src/types/panel.ts, src/components/FormPanel/FormPanel.tsx, src/utils/request.ts,
# and useDatasourceRequest of @volkovlabs/components 4.6.0).
#   * A request with method "datasource" runs `payload` as the query of the
#     datasource named by uid in `datasource`. Before that the query is turned
#     into JSON text and passed through Grafana's variable interpolation, with
#     the object returned by `getPayload` as variable "payload": so the SQL
#     reads ${payload.f0_hz}. That object is pasted into the SQL as it is, so
#     getPayload returns ready SQL literals and nothing a user typed.
#   * After the initial request every element with a `fieldName` takes the
#     value of that column in the last row of the result.
#   * A "number" element turns an empty input into 0, so f0 is a "string"
#     element: empty means NULL.
#   * `elementValueChanged` runs after every change; here it reloads the row
#     of the chosen mode. `sync` false: a dashboard refresh does not overwrite
#     what someone is typing.
# The only SQL that writes: UPDATE_MODE_SQL and BEGIN_LEVITATION_SQL.
# poldq.sqlcheck lets them through because each is the update payload of a
# form panel, and only in these shapes.

_JS_VALUES = sql("""
    const value = {};
    context.panel.elements.forEach((element) => { value[element.id] = element.value; });
""")
# The choice "levitation/mode" as two SQL literals, or NULL (matches no row)
# if either is anything but letters, digits, "_", "." and "-".
_JS_KEY = r"""const key = /^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/.exec(String(value.key ?? ''));
const levitation = key ? "'" + key[1] + "'" : 'NULL';
const name = key ? "'" + key[2] + "'" : 'NULL';"""

READ_MODE_PAYLOAD = _JS_VALUES + "\n" + _JS_KEY + "\nreturn { levitation, name };"

# A value that is not a valid number becomes a fixed text, which PostgreSQL
# refuses with "invalid input syntax for type double precision: <the text>";
# the panel shows that error and nothing is saved.
UPDATE_MODE_PAYLOAD = _JS_VALUES + "\n" + _JS_KEY + "\n" + sql("""
    const optional = (raw, what) => {
      const text = String(raw ?? '').trim();
      const number = Number(text);
      return text === '' ? 'NULL'
        : (Number.isFinite(number) && number > 0 ? String(number) : "'" + what + " must be empty or a positive number'");
    };
    const halfWidth = Number(value.half_width_hz);
    return {
      levitation,
      name,
      f0_hz: optional(value.f0_hz, 'f0'),
      half_width_hz: Number.isFinite(halfWidth) && halfWidth > 0 ? String(halfWidth)
        : "'half width must be a positive number of Hz'",
      check_snr: value.check_snr === true ? 'true' : 'false',
      conv_per_v: optional(value.conv_per_v, 'calibration'),
      modal_mass: optional(value.modal_mass, 'mass'),
      q: optional(value.q, 'Q'),
    };
""")

READ_MODE_SQL = """
    SELECT levitation || '/' || name AS key, f0_hz, half_width_hz, check_snr, conv_per_v, modal_mass, q
    FROM mode_settings
    WHERE levitation = ${payload.levitation} AND name = ${payload.name}
"""

# An empty f0 hands the mode back to the worker (source 'auto'), which then
# fills in the strongest free line of the next file. RETURNING tells the
# panel whether a row was changed.
UPDATE_MODE_SQL = """
    UPDATE mode_settings
    SET f0_hz = ${payload.f0_hz},
        half_width_hz = ${payload.half_width_hz},
        check_snr = ${payload.check_snr},
        conv_per_v = ${payload.conv_per_v},
        modal_mass = ${payload.modal_mass},
        q = ${payload.q},
        source = CASE WHEN ${payload.f0_hz} IS NULL THEN 'auto' ELSE 'manual' END,
        updated_at = now(),
        updated_by = ${__user.login:sqlstring}
    WHERE levitation = ${payload.levitation} AND name = ${payload.name}
    RETURNING name
"""

# The time is typed as it is shown on these dashboards, and PostgreSQL reads
# it in that zone. 'default' cannot move (schema.sql), nor can an empty name
# be saved.
BEGIN_LEVITATION_PAYLOAD = _JS_VALUES + "\n" + r"""const name = String(value.name ?? '').trim();
const since = String(value.since ?? '').trim();
return {
  name: /^[A-Za-z0-9_.-]+$/.test(name) && name !== 'default' ? "'" + name + "'" : "''",
  since: /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(since) ? "'" + since + " """ + DISPLAY_TIMEZONE + r"""'"
    : "'the time must look like 2030-03-10 14:00'",
};"""

BEGIN_LEVITATION_SQL = """
    INSERT INTO levitations (name, since, updated_by)
    VALUES (${payload.name}, ${payload.since}, ${__user.login:sqlstring})
    ON CONFLICT (name) DO UPDATE SET since = EXCLUDED.since, updated_by = EXCLUDED.updated_by
    RETURNING name
"""


def after_save_code(what: str, saved: str, nothing: str) -> str:
    """What the panel says when its request has come back."""
    return sql("""
        const frames = (context.panel.response && context.panel.response.data) || [];
        if (!context.panel.response) {
          return;
        }
        if (frames.some((frame) => frame.length > 0)) {
          context.grafana.notifySuccess(['WHAT', 'SAVED']);
          context.grafana.refresh();
        } else {
          context.grafana.notifyError(['WHAT', 'NOTHING']);
        }
    """).replace("WHAT", what).replace("SAVED", saved).replace("NOTHING", nothing)


ON_CHANGE_CODE = sql("""
    if (context.element.id === 'key' && context.panel.initialRequest) {
      context.panel.initialRequest();
    }
""")


def form_request(query: str, payload_code: str, code: str) -> dict:
    """The "initial" or "update" request of the form: one SQL query on the
    settings datasource."""
    return {
        "method": "datasource",
        "datasource": SETTINGS_DATASOURCE["uid"],
        "url": "",
        "header": [],
        "contentType": "application/json",
        "payloadMode": "custom",
        "getPayload": payload_code,
        "payload": {"refId": "A", "datasource": SETTINGS_DATASOURCE, "editorMode": "code",
                    "rawQuery": True, "format": "table", "rawSql": sql(query)},
        "code": code,
        "highlight": False,
        "highlightColor": "red",
        "confirm": True,
    }


def form_element(id_: str, title: str, kind: str, tooltip: str, **extra) -> dict:
    return {"uid": f"mode-settings-{id_}", "id": id_, "title": title, "type": kind,
            "labelWidth": 14, "width": None, "tooltip": tooltip, "section": "", "unit": "",
            "hidden": False, **extra}


def form(title: str, *, w: int, description: str, query: str, elements: list[dict],
         initial: dict, update: dict, modal: dict, on_change: str = "") -> dict:
    """One form panel. `query` is the panel's own, for the choices of a select."""
    button = {"variant": "hidden", "text": "", "icon": "process",
              "foregroundColor": "", "backgroundColor": ""}
    options = {
        "sync": False,
        "initial": initial,
        "updateEnabled": "auto",
        "update": update,
        "resetAction": {"mode": "initial", "code": "", "datasource": "", "getPayload": "",
                        "payload": {}, "confirm": False},
        "buttonGroup": {"orientation": "left", "size": "md"},
        "submit": {"variant": "primary", "text": "Save", "icon": "save",
                   "foregroundColor": "", "backgroundColor": ""},
        "reset": {**button, "text": "Reset"},
        "saveDefault": {"variant": "hidden", "text": "Save Default", "icon": "save"},
        "elements": elements,
        "layout": {"variant": "single", "sections": [], "padding": 10,
                   "orientation": "horizontal", "sectionVariant": "default"},
        "confirmModal": {
            **modal,
            "columns": {"include": ["name", "oldValue", "newValue"], "name": "Field",
                        "oldValue": "Old value", "newValue": "New value"},
            "confirm": "Save",
            "cancel": "Cancel",
            "elementDisplayMode": "all",
        },
        "elementValueChanged": on_change,
    }
    return {
        "w": w,
        "type": FORM_PANEL,
        "title": title,
        "description": description,
        "datasource": SETTINGS_DATASOURCE,
        "pluginVersion": FORM_PANEL_VERSION,
        "targets": [{"refId": "A", "datasource": SETTINGS_DATASOURCE, "editorMode": "code",
                     "rawQuery": True, "format": "table", "rawSql": query}],
        "options": options,
    }


def mode_settings_form(title: str, *, w: int, description: str) -> dict:
    """Choose a mode of a levitation, change its values, save."""
    return form(
        title, w=w, description=description,
        # The newest levitation first.
        query=("SELECT s.levitation || '/' || s.name AS key FROM mode_settings s "
               "JOIN levitations l ON l.name = s.levitation ORDER BY l.since DESC, s.name"),
        initial={**form_request(READ_MODE_SQL, READ_MODE_PAYLOAD, ""), "confirm": False},
        update=form_request(UPDATE_MODE_SQL, UPDATE_MODE_PAYLOAD, after_save_code(
            "Mode settings", "Saved. The worker uses it from its next pass.",
            "Nothing saved: choose a mode first.")),
        on_change=ON_CHANGE_CODE,
        modal={"title": "Save mode settings",
               "body": "New files use these values from the worker's next pass; the calibration "
                       "applies to every file of the levitation at once."},
        elements=[
            # Choices: column key of the panel's own query (refId A).
            form_element("key", "Levitation/mode", "select", "The mode to change.", value="",
                         optionsSource="Query", options=[], allowCustomValue=False,
                         queryOptions={"source": "A", "value": "key", "label": "key"}),
            form_element("f0_hz", "f0 (Hz)", "string",
                         "Centre frequency. Empty: not known, the worker detects it.",
                         value="", fieldName="f0_hz"),
            form_element("half_width_hz", "Half width (Hz)", "number",
                         "The peak is searched within f0 +- this.", value=0.5, min=0.001,
                         fieldName="half_width_hz"),
            form_element("check_snr", "Check SNR", "boolean",
                         "Whether a weak line makes a file warn.", value=False,
                         fieldName="check_snr"),
            form_element("conv_per_v", "Calibration (m/V)", "string",
                         "Motion per volt, e.g. 2e-7 (rad/V with a moment of inertia as mass). "
                         "Empty: not known, no temperature.", value="", fieldName="conv_per_v"),
            form_element("modal_mass", "Mass (kg)", "string",
                         "Modal mass, e.g. 1e-6. Empty: not known, no temperature.",
                         value="", fieldName="modal_mass"),
            form_element("q", "Quality factor Q", "string",
                         "Frequency over the width of the resonance, e.g. 1e6; empty: not known, "
                         "no temperature from the force noise.", value="", fieldName="q"),
        ])


def levitation_form(title: str, *, w: int, description: str) -> dict:
    """Begin a levitation, or move the start of one."""
    return form(
        title, w=w, description=description,
        query="SELECT name FROM levitations ORDER BY since DESC",
        initial={**form_request("SELECT name FROM levitations WHERE name IS NULL", "return {};", ""),
                 "confirm": False},
        update=form_request(BEGIN_LEVITATION_SQL, BEGIN_LEVITATION_PAYLOAD, after_save_code(
            "Levitation", "Saved. The worker processes the files after its start again.", "Nothing saved.")),
        modal={"title": "Begin a levitation",
               "body": "Every file from this time on is processed again, with new modes."},
        elements=[
            form_element("name", "Name", "string", "Letters, digits, '_', '.' and '-'. A name that "
                         "exists moves the start of that levitation; 'default' cannot move.", value=""),
            form_element("since", "Since", "string",
                         "When it began, Central European time, like 2030-03-10 14:00.", value=""),
        ])


# =============================================================================
# Dashboard: layout, variables, links
# =============================================================================


def variable(name: str, label: str, query: str, *, multi: bool) -> dict:
    """A template variable filled by a query.

    In SQL a variable is always written  column IN (${name:sqlstring}).

    THE QUERY MUST ALWAYS RETURN AT LEAST ONE ROW, or the variable goes into
    an error state and the panels send "run IN ()" (see the module
    docstring). So each query below is written as

        SELECT coalesce(x.col, '(placeholder)') ...
        FROM (SELECT 1) AS one
        LEFT JOIN ( <the real query> ) AS x ON true

    which gives the rows of the real query, or one placeholder row if it has
    none. The placeholder matches nothing, so the panels show "No data".
    """
    text = sql(query)
    var = {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DATASOURCE,
        # Object form (Grafana >= 12.4), so that `poldq check-sql` finds the
        # SQL under the key "rawSql" like every other query.
        "query": {"refId": name, "editorMode": "code", "rawQuery": True,
                  "format": "table", "rawSql": text},
        "definition": text,
        # 2 = run the query again whenever the time range changes, and every
        # auto-refresh changes it. So a new run, and the first data in place
        # of the placeholder row, appear without reloading the page. (1 would
        # be: only when the dashboard is loaded.)
        "refresh": 2,
        "sort": 0,  # keep the order of the query
        "multi": multi,
        "includeAll": multi,
        "options": [],
        "regex": "",
        "hide": 0,
    }
    if multi:
        var["current"] = {"selected": True, "text": ["All"], "value": ["$__all"]}
    return var


def var_run() -> dict:
    return variable(
        "run", "Run", multi=True,
        query="""
            SELECT coalesce(r.run, '(no data yet)') AS run
            FROM (SELECT 1) AS one
            LEFT JOIN (
                SELECT run, max(mtime) AS newest
                FROM files
                GROUP BY run
            ) AS r ON true
            ORDER BY r.newest DESC
        """,
    )


def var_mode() -> dict:
    # Every mode of table mode_settings, also one whose frequency is not known
    # yet, so the list does not depend on the time range.
    return variable(
        "mode", "Mode", multi=True,
        query="""
            SELECT coalesce(m.name, '(no modes)') AS mode
            FROM (SELECT 1) AS one
            LEFT JOIN (
                SELECT DISTINCT name
                FROM mode_settings
            ) AS m ON true
            ORDER BY m.name
        """,
    )


# --- from a point of a mode to its file ----------------------------------------
# Each point of a plot with one line per mode links to dashboard Signal
# (FILE_LINK, see timeseries()). A click on the point holds its tooltip, and
# the tooltip then offers the link. The link keeps the time range, the runs
# and the modes, and gives the time of the point, in milliseconds since 1970,
# to two variables of Signal: `clicked`, which is hidden, and File. Signal
# then shows the file of that point (clicked_file()).
#
# File gets the time too, not `clicked` alone, because Grafana keeps the
# value of a variable as long as its new options still hold it, and keeps a
# dashboard once opened, with its values, until the page is loaded again
# (MultiValueVariable of @grafana/scenes 9.1.1; DashboardScenePageStateManager
# of Grafana 13.3.2). With `clicked` alone, a second click, or a click on
# Signal itself, would leave the file of the first. So the File variable
# offers the file of `clicked` under the value of `clicked`, the value the
# link gives it, and the panels of Signal turn that value into the file
# (FILE_VARIABLE). Without a click the variable and the panels are as they
# were before the link existed.
SIGNAL_SHORT = DASHBOARDS["signal"][1].split(" - ")[-1]
FILE_LINK = {
    "title": f"Open the file of this point on {SIGNAL_SHORT}",
    "url": f"/d/{DASHBOARDS['signal'][0]}?${{__url_time_range}}&${{run:queryparam}}&${{mode:queryparam}}"
           "&var-clicked=${__value.time}&var-file=${__value.time}",
    "targetBlank": False,
}
# The same point opens the mode of its line on dashboard Mode too: the link
# gives the name of the point's series, "mode2" or " 45.25 Hz (mode2)" (see
# MODE_SERIES), to the hidden variable `line` and to the Mode variable
# (`focus`), whose options offer the mode under that name, as File offers
# the file of `clicked`. Mode has no variable `mode`: its links back would
# give one mode to the walls.
MODE_SHORT = DASHBOARDS["mode"][1].split(" - ")[-1]
MODE_LINK = {
    "title": f"Open this mode in the file of this point on {MODE_SHORT}",
    "url": f"/d/{DASHBOARDS['mode'][0]}?${{__url_time_range}}&${{run:queryparam}}"
           "&var-clicked=${__value.time}&var-file=${__value.time}&var-line=${__field.name}&var-focus=${__field.name}",
    "targetBlank": False,
}


def clicked_file(at: str) -> str:
    """SQL: the file of a point of a plot with one line per mode. `at` is SQL
    for a text that holds the time of the point, in milliseconds since 1970.
    Such a plot puts each row of table modes in the time bucket that holds
    the row's time, the start of its chunk, and the time of a point is the
    start of its bucket. A bucket can begin in the last chunk of one file
    and hold only rows of the next. So the file is that of the first row at
    or after the time of the point, among the chosen runs and in the time
    range; of two such rows, the one with the first path. A time before the
    range gives the first file in it, as on the first point of a plot, whose
    bucket can begin before the range. Nothing when no row follows, or when
    `at` holds anything but such a number: the regular expression then gives
    NULL, so no cast can fail, and no time is at or after NULL."""
    return sql("""
        SELECT m.path
        FROM modes m
        JOIN files c USING (path)
        WHERE m.t >= to_timestamp(substring({at}, '^[0-9]{{1,15}}$')::float8 / 1000)
          AND $__timeFilter(m.t)
          AND c.run IN (${{run:sqlstring}})
        ORDER BY m.t, m.path
        LIMIT 1
    """.format(at=at))


def var_file() -> dict:
    # Files with data in the time range: a file that started before the range
    # and ends inside it counts too, otherwise "Last 1 hour" would rarely
    # offer any file (a 5 kHz file is 100 minutes long). Newest first, so the
    # default is the latest file. The file of a click (see FILE_LINK) comes
    # first, under the value of `clicked`, so that it is the default then;
    # also when more than 1000 files are in the range. Once the time range
    # has moved past the file of a click, the click gives the first file in
    # the range: SQL does not know how long the bucket of the point was, so
    # it cannot tell such a time from that of a first point (clicked_file()).
    return variable(
        "file", "File", multi=False,
        query=f"""
            WITH clicked_file AS (
{textwrap.indent(clicked_file("${clicked:sqlstring}"), " " * 16)}
            )
            SELECT
                coalesce(f.name, '(no file in this time range)') AS __text,
                coalesce(CASE WHEN f.clicked THEN ${{clicked:sqlstring}} ELSE f.path END,
                         '(no file in this time range)') AS __value
            FROM (SELECT 1) AS one
            LEFT JOIN (
                SELECT name, path, t_start, path IN (SELECT path FROM clicked_file) AS clicked
                FROM files
                WHERE t_end >= $__timeFrom()::timestamptz
                  AND t_start <= $__timeTo()::timestamptz
                  AND run IN (${{run:sqlstring}})
                ORDER BY clicked DESC, t_start DESC
                LIMIT 1000
            ) AS f ON true
            ORDER BY f.clicked DESC, f.t_start DESC
        """,
    )


def text_box(name: str, label: str, *, hidden: bool = False) -> dict:
    """A box to type in (a text-box variable), empty by default; the URL
    sets it too (var-fmin=15). In SQL it is written ${name:sqlstring}:
    Grafana sends what is typed as one quoted string with ' doubled, and an
    empty box as '' (TextBoxVariable and sqlStringFormatter of
    @grafana/scenes 9.1.1, which Grafana 13.3.2 uses). Grafana takes the
    value from "query" when "current" is empty. "query" must be a string:
    without it the value is missing, the variable becomes nothing at all
    and the SQL breaks. `hidden`: no box on the page, only the URL sets it
    (hide 2, "hideVariable")."""
    return {"name": name, "label": label, "type": "textbox", "query": "",
            "current": {"text": "", "value": ""}, "hide": 2 if hidden else 0}


def var_clicked() -> dict:
    """The time of the point a link came from, see FILE_LINK. Like the
    boxes, it cannot stop the data source from expanding a macro inside
    quotes: an address with var-clicked=$__timeFrom() makes the query of
    the File variable fail. The link only ever writes digits."""
    return text_box("clicked", "Clicked time", hidden=True)


def var_window() -> list[dict]:
    """The two boxes of the frequency window, see WINDOW_SQL."""
    return [text_box("fmin", "f min (Hz)"), text_box("fmax", "f max (Hz)")]


class Dashboard:
    """One dashboard, built row by row.

    `row` is the only way to add panels. It numbers them 1, 2, 3, ... and
    places them left to right, each row below the previous one, so ids are
    unique and panels cannot overlap.
    """

    def __init__(self, key: str, *, time_from: str, refresh: str, variables: list[dict]):
        self.key = key
        self.uid, self.title = {**DASHBOARDS, **SETTINGS_PAGE}[key]
        self.time_from = time_from
        self.refresh = refresh
        self.variables = variables
        self.panels: list[dict] = []
        self.annotations: list[dict] = []
        self._y = 0

    def annotate(self, name: str, query: str, color: str) -> None:
        """Marks on every time axis: rows (time, text), or (time, "timeEnd",
        text) for a region from time to timeEnd."""
        self.annotations.append({"name": name, "datasource": DATASOURCE, "enable": True, "hide": False,
                                 "iconColor": color, "target": target(query, "table")})

    def row(self, height: int, *panels: dict) -> None:
        total = sum(p["w"] for p in panels)
        if total > GRID_COLUMNS:
            raise ValueError(f"{self.key}: row is {total} wide, the grid has {GRID_COLUMNS} columns")
        x = 0
        for p in panels:
            body = dict(p)
            w = body.pop("w")
            self.panels.append({
                "id": len(self.panels) + 1,
                "gridPos": {"h": height, "w": w, "x": x, "y": self._y},
                **body,
            })
            x += w
        self._y += height

    def json(self) -> dict:
        # From the page of the forms back into the main organisation, without
        # its time range (the dashboards have their own) and variables (it has none).
        back = self.key in SETTINGS_PAGE
        links = [
            {"type": "link", "title": title.split(" - ")[-1] + (" (wall)" if key in WALL_DISPLAYS else ""),
             "url": f"/d/{uid}" + (f"?orgId={MAIN_ORG_ID}" if back else ""),
             "icon": "dashboard", "tooltip": title, "tags": [], "asDropdown": False,
             "targetBlank": False, "includeVars": not back, "keepTime": not back}
            for key in [*WALL_DISPLAYS, *(key for key in DASHBOARDS if key not in WALL_DISPLAYS)]
            for uid, title in [DASHBOARDS[key]] if uid != self.uid
        ]
        return {
            "uid": self.uid,
            "title": self.title,
            "tags": ["poldq"],
            "schemaVersion": SCHEMA_VERSION,
            "editable": True,
            # The same zone for everyone, whatever their browser says.
            "timezone": DISPLAY_TIMEZONE,
            "graphTooltip": 1,  # shared crosshair
            "time": {"from": self.time_from, "to": "now"},
            "timepicker": {"quick_ranges": [{"display": display, "from": start, "to": end}
                                            for display, start, end in QUICK_RANGES]},
            "refresh": self.refresh,
            "links": links,
            "templating": {"list": self.variables},
            "annotations": {"list": self.annotations},
            "panels": self.panels,
        }


GAP_MARKS = 500


def annotate_gaps(d: Dashboard) -> None:
    # Gaps: a grey region where no file of a chosen run holds data, from the
    # end of one file to the start of the next of its run, when that is longer
    # than GAP_TOLERANCE_S (view file_timeline, where such a gap starts a new
    # segment). The plots have no points there; the region says why. At most
    # GAP_MARKS, the newest: a long time range of short files with gaps
    # between them would otherwise send thousands.
    d.annotate("Gaps", color=VERDICT_COLORS["unknown"], query=f"""
        SELECT
            t_start - gap_before_s * interval '1 second' AS "time",
            t_start AS "timeEnd",
            'no data for ' || CASE
                WHEN gap_before_s < 120 THEN round(gap_before_s::numeric) || ' s'
                WHEN gap_before_s < 7200 THEN round(gap_before_s::numeric / 60) || ' min'
                ELSE round(gap_before_s::numeric / 3600, 1) || ' h'
            END AS text
        FROM file_timeline
        WHERE gap_before_s > {GAP_TOLERANCE_S:g}
          AND run IN (${{run:sqlstring}})
          AND t_start >= $__timeFrom()::timestamptz
          AND t_start - gap_before_s * interval '1 second' <= $__timeTo()::timestamptz
        ORDER BY 1 DESC
        LIMIT {GAP_MARKS}
    """)


# =============================================================================
# Panels that more than one dashboard shows
# =============================================================================
# The overview and the wall displays show the same worker and data tiles,
# made here once, so that on all of them they turn red where the alerts fire
# (tests compare them).

# A count of FLAC copies that went wrong.
FAILED_COPIES = {"unit": "none", **from_one(VERDICT_COLORS["bad"])}


def worker_tile(*, w: int, wide_layout: bool = True) -> dict:
    return stat(
        "Worker",
        w=w,
        wide_layout=wide_layout,
        description=(
            "The newest heartbeat of the poldq worker: its age, whether its last pass over "
            "the archive worked, and how many files are still to process. Current state: not "
            "affected by the time range or the run. The age is yellow from "
            f"{HEARTBEAT_MAX_AGE_S // 2 // 60} minutes and red from "
            f"{HEARTBEAT_MAX_AGE_S // 60} minutes. 'last pass' is red and reads 'failed' when "
            "the worker is running but a whole pass failed, for example because the archive "
            "is not mounted. Either of them fires the alert after 5 more minutes. 'files "
            "pending' reads 'unknown' when the worker does not know the number. When it is "
            "red: the worker's own message is in the table 'Worker status' on dashboard "
            f"{DASHBOARDS['overview'][1]}; then look at the service on the machine that runs "
            "it (systemctl status poldq)."
        ),
        no_value="no heartbeat",
        # Newest row wins if several workers ever wrote one. heartbeat.ok
        # becomes 1 or 0 because the tiles show numbers only; the mapping
        # below turns it back into a word.
        query="""
            SELECT
                extract(epoch FROM now() - at)::float8 AS "heartbeat age",
                (CASE WHEN ok THEN 1 ELSE 0 END)::float8 AS "last pass",
                n_pending::float8 AS "files pending"
            FROM heartbeat
            ORDER BY at DESC
            LIMIT 1
        """,
        overrides=[
            override("heartbeat age", {
                "unit": "s",
                "color": {"mode": "thresholds"},
                "thresholds": thresholds(("green", None),
                                         ("yellow", HEARTBEAT_MAX_AGE_S // 2),
                                         ("red", HEARTBEAT_MAX_AGE_S)),
            }),
            override("last pass", {
                "mappings": value_mappings({"1": LAST_PASS[True], "0": LAST_PASS[False]}),
            }),
            # n_pending is NULL when the worker does not know the number.
            # That alone is no fault ('last pass' shows faults), so the
            # text has no status colour. Without this mapping the tile
            # would print the panel's "no heartbeat".
            override("files pending", {
                "unit": "none",
                "mappings": [{"type": "special", "options": {
                    "match": "null",
                    "result": {"text": "unknown", "color": NEUTRAL, "index": 0},
                }}],
            }),
        ],
    )


# The CTEs shared by rule poldq-no-new-file and the tile "Newest data", from
# WITH to `newest_data`: one row with the age of the newest data and its limit
# in seconds (see NO_NEW_FILE_FILES), both NULL without files. `newest` is the
# newest files that have times (a file has both or neither; DESC would put the
# others first), `usual` their usual length and delay and the end of the
# newest data. Of files that end at the same time, the one that starts first
# counts as the newer, and of files with the same times the first by path, in
# both places that sort them, so that the newest file is the same file in
# both. Their usual length is the median, so that a short last file of a run
# does not count, or the length of the newest file if that is longer: after a
# change to longer files the median would follow only once half of them are
# new, and until then the rule would fire after every new file.
# Their usual delay is the SMALLEST: a file processed again later (a backlog
# after an outage, a reprocess) has a long delay, and one file processed on
# time shows the worker's pace. It is at least 0 (data stamped ahead of the
# worker's clock), and at most NO_NEW_FILE_MAX_DELAY_S when every one of them
# was processed late. Two gaps: processing the newest files again while no
# data comes in raises the limit by up to NO_NEW_FILE_MAX_DELAY_S, so a firing
# alert may resolve and fire again; and in a database that holds nothing but
# the first files of a run, short test files at its start make the limit a
# few minutes until full files arrive.
NO_NEW_FILE_SQL = """
    WITH newest AS (
        SELECT
            path,
            t_start,
            t_end,
            extract(epoch FROM t_end - t_start)::float8 AS length_s,
            extract(epoch FROM processed_at - t_end)::float8 AS delay_s
        FROM files
        WHERE t_start IS NOT NULL
          AND t_end IS NOT NULL
        ORDER BY t_end DESC, t_start, path
        LIMIT {files}
    ),
    usual AS (
        SELECT
            max(t_end) AS newest_end,
            greatest(percentile_cont(0.5) WITHIN GROUP (ORDER BY length_s),
                     (array_agg(length_s ORDER BY t_end DESC, t_start, path))[1]) AS length_s,
            least(greatest(min(delay_s), 0), {max_delay}) AS delay_s
        FROM newest
    ),
    newest_data AS (
        SELECT
            extract(epoch FROM now() - newest_end)::float8 AS age_s,
            ({lengths} * length_s + delay_s + {slack})::float8 AS limit_s
        FROM usual
    )
"""


def no_new_file_sql() -> str:
    """The CTEs above; a query goes on with its SELECT."""
    return sql(NO_NEW_FILE_SQL.format(files=NO_NEW_FILE_FILES, lengths=NO_NEW_FILE_LENGTHS,
                                      max_delay=NO_NEW_FILE_MAX_DELAY_S, slack=NO_NEW_FILE_SLACK_S))


def no_new_file_limit_s(length_s: float, delay_s: float) -> float:
    """The limit NO_NEW_FILE_SQL gives for files of one length and one delay."""
    return (NO_NEW_FILE_LENGTHS * length_s + min(max(delay_s, 0), NO_NEW_FILE_MAX_DELAY_S)
            + NO_NEW_FILE_SLACK_S)


def no_new_file_examples() -> list[str]:
    """NO_NEW_FILE_EXAMPLES in words: '50 minutes for 20-minute files processed 5 minutes after they end'."""
    return [f"{in_words(no_new_file_limit_s(length_s, delay_s))} for {length_s // 60}-minute files "
            f"processed {in_words(delay_s)} after they end" for length_s, delay_s in NO_NEW_FILE_EXAMPLES]


def no_new_file_limit_text() -> str:
    """The limit in words, for the texts of tile and rule."""
    return (f"The limit is {NO_NEW_FILE_LENGTHS} times the usual length of a file plus the usual delay of "
            f"the worker plus {in_words(NO_NEW_FILE_SLACK_S)}, both read from the newest {NO_NEW_FILE_FILES} "
            "files, because the worker's settings are not in the database. The usual length is the median "
            "of their lengths, or the length of the newest file if that is longer. The usual delay is the "
            "shortest time from the end of one of them to its processing, at most "
            f"{in_words(NO_NEW_FILE_MAX_DELAY_S)}: a file processed again later, after an outage or in a "
            f"reprocess, has a far longer delay. For example, the limit is {' and '.join(no_new_file_examples())}.")


def newest_data_tile(*, w: int, text_mode: str = "value_and_name",
                     wide_layout: bool = True) -> dict:
    return stat(
        "Newest data",
        w=w,
        text_mode=text_mode,
        wide_layout=wide_layout,
        description=(
            "Time since the end of the newest data in the database, of all runs. Current "
            "state: not affected by the time range or the run. Yellow from "
            f"{100 * NO_NEW_FILE_WARN_FRACTION:g} % of its limit; red from the limit, which is "
            "when the alert fires. A negative age means the clock of the DAQ PC is ahead. When "
            "it is red: if 'Worker' is yellow or red, or its heartbeat is more than a few minutes "
            "old, start there (with short files, a worker that stopped turns this tile red "
            "first). Otherwise files may be waiting ('files "
            "pending' in 'Worker'), the new run folder may be outside the worker's scope "
            "(archive.runs and archive.ignore_file in its configuration), or the DAQ stopped "
            f"writing files. {no_new_file_limit_text()}"
        ),
        no_value="no data yet",
        # Percentage thresholds are of the field's range, min 0 here up to its largest value (calculateRange in
        # Grafana's fieldOverrides.ts): the query returns the limit, then the age, which the tile shows. An age past
        # the limit is the top of the range, a negative one below 0. One query, no transformation; no file, no row.
        query=no_new_file_sql() + "\n" + sql("""
            SELECT r.age AS "age of newest data"
            FROM newest_data d
            CROSS JOIN LATERAL unnest(ARRAY[d.limit_s, d.age_s]) WITH ORDINALITY AS r (age, n)
            WHERE d.age_s IS NOT NULL
            ORDER BY r.n
        """),
        overrides=[
            override("age of newest data", {
                "unit": "s",
                "min": 0,
                "color": {"mode": "thresholds"},
                "thresholds": thresholds(("green", None),
                                         ("yellow", 100 * NO_NEW_FILE_WARN_FRACTION),
                                         ("red", 100), mode="percentage"),
            }),
        ],
    )


def readout_timeline(*, w: int, legend: bool) -> dict:
    """The inferred state of the SQUID readout (view readout_state) over the
    time range, as the worst state of each time bucket (READOUT_STATES)."""
    numbers = "\n".join(f"                        WHEN '{state}' THEN {number}"
                        for number, (state, _text, _color) in enumerate(READOUT_STATES, 1))
    return state_timeline(
        "SQUID readout (inferred)",
        w=w,
        legend=legend,
        buckets=READOUT_BUCKETS,
        mappings=value_mappings({str(number): (text, color) for number, (_state, text, color)
                                 in enumerate(READOUT_STATES, 1)}),
        description=(
            "The state of the SQUID readout, INFERRED from the recorded signal: nothing "
            "records whether the SQUID is locked (view readout_state). Every chunk of data "
            "gets a state. Red, 'out of lock (inferred)': the output stood still for "
            f"{OUT_OF_LOCK_FLAT_S:g} s or longer (an unlocked loop rails at a constant value), "
            f"or the chunk holds {OUT_OF_LOCK_JUMPS} or more jumps, or the low-frequency bands "
            f"and the pulse-tube lines hold less than {100 * OUT_OF_LOCK_LF_SHARE:g} % of its "
            "variance (a working readout of a sensor in a cryostat is dominated by the "
            "cryostat's vibration; a readout that does not measure flux shows noise without "
            "it). Yellow, 'jump (inferred)': 1 to "
            f"{OUT_OF_LOCK_JUMPS - 1} jumps, each a flux jump or a reset of the flux-locked "
            "loop; the step also makes the mode amplitudes of that chunk read high. Green, "
            "'in lock (inferred)': none of these. Grey: 'no data' (NaN or infinity in the "
            "chunk) or 'unknown' (processed before the readout was measured). The strip is "
            "cut into time buckets of about 1/300 of the time range, and each bucket shows "
            "the worst state of its chunks, so one bad chunk is never hidden; hover over a "
            "bar for its time. Where there is no bar, no chunk was stored (no file, or a "
            "gap between files). A file that ends in zeros (an aborted acquisition) also "
            "reads out of lock in its last chunk. When it is red: check "
            "the SQUID electronics and lock the SQUID again; the numbers behind the states "
            f"are in the 'Readout' panels of dashboard {DASHBOARDS['signal'][1]}. Out of "
            "lock in a file checked in the last "
            f"{BAD_FILE_WINDOW_S // 3600} hours also fires the alert "
            f"'{READOUT_ALERT_TITLE}'."
        ),
        # The files are chosen first, by overlap with the time range and by
        # run, and handed to the view as an array of paths. PostgreSQL pushes
        # a condition on `path` into the view, because the view's window
        # function is partitioned by path, but not one on t or run: the
        # view would then read every chunk ever stored, and the band rows of
        # each, on every refresh. Measured on PostgreSQL 17 with a year of
        # chunks: 3.4 s with the filter on the view's output, 26 ms this way.
        query=f"""
            SELECT
                $__timeGroup(r.t, $__interval, NULL) AS "time",
                max(CASE r.state
{numbers}
                    END) AS state
            FROM readout_state r
            WHERE $__timeFilter(r.t)
              AND r.path = ANY (ARRAY(
                  SELECT f.path
                  FROM files f
                  WHERE f.t_end >= $__timeFrom()::timestamptz
                    AND f.t_start <= $__timeTo()::timestamptz
                    AND f.run IN (${{run:sqlstring}})
              ))
            GROUP BY 1
            ORDER BY 1
        """,
    )


# The low-frequency bands (table band_power) and the pulse-tube lines
# (chunks.pt_power_v2), one series each, per time bucket. A band is named by
# its edges, the lower one padded as in MODE_SERIES, so that the text order
# of the names, which Grafana keeps, is the order of the frequencies; the
# pulse-tube lines sort after the bands. A chunk without them (no
# metrics.pulse_tube_hz, or no harmonic measured) adds no row, so without
# them the series is absent. `aggregate` works on x.power_v2 (V^2).
BAND_SERIES = ("lpad(to_char(b.f_lo, 'FM9990.00'), 7) || ' to '"
               " || to_char(b.f_hi, 'FM9990.00') || ' Hz'")
PULSE_TUBE_SERIES = "pulse-tube lines"
BAND_SQL = """
    SELECT
        $__timeGroup(x.t, $__interval, NULL) AS "time",
        x.series AS metric,
        {aggregate} AS {name}
    FROM (
        SELECT b.t, {band} AS series, b.power_v2
        FROM band_power b
        JOIN files f USING (path)
        WHERE $__timeFilter(b.t)
          AND f.run IN (${{run:sqlstring}})
        UNION ALL
        SELECT c.t, '{pulse_tube}' AS series, c.pt_power_v2 AS power_v2
        FROM chunks c
        JOIN files f USING (path)
        WHERE $__timeFilter(c.t)
          AND f.run IN (${{run:sqlstring}})
          AND c.pt_power_v2 IS NOT NULL
    ) AS x
    GROUP BY 1, 2
    ORDER BY 1, 2
"""


def band_sql(aggregate: str, name: str) -> str:
    return BAND_SQL.format(aggregate=aggregate, name=name, band=BAND_SERIES,
                           pulse_tube=PULSE_TUBE_SERIES)


# =============================================================================
# Dashboard 1: overview (the shifter page)
# =============================================================================


def overview() -> Dashboard:
    d = Dashboard("overview", time_from="now-24h", refresh="1m", variables=[var_run()])
    annotate_gaps(d)

    d.row(
        4,
        worker_tile(w=6),
        newest_data_tile(w=3),
        stat(
            "Files by verdict",
            w=7,
            description=(
                "Number of files whose data starts in the time range, by final verdict "
                "(view file_timeline). Unreadable files are not counted here; see the table "
                "at the bottom."
            ),
            query="""
                SELECT
                    count(*) FILTER (WHERE verdict = 'good')::float8 AS good,
                    count(*) FILTER (WHERE verdict = 'warn')::float8 AS warn,
                    count(*) FILTER (WHERE verdict = 'bad')::float8 AS bad,
                    count(*) FILTER (WHERE verdict = 'unknown')::float8 AS unknown
                FROM file_timeline
                WHERE $__timeFilter(t_start)
                  AND run IN (${run:sqlstring})
            """,
            # warn and bad only take their colour when there is at least one.
            overrides=[
                override("good", {"color": fixed(VERDICT_COLORS["good"])}),
                override("warn", from_one(VERDICT_COLORS["warn"])),
                override("bad", from_one(VERDICT_COLORS["bad"])),
            ],
        ),
        stat(
            "FLAC copies",
            w=3,
            description=(
                "Number of files whose data starts in the time range and whose FLAC copy "
                "failed, for example because the output disk is full, nearly full or cannot "
                "be written to. Red from 1. The worker tries such a file again every hour, so "
                "the number goes back to 0 when the cause is gone. While the output disk is "
                "nearly full (compression.min_free_bytes) it does not try: 'Worker status' "
                "then says 'copies paused' at every scan and while the worker is idle, and "
                "the copies are made once there is room. A "
                "failed copy of data of the last 7 days also fires the alert for bad files. "
                "The files and the reasons are in 'Skipped and failed compressions' on "
                f"dashboard {DASHBOARDS['storage'][1]}."
            ),
            # Without this tile nothing on this page shows that copies fail:
            # the file itself is good, and so is the worker's pass.
            query="""
                SELECT count(*)::float8 AS failed
                FROM compression c
                JOIN files f USING (path)
                WHERE c.status = 'failed'
                  AND $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
            """,
            overrides=[override("failed", FAILED_COPIES)],
        ),
        stat(
            "Live-time fraction",
            w=5,
            description=(
                "Fraction of the time covered by recorded data, from the start of the time "
                "range to its end or to the end of the newest data in the database, whichever "
                "is earlier. Files are clipped at both ends. The time after the newest data is "
                "left out because those files are not processed yet (up to about 2 hours at "
                "5 kHz). So if the DAQ stops, this number does not fall until data come again: "
                "watch 'Newest data' for that."
            ),
            no_value="no data in range",
            # span: the time the fraction is taken over. It ends at the newest
            # data, not at "now": with "now" a gap-free run would read 91 to
            # 99 % over 24 hours and 0 to 67 % over one hour, going up and
            # down with every file. least() ignores a NULL, so an empty table
            # gives the plain time range.
            # clipped: every file that overlaps the span, cut to it. Not
            # $__timeFilter(t_start): that would drop the file that straddles
            # the start of the range (100 minutes at 5 kHz, 7 % of a day).
            # "t_to > t_from" keeps the division from ever seeing a zero.
            # No file in the span gives NULL, shown as the no-value text.
            query="""
                WITH span AS (
                    SELECT
                        $__timeFrom()::timestamptz AS t_from,
                        least($__timeTo()::timestamptz, max(t_end)) AS t_to
                    FROM files
                ),
                clipped AS (
                    SELECT
                        t.verdict,
                        extract(epoch FROM least(t.t_end, span.t_to)
                                         - greatest(t.t_start, span.t_from))
                            / extract(epoch FROM span.t_to - span.t_from) AS fraction
                    FROM file_timeline t
                    CROSS JOIN span
                    WHERE t.t_end >= span.t_from
                      AND t.t_start <= span.t_to
                      AND span.t_to > span.t_from
                      AND t.run IN (${run:sqlstring})
                )
                SELECT
                    sum(fraction)::float8 AS "all files",
                    sum(CASE WHEN verdict = 'good' THEN fraction ELSE 0 END)::float8 AS "good files"
                FROM clipped
            """,
            overrides=[
                override("all files", {"unit": "percentunit", "decimals": 1}),
                override("good files", {"unit": "percentunit", "decimals": 1}),
            ],
        ),
    )

    d.row(
        4,
        table(
            "Worker status",
            w=18,
            description=(
                "What the worker said with its newest heartbeat: when (Central European "
                "time), whether its last pass "
                "worked, its message, the last file it stored and its version. last_pass "
                "'failed' means the worker is running but cannot work (for example the "
                "archive is not mounted or the database refused it); the message says why. "
                "Current state: not affected by the time range or the run."
            ),
            # The same row the "Worker" tiles are computed from.
            query=f"""
                SELECT
                    {local_time("at")} AS heartbeat_at,
                    CASE WHEN ok THEN 'ok' ELSE 'failed' END AS last_pass,
                    message,
                    last_path,
                    version
                FROM heartbeat
                ORDER BY at DESC
                LIMIT 1
            """,
            # Narrow fixed columns, so the message gets the room.
            overrides=[
                override("heartbeat_at", {"custom.width": 260}),
                override("last_pass", {
                    "custom.width": 90,
                    **colored_cell(value_mappings({text: (text, color)
                                                   for text, color in LAST_PASS.values()})),
                }),
                override("version", {"custom.width": 100}),
            ],
        ),
        stat(
            "Sample rate",
            w=6,
            description=(
                "The run of the newest file that starts in the time range: its most common "
                "sample rate (view run_reference, over all files of the run), and how many "
                "files of that run have another rate. Those files carry the flag FS!=."
            ),
            no_value="no file in range",
            # round() as in view run_reference, so the count matches flag FS!=.
            query="""
                WITH newest AS (
                    SELECT run
                    FROM files
                    WHERE $__timeFilter(t_start)
                      AND run IN (${run:sqlstring})
                    ORDER BY t_start DESC
                    LIMIT 1
                )
                SELECT
                    r.fs_mode::float8 AS "sample rate",
                    (SELECT count(*)
                       FROM files f
                      WHERE f.run = r.run
                        AND f.t_start IS NOT NULL
                        AND round(f.fs_hz) <> r.fs_mode)::float8 AS "files at another rate"
                FROM newest
                JOIN run_reference r USING (run)
            """,
            overrides=[
                override("sample rate", {"unit": "hertz"}),
                override("files at another rate", {"unit": "none", **from_one(VERDICT_COLORS["warn"])}),
            ],
        ),
    )

    d.row(
        4,
        state_timeline(
            "File verdicts",
            w=24,
            description=(
                "One bar per file from its first to its last sample, coloured by verdict. "
                "Empty stretches are times without data, or, at the right edge, data that is "
                "not processed yet."
            ),
            mappings=verdict_mappings(),
            show_value="never",
            # t_end is the second time column: the end of each bar. Files are
            # chosen by overlap with the time range, not by $__timeFilter(t_start):
            # that would leave out the file that is running when the range starts
            # and draw up to 100 minutes of data as an empty stretch.
            query="""
                SELECT
                    t_start AS "time",
                    t_end,
                    verdict
                FROM file_timeline
                WHERE t_end >= $__timeFrom()::timestamptz
                  AND t_start <= $__timeTo()::timestamptz
                  AND run IN (${run:sqlstring})
                ORDER BY t_start
            """,
        ),
    )

    # Under the file verdicts, on the same time axis.
    d.row(4, readout_timeline(w=24, legend=True))

    d.row(
        10,
        table(
            "Latest files",
            w=24,
            description=(
                "Newest first, at most 100. gap_before_s is the time since the end of the "
                "previous file of the same run. flags compare a file with its run (view "
                "file_timeline): DUR!= and FS!= mean that its length or sample rate is not "
                "the most common one among the files of the run; RMS_OUTLIER and ADC_STEP "
                "that its RMS or ADC step is far from the median of the run's files that are "
                f"not bad; OVERLAP that it starts more than {OVERLAP_TOLERANCE_S:g} s before the "
                "previous file ended. A file with a flag is warn at best. In a run with two "
                "sample rates every file at the less common rate has FS!=, and DUR!= too "
                "because its length is counted in samples. ratio is raw size / compressed size. "
                "t_start is the start of the data in Central European time."
            ),
            # flags is text[]; array_to_string makes it one readable cell.
            query=f"""
                SELECT
                    t.name,
                    {local_time("t.t_start")} AS t_start,
                    t.fs_hz,
                    t.duration_s,
                    t.gap_before_s,
                    array_to_string(t.flags, ' ') AS flags,
                    t.verdict,
                    c.ratio
                FROM file_timeline t
                LEFT JOIN compression c USING (path)
                WHERE $__timeFilter(t.t_start)
                  AND t.run IN (${{run:sqlstring}})
                ORDER BY t.t_start DESC
                LIMIT 100
            """,
            overrides=[
                override("t_start", {"custom.width": 260}),
                override("fs_hz", {"unit": "hertz"}),
                override("duration_s", {"unit": "dthms"}),
                override("gap_before_s", {"unit": "s", "decimals": 2}),
                override("verdict", VERDICT_CELL),
                override("ratio", {"unit": "none", "decimals": 2}),
            ],
        ),
    )

    d.row(
        8,
        table(
            "Failed checks",
            w=14,
            description=(
                "Every per-file check that came out warn or bad, for files whose data starts "
                "in the time range. Files without a start time are not listed here: see "
                "'Unreadable files', which gives the reason. Newest first, at most 200. "
                "t_start is the start of the data in Central European time."
            ),
            query=f"""
                SELECT
                    {local_time("f.t_start")} AS t_start,
                    f.name,
                    f.fs_hz,
                    k.name AS check_name,
                    k.quality,
                    k.value,
                    k.detail
                FROM checks k
                JOIN files f USING (path)
                WHERE k.quality <> 'good'
                  AND $__timeFilter(f.t_start)
                  AND f.run IN (${{run:sqlstring}})
                ORDER BY f.t_start DESC, k.name
                LIMIT 200
            """,
            overrides=[
                override("t_start", {"custom.width": 260}),
                override("fs_hz", {"unit": "hertz"}),
                override("quality", VERDICT_CELL),
            ],
        ),
        table(
            "Unreadable files",
            w=10,
            description=(
                "Files without a usable start time (view unreadable_files): the worker could "
                "not read them, or their time base is unusable, for example because the DAQ "
                "clock was not set. reason is the worker's error message or, without one, "
                "the checks that came out bad. The worker tries a file it could not read "
                "again every hour. A file of a kind its reader does not take (several "
                "channels, NI scaling) is checked once and stays listed. The time range is "
                "applied to the file's modification time (mtime, Central European time). "
                "Newest first, at most 100. The sample rate of these files is not known."
            ),
            # These files have no t_start, so they are in no other panel.
            # `reason` comes from the view; no join with table checks here.
            # ORDER BY names the table: a bare "mtime" would be the text column.
            query=f"""
                SELECT
                    {local_time("mtime")} AS mtime,
                    run,
                    name,
                    size_bytes,
                    reason
                FROM unreadable_files
                WHERE $__timeFilter(mtime)
                  AND run IN (${{run:sqlstring}})
                ORDER BY unreadable_files.mtime DESC
                LIMIT 100
            """,
            # Narrow fixed columns, so the reason gets the room; it is wrapped
            # because it can be a long error message.
            overrides=[
                override("mtime", {"custom.width": 260}),
                override("size_bytes", {"unit": "decbytes", "custom.width": 90}),
                override("reason", {"custom.wrapText": True}),
            ],
        ),
    )
    return d


# =============================================================================
# Dashboard 2: signal
# =============================================================================

# The three chunk panels differ only in the aggregate and the unit. Each
# point is one $__interval bucket, so a month is as cheap to draw as a day.
# Mean for the RMS (a level); maximum for peak-to-peak and kurtosis (they
# exist to show spikes, which a mean would hide). The NULL makes Grafana add
# a row for every bucket without data, which breaks the line at a pause.
CHUNK_SQL = """
    SELECT
        $__timeGroup(c.t, $__interval, NULL) AS "time",
        {aggregate} AS {name}
    FROM chunks c
    JOIN files f USING (path)
    WHERE $__timeFilter(c.t)
      AND f.run IN (${{run:sqlstring}})
    GROUP BY 1
    ORDER BY 1
"""


# --- the frequency window --------------------------------------------------------
# Two boxes at the top of the page, "f min (Hz)" and "f max (Hz)"
# (var_window()), set a frequency window: the spectrogram and the spectra
# show only what lies in it, and their axes fit what is left (a log axis
# to whole powers of ten, see xychart(): the amplitude axis, and on the
# log-log spectrum the frequency axis too).
#
# What is typed is never cast as it is: a regular expression first takes
# out a plain number, at most 9 digits on each side of one decimal point
# or comma, with blanks around it. Anything else, an empty box too, leaves
# that end as it is, so nothing typed makes PostgreSQL fail. Grafana can:
# its data source expands a macro such as $__timeFrom() even inside quotes,
# so a box that holds one makes these panels show an error until it is
# emptied. SQL cannot stop that; no number holds a $.
BOX_NUMBER = r"^\s*([0-9]{1,9}(?:[.,][0-9]{0,9})?|[.,][0-9]{1,9})\s*$"
# CTEs `asked` and `shown` of each panel that follows the boxes. `asked`
# holds two windows: the one the boxes ask for, its ends swapped if they
# are in the wrong order and the panel's own ends (0 Hz and `upper`, see
# frequency_window()) where a box holds no number; and as a fallback the
# one of empty boxes. A typed end reaches one part in a million further
# out, so that it keeps the point it names: a frequency is stored as real,
# and 16.1 as 16.1000004. `shown` is the first window that the rows of
# `items` reach into: a window with nothing in it is ignored, and the
# panel shows what it shows with empty boxes. The panel then keeps what
# overlaps `shown` (in_window()).
WINDOW_SQL = """
    asked AS (
        SELECT
            fallback,
            coalesce(CASE WHEN a > b THEN b ELSE a END * 0.999999, 0) AS lo,
            coalesce(CASE WHEN a > b THEN a ELSE b END * 1.000001, {upper}) AS hi
        FROM (
            SELECT
                false AS fallback,
                {fmin} AS a,
                {fmax} AS b
            UNION ALL
            SELECT true, NULL, NULL
        ) AS typed
    ),
    shown AS (
        SELECT lo, hi
        FROM asked
        WHERE fallback
           OR EXISTS (SELECT 1 FROM {items} WHERE {inside})
        ORDER BY fallback
        LIMIT 1
    )
"""


def box(name: str) -> str:
    """SQL: the number in the box of variable `name` as float8, or NULL."""
    return f"replace((regexp_match(${{{name}:sqlstring}}, '{BOX_NUMBER}'))[1], ',', '.')::float8"


def in_window(low: str, high: str | None = None, window: str = "shown") -> str:
    """SQL: what reaches from `low` to `high`, or a point at `low`, overlaps `window`."""
    return f"{low} <= {window}.hi AND {high or low} >= {window}.lo"


def frequency_window(items: str, low: str, high: str | None = None, *, top: str | None = None) -> str:
    """WINDOW_SQL for a panel that shows the rows of table or CTE `items`,
    each from column `low` to column `high` (a point at `low` without it),
    from 0 Hz up, or up to `top`, when both boxes are empty. With f max
    empty, an f min at or above `top` shows all from there up."""
    upper = "'infinity'" if top is None else f"CASE WHEN a >= {top} THEN 'infinity' ELSE {top} END"
    return sql(WINDOW_SQL.format(fmin=box("fmin"), fmax=box("fmax"), upper=upper, items=items,
                                 inside=in_window(f"{items}.{low}", f"{items}.{high or low}", "asked")))


def window_words(*, bands: bool = False, log_x: bool = False) -> str:
    """What the boxes do, in the description of each panel that follows them;
    `log_x` for a spectrum whose frequency axis is on a log scale too."""
    log = "both axes" if log_x else "the amplitude axis"
    shown = ("the bands that reach into the window. The bands are wide, so a narrow window shows few rows"
             if bands else f"what lies in the window, and its axes fit that ({log}, on a log scale, to whole "
                           "powers of ten)")
    return ("The boxes 'f min (Hz)' and 'f max (Hz)' at the top of the page set a frequency window: type a "
            f"number of hertz, such as 15 or 12,5. This panel then shows only {shown}. A box that is empty, "
            "or holds anything but such a number, leaves its end as it is, and a window with nothing in it "
            "is ignored.")


# The spectra and the spectrogram are on the pre-calibration wall too. A
# spectrum shows one file, picked in one of two ways.
class FileChoice(NamedTuple):
    """How a spectrum panel picks its file: `paths` is SQL for the list in
    "path IN (...)", `name` goes into the title and `words` into the description."""
    paths: str
    name: str
    words: str


# The file of the File variable. Its value is the path of the file, or after
# a click on a point of a mode the time of the point (see FILE_LINK), which
# stands for the file of that point. A path holds a "/", so it is never read
# as a time.
FILE_VARIABLE = FileChoice(
    "${file:sqlstring}, (\n" + textwrap.indent(clicked_file("${file:sqlstring}"), " " * 12) + "\n        )",
    "one file", "the file chosen with the File variable")
# Among the files that start in the time range, of the chosen runs, the
# newest that has a spectrum: on the wall nobody chooses a file. Its lines,
# and those of FILE_VARIABLE, are indented to stand inside "IN (...)" of the
# queries below, which are written at the left margin of this file so that
# they all take it alike.
NEWEST_FILE = FileChoice(
    """
            SELECT n.path
            FROM files n
            JOIN spectra USING (path)
            WHERE $__timeFilter(n.t_start)
              AND n.run IN (${run:sqlstring})
            ORDER BY n.t_start DESC
            LIMIT 1
        """,
    "the newest file",
    "the newest file that starts in the time range, among the chosen runs")

# The CTEs of a whole-file spectrum, from WITH to `med`: `sel` is the
# spectrum of the file (freq_hz, psd), `med` the median of the time range.
# Zeros are dropped from `sel` because a log axis cannot show them, so `sel`
# is what can be drawn: the rows of the frequency window (WINDOW_SQL).
# The median is over files that start in the time range, and over no more
# than MEDIAN_SPECTRUM_FILES of them: every point of every one of these
# spectra is read and sorted, so without the limit the cost grows with the
# time range (see the constant). `newest` picks the files from table files
# alone; only their spectra are then read.
# It is taken over files with the run and sample rate of the shown file only
# (`chosen`). Files share a frequency grid when they share a sample rate, so
# the join on freq_hz matches bin for bin. Files with another rate have
# another grid, but a few hundred bins are the same numbers on both (from
# 0.1 Hz up, where every bin is kept), and there the median would mix the two
# rates. round() as in view run_reference.
FILE_SPECTRUM_SQL = """
    WITH chosen AS (
        SELECT run, round(fs_hz) AS fs
        FROM files
        WHERE path IN ({paths})
    ),
    sel AS (
        SELECT freq_hz, psd
        FROM spectra_long
        WHERE path IN ({paths})
          AND freq_hz > 0
          AND psd > 0
    ),
    newest AS (
        SELECT f.path
        FROM files f
        JOIN chosen ON chosen.run = f.run AND chosen.fs = round(f.fs_hz)
        WHERE $__timeFilter(f.t_start)
        ORDER BY f.t_start DESC
        LIMIT {files}
    ),
    med AS (
        SELECT
            s.freq_hz,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY s.psd) AS psd
        FROM newest
        JOIN spectra_long s USING (path)
        GROUP BY s.freq_hz
    )
"""


def file_spectrum(file: FileChoice) -> str:
    """The CTEs above for `file`; a query goes on after a comma or with its SELECT."""
    return sql(FILE_SPECTRUM_SQL.format(paths=file.paths, files=MEDIAN_SPECTRUM_FILES))


# The CTEs of a low-frequency spectrum: `sel` holds the points of the file
# from 0.2 Hz up, `med` the median of the newest 100 files.
LOW_SPECTRUM_SQL = """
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
    ),
    sel AS (
        SELECT u.i, (u.i - 1) * c.df_hz AS freq_hz, u.psd
        FROM chosen c
        CROSS JOIN LATERAL unnest(c.psd) WITH ORDINALITY AS u (psd, i)
        WHERE (u.i - 1) * c.df_hz >= 0.2
    )
"""


def low_frequency_spectrum(*, w: int, file: FileChoice) -> dict:
    # A file shorter than one chunk has a spectrum but no low-frequency one:
    # the newest file is the newest that has one, or the panel would be empty
    # whenever data taking stops in the middle of a file.
    paths = file.paths.replace("JOIN spectra USING (path)", "JOIN spectra_low USING (path)")
    short = " (a file shorter than one chunk has no such spectrum and is passed over)" if paths != file.paths else ""
    return xychart(
        f"Low-frequency spectrum of {file.name}",
        w=w,
        x="freq_hz",
        x_unit="hertz",
        x_label="frequency",
        y_unit="sci",
        y_label="V/\u221aHz",
        log_x=False,
        colors={"this file": SERIES_COLOR, "run median": VERDICT_COLORS["unknown"]},
        description=(
            f"The low end of the spectrum of {file.words}{short}, at "
            "the resolution of one chunk (1/60 Hz by default): the springs of the "
            "vibration isolation and the lines of a pulse-tube cooler (its frequency and "
            "every multiple of it) stand side by side. 'run median' is the median over "
            "the newest 100 files of the same run and sample rate that start in the time "
            "range. A spring line well above the median means that this spring is moving "
            "more than usual; its motion can reach the modes above it. " + window_words()
        ),
        query=sql(LOW_SPECTRUM_SQL.format(paths=paths)) + ",\n" + frequency_window("sel", "freq_hz") + "\n"
        + sql(f"""
            SELECT
                sel.freq_hz,
                sqrt(nullif(sel.psd, 0)) AS "this file",
                sqrt(nullif(med.psd, 0)) AS "run median"
            FROM sel
            CROSS JOIN shown
            LEFT JOIN med USING (i)
            WHERE {in_window("sel.freq_hz")}
            ORDER BY sel.i
        """),
    )


def spectrogram(*, w: int) -> dict:
    return heatmap(
        "Spectrogram",
        w=w,
        y_unit="hertz",
        cell_unit="dB",
        value_name="PSD",
        description=(
            "PSD in dB (10 log10 V^2/Hz) per frequency band and time bucket, averaged over "
            "the chunks in the bucket. The bands are log-spaced; each label is the lower "
            "edge of its band. Empty stretches are times without data. The last bucket, "
            "the one the end of the time range falls into, is not drawn. " + window_words(bands=True)
        ),
        # "time" is the END of the bucket (Grafana draws a cell to the left
        # of its time). metric is the band's lower edge; Grafana sorts the
        # bands by that number. The NULL fill gives every bucket of the
        # time range a row, which is what fixes the cell width at one
        # bucket; it also drops every row later than the end of the range,
        # so the bucket that ends after it. Rows: buckets x bands, see
        # SPECTROGRAM_BUCKETS. A band is shown when it overlaps the
        # frequency window, so a window inside one band shows that band.
        query="WITH " + frequency_window("spectrogram_bands", "f_lo", "f_hi") + "\n" + sql(f"""
            SELECT
                $__timeGroup(t, $__interval, NULL) + $__interval_ms / 1000.0 AS "time",
                f_lo::text AS metric,
                avg(psd_db) AS psd_db
            FROM spectrogram_long
            CROSS JOIN shown
            WHERE $__timeFilter(t)
              AND run IN (${{run:sqlstring}})
              AND {in_window("f_lo", "f_hi")}
            GROUP BY 1, 2
            ORDER BY 1
        """),
    )


# The linear spectrum of a file, on the wall the newest file's and on
# dashboard Signal the chosen file's: from 0 Hz up to `top`, as CTE `drawn`,
# with the file's own curve in column `line`. In a frequency window f min
# takes the place of 0 Hz and f max that of `top`, so a window can reach
# above `top`; so does f min alone at or above `top`, up to the end of the
# spectrum. The median comes first, so that it is drawn behind the file.
def linear_spectrum_sql(file: FileChoice, line: str) -> str:
    return file_spectrum(file) + ",\n" + sql(f"""
    top AS (
        SELECT coalesce(ceil({SPECTRUM_HEADROOM} * max(s.f0_hz) / {SPECTRUM_STEP_HZ}) * {SPECTRUM_STEP_HZ},
                        {SPECTRUM_TOP_HZ}) AS f_hz
        FROM files f
        JOIN mode_settings s ON s.levitation = f.levitation
        WHERE f.path IN ({file.paths})
    )
""") + ",\n" + frequency_window("sel", "freq_hz", top="(SELECT f_hz FROM top)") + ",\n" + sql(f"""
    drawn AS (
        SELECT
            sel.freq_hz,
            sqrt(nullif(med.psd, 0)) AS "median of the time range",
            sqrt(sel.psd) AS "{line}"
        FROM sel
        CROSS JOIN shown
        LEFT JOIN med USING (freq_hz)
        WHERE {in_window("sel.freq_hz")}
    )
""")


# A vertical line at the frequency setting f0 of each numbered mode: the mode
# whose name ends in the number N (the rule of mode_colors()) is column N of
# a second query of the spectrum panel, in the N-th of MODE_COLORS. A mode
# gives two rows at its f0, next to each other, with the lowest and the
# highest value drawn, and NULL in the other columns. The XY chart draws a
# column as a line through its points; on the log y axis a NULL is outside
# the plot and is left out (scatter.ts of Grafana 13.3), so each mode is one
# line from the bottom to the top. One mode per number: two would be joined
# by a diagonal. Only a mode whose f0 lies in the range drawn has a line: one
# outside would stretch the frequency axis.
F0_MARKERS = [f"f0 of mode {n}" for n in range(1, len(MODE_COLORS) + 1)]
F0_MARKER_COLUMNS = ",\n".join(f'        CASE m.n WHEN {n} THEN e.y END AS "{name}"'
                               for n, name in enumerate(F0_MARKERS, 1))


def f0_markers_sql(file: FileChoice, line: str) -> str:
    return linear_spectrum_sql(file, line) + ",\n" + sql(f"""
    ends AS (
        SELECT min(least("median of the time range", "{line}")) AS y
        FROM drawn
        UNION ALL
        SELECT max(greatest("median of the time range", "{line}"))
        FROM drawn
    ),
    marks AS (
        SELECT DISTINCT ON (n) s.f0_hz, right(s.name, 1)::int AS n
        FROM files f
        JOIN mode_settings s ON s.levitation = f.levitation
        CROSS JOIN shown
        WHERE f.path IN ({file.paths})
          AND {in_window("s.f0_hz")}
          AND s.name ~ '(^|[^0-9.])[1-{len(MODE_COLORS)}]$'
        ORDER BY n, s.name
    )
    SELECT
        m.f0_hz AS freq_hz,
{F0_MARKER_COLUMNS}
    FROM marks m
    CROSS JOIN ends e
    ORDER BY m.n, m.f0_hz, e.y
""")


def linear_spectrum(file: FileChoice, line: str, *, w: int, colours_in: str, settings_in: str,
                    moves_in: str, use: str = "") -> dict:
    """The spectrum of `file`, with a line at the f0 of each mode. The words
    of the description name what is elsewhere on the page: `colours_in`, the
    panels with the colours of the modes; `settings_in`, where 'Edit mode
    settings' is; `moves_in`, the panels that show a smaller move of a mode;
    `use` is said last, before what the boxes do."""
    panel = xychart(
        f"Amplitude spectrum of {file.name}",
        w=w,
        x="freq_hz",
        x_unit="hertz",
        x_label="frequency",
        y_unit="sci",
        y_label="V/\u221aHz",
        log_x=False,
        colors={"median of the time range": VERDICT_COLORS["unknown"], line: NEUTRAL},
        description=(
            "The amplitude spectral density (the square root of the Welch PSD) of "
            f"{file.words}, on a log axis against a linear frequency axis from 0 Hz to "
            f"{SPECTRUM_HEADROOM:g} times the highest frequency setting f0 of the file's "
            f"levitation, rounded up to {SPECTRUM_STEP_HZ} Hz ({SPECTRUM_TOP_HZ} Hz while no "
            "mode has an f0). In a frequency window f min takes the place of 0 Hz and f max that of "
            "the upper end; with f max empty, an f min at or above the upper end shows all from there up. "
            "'median of the time range' (grey, behind) is the median, per "
            "frequency bin, over the files of the same run and sample rate that start in the "
            f"time range, the newest {MEDIAN_SPECTRUM_FILES} of them at most. The dashed "
            "vertical lines stand at the f0 of the modes of the file's levitation that lie in the "
            "range drawn, each in the "
            f"colour of its mode in {colours_in} (the mode whose name ends in the number N, "
            f"1 to {len(MODE_COLORS)}, has the N-th colour; another mode has no line). The "
            "stored spectrum is thinned to log-spaced points (metrics.spectrum_points) about "
            "half a percent of the frequency apart: near 100 Hz about half a hertz, the "
            "default half width of a search window. So a line of the spectrum that stands "
            "beside its marker means that the mode has moved by a hertz or so, as after a "
            "new levitation, and its frequency setting needs an update: in 'Edit mode settings' "
            f"{settings_in}, or with a new levitation ('Begin a "
            "levitation' there). A smaller move, such as a mode leaving its search window, "
            f"shows in {moves_in}. A strong line without a marker is a mode that is not "
            "tracked, or another line, such as one of a cooler. " + use + window_words()
        ),
        query=linear_spectrum_sql(file, line) + "\n" + sql(f"""
            SELECT freq_hz, "median of the time range", "{line}"
            FROM drawn
            ORDER BY freq_hz
        """),
    )
    panel["targets"].append(target(f0_markers_sql(file, line), "table", "B"))
    # The markers stay out of the legend: their colours are those of the
    # legend of the plots of the modes, and eight entries need two lines.
    panel["fieldConfig"]["overrides"] += [
        override(name, {"color": fixed(color), "custom.lineStyle": {"fill": "dash", "dash": [10, 10]},
                        "custom.hideFrom": {"legend": True, "tooltip": False, "viz": False}})
        for name, color in zip(F0_MARKERS, MODE_COLORS)]
    return panel


def signal() -> Dashboard:
    d = Dashboard("signal", time_from="now-24h", refresh="5m",
                  variables=[var_run(), var_mode(), var_file(), var_clicked(), *var_window()])
    annotate_gaps(d)

    d.row(
        7,
        timeseries(
            "Chunk RMS",
            w=8,
            unit="volt",
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "RMS of each chunk after mean removal. Each point is the mean over one time "
                "bucket. The line stops where a bucket has no data."
            ),
            query=CHUNK_SQL.format(aggregate="avg(c.rms)", name="rms"),
        ),
        timeseries(
            "Chunk peak-to-peak",
            w=8,
            unit="volt",
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "Maximum minus minimum of each chunk. Each point is the largest value in one "
                "time bucket. The line stops where a bucket has no data."
            ),
            query=CHUNK_SQL.format(aggregate="max(c.p2p)", name="p2p"),
        ),
        timeseries(
            "Chunk kurtosis",
            w=8,
            unit="none",
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "Excess kurtosis of each chunk; spikes push it up, Gaussian noise gives 0. "
                "Each point is the largest value in one time bucket. The line stops where a "
                "bucket has no data."
            ),
            query=CHUNK_SQL.format(aggregate="max(c.kurtosis)", name="kurtosis"),
        ),
    )

    # The readout, per chunk: the numbers from which view readout_state
    # infers the state that dashboards overview and modes show. Each point is
    # the extreme of one time bucket, so that one chunk across a dashed line
    # is never averaged away.
    inferred = (f"'{READOUT_STATES[-1][1]}' in 'SQUID readout (inferred)' on dashboards "
                f"{DASHBOARDS['modes'][1]} and {DASHBOARDS['overview'][1]}")
    d.row(
        7,
        timeseries(
            "Readout: min and max",
            w=6,
            unit="volt",
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "The lowest and the highest sample of each chunk; each point is the extreme "
                "of one time bucket. An output at the end of its range (railed) shows as min "
                "or max standing at a fixed value. The line stops where a bucket has no data."
            ),
            query="""
                SELECT
                    $__timeGroup(c.t, $__interval, NULL) AS "time",
                    min(c.min) AS "min",
                    max(c.max) AS "max"
                FROM chunks c
                JOIN files f USING (path)
                WHERE $__timeFilter(c.t)
                  AND f.run IN (${run:sqlstring})
                GROUP BY 1
                ORDER BY 1
            """,
        ),
        timeseries(
            f"Readout: largest step in {JUMP_LAG_MS:g} ms",
            w=6,
            unit="volt",
            style="line",
            log_y=True,
            line_at=JUMP_MIN_V,
            min_interval=MIN_BUCKET,
            description=(
                f"The largest change of the signal over {JUMP_LAG_MS:g} ms in each chunk; each "
                "point is the largest of one time bucket. A change counts as a jump (a flux "
                "jump, or a reset of the flux-locked loop) when it is larger than 30 times the "
                "usual spread of such changes in its chunk and at least metrics.jump_min_v; the "
                f"dashed line is that floor, {JUMP_MIN_V:g} V by default. 1 to "
                f"{OUT_OF_LOCK_JUMPS - 1} jumps in a chunk make it '{READOUT_STATES[-2][1]}', "
                f"{OUT_OF_LOCK_JUMPS} or more {inferred}. Log scale: a time bucket whose "
                "output stood still all the time has a change of 0, which is not drawn; see "
                "'Readout: longest flat run'."
            ),
            query=CHUNK_SQL.format(aggregate="max(c.max_step_v)", name="max_step_v"),
        ),
        timeseries(
            "Readout: jumps per chunk",
            w=6,
            unit="none",
            style="line",
            y_min=0,
            line_at=OUT_OF_LOCK_JUMPS,
            min_interval=MIN_BUCKET,
            description=(
                "The number of jumps in a chunk (see 'Readout: largest step in "
                f"{JUMP_LAG_MS:g} ms'); each point is the most of one chunk in the time bucket. "
                "Changes less than 2 ms apart count as one jump. The dashed line is "
                f"{OUT_OF_LOCK_JUMPS}: from there a chunk is {inferred}; 1 to {OUT_OF_LOCK_JUMPS - 1} make it "
                f"'{READOUT_STATES[-2][1]}'."
            ),
            query=CHUNK_SQL.format(aggregate="max(c.n_jumps)", name="n_jumps"),
        ),
        timeseries(
            "Readout: longest flat run",
            w=6,
            unit="s",
            style="line",
            log_y=True,
            line_at=OUT_OF_LOCK_FLAT_S,
            min_interval=MIN_BUCKET,
            description=(
                "The longest stretch of identical samples in each chunk, in seconds; each "
                "point is the longest of one time bucket. A working readout always shows some "
                "noise, and an unlocked loop rails at a constant value. The dashed line is "
                f"{OUT_OF_LOCK_FLAT_S:g} s: from there a chunk is {inferred}. Log scale."
            ),
            query=CHUNK_SQL.format(aggregate="max(c.flat_s)", name="flat_s"),
        ),
    )

    d.row(
        7,
        timeseries(
            "Band power",
            w=24,
            unit="sci",
            style="line",
            log_y=True,
            color={"mode": "palette-classic"},
            axis_label="V^2",
            min_interval=MIN_BUCKET,
            description=(
                "The power of the signal in each low-frequency band (table band_power; the "
                "bands are metrics.band_edges_hz, by default 0.5 to 15 Hz, where the springs "
                "of a vibration isolation resonate), and in the lines of a pulse-tube cooler "
                f"alone ('{PULSE_TUBE_SERIES}', chunks.pt_power_v2; only with "
                "metrics.pulse_tube_hz), in V^2. Each point is the mean over one time bucket. "
                "The pulse-tube lines and the tracked modes of the sample are left out of the "
                "bands. With a working readout these bands and lines hold most of the "
                "signal's variance; when they hold less than "
                f"{100 * OUT_OF_LOCK_LF_SHARE:g} % of it, a chunk is {inferred}. Dashboard "
                f"{DASHBOARDS['modes'][1]} shows the square root of the same numbers, in "
                "volts. Log scale."
            ),
            query=band_sql("avg(x.power_v2)", "power_v2"),
        ),
    )

    # Why a chunk is not green: the view's reason, chunk by chunk. The files
    # go to the view as an array of paths, as in readout_timeline().
    d.row(
        7,
        table(
            "Readout: chunks not in lock (inferred)",
            w=24,
            description=(
                "Every chunk whose SQUID readout the worker infers to be not in lock (view "
                "readout_state), with the rule that decided (reason): the output stood still, "
                f"many jumps, the low bands holding less than {100 * OUT_OF_LOCK_LF_SHARE:g} % "
                "of the variance (lf_share), or 1 to "
                f"{OUT_OF_LOCK_JUMPS - 1} jumps; 'no data' and 'unknown' chunks too. The state "
                "is INFERRED from the signal: nothing records the lock. t is the start of the "
                "chunk (Central European time); max_step_v the largest change over "
                f"{JUMP_LAG_MS:g} ms (volts); flat_s the longest run of identical samples "
                "(seconds). Newest first, at most 200."
            ),
            query=f"""
                SELECT
                    {local_time("r.t")} AS t,
                    r.run,
                    f.name,
                    r.state,
                    r.reason,
                    r.n_jumps,
                    r.max_step_v,
                    r.flat_s,
                    r.lf_share
                FROM readout_state r
                JOIN files f USING (path)
                WHERE $__timeFilter(r.t)
                  AND r.state <> '{READOUT_STATES[0][0]}'
                  AND r.path = ANY (ARRAY(
                      SELECT f2.path
                      FROM files f2
                      WHERE f2.t_end >= $__timeFrom()::timestamptz
                        AND f2.t_start <= $__timeTo()::timestamptz
                        AND f2.run IN (${{run:sqlstring}})
                  ))
                ORDER BY r.t DESC
                LIMIT 200
            """,
            overrides=[
                override("t", {"custom.width": 260}),
                override("state", colored_cell(value_mappings(
                    {state: (text, color) for state, text, color in READOUT_STATES}))),
                override("max_step_v", {"unit": "volt", "decimals": 3}),
                override("flat_s", {"unit": "s", "decimals": 2}),
                override("lf_share", {"unit": "percentunit", "decimals": 1}),
                override("reason", {"custom.wrapText": True}),
            ],
        ),
    )

    # Mode frequency: one panel with the DEVIATION of every mode from its own
    # median, instead of one repeated panel per mode. The modes sit tens of
    # hertz apart and move by millihertz, so on a shared absolute axis each is a
    # flat line, and six repeated panels do not fit a screen. The median is
    # taken over the visible time range; the table on the right gives its
    # value, so the absolute frequency is not lost.
    d.row(
        7,
        timeseries(
            "Mode frequency, deviation from median",
            w=9,
            unit="hertz",
            per_mode=True,
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "Peak frequency of each tracked mode minus that mode's median over the visible "
                "time range (the medians are in the table on the right). Each point is the mean "
                "over one time bucket; the line stops where a bucket has no data. Filtered by "
                "the Mode variable."
            ),
            # With the NULL fill every mode gets a row for every bucket of
            # the time range, NULL where it has no value.
            query="""
                WITH sel AS (
                    SELECT m.t, m.mode, m.freq_hz
                    FROM modes m
                    JOIN files f USING (path)
                    WHERE $__timeFilter(m.t)
                      AND f.run IN (${run:sqlstring})
                      AND m.mode IN (${mode:sqlstring})
                ),
                ref AS (
                    SELECT
                        mode,
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY freq_hz) AS f_median
                    FROM sel
                    GROUP BY mode
                )
                SELECT
                    $__timeGroup(sel.t, $__interval, NULL) AS "time",
                    sel.mode AS metric,
                    avg(sel.freq_hz - ref.f_median) AS deviation
                FROM sel
                JOIN ref USING (mode)
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
        timeseries(
            "Mode SNR",
            w=9,
            unit="dB",
            per_mode=True,
            style="line",
            min_interval=MIN_BUCKET,
            description=(
                "Peak over median PSD in the search window of each tracked mode. Each point is "
                "the mean over one time bucket; the line stops where a bucket has no data. "
                "Filtered by the Mode variable."
            ),
            query="""
                SELECT
                    $__timeGroup(m.t, $__interval, NULL) AS "time",
                    m.mode AS metric,
                    avg(m.snr_db) AS snr_db
                FROM modes m
                JOIN files f USING (path)
                WHERE $__timeFilter(m.t)
                  AND f.run IN (${run:sqlstring})
                  AND m.mode IN (${mode:sqlstring})
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
        table(
            "Mode summary",
            w=6,
            description=(
                "Per tracked mode over the visible time range: median peak frequency (the zero "
                "of the plot on the left), largest minus smallest peak frequency, and median SNR."
            ),
            query="""
                SELECT
                    m.mode,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY m.freq_hz) AS median_hz,
                    max(m.freq_hz) - min(m.freq_hz) AS spread_hz,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY m.snr_db) AS median_snr_db
                FROM modes m
                JOIN files f USING (path)
                WHERE $__timeFilter(m.t)
                  AND f.run IN (${run:sqlstring})
                  AND m.mode IN (${mode:sqlstring})
                GROUP BY m.mode
                ORDER BY m.mode
            """,
            overrides=[
                # Fixed "Hz" with four decimals: the unit "hertz" would shorten 41.3125.
                override("median_hz", {"unit": "suffix:Hz", "decimals": 4}),
                override("spread_hz", {"unit": "hertz"}),
                override("median_snr_db", {"unit": "dB", "decimals": 1}),
            ],
        ),
    )
    d.row(
        8,
        table(
            "Q per mode over the time range",
            w=GRID_COLUMNS,
            description=q_description(
                "Per levitation and mode, over the time range, the chosen runs and modes: the quality factor Q "
                "and the ring-down time tau, with the numbers the gates below look at.")
            + " 'Q (means)': the same from plain means: right when every push has its step, high when pushes "
              "lose their steps, far too low when a lift-off is in the range. 'time in lock / tau': the time in "
              "lock in ring-down times, of the tau found here. 'P median / mean': the median line power over its "
              "mean, ln 2 = 0.69 for a thermal mode. 'step isotropy': the mean radial part of a step, divided by "
              f"the mean whole step per second and by {RADIAL_STEP_S:g} s (both means from medians, as above): 1 "
              "for a random force. 'steps': the chunks with a step.",
            query=q_per_mode(Q_TIME_RANGE) + "\n" + sql("""
                SELECT
                    levitation,
                    label AS mode,
                    f AS "f (Hz)",
                    tau AS "tau (s)",
                    q AS "Q",
                    q_means AS "Q (means)",
                    verdict,
                    ring_downs AS "time in lock / tau",
                    p_ratio AS "P median / mean",
                    isotropy AS "step isotropy",
                    steps
                FROM q
                ORDER BY levitation, f0_hz NULLS LAST, q.mode
            """),
            # Each column but the verdict as wide as its widest header or
            # value needs in Grafana's font, with the cell's padding; the
            # verdict takes the rest, on more lines on a narrow screen.
            overrides=[
                override("levitation", {"custom.width": 100}),
                override("mode", {"custom.width": 150}),
                override("f (Hz)", {"decimals": 4, "custom.width": 85}),
                *(override(name, {**Q_NUMBER, "custom.width": 70}) for name in ("tau (s)", "Q")),
                override("Q (means)", {**Q_NUMBER, "custom.width": 95}),
                override("verdict", {"custom.wrapText": True}),
                override("time in lock / tau", {"decimals": 1, "custom.width": 135}),
                override("P median / mean", {"decimals": 2, "custom.width": 135}),
                override("step isotropy", {"decimals": 2, "custom.width": 110}),
                override("steps", {"custom.width": 60}),
            ],
        ),
    )

    # The spectrogram across the page; below it two spectra of the chosen
    # file: on the left the modes, on a linear frequency axis, on the right
    # every frequency at once, on log axes.
    d.row(10, spectrogram(w=GRID_COLUMNS))
    whole = f"Amplitude spectrum of {FILE_VARIABLE.name}, all frequencies (log-log)"
    d.row(
        10,
        linear_spectrum(
            FILE_VARIABLE, "this file",
            w=14,
            colours_in="the plots of the modes above",
            settings_in=FORMS_AT,
            moves_in="'Mode frequency, deviation from median'",
            use=(
                "To see the file of a point of a plot with one line per mode, here or on dashboards "
                f"{DASHBOARDS['modes'][1]} and {DASHBOARDS['precalibration'][1]}, click the point, then "
                f"'{FILE_LINK['title']}': the File variable then holds the file of that point. Use this "
                f"panel for the modes; '{whole}' beside it shows every frequency at once. "
            ),
        ),
        xychart(
            whole,
            w=10,
            x="freq_hz",
            x_unit="hertz",
            x_label="frequency",
            y_unit="sci",
            y_label="V/\u221aHz",
            colors={"this file": SERIES_COLOR, "run median": VERDICT_COLORS["unknown"]},
            description=(
                "The amplitude spectral density (the square root of the Welch PSD) of the file "
                "chosen with the File variable, on log-log axes, from the lowest frequency stored to "
                "the highest. Use it to see the whole spectrum at once: the noise floor, broad bumps, "
                "and lines far below or above the modes. For the modes themselves use "
                f"'Amplitude spectrum of {FILE_VARIABLE.name}' on the left: its frequency axis is "
                "linear, and it marks the modes. 'run median' is the median, per frequency bin, over "
                "the files of the same run and sample rate that start in the time range, and over the "
                f"newest {MEDIAN_SPECTRUM_FILES} of them if there are more ('median of the time range' "
                "on the left). " + window_words(log_x=True)
            ),
            query=file_spectrum(FILE_VARIABLE) + ",\n" + frequency_window("sel", "freq_hz") + "\n" + sql(f"""
                SELECT
                    sel.freq_hz,
                    sqrt(sel.psd) AS "this file",
                    sqrt(nullif(med.psd, 0)) AS "run median"
                FROM sel
                CROSS JOIN shown
                LEFT JOIN med USING (freq_hz)
                WHERE {in_window("sel.freq_hz")}
                ORDER BY sel.freq_hz
            """),
        ),
    )

    d.row(
        9,
        low_frequency_spectrum(w=14, file=FILE_VARIABLE),
        timeseries(
            "Detection noise beside each mode (pm/\u221aHz)",
            w=10,
            unit="suffix: pm/\u221aHz",
            style="line",
            log_y=True,
            per_mode=True,
            min_interval=MIN_BUCKET,
            description=(
                "The detection noise near each mode, as a motion of the magnet (view "
                "mode_temperature, noise_psd): how small a motion the readout can see. It is "
                "the noise 2 to 6 half widths of the search window below and above the mode's "
                "frequency, from the side with less noise: right next to the line the mode's "
                "own motion under the force noise is often larger. Each point is the mean over "
                "one time bucket. A step in all modes at once is a change of the SQUID, its "
                "gain or its tuning. A mode without a calibration has no line."
            ),
            query="""
                SELECT
                    $__timeGroup(m.t, $__interval, NULL) AS "time",
                    m.mode AS metric,
                    1e12 * sqrt(avg(m.noise_psd)) AS noise
                FROM mode_temperature m
                JOIN files f USING (path)
                WHERE $__timeFilter(m.t)
                  AND f.run IN (${run:sqlstring})
                  AND m.mode IN (${mode:sqlstring})
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
    )
    d.row(
        9,
        timeseries(
            "Detected lines",
            w=24,
            unit="hertz",
            log_y=True,
            color={"mode": "palette-classic"},
            axis_label="frequency",
            description=(
                "The strongest narrow lines the worker found in the mean spectrum of each "
                "file, one point per line at the start of the file; 'rank 01' is the "
                "strongest. A mode shows as a row of points at one frequency. Use it to "
                f"choose f0 in 'Edit mode settings' {FORMS_AT}. Times in Central "
                "European time."
            ),
            # Two digits, so that the series sort by rank. lpad cuts a longer
            # text, so a rank of 100 or more keeps all of its digits.
            query="""
                SELECT
                    f.t_start AS "time",
                    'rank ' || lpad(d.rank::text, greatest(length(d.rank::text), 2), '0') AS metric,
                    d.f_hz
                FROM detected_lines d
                JOIN files f USING (path)
                WHERE $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
                ORDER BY 1, 2
            """,
        ),
    )
    return d


def mode_settings_table(*, w: int, datasource: dict) -> dict:
    """The rows the forms change; on the page of the forms through their own
    datasource, the only one of that organisation."""
    panel = table(
        "Mode settings",
        w=w,
        description=(
            "The modes of each levitation (tables mode_settings and levitations), the "
            "newest levitation first, as the worker uses them from its next pass. A "
            "levitation lasts from 'since' (Central European time) until the next one "
            "begins. f0 empty: not known yet; the worker fills it from the detected lines "
            "(source auto). conv_per_v (metres per recorded volt), modal_mass (kg) and the "
            "quality factor q are the calibration. 'missing': what the mode still lacks for "
            "its temperature (f0, conv_per_v, modal_mass) and for the temperature its force "
            "noise stands for (q as well). updated_by: 'config', the row follows the "
            "worker's configuration; 'poldq', the worker made the row or found the "
            "frequency, and the configuration still wins where it gives a value; else the "
            "Grafana login sent with a change on page Settings (not checked; "
            f"'{TRUSTED_LOGIN}' from a trusted network without a login), and then nothing "
            "else changes the row. updated_at: when the row last changed. Current state: "
            "not affected by the time range or the run."
        ),
        query=f"""
            SELECT
                s.levitation,
                {local_time("l.since")} AS since,
                s.name,
                s.f0_hz,
                s.half_width_hz,
                s.check_snr,
                s.conv_per_v,
                s.modal_mass,
                s.q,
                coalesce(nullif(concat_ws(', ',
                    CASE WHEN s.f0_hz IS NULL THEN 'f0' END,
                    CASE WHEN s.conv_per_v IS NULL THEN 'conv_per_v' END,
                    CASE WHEN s.modal_mass IS NULL THEN 'modal_mass' END,
                    CASE WHEN s.q IS NULL THEN 'q (for T force)' END
                ), ''), 'nothing') AS missing,
                s.source,
                s.updated_by,
                {local_time("s.updated_at")} AS updated_at
            FROM mode_settings s
            JOIN levitations l ON l.name = s.levitation
            ORDER BY l.since DESC, s.f0_hz NULLS LAST, s.name
        """,
        overrides=[
            override("f0_hz", {"unit": "suffix:Hz", "decimals": 4, "mappings": [
                {"type": "special", "options": {
                    "match": "null",
                    "result": {"text": "not known yet", "index": 0},
                }}]}),
            override("half_width_hz", {"unit": "suffix:Hz"}),
            override("conv_per_v", {"unit": "sci", "decimals": 2}),
            override("modal_mass", {"unit": "sci", "decimals": 2}),
            override("q", {"unit": "sci", "decimals": 2}),
        ],
    )
    panel["datasource"] = datasource
    for query in panel["targets"]:
        query["datasource"] = datasource
    return panel


def calibration_notes(*, w: int) -> dict:
    """Where the forms are, for those who may use them, and the formulas."""
    return {
        "w": w,
        "type": "text",
        "title": "Changing the settings, and the formulas",
        "description": "The forms are on a page of their own, in Grafana's organisation "
                       f"{SETTINGS_ORG_NAME}; anonymous visitors cannot reach it. The formulas "
                       "are those of view mode_temperature.",
        "pluginVersion": PLUGIN_VERSION,
        "options": {
            "mode": "markdown",
            "code": {"language": "plaintext", "showLineNumbers": False, "showMiniMap": False},
            "content": sql(f"""
                The mode settings and the levitations are changed on page
                [{SETTINGS_TITLE}]({SETTINGS_URL}), with 'Edit mode settings' and
                'Begin a levitation'. Grafana opens it after a login with an account
                that its admin has made a member of organisation {SETTINGS_ORG_NAME},
                and without a login from a network this machine trusts (a VPN, for
                example) and, if it trusts itself, from this machine. Everyone else
                sees the tables of this page, which hold the same rows.

                Per mode, with P the line power (V^2), f its measured frequency, D the
                power the force feeds into it per second (V^2/s), c = conv_per_v,
                M = modal_mass, k_B the Boltzmann constant:

                - temperature: T = M (2 pi f)^2 c^2 P / k_B
                - force noise: S_F = 4 M (M (2 pi f)^2 c^2) D
                - temperature of the force noise: T force = S_F Q / (4 k_B M 2 pi f)
                - quality factor: Q = pi f tau, tau the ring-down time of the amplitude

                conv_per_v is the motion per **recorded** volt: it holds for the gain of
                the readout at which it was found. Nothing records the gain yet, so enter
                a change of gain as a new levitation, from the time of the change; give
                it the conv_per_v of the new gain, and check the f0 that the worker then
                fills in.
            """),
        },
    }


def settings() -> Dashboard:
    """The page of the forms, in organisation Settings (see SETTINGS_ORG_ID)."""
    d = Dashboard("settings", time_from="now-24h", refresh="", variables=[])
    d.row(
        11,
        mode_settings_table(w=12, datasource=SETTINGS_DATASOURCE),
        mode_settings_form(
            "Edit mode settings",
            w=7,
            description=(
                "Choose a mode, change its values and press Save. From then on the row is "
                "yours: neither the worker nor its configuration changes it again. New files "
                "use the values from the worker's next pass; files already stored keep their "
                "results until they are processed again (poldq-reprocess), except that the "
                "calibration applies to every file of the levitation at once. To let the "
                "worker detect f0 again, empty the f0 field and save. updated_by holds the "
                f"login the browser sends with the change ('{TRUSTED_LOGIN}' from a trusted "
                "network without a login); Grafana does not check it."
            ),
        ),
        levitation_form(
            "Begin a levitation",
            w=5,
            description=(
                "The frequencies of the modes change every time the magnet is cooled down. "
                "Give the new levitation a name and the time it began; the worker then "
                "processes the files from that time on again, takes the strongest lines as "
                "the modes, the lowest as mode1, and measures those files once more with "
                "them. Then check the frequencies and set the calibration in 'Edit mode "
                "settings'. A name that exists moves the start of that levitation; a "
                "levitation entered by mistake is put out of use by a start far in the "
                "future. 'default' holds the data before the first levitation and cannot "
                "move, and every levitation begins after 1970."
            ),
        ),
    )
    return d


# =============================================================================
# Dashboard 3: timeline
# =============================================================================


def timeline() -> Dashboard:
    d = Dashboard("timeline", time_from="now-30d", refresh="5m", variables=[var_run()])
    annotate_gaps(d)

    d.row(
        8,
        timeseries(
            "Gap before each file",
            w=16,
            unit="s",
            log_y=True,
            line_at=GAP_TOLERANCE_S,
            description=(
                "Time between the end of the previous file of the run and the start of this "
                "one, on a log axis. A file change usually takes about a second, and "
                f"some seconds when the recording computer is busy. The dashed line is {GAP_TOLERANCE_S:g} s: a "
                "longer gap starts a new segment. Overlaps (negative gaps) cannot be drawn on "
                "a log axis; they are counted as OVERLAP on the right."
            ),
            query="""
                SELECT
                    t_start AS "time",
                    gap_before_s
                FROM file_timeline
                WHERE $__timeFilter(t_start)
                  AND run IN (${run:sqlstring})
                  AND gap_before_s > 0
                ORDER BY 1
            """,
        ),
        barchart(
            "Files per flag",
            w=8,
            x="flag",
            description=(
                "Number of files carrying each run-relative flag of view file_timeline. "
                "DUR!= and FS!=: the length or the sample rate is not the most common one "
                "among the files of the run. RMS_OUTLIER and ADC_STEP: the RMS or the ADC "
                "step is far from the median of the run's files that are not bad. OVERLAP: "
                f"the file starts more than {OVERLAP_TOLERANCE_S:g} s before the previous one "
                "ended. 'No data' means no file in the time range is flagged."
            ),
            query="""
                SELECT
                    u.flag,
                    count(*) AS files
                FROM file_timeline t
                CROSS JOIN LATERAL unnest(t.flags) AS u (flag)
                WHERE $__timeFilter(t.t_start)
                  AND t.run IN (${run:sqlstring})
                GROUP BY u.flag
                ORDER BY u.flag
            """,
        ),
    )

    d.row(
        5,
        state_timeline(
            "Continuous segments",
            w=24,
            legend=False,
            line_width=1,
            description=(
                "One bar per continuous segment: files of a run that follow each other with "
                f"gaps of at most {GAP_TOLERANCE_S:g} s and no overlap of more than "
                f"{OVERLAP_TOLERANCE_S:g} s. The number is the segment number within its run."
            ),
            # One row per segment; max(t_end) is the end of its bar. Files
            # are chosen by overlap with the time range, as for "File
            # verdicts" on the overview, so a segment that is running when
            # the range starts is drawn from the left edge.
            query="""
                SELECT
                    min(t_start) AS "time",
                    max(t_end) AS t_end,
                    segment::text AS segment
                FROM file_timeline
                WHERE t_end >= $__timeFrom()::timestamptz
                  AND t_start <= $__timeTo()::timestamptz
                  AND run IN (${run:sqlstring})
                GROUP BY run, file_timeline.segment
                ORDER BY 1
            """,
        ),
    )

    d.row(
        9,
        timeseries(
            "Daily live time",
            w=24,
            unit="suffix:h",  # no space after the colon: Grafana adds one itself
            style="stacked_bars",
            y_min=0,
            y_max=24,  # the view splits a file at midnight, so no day has more
            axis_label="hours of data per UTC day",
            description=(
                "Hours of recorded data per UTC day (view livetime_daily). The whole bar is "
                "all files; the green part is files with verdict good. A file that runs over "
                "midnight is split between the two days, so a day without pauses reads just "
                "under 24 hours: every file change takes about a second. The first and the "
                "last day of the time range are shown too, each with the hours of the whole "
                "day. A day without a bar has no data. Days are split at UTC midnight, not "
                "at midnight Central European time: on this time axis, which shows Central "
                "European time, a bar starts at 01:00 (02:00 in summer)."
            ),
            # Two parts that add up to the total, so they can be stacked.
            # `day` is the midnight that STARTS a UTC day. $__timeFilter(day)
            # would therefore drop the day in which the time range begins
            # (with "Last 24 hours": yesterday), so the range start is moved
            # back to its own UTC midnight, with the same date_trunc as in
            # the view: the third argument makes it independent of the
            # session time zone.
            # $__timeGroup leaves `day` as it is (it is already a multiple of
            # one day). It is there for its NULL: Grafana then adds a row
            # for every day without data, and the bars stay one day wide
            # when days are missing.
            query="""
                SELECT
                    $__timeGroup(day, '1d', NULL) AS "time",
                    coalesce(sum(good_live_s), 0) / 3600.0 AS "good files",
                    (sum(live_s) - coalesce(sum(good_live_s), 0)) / 3600.0 AS "other files"
                FROM livetime_daily
                WHERE day >= date_trunc('day', $__timeFrom()::timestamptz, 'UTC')
                  AND day <= $__timeTo()::timestamptz
                  AND run IN (${run:sqlstring})
                GROUP BY 1
                ORDER BY 1
            """,
            overrides=[
                override("good files", {"color": fixed(VERDICT_COLORS["good"])}),
                override("other files", {"color": fixed(VERDICT_COLORS["unknown"])}),
            ],
        ),
    )
    return d


# =============================================================================
# Dashboard 4: storage
# =============================================================================

# Compression panels use the START OF THE DATA (files.t_start) as their time,
# like every other dashboard, not the time the file was compressed.
COMPRESSION_SQL = """
    SELECT
        f.t_start AS "time",
        c.{column}
    FROM compression c
    JOIN files f USING (path)
    WHERE c.status = 'done'
      AND $__timeFilter(f.t_start)
      AND f.run IN (${{run:sqlstring}})
    ORDER BY 1
"""


def storage() -> Dashboard:
    d = Dashboard("storage", time_from="now-30d", refresh="5m", variables=[var_run()])
    annotate_gaps(d)

    d.row(
        5,
        stat(
            "Raw versus compressed",
            w=8,
            description=(
                "Totals over the compressed files whose data starts in the time range: size of "
                "the raw TDMS files, size of their FLAC + sidecar bundles, and the fraction saved."
            ),
            no_value="nothing compressed",
            query="""
                SELECT
                    sum(f.size_bytes)::float8 AS raw,
                    sum(c.flac_bytes + coalesce(c.sidecar_bytes, 0))::float8 AS compressed,
                    (1 - sum(c.flac_bytes + coalesce(c.sidecar_bytes, 0))
                         / nullif(sum(f.size_bytes), 0))::float8 AS saved
                FROM compression c
                JOIN files f USING (path)
                WHERE c.status = 'done'
                  AND $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
            """,
            overrides=[
                override("raw", {"unit": "decbytes"}),
                override("compressed", {"unit": "decbytes"}),
                override("saved", {"unit": "percentunit", "decimals": 1}),
            ],
        ),
        stat(
            "FLAC copies read back",
            w=8,
            description=(
                "The files whose data starts in the time range, by the round trip through "
                "FLAC that every file makes from 0.3.0 on: its copy is written, read back "
                "from the disk and compared with the raw data, and the file's numbers are "
                "computed from the copy as read back. 'verified': equal bit for bit. That "
                "includes copies that are not kept (copies off, a small file, no usable time "
                "base, a full disk), which make the round trip in a scratch folder. 'not "
                "verified': no copy could be made and read back equal, so the file has no "
                "numbers; red from 1. The reason is in the table below; a file with status "
                "failed is tried again every hour. 'not read back': processed by a worker "
                "older than 0.3.0. 'from the copy alone': processed again (a new worker version, "
                "a levitation added, poldq once --all) from the kept copy, without the raw file "
                "being read again; the copy must decode to the number of samples and the "
                "checksum stored."
            ),
            # verified is true for every file that has numbers, whatever the
            # status of its copy; NULL in rows stored before 0.3.0.
            query="""
                SELECT
                    count(*) FILTER (WHERE c.verified)::float8 AS verified,
                    count(*) FILTER (WHERE NOT c.verified)::float8 AS "not verified",
                    count(*) FILTER (WHERE c.verified IS NULL)::float8 AS "not read back",
                    count(*) FILTER (WHERE f.from_copy)::float8 AS "from the copy alone"
                FROM compression c
                JOIN files f USING (path)
                WHERE $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
            """,
            overrides=[
                override("verified", {"unit": "none"}),
                override("not verified", FAILED_COPIES),
                override("not read back", {"unit": "none"}),
                override("from the copy alone", {"unit": "none"}),
            ],
        ),
        barchart(
            "Encoding",
            w=8,
            x="encoding",
            description="Number of compressed files per integer encoding and FLAC sample width.",
            # concat() skips NULLs, so a missing value cannot blank the label.
            query="""
                SELECT
                    concat(c.encoding, ' ', c.bits_per_sample, '-bit') AS encoding,
                    count(*) AS files
                FROM compression c
                JOIN files f USING (path)
                WHERE c.status = 'done'
                  AND $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
                GROUP BY 1
                ORDER BY 1
            """,
        ),
    )

    d.row(
        8,
        timeseries(
            "Compression ratio",
            w=12,
            unit="none",
            axis_label="raw size / compressed size",
            description="One point per compressed file, at the start of its data.",
            query=COMPRESSION_SQL.format(column="ratio"),
        ),
        timeseries(
            "Bits on disk per sample",
            w=12,
            unit="none",
            axis_label="bits per sample",
            description=(
                "FLAC bytes x 8 / number of samples, one point per compressed file. The raw "
                "files use 64 bits per sample."
            ),
            query=COMPRESSION_SQL.format(column="bits_on_disk"),
        ),
    )

    d.row(
        9,
        table(
            "Skipped and failed compressions",
            w=24,
            description=(
                "Files whose FLAC copy is not kept, with the reason. 'skipped': copies are "
                "off, or the file is small, was not read cleanly or has no usable time base, "
                "or no copy of it can be made at all. 'failed': the copy could not be made or "
                "kept, for example on a full disk; the worker tries again every hour. "
                "'verified': the copy, made in a scratch folder if it is not kept, was read "
                "back equal to the raw data, so the file has its numbers; false: the file has "
                "no numbers (check flac_copy in 'Failed checks' on dashboard "
                f"{DASHBOARDS['overview'][1]}). The failed copies and the files that are not "
                "verified come first, then the others; newest data first in each, at most "
                "200. t_start is the start of the data in Central European time."
            ),
            # With copies off every file has a row here; what needs a look
            # comes first, so that the tiles that name this table lead to it.
            query=f"""
                SELECT
                    {local_time("f.t_start")} AS t_start,
                    f.name,
                    f.fs_hz,
                    c.status,
                    c.verified,
                    c.reason,
                    f.size_bytes
                FROM compression c
                JOIN files f USING (path)
                WHERE c.status IN ('skipped', 'failed')
                  AND $__timeFilter(f.t_start)
                  AND f.run IN (${{run:sqlstring}})
                ORDER BY (c.status = 'failed' OR c.verified IS FALSE) DESC, f.t_start DESC
                LIMIT 200
            """,
            overrides=[
                override("t_start", {"custom.width": 260}),
                override("fs_hz", {"unit": "hertz"}),
                override("size_bytes", {"unit": "decbytes"}),
            ],
        ),
    )
    return d


# =============================================================================
# Dashboard 5: modes (amplitude and temperature; the wall display)
# =============================================================================

# How a mode is named in legends and tables: by its frequency setting first.
# Numbering schemes differ and frequencies change with every levitation, so
# the frequency is the one name everybody reads the same.
MODE_LABEL = ("coalesce(to_char(s.f0_hz, 'FM9990.00') || ' Hz', 'f0 not known')"
              " || ' (' || m.mode || ')'")
# The same for the series of a time series panel. Grafana orders the series
# by their name as text ('120.50 Hz' before '45.25 Hz'); spaces in front of
# the frequency make that the order of the frequencies. The legend does not
# show them; the tooltip does.
MODE_SERIES = ("coalesce(lpad(to_char(s.f0_hz, 'FM9990.00'), 7) || ' Hz', 'f0 not known')"
               " || ' (' || m.mode || ')'")


# The frequency alone, for lists of modes.
MODE_FREQUENCY = "coalesce(to_char(s.f0_hz, 'FM9990.0') || ' Hz', m.mode)"


# The time range and the Run and Mode variables, for a query of table modes
# (m) joined with files (f); indented as the queries in the dashboard
# functions below are, which it goes into.
MODE_WHERE = """
                WHERE $__timeFilter(m.t)
                  AND f.run IN (${run:sqlstring})
                  AND m.mode IN (${mode:sqlstring})"""

# Below: what both wall displays show, dashboard modes and, for a run whose
# calibration is not known yet, dashboard precalibration.


def annotate_kicks(d: Dashboard) -> None:
    # Kicks: minutes in which the force on a mode did KICK_RATIO times its
    # usual work, the median over the time range / ln 2 (the work of a random
    # force is spread like an exponential distribution). The mark names every
    # mode at KICK_ALSO times or more in that minute, with its factor. Several
    # modes at once are a knock on the cryostat; one alone was driven.
    d.annotate("Kicks", color="orange", query=f"""
        WITH x AS (
            SELECT m.t, {MODE_FREQUENCY} AS mode, m.drive_v2_per_s AS drive,
                   m.step_noise_v2_per_s AS noise, s.f0_hz, f.levitation, m.mode AS name
            FROM modes m
            JOIN files f USING (path)
            JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode{MODE_WHERE}
              AND m.drive_v2_per_s IS NOT NULL
        ),
        usual AS (
            SELECT levitation, name,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY drive + noise) / ln(2.0::float8)
                   - avg(noise) AS drive
            FROM x
            GROUP BY levitation, name
        ),
        times AS (
            SELECT x.t, x.mode, x.f0_hz, x.drive / usual.drive AS times
            FROM x
            JOIN usual USING (levitation, name)
            WHERE usual.drive > 0
        )
        SELECT t AS "time",
               'kick: ' || string_agg(mode || ' ' || round(times)::text || 'x', ', ' ORDER BY f0_hz) AS text
        FROM times
        WHERE times >= {KICK_ALSO}
        GROUP BY t
        HAVING max(times) > {KICK_RATIO}
        ORDER BY t DESC
        LIMIT 100
    """)


def runs_shown_tile(*, w: int) -> dict:
    return stat(
        "Runs shown",
        w=w,
        text_mode="value",
        wide_layout=False,
        fields="/^runs$/",
        no_value="no data in range",
        description=(
            "The runs with data in the time range, newest first, among the runs chosen "
            "with the Run variable: every panel on this page shows these runs. 'no data "
            "in range': none of the chosen runs has data in the time range; then look at "
            "'Newest data' and 'Worker'."
        ),
        # Files by overlap with the time range, like the chunks the plots show.
        query="""
            SELECT string_agg(r.run, ', ' ORDER BY r.newest DESC) AS runs
            FROM (
                SELECT f.run, max(f.t_end) AS newest
                FROM files f
                WHERE f.t_end >= $__timeFrom()::timestamptz
                  AND f.t_start <= $__timeTo()::timestamptz
                  AND f.run IN (${run:sqlstring})
                GROUP BY f.run
            ) AS r
        """,
        overrides=[],
    )


def calibration_tile(*, w: int) -> dict:
    return stat(
        "Calibration",
        w=w,
        wide_layout=False,
        no_value="no file in range",
        description=(
            "The modes of the levitation of the newest file that starts in the time "
            "range, among the chosen runs (table mode_settings): 'modes', how many it "
            "has, and 'calibrated', how many of them have a calibration. A mode "
            "temperature needs two numbers per mode: conv_per_v, the motion per volt "
            "(metres, or radians for a rotational mode), and modal_mass, the modal mass in "
            "kg (for a rotational mode the moment of inertia); the temperature that the "
            "force noise stands for needs the quality factor Q as well. Type them in "
            f"'Edit mode settings' {FORMS_AT}; dashboard {DASHBOARDS['modes'][1]} then "
            "shows the temperature and the force noise of each calibrated mode. Everything "
            f"on dashboard {DASHBOARDS['precalibration'][1]} is in volts and hertz and "
            "needs no calibration."
        ),
        # One row per levitation, so no row without a file in the range.
        query="""
            WITH newest AS (
                SELECT levitation
                FROM files
                WHERE $__timeFilter(t_start)
                  AND run IN (${run:sqlstring})
                ORDER BY t_start DESC
                LIMIT 1
            )
            SELECT
                count(s.name)::float8 AS modes,
                count(s.name) FILTER (WHERE s.conv_per_v IS NOT NULL
                                        AND s.modal_mass IS NOT NULL)::float8 AS calibrated
            FROM newest
            LEFT JOIN mode_settings s ON s.levitation = newest.levitation
            GROUP BY newest.levitation
        """,
        overrides=[override("modes", {"unit": "none"}), override("calibrated", {"unit": "none"})],
    )


# The text of tile 'Mode lines', for the file of the wall's spectra
# (NEWEST_FILE) and the modes of its levitation that have an f0: per mode
# whether its line is there (`found`) and the strongest line of the file
# within LINE_MOVE_HZ of f0 that lies in no search window of the levitation
# (`now_hz`). A file without such modes still gives a row, no file none.
LINES_SQL = """
    WITH newest AS (
        SELECT path, levitation
        FROM files
        WHERE path IN ({paths})
    ),
    tracked AS (
        SELECT
            s.f0_hz,
            coalesce((
                SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY m.snr_db)
                FROM modes m
                WHERE m.path = newest.path
                  AND m.mode = s.name
            ) >= {snr:g}, false) AS found,
            (
                SELECT d.f_hz
                FROM detected_lines d
                WHERE d.path = newest.path
                  AND abs(d.f_hz - s.f0_hz) <= {move:g}
                  AND NOT EXISTS (
                      SELECT 1
                      FROM mode_settings w
                      WHERE w.levitation = newest.levitation
                        AND abs(d.f_hz - w.f0_hz) <= w.half_width_hz
                  )
                ORDER BY d.rank
                LIMIT 1
            ) AS now_hz
        FROM newest
        JOIN mode_settings s ON s.levitation = newest.levitation
        WHERE s.f0_hz IS NOT NULL
    )
    SELECT
        CASE
            WHEN count(tracked.f0_hz) = 0 THEN 'no tracked mode'
            WHEN 2 * count(*) FILTER (WHERE NOT found) >= count(*)
                 AND count(now_hz) FILTER (WHERE NOT found) > 0
            THEN 'moved: ' || string_agg(to_char(now_hz, 'FM9990.00'), ', ' ORDER BY f0_hz)
                                  FILTER (WHERE NOT found) || ' Hz'
            ELSE count(*) FILTER (WHERE found) || ' of ' || count(*) || ' in place'
        END AS lines
    FROM newest
    LEFT JOIN tracked ON true
    GROUP BY newest.path
"""
# Red for moved lines, else the text colour. A regex mapping without a text
# keeps the text (getValueMappingResult in valueMappings.ts, 13.3.2).
MOVED = [{"type": "regex",
          "options": {"pattern": "/^moved/", "result": {"color": VERDICT_COLORS["bad"], "index": 0}}}]


def lines_tile(*, w: int) -> dict:
    return stat(
        "Mode lines",
        w=w,
        text_mode="value",
        wide_layout=False,
        fields="/^lines$/",
        no_value="no file in range",
        description=(
            "Whether the lines of the modes are where their frequency settings say, in "
            f"{NEWEST_FILE.words} (the file of 'Amplitude spectrum of the newest file' on dashboard "
            f"{DASHBOARDS['precalibration'][1]}), for the modes of its levitation that have an f0. A "
            f"mode is in place when its line stands {LINE_SNR_DB:g} dB or more above the median of its "
            "search window (the median SNR of its chunks in that file). 'N of M in place': N of those M "
            "modes are. When at least half of them are not, and the worker found lines in that file "
            f"within {LINE_MOVE_HZ:g} Hz of their f0 and outside every search window of the levitation "
            f"(table 'Detected lines' on dashboard {DASHBOARDS['signal'][1]}: the strongest lines of "
            "each file), the tile turns red and reads 'moved:' with the frequencies of those lines, in "
            "the order of the modes' f0: the magnet was probably levitated anew. Then enter the new "
            f"levitation from the time the lines moved with 'Begin a levitation' {FORMS_AT}, and "
            "compare the frequencies the worker then takes with these in 'Edit mode settings'. A single "
            "weak mode beside some other line is common and is not reported. 'no tracked mode': no "
            "mode of the levitation has an f0 yet; the worker fills them in from the detected lines."
        ),
        query=LINES_SQL.format(paths=NEWEST_FILE.paths, snr=LINE_SNR_DB, move=LINE_MOVE_HZ),
        overrides=[override("lines", {"mappings": MOVED})],
    )


# Grafana's own list of alert rules: it reads their states from Grafana, so it
# has no query. Read in public/app/plugins/panel/alertlist of Grafana 13.3.2:
# with nothing to list it says "No alerts matching filters". A rule takes about
# 70 px (name, state and since when, number of instances) and a tile 3 units
# high has 56 px (PanelChrome.tsx), so it shows the name and state of the first
# rule. The list is fetched again whenever the time range is refreshed, every
# minute here (DashboardModelCompatibilityWrapper.ts). Role Viewer, the role
# of a viewer without login, may read it (alert.rules:read in roles.go of
# pkg/services/ngalert/accesscontrol).
# Grafana lists a rule by the state of the rule, which an instance in state
# Error or NoData leaves "inactive" (ComputeRuleState in api_prometheus.go);
# the filters for those two states act on instances only (filterRulesByState
# there), so they are off. Only listing every normal rule too would show such
# a rule, and would push a firing one out of the tile. The rules here never
# have those states: an error or no data makes poldq-heartbeat fire, no data
# makes poldq-no-new-file fire, and otherwise a rule keeps its last state or
# is OK.
ALERT_LIST = "alertlist"


def alerts_panel(*, w: int) -> dict:
    n_rules = sum(len(group["rules"]) for group in alert_rules()["groups"])
    return {
        "w": w,
        "type": ALERT_LIST,
        "title": "Alerts",
        "description": (
            "The alert rules of this system that fire now, or will fire if their condition "
            "holds a little longer (pending): each with its name, its state and how long it "
            "has been in it. Where a contact point is set up, Grafana also sends their alert messages "
            "to it. 'No alerts matching "
            "filters' (Grafana's words) means that none of them fires or is pending. The tile "
            "has room for one rule, the first by name: all of them, with their texts, are in "
            "Grafana's menu under Alerting, Alert rules. A rule whose query fails is listed "
            "only if it fires: the rule on the worker fires then, the others keep their last "
            "state."
        ),
        "pluginVersion": PLUGIN_VERSION,
        "options": {
            "viewMode": "list",
            "groupMode": "default",
            "groupBy": [],
            "maxItems": n_rules,
            # By name. "Importance" (3) sorts by a field the rules lack in 13.3.2 (sortRules in UnifiedAlertList.tsx).
            "sortOrder": 1,
            "dashboardAlerts": False,
            "alertName": "",
            "alertInstanceLabelFilter": "{" + ", ".join(f'{k}="{v}"' for k, v in RULE_LABELS.items()) + "}",
            "showInactiveAlerts": False,
            "stateFilter": {"firing": True, "pending": True, "recovering": True, "noData": False,
                            "error": False, "normal": False},
        },
    }


def mode_amplitude(*, w: int) -> dict:
    return timeseries(
        "Mode amplitude (rms of the line, volts)",
        w=w,
        unit="volt",
        style="line",
        log_y=True,
        per_mode=True,
        min_interval=MIN_BUCKET,
        description=(
            "For each tracked mode, the rms of its line in the SQUID signal: the square root "
            "of the line power, which is the PSD of a 60 s Hann chunk summed over the "
            "strongest bin in the mode's window and two bins on each side (column "
            "line_power_v2). Each point is the rms over one time bucket (square root of the "
            "mean power). The noise in those 5 bins is included, so a mode that is not "
            "there reads as the noise level. The line stops where a bucket has no data. "
            "Filtered by the Mode variable. If every mode rises at the same moment, look "
            "at 'SQUID readout (inferred)': a jump in the readout makes the line powers "
            "of its chunk read high. If one mode falls to the noise level, its line may "
            f"have left the search window: compare 'Detected lines' on dashboard {DASHBOARDS['signal'][1]} "
            f"with 'Mode settings' on dashboard {DASHBOARDS['calibration'][1]}. The tile 'Mode lines' "
            "says when most lines have moved."
        ),
        # The filter of MODE_WHERE, written out: this query stands further
        # left than those it is made for, and the generated JSON keeps its
        # indentation.
        query=f"""
            SELECT
                $__timeGroup(m.t, $__interval, NULL) AS "time",
                {MODE_SERIES} AS metric,
                sqrt(avg(m.line_power_v2)) AS amplitude
            FROM modes m
            JOIN files f USING (path)
            JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode
            WHERE $__timeFilter(m.t)
              AND f.run IN (${{run:sqlstring}})
              AND m.mode IN (${{mode:sqlstring}})
            GROUP BY 1, 2
            ORDER BY 1, 2
        """,
    )


def mass_spring_bands(*, w: int) -> dict:
    return timeseries(
        "Mass-spring bands (rms in each band, volts)",
        w=w,
        unit="volt",
        style="line",
        log_y=True,
        color={"mode": "palette-classic"},
        min_interval=MIN_BUCKET,
        description=(
            "How strongly the springs of the vibration isolation move, as the SQUID "
            "signal shows it: for each low-frequency band, the rms of the signal in that "
            "band, the square root of its power in the spectrum of each chunk (table "
            "band_power; the bands are metrics.band_edges_hz, by default 0.5 to 15 Hz, "
            "where such springs resonate). Each point is the rms over one time bucket. "
            "The lines of a pulse-tube cooler and the tracked modes of the sample are "
            f"left out of the bands; '{PULSE_TUBE_SERIES}' is the rms of the cooler's "
            "lines alone, shown only when the worker measures them "
            "(metrics.pulse_tube_hz). Log scale: one decade is a factor 10 in "
            "amplitude. A band that rises means more shaking in its frequency range, "
            "for example from the cooler, pumps or other machines, or people nearby; "
            "compare with the mode amplitudes above. If every band drops far at once, the "
            "readout may have stopped measuring: see 'SQUID readout (inferred)'."
        ),
        query=band_sql("sqrt(avg(x.power_v2))", "rms"),
    )


def modes() -> Dashboard:
    d = Dashboard("modes", time_from="now-24h", refresh="1m", variables=[var_run(), var_mode()])
    annotate_kicks(d)
    annotate_gaps(d)

    # The wall display: a monitor of 1920 x 1200 shows this dashboard in
    # kiosk mode to people a few metres away, without scrolling. The rows
    # add up to 29 grid units of 38 px (3 + 10 + 8 + 8): what the screen holds
    # under Grafana's row of controls, of which the NixOS module's wall
    # display keeps the time picker and the variables, side by side (a 30th
    # unit pushes the bottom out of view). The table at the bottom has room
    # for a header and six modes (rows of 36 px).
    #
    # Temperature first: it is what the page is for.

    # The strip: what is shown, the readout, whether data still comes in,
    # whether the lines of the modes are where they were, and which alerts
    # fire. Its tiles are short and wide, so they keep the name above the
    # value (wide_layout False, see stat()); Worker and Newest data are the
    # overview's tiles. Newest data is 3 units wide: with 2 its title was cut
    # to "Newes...". The alert list is 4 units wide: on this screen that is
    # too narrow for Grafana's link text beside a rule's name (it hides it
    # below 320 px), which leaves the name the most room.
    d.row(
        3,
        runs_shown_tile(w=3),
        readout_timeline(w=4, legend=False),
        newest_data_tile(w=3, text_mode="value", wide_layout=False),
        worker_tile(w=4, wide_layout=False),
        stat(
            "FLAC copies",
            w=3,
            wide_layout=False,
            description=(
                "The FLAC copies of the files whose data starts in the time range. "
                "'verified': files whose copy was read back from the disk and was equal to "
                "the raw data bit for bit; their numbers come from that copy. A copy that is "
                "not kept (copies off, a small file, no usable time base) makes the same "
                "round trip in a scratch folder and counts too. 'failed': files whose copy "
                "failed, red from 1; the worker tries such a file again every hour, so the "
                "count goes back to 0 when the cause is gone. A file processed by a worker "
                "older than 0.3.0 was not read back and is not counted as verified. When "
                "'failed' is red: the output disk may be full, nearly full or not writable; "
                "the files and the reasons are in the table 'Skipped and failed compressions' "
                f"on dashboard {DASHBOARDS['storage'][1]}."
            ),
            # Every file has a row in compression from 0.3.0 on, also when no
            # copy is kept; verified is true for every file that has numbers,
            # whatever its status. A count of status other than 'done' would
            # count those as failures.
            query="""
                SELECT
                    count(*) FILTER (WHERE c.verified)::float8 AS verified,
                    count(*) FILTER (WHERE c.status = 'failed')::float8 AS failed
                FROM compression c
                JOIN files f USING (path)
                WHERE $__timeFilter(f.t_start)
                  AND f.run IN (${run:sqlstring})
            """,
            overrides=[
                override("verified", {"unit": "none"}),
                override("failed", FAILED_COPIES),
            ],
        ),
        lines_tile(w=3),
        alerts_panel(w=4),
    )
    d.row(
        10,
        timeseries(
            "Mode temperature (equipartition, kelvin)",
            w=24,
            unit="kelvin",
            style="line",
            log_y=True,
            per_mode=True,
            min_interval=MIN_BUCKET,
            description=(
                "T = M (2 pi f)^2 conv^2 P / k_B per mode (view mode_temperature): the mean "
                "energy of the mode in units of k_B, from the line power P (V^2, as in the "
                "amplitude panel), the measured frequency f, and the calibration of the mode "
                "in its levitation (conv in m/V, modal mass M in kg; table 'Mode settings' on "
                f"dashboard {DASHBOARDS['calibration'][1]}). A mode without a calibration has no "
                "line. Each point is the mean over one time bucket. The energy of a thermal "
                "mode changes over about half its ring-down time (hours for Q ~ 1e6), so a "
                "single point scatters by about 100 %; the level over many hours is the "
                "temperature. A mode far hotter than its surroundings is driven by "
                "something else, usually vibration: 'Force noise' shows how hard, within "
                "minutes. Orange marks are kicks: one minute in which the force on a mode did "
                f"{KICK_RATIO} times its usual work (the median over the time range / ln 2); the "
                f"mark names every mode at {KICK_ALSO} times or more in that minute, with its "
                "factor. Several modes at once mean a knock on the cryostat, one mode alone "
                "that something drove it; the modes keep the energy for hours afterwards."
            ),
            query=f"""
                SELECT
                    $__timeGroup(m.t, $__interval, NULL) AS "time",
                    {MODE_SERIES} AS metric,
                    avg(m.t_k) AS temperature
                FROM mode_temperature m
                JOIN files f USING (path)
                JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode{MODE_WHERE}
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
    )
    d.row(
        8,
        mode_amplitude(w=12),
        timeseries(
            "Force noise on each mode (aN/\u221aHz)",
            w=12,
            unit="suffix: aN/\u221aHz",
            style="line",
            log_y=True,
            per_mode=True,
            min_interval=FORCE_BUCKET,
            description=(
                "The random force on each mode, from how far its motion (amplitude and phase) "
                "moves from one minute to the next (view mode_temperature). Unlike the "
                "temperature it does not remember the last hours, so it shows within half an "
                "hour that the surroundings got quieter or louder. Each point is the median "
                "of the steps over one time bucket of at least 30 minutes, divided by ln 2 "
                "(which makes it the mean for random noise, without the kicks), less the mean "
                "part of the detection noise in them, as the square root; it scatters by about "
                "14 %. In equilibrium the force noise and the temperature T say the same: "
                "S_F = 4 k_B T M 2 pi f / Q. For a rotational mode calibrated in m/V it is the "
                "equivalent force on the whole mass. A mode that rings down in some minutes "
                "reads about 5 % low. While a mode with energy E far above its equilibrium "
                "energy E_eq rings down it reads high, by a fraction of about E/E_eq x "
                "L/(3 tau) (L = 60 s, tau the ring-down time of the amplitude): 10 % at "
                "100 E_eq for tau = 20000 s. With feedback "
                "cooling it is not the force of the surroundings: the feedback's force and "
                "damping are in the steps. No line: the mode has no calibration, or its line "
                f"stood less than {LINE_SNR_DB:g} dB above the noise, where a step cannot be told from noise."
            ),
            query=f"""
                SELECT
                    $__timeGroup(m.t, $__interval, NULL) AS "time",
                    {MODE_SERIES} AS metric,
                    1e18 * sqrt(nullif(greatest(percentile_cont(0.5) WITHIN GROUP (ORDER BY m.force_psd_step)
                                                / ln(2.0::float8) - avg(m.force_psd_noise), 0), 0)) AS force_noise
                FROM mode_temperature m
                JOIN files f USING (path)
                JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode{MODE_WHERE}
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
    )
    d.row(
        8,
        mass_spring_bands(w=8),
        table(
            "Modes over the time range",
            w=16,
            description=(
                "Per mode over the time range, in the order of the frequency settings; a mode "
                "has one row per levitation. 'f': median measured frequency. 'rms (V)' and "
                "'rms (pm)': the square root of the mean line power, and the motion it stands "
                "for. 'T mean' and 'T median': the equipartition temperature over the chunks; "
                "the mean is the definition. For a mode at rest with a steady random force the "
                "median is ln 2 = 0.69 of the mean; far below that, a few large excursions "
                "make the mean (kicks). 'T force': the temperature that the force noise keeps "
                "the mode at, S_F Q / (4 k_B M 2\u03c0f), empty without Q; for a mode that rings "
                "down within some minutes it reads up to 10 % low. Near 'T mean', the mode is in "
                "equilibrium with what drives it; 'T mean' far above it, the mode still holds "
                "energy from a kick. 'Force': the force noise, as in 'Force noise on each "
                "mode', over the whole time range. 'Detection': the detection noise near the "
                "mode as a motion, 2 to 6 half widths of the search window from it: what the "
                "readout can see. 'SNR': peak over the median PSD "
                "of the search window; about 8 dB means no line. 'set by': 'auto' means that "
                "the worker chose the strongest free line, which need not be a mode; drive it "
                "to confirm, then save its frequency. Empty cells: no calibration. The "
                "frequencies and calibrations are in 'Mode settings' on dashboard "
                f"{DASHBOARDS['calibration'][1]}."
            ),
            # The force noise is used twice: worked out once, in the subquery.
            query=f"""
                SELECT mode, "f (Hz)", "rms (V)", "rms (pm)", "T mean (K)", "T median (K)",
                       force_psd * t_k_per_force_psd AS "T force (K)",
                       1e18 * sqrt(force_psd) AS "Force (aN/\u221aHz)",
                       "Detection (pm/\u221aHz)", "SNR (dB)", "set by"
                FROM (
                    SELECT
                        {MODE_LABEL} AS mode,
                        m.mode AS name,
                        s.f0_hz,
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY m.freq_hz) AS "f (Hz)",
                        sqrt(avg(m.line_power_v2)) AS "rms (V)",
                        1e12 * sqrt(avg(m.amp_rms ^ 2)) AS "rms (pm)",
                        avg(m.t_k) AS "T mean (K)",
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY m.t_k) AS "T median (K)",
                        nullif(greatest(percentile_cont(0.5) WITHIN GROUP (ORDER BY m.force_psd_step)
                                 / ln(2.0::float8) - avg(m.force_psd_noise), 0), 0) AS force_psd,
                        avg(m.t_k_per_force_psd) AS t_k_per_force_psd,
                        1e12 * sqrt(percentile_cont(0.5) WITHIN GROUP (ORDER BY m.noise_psd))
                            AS "Detection (pm/\u221aHz)",
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY m.snr_db) AS "SNR (dB)",
                        s.source AS "set by"
                    FROM mode_temperature m
                    JOIN files f USING (path)
                    JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode{MODE_WHERE}
                    GROUP BY f.levitation, m.mode, s.f0_hz, s.source
                ) per_mode
                ORDER BY f0_hz NULLS LAST, name
            """,
            # Widths that fit each column name on one line in the panel's
            # 1240 px; the mode's name takes the rest.
            overrides=[
                override("f (Hz)", {"decimals": 4, "custom.width": 95}),
                override("rms (V)", {"unit": "sci", "decimals": 2, "custom.width": 95}),
                # Plain numbers: the unit "short" writes 3700 as "3.7 K", in a column of
                # kelvin. Without "decimals" Grafana shows about three digits of any size.
                *(override(name, {"unit": "none", "custom.width": width})
                  for name, width in (("rms (pm)", 95), ("T mean (K)", 100), ("T median (K)", 115),
                                      ("T force (K)", 105), ("Force (aN/\u221aHz)", 135),
                                      ("Detection (pm/\u221aHz)", 165))),
                override("SNR (dB)", {"decimals": 1, "custom.width": 85}),
                override("set by", {"custom.width": 75}),
            ],
        ),
    )
    return d


# =============================================================================
# Q per mode, from the volts alone (dashboards signal and precalibration)
# =============================================================================

# The CTEs of a table of Q per levitation and mode, from WITH to `q`, for the
# chunks of `scope` (Q_TIME_RANGE or Q_NEWEST_LEVITATIONS) whose readout is in
# lock. Per chunk (`x`): P, the line power less the detection noise in its
# bins; the drive and the detection noise's part of its step; and the radial
# part of that step, where the chunk before is its neighbour. Per mode
# (`sums`): medians over ln 2 for the means; the median of the noise's part
# is taken off the median step. `estimates` drops a mode with too few steps,
# `gates` judges the others (NULL fails), and `q` gives Q and tau only where
# all three gates hold, and a verdict: 'ok', why Q is withheld, or that
# pushes carry energy. A time in lock is rounded to one decimal, but never up
# to the gate itself, which it is short of. The verdicts are short enough for
# one line of the wall's column (a test checks); the dash in the Q cell says
# that Q is withheld.
Q_SQL = """
    WITH x AS (
        SELECT
            f.levitation, m.mode, s.f0_hz, m.freq_hz, l.df_hz,
            {label} AS label,
            m.line_power_v2 - {bins} * coalesce(m.noise_v2_hz * l.df_hz, 0) AS p,
            m.drive_v2_per_s AS drive,
            m.step_noise_v2_per_s AS step_noise,
            CASE WHEN m.drive_v2_per_s IS NOT NULL
                  AND lag(m.t) OVER w > m.t - interval '{neighbour_s} seconds'
                  AND m.line_power_v2 > 0
                  AND lag(m.line_power_v2) OVER w > 0
                 THEN (sqrt(m.line_power_v2) - sqrt(lag(m.line_power_v2) OVER w)) ^ 2
            END AS radial
        FROM modes m
        JOIN files f USING (path)
        JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode
        LEFT JOIN spectra_low l ON l.path = m.path
        JOIN readout_state r ON r.path = m.path AND r.t = m.t{scope}
          AND m.mode IN (${{mode:sqlstring}})
          AND r.state = '{in_lock}'
          AND m.line_power_v2 IS NOT NULL
        WINDOW w AS (PARTITION BY m.path, m.mode ORDER BY m.t)
    ),
    sums AS (
        SELECT
            levitation, mode, f0_hz, label,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY freq_hz) AS f,
            count(*) / avg(df_hz) AS lock_s,
            avg(p) AS p_mean,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY p) / {ln2} AS p_med,
            avg(drive) AS d_mean,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY drive + step_noise) / {ln2} AS step_med,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY drive + step_noise) / {ln2}
                - percentile_cont(0.5) WITHIN GROUP (ORDER BY step_noise) AS d_med,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY radial) / {chi_square} AS radial_med,
            count(drive) AS steps,
            count(*) AS chunks,
            avg(step_noise) / nullif(avg(drive), 0) AS noise_share
        FROM x
        GROUP BY levitation, mode, f0_hz, label
    ),
    estimates AS (
        SELECT
            *,
            2 * p_med / nullif(d_med, 0) AS tau,
            lock_s * d_med / nullif(2 * p_med, 0) AS ring_downs,
            radial_med / nullif(step_med, 0) / {radial_s} AS isotropy,
            p_med * {ln2} / nullif(p_mean, 0) AS p_ratio
        FROM sums
        WHERE steps >= {min_steps}
          AND d_med > 0
    ),
    gates AS (
        SELECT
            *,
            coalesce(steps >= {step_share} * chunks AND noise_share < {noise_share}, false) AS strong,
            coalesce(ring_downs >= {ring_downs}, false) AS long,
            coalesce(isotropy BETWEEN {isotropy_low} AND {isotropy_high}, false) AS isotropic
        FROM estimates
    ),
    q AS (
        SELECT
            levitation, mode, f0_hz, label, f, ring_downs, p_ratio, isotropy, steps,
            CASE WHEN strong AND long AND isotropic THEN tau END AS tau,
            CASE WHEN strong AND long AND isotropic THEN pi() * f * tau END AS q,
            CASE WHEN strong AND long AND isotropic THEN 2 * pi() * f * p_mean / nullif(d_mean, 0) END AS q_means,
            CASE WHEN NOT strong THEN 'line too weak for steps'
                 WHEN ring_downs IS NULL THEN 'time in lock not known'
                 WHEN NOT long THEN format('%s tau in lock, {ring_downs} needed',
                                          least(round(ring_downs::numeric, 1), {ring_downs} - 0.1))
                 WHEN isotropy IS NULL THEN 'steps cannot be judged'
                 WHEN NOT isotropic THEN 'steps not a random force'
                 WHEN p_ratio < {pushes} THEN 'pushes: Q may be 2x off'
                 ELSE 'ok'
            END AS verdict
        FROM gates
    )
"""
# The chunks of the time range (dashboard signal) ...
Q_TIME_RANGE = """
        WHERE $__timeFilter(m.t)
          AND f.run IN (${run:sqlstring})"""
# ... or of each of the newest Q_LEVITATIONS levitations (by their `since`)
# that have a file of the chosen runs with times (a file has both times or
# neither): from Q_SPAN_DAYS before the end of its newest file of the chosen
# runs on, but none of the first Q_SETTLE_HOURS after the start of its first
# file of any run, and, if a newer levitation exists, none of the last
# Q_END_HOURS before the end of that newest file (the pre-calibration wall).
Q_SPANS = f"""
            SELECT
                v.name AS levitation,
                greatest(max(lf.t_end) FILTER (WHERE lf.run IN (${{run:sqlstring}})) - interval '{Q_SPAN_DAYS} days',
                         min(lf.t_start) + interval '{Q_SETTLE_HOURS} hours') AS since,
                CASE WHEN v.since < (SELECT max(since) FROM levitations)
                     THEN max(lf.t_end) FILTER (WHERE lf.run IN (${{run:sqlstring}})) - interval '{Q_END_HOURS} hours'
                     ELSE 'infinity'
                END AS until
            FROM levitations v
            JOIN files lf ON lf.levitation = v.name
            GROUP BY v.name, v.since
            HAVING max(lf.t_end) FILTER (WHERE lf.run IN (${{run:sqlstring}})) IS NOT NULL
            ORDER BY v.since DESC
            LIMIT {Q_LEVITATIONS}"""
# The second lower bound on m.t, the earliest `since` of the spans, says
# nothing new, but in a form the planner can use where it reads table modes:
# without it, it reads the chunks of every run and time and drops most of
# them only after the join.
Q_NEWEST_LEVITATIONS = f"""
        JOIN ({Q_SPANS}
        ) AS span ON span.levitation = f.levitation
        WHERE m.t >= span.since
          AND m.t < span.until
          AND m.t >= (SELECT min(since) FROM ({Q_SPANS}
          ) AS spans)
          AND f.run IN (${{run:sqlstring}})"""


def q_per_mode(scope: str) -> str:
    """Q_SQL for the chunks of `scope`; a query goes on with its SELECT from q."""
    low, high = Q_ISOTROPY
    return sql(Q_SQL.format(
        scope=scope, label=MODE_LABEL, bins=LINE_BINS, neighbour_s=NEIGHBOUR_S, in_lock=READOUT_STATES[0][0],
        ln2=EXPONENTIAL_MEDIAN, chi_square=CHI_SQUARE_1_MEDIAN, radial_s=RADIAL_STEP_S, min_steps=Q_MIN_STEPS,
        step_share=Q_MIN_STEP_SHARE, noise_share=Q_MAX_NOISE_SHARE, ring_downs=Q_MIN_RING_DOWNS,
        isotropy_low=low, isotropy_high=high, pushes=Q_PUSHES_BELOW))


# Q and tau scatter by 10 % or more (see Q_MIN_RING_DOWNS): two digits. The
# unit "sci" writes value.toExponential(decimals), 1.1e+6 (Grafana 13.3.2,
# packages/grafana-data/src/valueFormats/arithmeticFormatters.ts).
# A withheld value shows as a dash, not as an empty cell.
Q_NUMBER = {"unit": "sci", "decimals": 1, "noValue": "-"}


def q_description(scope: str) -> str:
    """What both Q tables say, after `scope`, the sentences on their chunks."""
    low, high = Q_ISOTROPY
    return (
        f"{scope} Worked out from the volts alone, without a calibration: for a free mode in equilibrium "
        "with a random force, the power the force feeds into the mode (its drive, from the step of the "
        "line's complex amplitude from one chunk to the next) balances what the damping takes out, "
        "<P> = <drive> tau / 2. So tau = 2 <P> / <drive> is the ring-down time of the amplitude, and "
        f"Q = pi f tau. P is the line power less the detection noise in its {LINE_BINS} bins, f the median "
        "measured frequency. Each mean is a median over ln 2, which leaves out pushes: P and the steps of a "
        "thermal mode are spread like an exponential distribution, whose median is ln 2 = 0.69 of its mean. "
        "The median of the detection noise's part of the steps is taken off. Only chunks whose readout is "
        "in lock (inferred) count. Q is INFERRED, not measured: it holds for a free mode with no feedback "
        f"acting on it. It is shown only (1) for a time in lock of {Q_MIN_RING_DOWNS} ring-down times or "
        "more, as with fewer it scatters by more than 30 %; these are ring-down times of the tau found here, "
        "so a wrong tau can pass this gate; (2) for steps of a random force, whose radial part, the change "
        f"of the rms amplitude, is half of the whole step (step isotropy {low:g} to {high:g}; a modulated "
        "line, a second line near the mode or phase noise fall outside); and (3) for a line strong enough for "
        f"steps: {100 * Q_MIN_STEP_SHARE:g} % of its chunks or more have one, and the detection noise's part "
        f"of them is below {Q_MAX_NOISE_SHARE:g} of the drive. Otherwise 'verdict' says why Q is withheld; a "
        f"mode with fewer than {Q_MIN_STEPS} steps has no row. Q from n ring-down times scatters by about "
        "1/sqrt(n), hence two digits, and it can still be wrong. A range that starts at a lift-off, or during "
        "the ring-down after a push, is not in equilibrium, and the gates do not catch it: Q can read several "
        "times too high, or far too low (a mode still rising after a lift-off). When pushes carry energy "
        f"(P median / mean well below 0.69; the verdict says so below {Q_PUSHES_BELOW:g}) the medians read Q "
        "high, about 2 times or more where pushes carry most of the energy. Where a clean ring-down exists, "
        "pi f tau from a fit to it is the better number."
    )


# =============================================================================
# Dashboard 6: precalibration (the wall display before a calibration)
# =============================================================================


def precalibration() -> Dashboard:
    d = Dashboard("precalibration", time_from="now-24h", refresh="1m",
                  variables=[var_run(), var_mode(), *var_window()])

    annotate_kicks(d)
    annotate_gaps(d)

    # The second wall display, for a run whose calibration is not known yet:
    # everything on it is in volts and hertz, from what the worker stores
    # anyway, so that no panel stands empty. The frame is that of modes():
    # 3 + 10 + 8 + 8 = 29 grid units, the most the screen holds.

    # The strip of modes(), with the calibration where the FLAC copies are.
    d.row(
        3,
        runs_shown_tile(w=3),
        readout_timeline(w=4, legend=False),
        newest_data_tile(w=3, text_mode="value", wide_layout=False),
        worker_tile(w=4, wide_layout=False),
        calibration_tile(w=3),
        lines_tile(w=3),
        alerts_panel(w=4),
    )
    d.row(
        10,
        mode_amplitude(w=12),
        linear_spectrum(
            NEWEST_FILE, "newest file",
            w=12,
            colours_in="'Mode amplitude'",
            settings_in=FORMS_AT,
            moves_in="'Mode frequency, deviation from median' and in the table 'Modes in the newest hour'",
        ),
    )
    d.row(
        8,
        timeseries(
            "Mode frequency, deviation from median",
            w=8,
            unit="hertz",
            per_mode=True,
            style="line",
            min_interval=MIN_BUCKET,
            # A legend of one entry per mode and levitation takes several
            # lines of this short panel after a new levitation.
            legend=False,
            description=(
                "Peak frequency of each tracked mode minus the median of that mode over the "
                "time range, taken per levitation: a new levitation moves every mode by a "
                "large step, which would flatten the plot. Only chunks in which the line "
                f"stands {LINE_SNR_DB:g} dB or more above the median of its search window "
                "count (its SNR), so a mode that is not there does not draw the noise of its "
                "window. Each point is the mean over one time bucket; the line stops where a "
                "bucket has no data. No legend: the colours are those of 'Mode amplitude', "
                "and the tooltip names each line. A mode that drifts by a good part of its "
                "half width (the search window is f0 +- the half width) is about to leave the "
                "window. A mode whose points stop, or that stays at f0 +- its half width, has "
                "left it: look for its line in the spectrum and set its f0 anew in 'Edit mode "
                f"settings' {FORMS_AT}. "
                "Filtered by the Mode variable."
            ),
            # The series is named as on the amplitude panel (MODE_SERIES); it
            # holds the frequency setting, which belongs to one levitation.
            query=f"""
                WITH sel AS (
                    SELECT m.t, f.levitation, {MODE_SERIES} AS mode, m.freq_hz
                    FROM modes m
                    JOIN files f USING (path)
                    JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode
                    WHERE $__timeFilter(m.t)
                      AND f.run IN (${{run:sqlstring}})
                      AND m.mode IN (${{mode:sqlstring}})
                      AND m.snr_db >= {LINE_SNR_DB:g}
                ),
                ref AS (
                    SELECT
                        levitation,
                        mode,
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY freq_hz) AS f_median
                    FROM sel
                    GROUP BY levitation, mode
                )
                SELECT
                    $__timeGroup(sel.t, $__interval, NULL) AS "time",
                    sel.mode AS metric,
                    avg(sel.freq_hz - ref.f_median) AS deviation
                FROM sel
                JOIN ref USING (levitation, mode)
                GROUP BY 1, 2
                ORDER BY 1, 2
            """,
        ),
        mass_spring_bands(w=8),
        low_frequency_spectrum(w=8, file=NEWEST_FILE),
    )
    d.row(
        8,
        spectrogram(w=8),
        table(
            "Modes in the newest hour",
            w=8,
            description=(
                "Per mode and levitation, over the newest hour of that levitation in "
                "the time range: how the modes are now, and how they were at the end of an "
                "earlier levitation. The newest levitation comes first, then the order of the "
                "frequency settings; nothing here needs a calibration. 'mode': its frequency "
                "setting f0 and its name. 'f': the median measured peak frequency; far from "
                "f0, the line is near the edge of its search window or has left it. 'rms (V)': "
                "the square root of the mean line power, as in 'Mode amplitude'. 'SNR': the "
                "median peak over the median PSD of the search window; about 8 dB means no "
                f"line, {LINE_SNR_DB:g} dB or more a clear one. 'P / quiet', quiet or not: the "
                f"mean line power of the newest hour over that of the quietest {QUIET_HOURS} "
                "hours of the last day, the 24 hours up to the newest chunk, as far as they lie "
                "in the time range; it is also the ratio of the temperatures. The day is cut "
                f"into windows of {QUIET_HOURS} hours counted back from the newest chunk, and a "
                f"window counts when its chunks span {QUIET_HOURS / 2:g} hour or more and its line is "
                f"clear (median SNR of {LINE_SNR_DB:g} dB or more). About 1: "
                "as quiet as the quietest hours of the day; 10: ten times the energy; below 1: "
                "the newest hour is quieter still. A dash: no such window. The frequency "
                f"settings are in 'Mode settings' on dashboard {DASHBOARDS['calibration'][1]}."
            ),
            # The newest hour of each levitation: a median over a day is
            # mostly made of the hours before a change, and the plots show the
            # history. The newest chunk of a levitation is found after the
            # filter, so among the chosen runs and modes in the time range.
            query=f"""
                WITH sel AS (
                    SELECT
                        m.mode, m.t, m.freq_hz, m.line_power_v2, m.snr_db, f.levitation,
                        max(m.t) OVER (PARTITION BY f.levitation) AS newest
                    FROM modes m
                    JOIN files f USING (path)
                    WHERE $__timeFilter(m.t)
                      AND f.run IN (${{run:sqlstring}})
                      AND m.mode IN (${{mode:sqlstring}})
                ),
                quiet AS (
                    SELECT levitation, mode, min(p) AS p
                    FROM (
                        SELECT levitation, mode, avg(line_power_v2) AS p
                        FROM sel
                        WHERE t > newest - interval '1 day'
                        GROUP BY levitation, mode, floor(extract(epoch FROM newest - t) / {QUIET_HOURS * 3600})
                        HAVING max(t) - min(t) >= interval '{QUIET_HOURS * 30} minutes'
                           AND percentile_cont(0.5) WITHIN GROUP (ORDER BY snr_db) >= {LINE_SNR_DB:g}
                    ) AS windows
                    GROUP BY levitation, mode
                )
                SELECT
                    {MODE_LABEL} AS mode,
                    m.levitation,
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY m.freq_hz) AS "f (Hz)",
                    sqrt(avg(m.line_power_v2)) AS "rms (V)",
                    percentile_cont(0.5) WITHIN GROUP (ORDER BY m.snr_db) AS "SNR (dB)",
                    avg(m.line_power_v2) / nullif(min(q.p), 0) AS "P / quiet"
                FROM sel m
                JOIN mode_settings s ON s.levitation = m.levitation AND s.name = m.mode
                JOIN levitations l ON l.name = m.levitation
                LEFT JOIN quiet q ON q.levitation = m.levitation AND q.mode = m.mode
                WHERE m.t > m.newest - interval '1 hour'
                GROUP BY m.levitation, l.since, m.mode, s.f0_hz
                ORDER BY l.since DESC, s.f0_hz NULLS LAST, m.mode
            """,
            # The mode's name takes the rest (a test checks that it fits).
            overrides=[
                override("levitation", {"custom.width": 90}),
                override("f (Hz)", {"decimals": 4, "custom.width": 85}),
                override("rms (V)", {"unit": "sci", "decimals": 2, "custom.width": 95}),
                override("SNR (dB)", {"decimals": 1, "custom.width": 85}),
                override("P / quiet", {"unit": "none", "decimals": 1, "noValue": "-", "custom.width": 85}),
            ],
        ),
        table(
            "Q per mode (newest levitation that gives one)",
            w=8,
            description=q_description(
                "One row per mode: the quality factor Q and the ring-down time tau (s) of the newest levitation "
                "that gives a Q for that mode. Where none gives one, the row of the newest levitation that has a "
                "row for the mode, whose verdict says why Q is withheld. 'levitation' says which levitation a "
                "row is from: a Q of an earlier levitation is the Q the mode had then, not today's. The table "
                f"looks at the newest {Q_LEVITATIONS} levitations that have a file of the chosen runs with a start "
                "and an end time, as a mode often needs days in lock before it gives a Q. Of each, it counts the "
                f"chunks of the last {Q_SPAN_DAYS} days up to the end of its newest file, which keeps the query "
                f"fast, but none of the first {Q_SETTLE_HOURS} hours after the start of its first file: after a "
                "lift-off the modes are far from equilibrium for a day or more. Of a levitation that has ended (a "
                f"newer one exists), it also leaves out the last {Q_END_HOURS} hours: a levitation ends when the "
                "particle is lost or let down, and the hours before are often out of equilibrium too. This table "
                "does NOT follow the time range: Q needs a time in lock of many ring-down times, often more than "
                "the wall's day.")
            + f" The table 'Q per mode over the time range' on dashboard {DASHBOARDS['signal'][1]} gives Q "
              "for any time range, with the numbers the gates look at.",
            # Per mode, the row of the newest levitation that gives a Q, or
            # else of the newest levitation that has a row for it.
            query=q_per_mode(Q_NEWEST_LEVITATIONS) + "\n" + sql("""
                SELECT
                    label AS mode,
                    levitation,
                    q AS "Q",
                    tau AS "tau (s)",
                    verdict
                FROM (
                    SELECT DISTINCT ON (q.mode)
                        q.mode, q.f0_hz, q.label, q.levitation, q.q, q.tau, q.verdict
                    FROM q
                    JOIN levitations v ON v.name = q.levitation
                    ORDER BY q.mode, (q.q IS NOT NULL) DESC, v.since DESC
                ) AS best
                ORDER BY f0_hz NULLS LAST, best.mode
            """),
            # One line per mode, so that six modes fit without scrolling:
            # the mode's name, the levitation, Q and tau as wide as they
            # need, and the verdict the rest (a test checks that the longest
            # fits).
            overrides=[
                override("mode", {"custom.width": 150}),
                override("levitation", {"custom.width": 90}),
                override("Q", {**Q_NUMBER, "custom.width": 60}),
                override("tau (s)", {**Q_NUMBER, "custom.width": 65}),
            ],
            no_value=f"No chosen mode has {Q_MIN_STEPS} steps in lock in the chunks counted (see the description)",
        ),
    )
    return d


# =============================================================================
# Dashboard 7: calibration
# =============================================================================


def calibration() -> Dashboard:
    """What the modes are set to, what a temperature still needs, and where
    that is changed: the forms are on the page of organisation Settings."""
    d = Dashboard("calibration", time_from="now-24h", refresh="1m", variables=[var_run()])
    d.row(4, calibration_tile(w=6), lines_tile(w=18))
    d.row(12, mode_settings_table(w=GRID_COLUMNS, datasource=DATASOURCE))
    d.row(
        12,
        table(
            "Levitations",
            w=12,
            no_value="-",
            description=(
                "Each levitation of the magnet (table levitations), the newest first. It lasts "
                "from 'since' (Central European time) until the next one begins, and every file "
                "whose data start in that span is measured with its modes. 'files': how many "
                "files of all runs lie in it, 'newest file' when the newest of them starts. "
                "'modes' and 'calibrated': how many modes it has, and how many of them have "
                "conv_per_v and modal_mass. updated_by: 'config', from the worker's "
                "configuration; else the Grafana login that entered it. A new one is entered "
                f"with 'Begin a levitation' on page {SETTINGS_TITLE} (see the text beside). "
                "Current state: not affected by the time range or the run."
            ),
            query=f"""
                SELECT
                    l.name AS levitation,
                    {local_time("l.since")} AS since,
                    coalesce(f.files, 0) AS files,
                    coalesce({local_time("f.newest")}, 'no file') AS "newest file",
                    coalesce(s.modes, 0) AS modes,
                    coalesce(s.calibrated, 0) AS calibrated,
                    l.updated_by,
                    l.note
                FROM levitations l
                LEFT JOIN (
                    SELECT levitation, count(*) AS files, max(t_start) AS newest
                    FROM files
                    GROUP BY levitation
                ) AS f ON f.levitation = l.name
                LEFT JOIN (
                    SELECT
                        levitation,
                        count(*) AS modes,
                        count(*) FILTER (WHERE conv_per_v IS NOT NULL AND modal_mass IS NOT NULL) AS calibrated
                    FROM mode_settings
                    GROUP BY levitation
                ) AS s ON s.levitation = l.name
                ORDER BY l.since DESC
            """,
        ),
        calibration_notes(w=12),
    )
    return d


# =============================================================================
# Dashboard 8: mode (one mode at full resolution)
# =============================================================================
# One mode in the spectrum of table spectra_fine (metrics.fine_spectrum, bins
# 1/600 Hz apart by default), reached from a point of a mode (MODE_LINK). A
# file stored before that table existed has no fine spectrum until it is
# processed again: its stored Welch spectrum (table spectra) stands in, and
# its numbers come from its chunks (table modes).

# The spans the Span variable offers around the line: a share of its
# frequency (the default), then fixed half widths.
MODE_SPAN_SHARE = 0.1
MODE_SPANS_HZ = (1.0, 0.1)
# The most files whose spectra the median and the mean of the time range
# read, and the most rows of the table: each file holds 600 bins per hertz.
MODE_FILES = 50
MODE_TABLE_FILES = 200
# The most rows of the zoomed spectrogram; a wide span shows the largest bin
# of each group of bins. Its columns are the newest SPECTROGRAM_BUCKETS
# buckets of the time range.
MODE_SPECTROGRAM_ROWS = 300
# The line is the strongest bin of the mode's window, its half width around
# where the chunks put the line. The more bins the window holds, the more
# often noise alone puts one of them high: the significance counts them all.
# A file in whose chunks the line does not stand out is searched where it
# stood in the newest earlier file of its levitation in which it did, at
# most this many hours before; else at f0.
LINE_CENTRE_HOURS = 24
# The bins on each side of the strongest bin that the line's own shape fills
# (through a Hann window 3 bins for a line on a bin, 4 to 8 between bins):
# multiplied by offset^2 they show the line, not the force noise.
LINE_NEAR_BINS = 8
# The floor of the fine spectrum: its bins from 2 to 6 half widths of the
# mode's window away from the line, on both sides, as the worker measures
# the detection noise (metrics.NOISE_RING); both sides together, since a
# line covers few bins of the fine spectrum. Each side holds at least
# FLOOR_RING_MIN_BINS bins: the median of fewer scatters so much that noise
# alone passes SIGNIFICANCE_MIN in up to 1 % of the files of a narrow window.
FLOOR_RING = (2, 6)
FLOOR_RING_MIN_BINS = 170
# A line counts, and has a frequency, an rms and an error, when noise alone
# would put the strongest bin of the window that far above the floor no
# more often than a normal distribution goes this many standard deviations
# up (0.135 % for 3).
SIGNIFICANCE_MIN = 3
# The chances of noise alone sum over at most this many stretches (a file
# of about 17 hours); a longer file is counted as this many, which
# overstates the chance.
STRETCHES_COUNTED = 100
# The standard deviation of the PSD summed over the 5 bins of a line, for
# noise alone through a Hann window, in units of the floor: neighbouring
# bins share 4/9 of their fluctuation of power, bins two apart 1/36.
LINE_NOISE_STD = math.sqrt(5 + 2 * (4 * 4 / 9 + 3 / 36))
# A steady line beats with the noise in its 5 bins, which adds 2 LINE_CROSS q
# to that variance, q the line's part of the 5 bins in units of the floor:
# 35/18 for a Hann window and a line on a bin, at most 0.5 % more between bins.
LINE_CROSS = 35 / 18
# The upper limit on the line's power, given for every file: the power whose
# line would read more than measured in 95 % of the files (UPPER_LIMIT_Z
# standard deviations of a normal distribution).
UPPER_LIMIT = "95 % upper limit"
UPPER_LIMIT_Z = 1.645
# A bin of the wings counts in N when it stands this many times above the floor.
WING_FLOOR_FACTOR = 5
BOLTZMANN = 1.380649e-23
# How often noise alone passes SIGNIFICANCE_MIN, how N compares with 'N by
# chance' for a file with a line, and how much N scatters: simulated with
# white noise through a Hann window, the floor measured as fine_floor() does,
# in windows of 3 to 300 bins a side (tests/test_dashboards.py: 6 and 42).
NOISE_PASSES = "0.15 to 0.22 % of the files (a normal distribution: 0.135 %)"
N_BY_CHANCE_WORDS = ("for a file with a line, noise alone gives an N up to about 10 % above it, as the floor "
                     "scatters; for a file without one, less, since the strongest bin of noise and its "
                     "neighbours are then left out")
N_SPREAD = 1.2
NEEDS_CALIBRATION = "needs m/V and mass"

# The mode of the Mode variable (`focus`): its value is the mode's name, or
# a series name that ends in it in brackets (MODE_LINK).
MODE_IN_BRACKETS = r"'\(([A-Za-z0-9_.-]+)\)$'"


def mode_of(value: str) -> str:
    return f"coalesce(substring({value}, {MODE_IN_BRACKETS}), {value})"


FOCUS = mode_of("${focus:sqlstring}")


def var_focus() -> dict:
    # Every mode of table mode_settings; the mode of a click (`line`) first,
    # under the name of the clicked series, which the link gives the variable.
    return variable(
        "focus", "Mode", multi=False,
        query=f"""
            WITH clicked AS (
                SELECT ${{line:sqlstring}} AS value, {mode_of("${line:sqlstring}")} AS name
            )
            SELECT coalesce(m.name, '(no modes)') AS __text, coalesce(m.value, '(no modes)') AS __value
            FROM (SELECT 1) AS one
            LEFT JOIN (
                SELECT DISTINCT s.name, coalesce(c.value, s.name) AS value, c.value IS NOT NULL AS clicked
                FROM mode_settings s
                LEFT JOIN clicked c USING (name)
            ) AS m ON true
            ORDER BY m.clicked DESC, m.name
        """,
    )


def var_line() -> dict:
    """The name of the series a link came from, see MODE_LINK. As with
    `clicked` (var_clicked()), an address that puts a macro into it makes
    the query of the Mode variable fail; the link only writes series names."""
    return text_box("line", "Clicked series", hidden=True)


def span_choices() -> list[tuple[str, str]]:
    """(text, value) of each span, the default first."""
    return [(f"±{100 * MODE_SPAN_SHARE:g} %", f"{100 * MODE_SPAN_SHARE:g}%"),
            *((f"±{hz:g} Hz", f"{hz:g}Hz") for hz in MODE_SPANS_HZ)]


def var_span() -> dict:
    choices = " UNION ALL ".join(f"SELECT {i} AS o, '{text}' AS label, '{value}' AS value"
                                 for i, (text, value) in enumerate(span_choices()))
    return variable("span", "Span", multi=False,
                    query=f"SELECT label AS __text, value AS __value FROM ({choices}) AS v ORDER BY o")


def half_span(centre: str) -> str:
    """SQL: half the span of the Span variable around frequency `centre`."""
    fixed_spans = " ".join(f"WHEN '{value}' THEN {hz:g}"
                           for (_text, value), hz in zip(span_choices()[1:], MODE_SPANS_HZ))
    return f"CASE ${{span:sqlstring}} {fixed_spans} ELSE {MODE_SPAN_SHARE:g} * {centre} END"


def clear_line(path: str, mode: str) -> str:
    """SQL: the median frequency of the chunks of file `path` in which the
    line of `mode` stands LINE_SNR_DB above the median of its window."""
    return (f"(SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY lc.freq_hz) FROM modes lc"
            f" WHERE lc.path = {path} AND lc.mode = {mode} AND lc.snr_db >= {LINE_SNR_DB:g})")


def line_centre(file: str, mode: str, f0: str) -> str:
    """SQL: where the line of `mode` lies in `file` (columns path, run,
    levitation and t_start of files): clear_line() of the file; if its
    chunks see none, that of the newest earlier file of the same run and
    levitation in which they do, at most LINE_CENTRE_HOURS before; else `f0`."""
    earlier = (f"(SELECT e.path FROM files e WHERE e.run = {file}.run AND e.levitation = {file}.levitation"
               f" AND e.t_start < {file}.t_start AND e.t_start >= {file}.t_start - interval '{LINE_CENTRE_HOURS} hours'"
               f" AND EXISTS (SELECT 1 FROM modes x WHERE x.path = e.path AND x.mode = {mode}"
               f" AND x.snr_db >= {LINE_SNR_DB:g}) ORDER BY e.t_start DESC LIMIT 1)")
    return f"coalesce({clear_line(f'{file}.path', mode)}, {clear_line(earlier, mode)}, {f0})"


def gamma_median(k: str) -> str:
    """SQL: the median of the mean of `k` exponential draws of mean 1: ln 2
    for one, else (1 - 1/9k)^3 (Wilson and Hilferty; 0.4 % high for two)."""
    return f"CASE WHEN {k} = 1 THEN ln(2.0::float8) ELSE (1 - 1 / (9.0 * {k})) ^ 3 END"


def gamma_tail_ln(k: str, x: str) -> str:
    """SQL: ln of the chance that the mean of `k` exponential draws of mean 1
    (a bin of the fine spectrum of noise alone over its mean, from k
    stretches) is `x` or more: ln sum_{j<k} e^-kx (kx)^j / j!. From kx = 700
    on, where exp() would leave the range of a float8, its last term times
    1 / (1 - (k-1)/kx), which bounds the others by a geometric series."""
    kx = f"({k} * {x})"
    return (f"CASE WHEN {kx} < 700 THEN ln((SELECT sum(exp(tail.j * ln({kx}) - {kx}) / factorial(tail.j))"
            f" FROM generate_series(0, {k} - 1) AS tail (j)))"
            f" ELSE ({k} - 1) * ln({kx}) - {kx} - ln(factorial({k} - 1)) - ln(1 - ({k} - 1) / {kx}) END")


def significance(x: str, k: str, n: str) -> str:
    """SQL: how significant a line is whose strongest bin, of the `n`
    searched, stands `x` times above the floor, each bin the mean of `k`
    stretches: the chance p that noise alone puts one of them that high
    (counted as independent bins), as the standard deviations that a normal
    distribution goes up with the same chance (Abramowitz and Stegun
    26.2.23, within 0.0005); 0 where p is a half or more; NULL without x."""
    ln_p = f"least(0.0, ln(({n})::float8) + {gamma_tail_ln(k, x)})"
    return (f"(SELECT CASE WHEN sig.t > {math.sqrt(2 * math.log(2)):.6f}"
            " THEN sig.t - (2.515517 + 0.802853 * sig.t + 0.010328 * sig.t ^ 2)"
            " / (1 + 1.432788 * sig.t + 0.189269 * sig.t ^ 2 + 0.001308 * sig.t ^ 3) ELSE 0 END"
            f" FROM (SELECT sqrt(-2 * {ln_p}) AS t WHERE {x} > 0 AND {k} >= 1) AS sig)")


def upper_limit(excess: str, k: str) -> str:
    """SQL: the UPPER_LIMIT U on a line's part of its 5 bins, in units of
    the floor, from the `excess` of the 5 bins over 5 floors (in floors, at
    least 0) in the mean of `k` stretches: the root of U = excess + z
    sqrt((LINE_NOISE_STD^2 + 2 LINE_CROSS U) / k), z = UPPER_LIMIT_Z."""
    a = f"({UPPER_LIMIT_Z ** 2:.6f} / {k})"
    return (f"({excess} + {LINE_CROSS:.6f} * {a}"
            f" + sqrt({a} * ({LINE_NOISE_STD ** 2:.6f} + {2 * LINE_CROSS:.6f} * {excess} + {LINE_CROSS ** 2:.6f} * {a})))")


def line_share(df: str, q: str, f: str) -> str:
    """SQL: the share of a line's mean square in its 5 bins of width `df`:
    with a quality factor `q`, that of a Lorentzian of half width at half
    maximum f / 2Q (f the line's frequency) within 2.5 bins of its centre;
    without one, 1, as for a line much narrower than a bin."""
    return f"coalesce(2 / pi() * atan(5 * {q} * {df} / {f}), 1)"


def between_bins(top: str, below: str, above: str) -> str:
    """SQL: where between its strongest bin and the stronger neighbour a line
    lies, in bins, from the PSD of those bins, as for a Hann window."""
    return (f"(SELECT least(0.5, greatest(0.0, (2 * q.r - 1) / (q.r + 1)))"
            f" * CASE WHEN {above} >= {below} OR {below} IS NULL THEN 1 ELSE -1 END"
            f" FROM (SELECT sqrt(greatest({below}, {above}) / {top}) AS r) AS q)")


# CTEs `chosen`, the file of the File variable with the setting of the mode,
# where its line lies (f_hz), the half width of the mode's window (hw) and
# the bin width of its fine spectrum (df, NULL without one); and `span`, the
# same with the ends of the span around f_hz.
CHOSEN_SQL = f"""
    chosen AS (
        SELECT f.path, f.run, round(f.fs_hz) AS fs, f.levitation, s.name AS mode, s.half_width_hz AS hw,
               {line_centre("f", "s.name", "s.f0_hz")} AS f_hz,
               (SELECT x.df_hz FROM spectra_fine x WHERE x.path = f.path LIMIT 1) AS df
        FROM files f
        JOIN mode_settings s ON s.levitation = f.levitation AND s.name = {FOCUS}
        WHERE f.path IN ({FILE_VARIABLE.paths})
    ),
    span AS (
        SELECT chosen.*, chosen.f_hz - h.hz AS lo, chosen.f_hz + h.hz AS hi
        FROM chosen
        CROSS JOIN LATERAL (SELECT {half_span("chosen.f_hz")} AS hz) AS h
    )
"""
# The bins of CTE `wanted` (path, lo, hi, fine) as rows of CTE `points`
# (path, freq_hz, psd): from lo to hi from the fine spectrum, or where
# `fine` is false the points of the Welch spectrum that reach into lo to hi,
# with the nearest point on each side. A fine bin's frequency is counted from
# its number, so that equal bins of two files are equal numbers.
FINE_BIN = "(round(r.f_hz / r.df_hz) + u.i - 1)"
FINE_PSD = "10 ^ (u.db / 1000.0::float8)"
POINTS_SQL = f"""
    points AS (
        SELECT w.path, {FINE_BIN} * r.df_hz AS freq_hz, {FINE_PSD} AS psd
        FROM wanted w
        JOIN spectra_fine r ON r.path = w.path AND r.hz BETWEEN floor(w.lo) AND floor(w.hi)
        CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)
        WHERE w.fine
          AND u.db IS NOT NULL
          AND {FINE_BIN} * r.df_hz BETWEEN w.lo AND w.hi
        UNION ALL
        SELECT p.path, p.freq_hz, p.psd
        FROM (
            SELECT w.path, w.lo, w.hi, s.freq_hz, s.psd,
                   lag(s.freq_hz) OVER (PARTITION BY w.path ORDER BY s.freq_hz) AS below,
                   lead(s.freq_hz) OVER (PARTITION BY w.path ORDER BY s.freq_hz) AS above
            FROM wanted w
            JOIN spectra_long s ON s.path = w.path
            WHERE NOT w.fine
              AND s.psd > 0
        ) AS p
        WHERE coalesce(p.above, p.freq_hz) >= p.lo
          AND coalesce(p.below, p.freq_hz) <= p.hi
    )
"""


def ring_far(hw: str, df: str) -> str:
    """SQL: how far from the line the ring of the floor reaches, for a
    window of half width `hw` and bins `df` apart."""
    near, far = FLOOR_RING
    return f"greatest({far} * {hw}, {near} * {hw} + {FLOOR_RING_MIN_BINS} * {df})"


def fine_floor(path: str, centre: str, hw: str, df: str) -> str:
    """SQL: the detection noise (V^2/Hz) in the fine spectrum of file `path`
    (bins `df` apart) around a line at `centre` in a window of half width
    `hw`: the median of its bins in the ring (FLOOR_RING, ring_far()) over
    that of noise alone (gamma_median()), which a few lines in the ring
    hardly move; NULL without a whole stretch."""
    near, far = f"{FLOOR_RING[0]} * {hw}", ring_far(hw, df)
    return (f"(SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY {FINE_PSD}) / {gamma_median('min(r.stretches)')}"
            f" FROM spectra_fine r CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)"
            f" WHERE r.path = {path} AND r.stretches > 0"
            f" AND r.hz BETWEEN floor({centre} - {far}) AND floor({centre} + {far})"
            f" AND u.db IS NOT NULL AND abs({FINE_BIN} * r.df_hz - {centre}) BETWEEN {near} AND {far})")


# CTE `noise`: the floor of the chosen file (V^2/Hz): fine_floor(), else the
# mean detection noise near the mode over its chunks (modes.noise_v2_hz);
# computed once, not again for each row it is joined to. `fine`: whether it
# comes from the fine spectrum.
NOISE_SQL = f"""
    noise AS MATERIALIZED (
        SELECT coalesce(x.v2, (SELECT avg(m.noise_v2_hz) FROM modes m WHERE m.path = span.path AND m.mode = span.mode))
                   AS v2,
               x.v2 IS NOT NULL AS fine
        FROM span
        CROSS JOIN LATERAL (SELECT {fine_floor("span.path", "span.f_hz", "span.hw", "span.df")} AS v2) AS x
    )
"""
FLOOR_WORDS = ("the detection noise near the mode: in the fine spectrum the median of its bins "
               f"{FLOOR_RING[0]} to {FLOOR_RING[1]} half widths of the mode's search window away from the line on "
               f"both sides (each side at least {FLOOR_RING_MIN_BINS} bins wide), divided by the median of noise "
               "alone (ln 2 for one stretch), so that noise alone gives its mean; for a file without a whole "
               "stretch of the fine spectrum, the mean over its chunks (modes.noise_v2_hz, the same ring around "
               "f0, the quieter side, which reads 8 % low with the default window and up to 17 % with a narrow one)")
SPAN_WORDS = (f"The span is set by the variable 'Span' (±{100 * MODE_SPAN_SHARE:g} % of the frequency, "
              + ", ".join(f"±{hz:g} Hz" for hz in MODE_SPANS_HZ) + ") around the line: the median "
              f"frequency of the file's chunks in which the line stands {LINE_SNR_DB:g} dB above the median of "
              "its search window; if there are none, that of the newest earlier file of the levitation that has "
              f"some, at most {LINE_CENTRE_HOURS} hours before; else the frequency setting f0.")
FINE_WORDS = ("The fine spectrum of a file (table spectra_fine) is the mean PSD of its whole stretches of "
              "metrics.fine_stretch_s (600 s by default, so bins 1/600 Hz apart) through a Hann window. A file "
              "processed before that table existed has none until it is processed again "
              "(poldq-reprocess); for such a file this panel shows the stored Welch spectrum, whose points are "
              "about half a percent of the frequency apart.")
# The bins of the floor on the spectrum around the mode: a wide grey band.
FLOOR_RING_WORDS = "ring of the floor"
RING_COLOR = "rgba(128, 128, 128, 0.35)"
# What a plot of the page shows without rows.
NO_MODE_IN_FILE = "No file chosen, or the levitation of the chosen file has no such mode"


def mode_spectrum(*, w: int) -> dict:
    near, far = f"{FLOOR_RING[0]} * span.hw", ring_far("span.hw", "span.df")
    query = "WITH " + sql(CHOSEN_SQL) + ",\n" + sql(f"""
        newest AS (
            SELECT f.path, span.lo, span.hi, span.df IS NOT NULL AS fine
            FROM span
            JOIN files f ON f.run = span.run AND round(f.fs_hz) = span.fs
            WHERE $__timeFilter(f.t_start)
              AND CASE WHEN span.df IS NULL THEN NOT EXISTS (SELECT 1 FROM spectra_fine x WHERE x.path = f.path)
                       ELSE EXISTS (SELECT 1 FROM spectra_fine x
                                    WHERE x.path = f.path AND x.df_hz = span.df AND x.stretches > 0) END
            ORDER BY f.t_start DESC
            LIMIT {MODE_FILES}
        ),
        wanted AS (
            SELECT path, lo, hi, df IS NOT NULL AS fine
            FROM span
            UNION
            SELECT path, lo, hi, fine
            FROM newest
        ),
    """) + "\n" + sql(POINTS_SQL) + ",\n" + sql(f"""
        med AS (
            SELECT p.freq_hz, percentile_cont(0.5) WITHIN GROUP (ORDER BY p.psd) AS psd
            FROM newest
            JOIN points p USING (path)
            GROUP BY p.freq_hz
        ),
    """) + "\n" + sql(NOISE_SQL) + "\n" + sql(f"""
        SELECT
            p.freq_hz,
            sqrt(med.psd) AS "median of the time range",
            sqrt(p.psd) AS "this file",
            sqrt(noise.v2) AS "floor",
            sqrt({WING_FLOOR_FACTOR} * noise.v2) AS "{WING_FLOOR_FACTOR} x floor",
            CASE WHEN noise.fine AND span.f_hz - p.freq_hz BETWEEN {near} AND {far}
                 THEN sqrt(noise.v2) END AS "{FLOOR_RING_WORDS}",
            CASE WHEN noise.fine AND p.freq_hz - span.f_hz BETWEEN {near} AND {far}
                 THEN sqrt(noise.v2) END AS "{FLOOR_RING_WORDS} above"
        FROM span
        JOIN points p USING (path)
        LEFT JOIN med USING (freq_hz)
        CROSS JOIN noise
        ORDER BY p.freq_hz
    """)
    markers = "WITH " + sql(CHOSEN_SQL) + ",\n" + sql("""
        wanted AS (
            SELECT path, lo, hi, df IS NOT NULL AS fine
            FROM span
        ),
    """) + "\n" + sql(POINTS_SQL) + ",\n" + sql(f"""
        ends AS (
            SELECT sqrt(min(psd)) AS y
            FROM points
            UNION ALL
            SELECT sqrt(max(psd))
            FROM points
        ),
        marks AS (
            SELECT DISTINCT ON (n) s.f0_hz, right(s.name, 1)::int AS n
            FROM span
            JOIN mode_settings s ON s.levitation = span.levitation
            WHERE s.f0_hz BETWEEN span.lo AND span.hi
              AND s.name ~ '(^|[^0-9.])[1-{len(MODE_COLORS)}]$'
            ORDER BY n, s.name
        )
        SELECT
            m.f0_hz AS freq_hz,
    """) + "\n" + F0_MARKER_COLUMNS + "\n" + sql("""
        FROM marks m
        CROSS JOIN ends e
        ORDER BY m.n, m.f0_hz, e.y
    """)
    floor_ = {"color": fixed(NEUTRAL), "custom.lineStyle": {"fill": "dash", "dash": [4, 4]}}
    ring = {"color": fixed(RING_COLOR), "custom.lineWidth": 8}
    panel = xychart(
        "Spectrum around the mode in this file",
        w=w,
        x="freq_hz",
        x_unit="hertz",
        x_label="frequency",
        y_unit="sci",
        y_label="V/√Hz",
        log_x=False,
        colors={"median of the time range": VERDICT_COLORS["unknown"], "this file": SERIES_COLOR},
        description=(
            "The amplitude spectral density (the square root of the PSD) of the file chosen with the "
            "variable 'File', around the line of the mode chosen with 'Mode', one point per bin. "
            + SPAN_WORDS + " " + FINE_WORDS + " 'median of the time range' (grey, behind) is the median, "
            "per bin, over the files of the same run and sample rate that start in the time range, the "
            f"newest {MODE_FILES} of them at most, of the same kind as the chosen file (a fine spectrum of "
            "whole stretches, or a Welch spectrum). "
            f"'floor' (dashed) is {FLOOR_WORDS}; "
            f"'{WING_FLOOR_FACTOR} x floor' is {WING_FLOOR_FACTOR} times that in power; '{FLOOR_RING_WORDS}' "
            "(wide, grey) marks the bins the floor is taken from, where they lie in the span. Each dashed "
            "vertical line in a colour stands at the f0 of a numbered mode of the file's levitation, in "
            "the colour of the mode on the other plots. In volts: the calibration to metres waits for "
            "the lab's choice of units. Lines of a cooler or of the mains are not marked."
        ),
        query=query,
    )
    panel["targets"].append(target(markers, "table", "B"))
    panel["fieldConfig"]["defaults"]["noValue"] = NO_MODE_IN_FILE
    panel["fieldConfig"]["overrides"] += [
        override("floor", floor_), override(f"{WING_FLOOR_FACTOR} x floor", floor_),
        override(FLOOR_RING_WORDS, ring),
        override(f"{FLOOR_RING_WORDS} above", {**ring, "custom.hideFrom": {"legend": True, "tooltip": False, "viz": False}}),
        *(override(name, {"color": fixed(color), "custom.lineStyle": {"fill": "dash", "dash": [10, 10]},
                          "custom.hideFrom": {"legend": True, "tooltip": False, "viz": False}})
          for name, color in zip(F0_MARKERS, MODE_COLORS))]
    return panel


def force_noise(*, w: int) -> dict:
    # CTE `shifted`: the bins of the span of the chosen file (own) and of the
    # newest files with a whole stretch (in_mean), each with its offset from
    # its own line, where between its bins the strongest of its window lies.
    shifted = "WITH " + sql(CHOSEN_SQL) + ",\n" + sql(f"""
        newest AS (
            SELECT f.path
            FROM span
            JOIN files f ON f.run = span.run AND round(f.fs_hz) = span.fs
            WHERE $__timeFilter(f.t_start)
              AND EXISTS (SELECT 1 FROM spectra_fine x WHERE x.path = f.path AND x.df_hz = span.df AND x.stretches > 0)
            ORDER BY f.t_start DESC
            LIMIT {MODE_FILES}
        ),
        wanted AS (
            SELECT u.path, bool_or(u.own) AS own, bool_or(NOT u.own) AS in_mean
            FROM (
                SELECT path, true AS own
                FROM span
                WHERE df IS NOT NULL
                UNION ALL
                SELECT path, false
                FROM newest
            ) AS u
            GROUP BY u.path
        ),
        centres AS (
            SELECT w.path, w.own, w.in_mean, {line_centre("f", "s.name", "s.f0_hz")} AS f_hz, s.half_width_hz AS hw
            FROM wanted w
            JOIN files f USING (path)
            JOIN mode_settings s ON s.levitation = f.levitation AND s.name = {FOCUS}
        ),
        bins AS (
            SELECT c.path, {FINE_BIN} AS k, {FINE_PSD} AS psd
            FROM centres c
            CROSS JOIN span
            CROSS JOIN LATERAL (SELECT greatest(span.hi - span.f_hz, c.hw) + 1 AS hz) AS reach
            JOIN spectra_fine r ON r.path = c.path
                AND r.hz BETWEEN floor(c.f_hz - reach.hz) AND floor(c.f_hz + reach.hz)
            CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)
            WHERE u.db IS NOT NULL
        ),
        peaks AS (
            SELECT DISTINCT ON (b.path) b.path, b.k
            FROM bins b
            JOIN centres c USING (path)
            CROSS JOIN span
            WHERE abs(b.k * span.df - c.f_hz) <= c.hw
            ORDER BY b.path, b.psd DESC
        ),
        lines AS (
            SELECT n.path, n.k, n.k + {between_bins("n.top", "n.below", "n.above")} AS line
            FROM (
                SELECT p.path, p.k,
                       max(b.psd) FILTER (WHERE b.k = p.k) AS top,
                       max(b.psd) FILTER (WHERE b.k = p.k - 1) AS below,
                       max(b.psd) FILTER (WHERE b.k = p.k + 1) AS above
                FROM peaks p
                JOIN bins b ON b.path = p.path AND abs(b.k - p.k) <= 1
                GROUP BY p.path, p.k
            ) AS n
        ),
        shifted AS (
            SELECT c.own, c.in_mean, b.k - l.k AS j, (b.k - l.line) * span.df AS offset_hz, b.psd
            FROM bins b
            JOIN lines l USING (path)
            JOIN centres c USING (path)
            CROSS JOIN span
            WHERE abs(b.k - l.k) * span.df <= span.hi - span.f_hz
              AND b.k <> l.k
        )""")
    query = shifted + ",\n" + sql(NOISE_SQL) + "\n" + sql(f"""
        SELECT
            x.offset_hz,
            x.psd * x.offset_hz ^ 2 AS "this file",
            CASE WHEN abs(x.j) <= {LINE_NEAR_BINS} THEN x.psd * x.offset_hz ^ 2 END AS "next to the line",
            noise.v2 * x.offset_hz ^ 2 AS "floor x offset^2"
        FROM shifted x
        CROSS JOIN noise
        WHERE x.own
        ORDER BY x.offset_hz
    """)
    mean = shifted + "\n" + sql("""
        SELECT avg(x.offset_hz) AS offset_hz, avg(x.psd * x.offset_hz ^ 2) AS "mean of the time range"
        FROM shifted x
        WHERE x.in_mean
        GROUP BY x.j
        ORDER BY 1
    """)
    panel = xychart(
        "Force noise: spectrum x offset^2",
        w=w,
        x="offset_hz",
        x_unit="hertz",
        x_label="offset from the line",
        y_unit="sci",
        y_label="V^2 Hz",
        log_x=False,
        colors={"mean of the time range": VERDICT_COLORS["unknown"], "this file": SERIES_COLOR,
                "next to the line": VERDICT_COLORS["unknown"]},
        description=(
            "The PSD of the fine spectrum around the line times the square of the offset from the line, "
            "over the span of 'Spectrum around the mode in this file'. The line is the strongest bin of "
            "the mode's window, as in the table below, placed between the bins as there. A mode driven "
            "by a white force has a Lorentzian line, which falls off as 1/offset^2 beside it: where the "
            "force noise dominates this is flat, at a level proportional to the force noise (times "
            "(8π^2 M f m/V)^2 it is the force noise PSD in N^2/Hz); where the detection noise dominates "
            "it rises as 'floor x offset^2' (dashed), and the two meet where the detection noise takes "
            f"over. 'next to the line' (grey): the {LINE_NEAR_BINS} bins on each side of the strongest, "
            "which the line's own shape fills through the Hann window, more when the line moved during "
            "the file: read nothing there. 'mean of the time range' (grey, behind): the mean over the "
            "files of the same run and bin width with at least one whole stretch that start in the time "
            f"range, the newest {MODE_FILES} at most, each at its offset from its own line. Only from the "
            "fine spectrum: a file processed before it existed shows nothing here until it is processed "
            "again. A readout jump or a kick in a file spreads over its whole spectrum and lifts the wings."
        ),
        query=query,
    )
    panel["targets"].append(target(mean, "table", "B"))
    panel["fieldConfig"]["overrides"].append(
        override("floor x offset^2", {"color": fixed(NEUTRAL), "custom.lineStyle": {"fill": "dash", "dash": [4, 4]}}))
    panel["fieldConfig"]["defaults"]["noValue"] = (
        "No fine spectrum of the chosen file: a file processed before it existed gets one when processed again")
    return panel


def mode_spectrogram(*, w: int) -> dict:
    rows = MODE_SPECTROGRAM_ROWS
    query = "WITH " + sql(CHOSEN_SQL) + ",\n" + sql(f"""
        grid AS (
            SELECT span.lo, g.dh, ceil((span.hi - span.lo) / g.dh)::int AS n
            FROM span
            CROSS JOIN LATERAL (
                SELECT CASE WHEN span.df IS NULL THEN (span.hi - span.lo) / {rows}
                            ELSE ceil((span.hi - span.lo) / {rows} / span.df) * span.df END AS dh
            ) AS g
        ),
        range_ AS (
            SELECT extract(epoch FROM $__timeFrom()::timestamptz) AS t0,
                   $__interval_ms / 1000.0 AS s,
                   floor(extract(epoch FROM $__timeTo()::timestamptz - $__timeFrom()::timestamptz)
                         / ($__interval_ms / 1000.0))::int AS n
        ),
        buckets AS (
            SELECT to_timestamp(range_.t0 + b.i * range_.s) AS t0, to_timestamp(range_.t0 + (b.i + 1) * range_.s) AS t1
            FROM range_
            CROSS JOIN generate_series(greatest(0, range_.n - {SPECTROGRAM_BUCKETS}), range_.n - 1) AS b (i)
        ),
        cols AS (
            SELECT bk.t1, x.path
            FROM buckets bk
            LEFT JOIN LATERAL (
                SELECT f.path
                FROM files f
                WHERE f.run IN (${{run:sqlstring}})
                  AND f.t_start < bk.t1
                  AND f.t_end > bk.t0
                ORDER BY f.t_start DESC
                LIMIT 1
            ) AS x ON true
        ),
        shown AS (
            SELECT DISTINCT c.path, EXISTS (SELECT 1 FROM spectra_fine x WHERE x.path = c.path) AS fine
            FROM cols c
            WHERE c.path IS NOT NULL
        ),
        cells AS (
            SELECT r.path, floor(({FINE_BIN} * r.df_hz - grid.lo) / grid.dh) AS g, max(u.db) / 100.0 AS db
            FROM shown s
            CROSS JOIN grid
            JOIN spectra_fine r ON r.path = s.path AND r.hz BETWEEN floor(grid.lo) AND floor(grid.lo + grid.n * grid.dh)
            CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)
            WHERE {FINE_BIN} * r.df_hz >= grid.lo
              AND {FINE_BIN} * r.df_hz < grid.lo + grid.n * grid.dh
            GROUP BY 1, 2
            UNION ALL
            SELECT p.path, e.g, 10 * log10(p.psd)
            FROM (
                SELECT s.path, w.freq_hz, w.psd, lead(w.freq_hz) OVER (PARTITION BY s.path ORDER BY w.freq_hz) AS above
                FROM shown s
                JOIN spectra_long w ON w.path = s.path
                WHERE NOT s.fine
                  AND w.psd > 0
            ) AS p
            CROSS JOIN grid
            CROSS JOIN generate_series(greatest(0, ceil((p.freq_hz - grid.lo) / grid.dh)::int),
                                       least(grid.n, ceil((p.above - grid.lo) / grid.dh)::int) - 1) AS e (g)
        )
        SELECT
            c.t1 AS "time",
            round((grid.lo + rg.g * grid.dh)::numeric, 4)::text AS metric,
            x.db AS psd_db
        FROM cols c
        CROSS JOIN grid
        CROSS JOIN generate_series(0, grid.n - 1) AS rg (g)
        LEFT JOIN cells x ON x.path = c.path AND x.g = rg.g
        ORDER BY 1
    """)
    panel = heatmap(
        "Spectrogram around the mode",
        w=w,
        y_unit="hertz",
        cell_unit="dB",
        value_name="PSD",
        description=(
            "The fine spectrum of each file over the time range, around the line of the chosen mode in "
            "the chosen file and over the same span as 'Spectrum around the mode in this file': PSD in dB "
            "(10 log10 V^2/Hz). Each column is one time bucket and shows the newest file of the chosen "
            "runs that has data in it, so a file longer than a bucket fills several columns and a long "
            f"time range skips files. At most {rows} rows: a wide span shows the strongest bin of each "
            f"group of bins; each label is the lower edge of its row. At most {SPECTROGRAM_BUCKETS} "
            "columns, the newest: a longer range shows its newest part. A file without a fine spectrum "
            "shows its Welch spectrum, each point up to the next. Empty columns are times without a file. "
            + FINE_WORDS.split(". ", 1)[0] + "."
        ),
        query=query,
    )
    panel["fieldConfig"]["defaults"]["noValue"] = NO_MODE_IN_FILE
    return panel


def sci_text(number: str, digits: int = 3) -> str:
    """SQL: a number as text with `digits` digits and its power of ten, so
    that '<' can mark an upper limit and '±' an error."""
    return f"btrim(to_char({number}, '9.{'9' * (digits - 1)}EEEE'))"


def mode_files(*, w: int) -> dict:
    # CTE `power`: the line's power (V^2) where a line is, and from the fine
    # spectrum its standard deviation and the upper limit; e: the line's part
    # of its 5 bins, in floors.
    stretches = f"least(p.stretches, {STRETCHES_COUNTED})"
    counted = f"p.z >= {SIGNIFICANCE_MIN}"
    def kelvin(v2: str, f: str = "p.f_line", digits: int = 3) -> str:
        return sci_text(f"p.modal_mass * (2 * pi() * {f}) ^ 2 * p.conv_per_v ^ 2 * {v2} / {BOLTZMANN}", digits)

    by_chance = f"p.wing_bins * exp({gamma_tail_ln(stretches, f'{WING_FLOOR_FACTOR}::float8')})"
    query = sql(f"""
        WITH f AS (
            SELECT f.path, f.run, f.t_start, f.levitation, s.name AS mode, s.f0_hz, s.half_width_hz AS hw,
                   s.conv_per_v, s.modal_mass, s.q
            FROM files f
            JOIN mode_settings s ON s.levitation = f.levitation AND s.name = {FOCUS}
            WHERE f.t_end >= $__timeFrom()::timestamptz
              AND f.t_start <= $__timeTo()::timestamptz
              AND f.run IN (${{run:sqlstring}})
            ORDER BY f.t_start DESC
            LIMIT {MODE_TABLE_FILES}
        ),
        chunk AS (
            SELECT f.path,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY m.freq_hz) FILTER (WHERE m.snr_db >= {LINE_SNR_DB:g})
                       AS f_hz,
                   avg(m.line_power_v2) AS power_v2,
                   avg(m.noise_v2_hz) AS floor_v2_hz,
                   count(m.line_power_v2) AS chunks
            FROM f
            JOIN modes m ON m.path = f.path AND m.mode = f.mode
            GROUP BY f.path
        ),
        centre AS (
            SELECT c.path, c.f_hz, c.hw,
                   coalesce({fine_floor("c.path", "c.f_hz", "c.hw", "c.df")}, ch.floor_v2_hz) AS floor_v2_hz
            FROM (
                SELECT f.path, {line_centre("f", "f.mode", "f.f0_hz")} AS f_hz, f.hw,
                       (SELECT x.df_hz FROM spectra_fine x WHERE x.path = f.path LIMIT 1) AS df
                FROM f
            ) AS c
            LEFT JOIN chunk ch USING (path)
        ),
        bins AS (
            SELECT c.path, {FINE_BIN} AS k, r.df_hz, r.stretches, {FINE_PSD} AS psd
            FROM centre c
            JOIN spectra_fine r ON r.path = c.path AND r.stretches > 0
                AND r.hz BETWEEN floor(c.f_hz - c.hw) - 1 AND floor(c.f_hz + c.hw) + 1
            CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)
            WHERE u.db IS NOT NULL
        ),
        peak AS (
            SELECT DISTINCT ON (b.path) b.path, b.k
            FROM bins b
            JOIN centre c USING (path)
            WHERE abs(b.k * b.df_hz - c.f_hz) <= c.hw
            ORDER BY b.path, b.psd DESC
        ),
        line AS (
            SELECT
                p.path,
                p.k,
                min(b.df_hz) AS df_hz,
                min(b.stretches) AS stretches,
                sum(b.psd) FILTER (WHERE abs(b.k - p.k) <= 2) AS sum5,
                max(b.psd) FILTER (WHERE b.k = p.k) AS top,
                max(b.psd) FILTER (WHERE b.k = p.k - 1) AS below,
                max(b.psd) FILTER (WHERE b.k = p.k + 1) AS above,
                count(*) FILTER (WHERE abs(b.k * b.df_hz - c.f_hz) <= c.hw) AS searched,
                count(*) FILTER (WHERE abs(b.k - p.k) > {LINE_NEAR_BINS} AND abs(b.k * b.df_hz - c.f_hz) <= c.hw)
                    AS wing_bins,
                count(*) FILTER (WHERE abs(b.k - p.k) > {LINE_NEAR_BINS} AND abs(b.k * b.df_hz - c.f_hz) <= c.hw
                                 AND b.psd > {WING_FLOOR_FACTOR} * c.floor_v2_hz) AS wings
            FROM peak p
            JOIN bins b USING (path)
            JOIN centre c USING (path)
            GROUP BY p.path, p.k
        ),
        measured AS (
            SELECT
                f.path, f.t_start, f.levitation, f.conv_per_v, f.modal_mass, f.q,
                ce.floor_v2_hz AS floor, ce.f_hz AS f_centre, c.chunks, l.stretches, l.wings, l.wing_bins,
                coalesce(l.df_hz, low.df_hz) AS df_hz,
                coalesce((l.k + {between_bins("l.top", "l.below", "l.above")}) * l.df_hz, c.f_hz) AS f_line,
                coalesce(l.sum5, c.power_v2 / low.df_hz) - 5 * ce.floor_v2_hz AS excess,
                {significance("l.top / nullif(ce.floor_v2_hz, 0)", f"least(l.stretches, {STRETCHES_COUNTED})",
                              "l.searched")} AS z
            FROM f
            JOIN centre ce USING (path)
            LEFT JOIN chunk c USING (path)
            LEFT JOIN line l USING (path)
            LEFT JOIN spectra_low low USING (path)
        ),
        power AS (
            SELECT m.*,
                   CASE WHEN m.f_line IS NOT NULL THEN greatest(m.excess, 0) * m.df_hz / s.share END AS v2,
                   sqrt(({LINE_NOISE_STD ** 2:.6f} + {2 * LINE_CROSS:.6f} * e.e) / m.stretches) * m.floor * m.df_hz
                       / s.share AS v2_error,
                   {upper_limit("e.e", "m.stretches")} * m.floor * m.df_hz / s.share AS v2_limit
            FROM measured m
            CROSS JOIN LATERAL (SELECT greatest(m.excess / nullif(m.floor, 0), 0) AS e) AS e
            CROSS JOIN LATERAL (SELECT {line_share("m.df_hz", "m.q", "m.f_line")} AS share) AS s
        )
        SELECT
            {local_time("p.t_start")} AS "start",
            p.path AS file,
            p.levitation,
            CASE
                WHEN p.stretches > 1 THEN p.stretches || ' x ' || round(1 / p.df_hz) || ' s'
                WHEN p.stretches = 1 THEN round(1 / p.df_hz) || ' s'
                WHEN p.chunks > 0 THEN p.chunks || ' chunks of ' || round(1 / p.df_hz) || ' s'
            END AS spectrum,
            CASE WHEN p.z < {SIGNIFICANCE_MIN} THEN NULL ELSE p.f_line END AS "f (Hz)",
            CASE WHEN p.z < {SIGNIFICANCE_MIN} THEN NULL ELSE sqrt(p.v2) END AS "rms (V)",
            CASE WHEN {counted} THEN p.v2_error / nullif(2 * sqrt(p.v2), 0) END AS "± (V)",
            sqrt(p.v2_limit) AS "{UPPER_LIMIT} (V)",
            sqrt(p.floor) AS "floor (V/√Hz)",
            p.z AS significance,
            p.wings AS "N",
            round(({by_chance})::numeric, 1) || ' ± ' || round(({N_SPREAD} * sqrt({by_chance}))::numeric, 1)
                AS "N by chance",
            (SELECT sum(k.n_jumps) FROM chunks k WHERE k.path = p.path) AS jumps,
            coalesce(
                CASE WHEN p.z < {SIGNIFICANCE_MIN} THEN '< ' || {kelvin("p.v2_limit", "p.f_centre")}
                     WHEN {counted} THEN {kelvin("p.v2")} || ' ± ' || {kelvin("p.v2_error", digits=2)}
                     ELSE {kelvin("p.v2")} END,
                CASE WHEN p.conv_per_v IS NULL OR p.modal_mass IS NULL THEN '{NEEDS_CALIBRATION}' END) AS "T (K)"
        FROM power p
        ORDER BY p.t_start DESC
    """)
    link = (f"/d/{DASHBOARDS['mode'][0]}?${{__url_time_range}}&${{run:queryparam}}&${{focus:queryparam}}"
            "&${line:queryparam}&${span:queryparam}&var-clicked=&var-file=${__value.raw}")
    calibration = DASHBOARDS["calibration"][1].split(" - ")[-1]
    return table(
        "The mode in each file",
        query,
        w=w,
        no_value="-",
        description=(
            "Per file of the chosen runs with data in the time range, newest first, at most "
            f"{MODE_TABLE_FILES}: the line of the chosen mode in the file's fine spectrum. Click a file to "
            "show it in the panels above; the rows next to it are the files before and after. "
            "'spectrum': what the numbers come from: the whole stretches of the fine spectrum, or the chunks "
            "(table modes) for a file processed before the fine spectrum existed, until it is processed "
            "again, and for a file shorter than one stretch. "
            "'f (Hz)': the strongest bin of the mode's window (its half width around where the chunks put "
            "the line, as for the span of the plots above), and where between the bins the line lies (from "
            "the bin's neighbours, as for the Hann window); from chunks, the median of those in which the "
            "line stands out. 'rms (V)': the root of the line's mean square P: the PSD of its 5 bins times "
            "the bin width, with the floor's part of those bins taken off, over the share of the line in "
            f"them. That share is that of a Lorentzian of the mode's Q (column q, dashboard {calibration}); "
            "without a Q the 5 bins are taken to hold the whole line, which is right for a line much "
            "narrower than a bin: a ring-down of the amplitude longer than a stretch (96 % for one as long, "
            "84 % for a quarter). '± (V)': its standard deviation from the detection noise in the 5 bins, "
            f"with which a steady line beats. '{UPPER_LIMIT} (V)', for every file: the rms of a line that "
            "would read more than this file's 5 bins in 95 % of the files. "
            f"'floor (V/√Hz)': {FLOOR_WORDS}. 'significance': how unlikely noise alone is to put the strongest "
            "bin of the window so far above the floor, as the standard deviations a normal distribution "
            "goes up with the same chance (a bin of noise alone is the mean of as many exponential draws as "
            "there are stretches). Every bin of the window is a chance, counted as independent: in the "
            "default window, ±0.5 Hz in bins of 1/600 Hz, a line must stand about 2 dB higher than in one "
            f"of 5 bins. Noise alone reaches {SIGNIFICANCE_MIN} in {NOISE_PASSES}. Below "
            f"{SIGNIFICANCE_MIN} (grey) no line stands out: 'f', 'rms' and '±' are '-', and 'T' is its "
            f"{UPPER_LIMIT} ('<'). From chunks there is no significance, error or limit, and '-' where the "
            f"chunks see no line. 'N': the bins of the window, more than {LINE_NEAR_BINS} bins from the line, "
            f"that stand {WING_FLOOR_FACTOR} times above the floor (the wings of a mode driven by force "
            "noise); 'N by chance': how many of them noise alone gives on average, ± how much that scatters "
            f"(about {N_SPREAD:g} times its root: neighbouring bins share their fluctuations; "
            f"{N_BY_CHANCE_WORDS}). 'jumps': the jumps of the readout in the file (chunks.n_jumps; orange "
            "from one): a jump spreads over the whole spectrum of the file and lifts its floor and wings. "
            "'T (K)': the energy in the line as a temperature, M (2πf)^2 (m/V)^2 P / k_B, with its error "
            f"as for 'rms'; it needs m/V and the mass (dashboard {calibration}). The energy of a mode "
            "changes over its ring-down time, so beyond that error one file scatters by about 100 % for a "
            "ring-down longer than the file. The force-noise temperature from the wings, and the errors "
            "that go with it, wait for a trial on real files. Times in Central European time."
        ),
        overrides=[
            override("start", {"custom.width": 250}),
            override("file", {
                "mappings": [{"type": "regex", "options": {
                    "pattern": r"/^.*\/([^/]*)$/", "result": {"text": "$1", "index": 0}}}],
                "links": [{"title": f"Show this file on {MODE_SHORT}", "url": link, "targetBlank": False}]}),
            override("levitation", {"custom.width": 100}),
            override("spectrum", {"custom.width": 150}),
            override("f (Hz)", {"decimals": 5, "custom.width": 100}),
            override("rms (V)", {"unit": "sci", "decimals": 2, "custom.width": 100}),
            override("± (V)", {"unit": "sci", "decimals": 1, "custom.width": 80}),
            override(f"{UPPER_LIMIT} (V)", {"unit": "sci", "decimals": 2, "custom.width": 160}),
            override("floor (V/√Hz)", {"unit": "sci", "decimals": 2, "custom.width": 100}),
            override("significance", {
                "decimals": 1, "custom.width": 105, "color": {"mode": "thresholds"},
                "thresholds": thresholds((VERDICT_COLORS["unknown"], None), (NEUTRAL, SIGNIFICANCE_MIN)),
                "custom.cellOptions": {"type": "color-text"}}),
            override("N", {"decimals": 0, "custom.width": 60}),
            override("N by chance", {"custom.width": 110}),
            override("jumps", {
                "decimals": 0, "custom.width": 70, "color": {"mode": "thresholds"},
                "thresholds": thresholds((NEUTRAL, None), (VERDICT_COLORS["warn"], 1)),
                "custom.cellOptions": {"type": "color-text"}}),
            override("T (K)", {"custom.width": 170}),
        ],
    )


def mode() -> Dashboard:
    # Refreshed as the walls are, whose points lead here.
    d = Dashboard("mode", time_from="now-24h", refresh="1m",
                  variables=[var_run(), var_focus(), var_span(), var_file(), var_clicked(), var_line()])
    annotate_gaps(d)
    d.row(11, mode_spectrum(w=15), force_noise(w=9))
    d.row(10, mode_spectrogram(w=GRID_COLUMNS))
    d.row(10, mode_files(w=GRID_COLUMNS))
    return d


# =============================================================================
# Alert rules
# =============================================================================


def alert_rule(uid: str, title: str, *, query: str, window_s: int, above: float,
               wait: str, no_data: str, on_error: str, severity: str,
               summary: str, description: str) -> dict:
    """One rule: query A gives one number, the rule fires while it is > `above`.

    `query` must return exactly one row with two columns: "time" (now() will
    do) and the number. That is the time_series format with a single point;
    node B takes that point and node C compares it (see the docstring).
    `window_s` is the time range $__timeFilter gets, in seconds before now.
    `wait` is how long the condition must hold before firing.
    """
    expression = {"type": "__expr__", "uid": "__expr__"}
    data = [
        {
            "refId": "A",
            "datasourceUid": DATASOURCE["uid"],
            "relativeTimeRange": {"from": window_s, "to": 0},  # whole seconds
            "model": {**target(query, "time_series"), "intervalMs": 1000, "maxDataPoints": 43200},
        },
        {
            "refId": "B",
            "datasourceUid": "__expr__",
            "relativeTimeRange": {"from": 0, "to": 0},
            "model": {
                "refId": "B",
                "type": "reduce",
                "datasource": expression,
                "expression": "A",
                "reducer": "last",
                "intervalMs": 1000,
                "maxDataPoints": 43200,
            },
        },
        {
            "refId": "C",
            "datasourceUid": "__expr__",
            "relativeTimeRange": {"from": 0, "to": 0},
            "model": {
                "refId": "C",
                "type": "threshold",
                "datasource": expression,
                "expression": "B",
                # Grafana reads only "evaluator". The other keys are what its
                # own export writes, kept so the rule opens cleanly in the UI.
                "conditions": [{
                    "type": "query",
                    "evaluator": {"type": "gt", "params": [above]},
                    "operator": {"type": "and"},
                    "query": {"params": ["C"]},
                    "reducer": {"type": "last", "params": []},
                }],
                "intervalMs": 1000,
                "maxDataPoints": 43200,
            },
        },
    ]
    return {
        "uid": uid,
        "title": title,
        "condition": "C",
        "data": data,
        "noDataState": no_data,
        "execErrState": on_error,
        "for": wait,
        "annotations": {"summary": summary, "description": description},
        # The rule names no contact point on purpose; see the end of the docstring.
        "labels": {**RULE_LABELS, "severity": severity},
        "isPaused": False,
    }


def alert_rules() -> dict:
    overview_title = DASHBOARDS["overview"][1]
    # The thresholds and the window, as the texts give them.
    heartbeat_age = f"{HEARTBEAT_MAX_AGE_S // 60} minutes"
    bad_file_window = f"{BAD_FILE_WINDOW_S // 3600} hours"
    rules = [
        # The number is the age of the newest heartbeat row, the same row the
        # "Worker" tiles show. Two cases are turned into a huge age, so that
        # one threshold covers all three ways the worker can be out of work:
        # no row at all (the subquery is NULL), and ok = false (the worker
        # is alive and its heartbeat is fresh, but the whole pass failed).
        # If the database cannot be reached the worker cannot write either,
        # so an error counts as alerting. The wait, HEARTBEAT_WAIT_S, keeps a
        # database restart from paging anyone; the other two rules keep their
        # last state on errors, so one outage gives one alert, not three.
        # A failed pass is tried again after [worker] scan_interval_s, 5
        # minutes by default. So one failed pass that the next one cures is
        # on the edge of the wait and may or may not be reported.
        alert_rule(
            "poldq-heartbeat",
            "poldq worker stopped or failing",
            window_s=600,  # unused by the query, but Grafana requires from > to
            above=HEARTBEAT_MAX_AGE_S,
            wait=f"{HEARTBEAT_WAIT_S}s",
            no_data="Alerting",
            on_error="Alerting",
            severity="critical",
            summary=f"The poldq worker has not reported for {heartbeat_age}, or its last pass failed.",
            description=(
                f"Table heartbeat has no row newer than {heartbeat_age} (or no row at all, or the "
                "database cannot be queried), or the newest row says that the last pass over "
                "the archive failed as a whole, for example because the archive is not "
                "mounted. New files are not being checked or compressed. The worker's own "
                f"message is in 'Worker status' on dashboard {overview_title}; then check "
                "'systemctl status poldq'."
            ),
            query="""
                SELECT
                    now() AS "time",
                    coalesce((
                        SELECT CASE WHEN ok THEN extract(epoch FROM now() - at) ELSE 1e9 END
                        FROM heartbeat
                        ORDER BY at DESC
                        LIMIT 1
                    ), 1e9)::float8 AS age_s
            """,
        ),
        # The window is on processed_at, the time the worker CHECKED the
        # file, because that is when a bad file becomes known. A window on
        # the time of the data would miss every file that is processed late:
        # a 5 kHz file is 100 minutes long and is normally processed about
        # 20 minutes after it ends, and after an outage the worker stores
        # files whose data is many hours old.
        # Re-processing (`poldq once --all`, a new worker version) gives
        # every file a new processed_at. So that this does not page for the
        # bad files of an old run, only data of the last 7 days counts;
        # unreadable files have no t_end, so their modification time is used.
        # Table files is read directly: verdict 'bad' in view file_timeline
        # is exactly quality 'bad', and the view would sort all files of all
        # runs on every evaluation, once a minute.
        # A file whose FLAC copy failed counts as well, whatever its quality.
        # When the output disk is full or cannot be written to, every copy
        # fails while the files are good and the worker's passes succeed, so
        # no other rule sees it. One count over files and their compression
        # row, so that a bad file whose copy failed is one file, not two.
        # How long it fires: a file that is bad for a reason inside it is
        # checked once, so the rule ends by itself when the window has
        # passed. A file the worker could not read is tried again every hour
        # (RETRY_FAILED_AFTER in src/poldq/worker.py) and gets a new
        # processed_at each time. The window is two hours, so the rule keeps
        # firing until the file can be read, or is 7 days old.
        # A failed copy counts for as long as it is failed, without the
        # window. The worker does not read a file again only to copy it
        # while the output disk is below compression.min_free_bytes
        # (choose_pending in src/poldq/worker.py), so processed_at gets old
        # while the copy is still missing; with the window the rule would go
        # quiet two hours after the last new file, on a disk that is still
        # full. It ends when the copy is made or the data are 7 days old.
        # count(*) always gives one row, so "no rows" cannot happen; if
        # Grafana still reports no data that is not evidence of a bad file,
        # hence OK.
        alert_rule(
            "poldq-bad-file",
            "poldq file bad, unreadable or not copied",
            window_s=BAD_FILE_WINDOW_S,
            above=0,
            wait="0s",
            no_data="OK",
            on_error="KeepLast",
            severity="warning",
            summary=(f"A data file checked in the last {bad_file_window} is bad or unreadable, "
                     "or a FLAC copy failed."),
            description=(
                f"The worker checked a file in the last {bad_file_window} and found it bad or could not "
                "read it, or the FLAC copy of a file could not be written. Only files with "
                "data of the last 7 days count (for a file that could not be read: modified "
                "in the last 7 days). The worker tries a file it could not read again every "
                "hour, so this alert keeps firing until the file can be read, or is 7 days "
                "old. A failed copy counts until the copy is made, or the data are 7 days "
                "old. For a file that is bad for a reason inside it, or of a kind the reader "
                f"does not take, the alert ends by itself after {bad_file_window}. If many copies fail "
                "at once, the output disk is probably full, nearly full or cannot be written "
                "to; while it is nearly full the worker makes no copies, and 'Worker status' "
                "says 'copies paused' at every scan and while the worker is idle. See the "
                "tables 'Failed checks' and "
                f"'Unreadable files' on dashboard {overview_title} and 'Skipped and failed "
                f"compressions' on dashboard {DASHBOARDS['storage'][1]}; set the time range "
                "to 7 days if the file is not listed."
            ),
            query="""
                SELECT
                    now() AS "time",
                    (
                        (SELECT count(*)
                           FROM files f
                           LEFT JOIN compression c USING (path)
                          WHERE f.t_start IS NOT NULL
                            AND f.t_end > now() - interval '7 days'
                            AND (c.status = 'failed'
                                 OR (f.quality = 'bad' AND $__timeFilter(f.processed_at))))
                        + (SELECT count(*) FROM unreadable_files
                            WHERE $__timeFilter(processed_at)
                              AND mtime > now() - interval '7 days')
                    )::float8 AS n_files
            """,
        ),
        # The number is the age of the newest data divided by its limit
        # (NO_NEW_FILE_SQL): the rule fires above 1, where the tile "Newest
        # data" turns red. A ratio rather than the seconds past the limit,
        # because Grafana's alert view and messages show the bare number of
        # node B: 0.3 or 1.2 says how far into its limit the age is, whatever
        # the length of the files, and is never a large negative number.
        # With no file at all both are NULL -> huge number -> fires: "no
        # file has ever arrived" is also "no new file". The worker accepts
        # files stamped up to an hour after its own clock. Such a file makes
        # the age negative and this rule up to an hour late.
        alert_rule(
            "poldq-no-new-file",
            "poldq no new data file",
            window_s=600,  # unused by the query, but Grafana requires from > to
            above=1,
            wait="0s",
            no_data="Alerting",
            on_error="KeepLast",
            severity="critical",
            summary=(f"No new data file: the newest data ended longer ago than its limit, {NO_NEW_FILE_LENGTHS} "
                     "times the usual length of a file plus the usual delay of the worker plus "
                     f"{in_words(NO_NEW_FILE_SLACK_S)} (for example {no_new_file_examples()[0]})."),
            description=(
                "The newest data in the database ended longer ago than its limit, or the database "
                "holds no data at all. The number Grafana gives with this alert is the age of the "
                "newest data divided by its limit: the rule fires above 1, where the tile 'Newest "
                f"data' turns red. First look at the tile 'Worker' on dashboard {overview_title}. The "
                "worker reports every few minutes: if its heartbeat is older than that, or the tile is "
                "yellow or red, start with the worker. A worker that stopped can make this rule fire "
                f"before its own rule, which fires once the heartbeat is {heartbeat_age} old and has stayed "
                f"so for {in_words(HEARTBEAT_WAIT_S)}: about {in_words(HEARTBEAT_MAX_AGE_S + HEARTBEAT_WAIT_S)} "
                "after the worker's last report. An archive that is not mounted, for example, makes every "
                "pass fail. Otherwise check in "
                f"this order. 1: 'files pending' on dashboard {overview_title}. If files are waiting, "
                "the worker is behind or is processing the archive again. 2: the newest run folder "
                "in the archive against archive.runs and archive.ignore_file in the worker's "
                "configuration (/etc/poldq/poldq.toml on NixOS). A folder that is not in scope is "
                "skipped without any message, and the worker still reports a pass that worked. "
                f"3: the DAQ; it may have stopped writing files. {no_new_file_limit_text()} "
                "Processing the newest files again while no data comes in (a new version of the "
                "worker, changed settings) lengthens their delay, and the limit with it, by up to "
                f"{in_words(NO_NEW_FILE_MAX_DELAY_S)}: the alert may then resolve and fire again."
            ),
            query=no_new_file_sql() + "\n" + sql("""
                SELECT
                    now() AS "time",
                    coalesce(age_s / limit_s, 1e9)::float8 AS age_over_limit
                FROM newest_data
            """),
        ),
        # The readout out of lock, as view readout_state infers it from the
        # signal (nothing records the lock), in a file the worker checked in
        # the window: the window and the 7 days of the bad-file rule, for the
        # same reasons. A file is checked once, so the rule ends by itself
        # when the window has passed; processing old data again does not
        # fire it. The number is the count of such files.
        # The files are chosen first and handed to the view as an array of
        # paths, which PostgreSQL pushes into the view (see
        # readout_timeline()); a filter on the view's output would read every
        # chunk ever stored, once a minute. count() always gives one row, so
        # no data is not evidence of anything, hence OK.
        alert_rule(
            "poldq-readout",
            READOUT_ALERT_TITLE,
            window_s=BAD_FILE_WINDOW_S,
            above=0,
            wait="0s",
            no_data="OK",
            on_error="KeepLast",
            severity="warning",
            summary=(f"In a data file checked in the last {bad_file_window}, the SQUID readout is "
                     "out of lock (inferred from the signal) in at least one chunk."),
            description=(
                "No signal records whether the SQUID is locked: view readout_state infers it "
                "from the recorded signal, chunk by chunk. A chunk is out of lock (inferred) "
                f"when the output stood still for {OUT_OF_LOCK_FLAT_S:g} s or longer, when it "
                f"holds {OUT_OF_LOCK_JUMPS} or more jumps, or when the low-frequency bands and "
                f"the pulse-tube lines hold less than {100 * OUT_OF_LOCK_LF_SHARE:g} % of its "
                "variance. This rule counts the files checked in the last "
                f"{bad_file_window} with at least one such chunk. Only files with data of the "
                "last 7 days count, so processing old data again does not fire it; it ends by "
                f"itself {bad_file_window} after the last such file was checked. A file that "
                "ends in zeros (an aborted acquisition) also reads out of lock in its last "
                "chunk. See 'SQUID readout (inferred)' on dashboards "
                f"{DASHBOARDS['modes'][1]} and {overview_title}, and the 'Readout' panels on "
                f"dashboard {DASHBOARDS['signal'][1]}. If the readout did lose lock, check the "
                "SQUID electronics and lock it again."
            ),
            query="""
                SELECT
                    now() AS "time",
                    count(DISTINCT r.path)::float8 AS n_files
                FROM readout_state r
                WHERE r.state = 'out of lock'
                  AND r.path = ANY (ARRAY(
                      SELECT f.path
                      FROM files f
                      WHERE $__timeFilter(f.processed_at)
                        AND f.t_end > now() - interval '7 days'
                  ))
            """,
        ),
    ]
    return {
        "apiVersion": 1,
        "groups": [{
            "orgId": MAIN_ORG_ID,
            "name": RULE_GROUP,
            "folder": FOLDER,
            "interval": "1m",
            "rules": rules,
        }],
    }


# =============================================================================
# Writing the files
# =============================================================================


def outputs() -> dict[Path, bytes]:
    """Every generated file: path -> exact bytes."""
    documents = {DASHBOARD_DIR / f"{d.key}.json": d.json()
                 for d in (overview(), signal(), mode(), timeline(), storage(), modes(), precalibration(),
                           calibration())}
    documents[ALERTING_DIR / "rules.json"] = alert_rules()
    documents[SETTINGS_DIR / "settings.json"] = settings().json()
    # ASCII only and a fixed layout, so the output is the same on every machine.
    return {path: (json.dumps(doc, indent=2, ensure_ascii=True) + "\n").encode("ascii")
            for path, doc in documents.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate the Grafana dashboards and alert rules.")
    ap.add_argument("--check", action="store_true",
                    help="write nothing; exit 1 if the files on disk differ from the generator")
    args = ap.parse_args(argv)

    wanted = outputs()
    # A JSON file the generator does not know would still be provisioned.
    on_disk = {p for d in (DASHBOARD_DIR, ALERTING_DIR, SETTINGS_DIR) for p in d.glob("*.json")}
    strays = sorted(on_disk - set(wanted))

    if args.check:
        stale = [p for p, content in wanted.items()
                 if not p.exists() or p.read_bytes() != content]
        for p in stale:
            print(f"stale: {p.relative_to(HERE.parent)}  (run: python grafana/build.py)",
                  file=sys.stderr)
        for p in strays:
            print(f"not generated by build.py: {p.relative_to(HERE.parent)}  (delete it)",
                  file=sys.stderr)
        if stale or strays:
            return 1
        print(f"{len(wanted)} files up to date")
        return 0

    for p, content in wanted.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        print(f"wrote {p.relative_to(HERE.parent)}")
    for p in strays:
        print(f"warning: {p.relative_to(HERE.parent)} is not generated by build.py; "
              "delete it or it will be provisioned", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
