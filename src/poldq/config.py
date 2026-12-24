"""Configuration: frozen dataclasses loaded from a TOML file.

The defaults below are the single source of truth in code and must stay
identical to ``config/poldq.example.toml`` (tests/test_config.py checks it).

Order of precedence, lowest first:

1. the defaults in this file,
2. the TOML file (``--config``, else the environment variable POLDQ_CONFIG),
3. environment variables ``POLDQ_<SECTION>_<KEY>``, e.g. POLDQ_DATABASE_DSN.

How an environment value is read depends on the type of the default:
text is taken as is, numbers are parsed, booleans are true/false/1/0, lists
are comma-separated, and ``POLDQ_METRICS_MODES`` is a JSON list of objects
with the same keys as a ``[[metrics.modes]]`` table.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone


class ConfigError(Exception):
    """The configuration is wrong. The message says which key and why."""


# The mode names the form on the website can edit: it matches the name with
# /^[A-Za-z0-9_.-]+$/ (grafana/build.py) and edits nothing for any other.
MODE_NAME = re.compile(r"[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Mode:
    """One tracked spectral line: a row of table `mode_settings`.

    The table follows the configuration until somebody edits the row on the
    website (see Store.seed); the defaults here are those of its columns.
    """

    name: str
    # None = not known yet: the line is not tracked, and the worker fills in
    # a detected line (see store.auto_f0).
    f0_hz: float | None = None
    half_width_hz: float = 0.5
    # False = track and plot the line, but a weak line raises no warning.
    check_snr: bool = False
    # Calibration for the mode temperature (view mode_temperature); None =
    # not known, no temperature. conv_per_v turns volts into the mode's
    # coordinate: m/V for a translational mode, rad/V for a rotational one.
    # modal_mass is then in kg, or the moment of inertia in kg m^2. q, the
    # quality factor, turns a force noise into a temperature.
    conv_per_v: float | None = None
    modal_mass: float | None = None
    q: float | None = None


@dataclass(frozen=True)
class Levitation:
    """The time from `since` until the next levitation begins, and the modes
    the magnet has in it: a row of table `levitations` and its modes."""

    name: str
    since: datetime
    note: str | None = None
    modes: tuple[Mode, ...] = ()
    # Kept by the store, not configured: see levitations.filled_at in schema.sql.
    filled_at: datetime | None = None


# The levitation of [[metrics.modes]]: all data before the first one that is
# given. schema.sql creates it under the same name and time.
DEFAULT_LEVITATION = "default"
BEGINNING = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Archive:
    root: str = "/data/polonaise"
    runs: tuple[str, ...] = ()
    ignore_file: str = ""
    patterns: tuple[str, ...] = ("**/*.tdms",)
    skip_recent_minutes: int = 15


@dataclass(frozen=True)
class Database:
    dsn: str = "postgresql:///poldq?host=/run/postgresql"


@dataclass(frozen=True)
class Worker:
    scan_interval_s: int = 300
    jobs: int = 2
    file_timeout_s: int = 1800


# The six modes of a rigid body in a trap: three translations and three
# rotations. The worker looks for their frequencies.
DEFAULT_MODES = tuple(Mode(f"mode{i}") for i in range(1, 7))


# The threshold for a jump of the readout is at most this (volts; see
# metrics.JUMP_SIGMAS), and at least 2 x metrics.jump_min_v.
JUMP_CAP_V = 1.0


@dataclass(frozen=True)
class Metrics:
    chunk_s: float = 60.0
    welch_segment_s: float = 10.0
    spectrum_points: int = 2000
    spectrogram_bands: int = 96
    spectrogram_f_min: float = 1.0
    spectrogram_f_max: float = 2500.0
    detect_lines: int = 10
    detect_band_hz: tuple[float, ...] = (10.0, 500.0)
    detect_window_hz: float = 5.0
    detect_min_snr_db: float = 10.0
    # Low-frequency bands (table band_power), as edges: band i is
    # edges[i] <= f < edges[i + 1].
    band_edges_hz: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0)
    # Frequency of a pulse-tube cooler (Hz). Its lines are left out of the
    # bands and summed in chunks.pt_power_v2. 0 = none.
    pulse_tube_hz: float = 0.0
    # An abrupt step of the output larger than this counts as a jump of the
    # readout (volts; chunks.n_jumps; see metrics.JUMP_LAG_S). At most
    # JUMP_CAP_V / 2: a larger value would change nothing.
    jump_min_v: float = 0.1
    # The spectrum at full resolution (table spectra_fine): from 0 Hz to
    # fine_top_hz, in bins of 1 / fine_stretch_s.
    fine_top_hz: float = 250.0
    fine_stretch_s: float = 600.0
    modes: tuple[Mode, ...] = DEFAULT_MODES


@dataclass(frozen=True)
class Checks:
    max_nonfinite: int = 0
    max_trailing_zeros: int = 100
    min_levels: int = 2
    max_chunk_kurtosis: float = 50.0
    min_mode_snr_db: float = 10.0


@dataclass(frozen=True)
class Compression:
    enabled: bool = True
    output_root: str = "/var/lib/poldq/compressed"
    pipeline_repo: str = "/var/lib/poldq/polonaise_data_pipeline"
    min_bytes: int = 10485760
    min_free_bytes: int = 0


@dataclass(frozen=True)
class Config:
    archive: Archive = Archive()
    database: Database = Database()
    worker: Worker = Worker()
    metrics: Metrics = Metrics()
    checks: Checks = Checks()
    compression: Compression = Compression()
    # The levitations after the default one; from the store (with_timeline)
    # all of them, as they are there.
    levitations: tuple[Levitation, ...] = ()

    def timeline(self) -> tuple[Levitation, ...]:
        """Every levitation, the default one first, in order of time."""
        given = tuple(sorted(self.levitations, key=lambda levitation: levitation.since))
        if given and given[0].name == DEFAULT_LEVITATION:
            return given
        return (Levitation(DEFAULT_LEVITATION, BEGINNING, modes=self.metrics.modes), *given)

    def with_timeline(self, levitations: tuple[Levitation, ...]) -> Config:
        """This configuration with the levitations (and modes) of the store."""
        return dataclasses.replace(self, levitations=tuple(levitations))

    def levitation_at(self, t: datetime | None) -> Levitation | None:
        """The levitation that time t lies in."""
        begun = [l for l in self.timeline() if t is not None and l.since <= t]
        return max(begun, key=lambda levitation: levitation.since, default=None)


def _convert(where: str, value, default):
    """Check a TOML value against the type of the default and return it."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
    elif isinstance(default, int):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif isinstance(default, float):
        # TOML writers often drop the ".0"; accept a whole number.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif isinstance(default, str):
        if isinstance(value, str):
            return value
    elif isinstance(default, tuple):
        if isinstance(value, list):
            # The type of the items is that of the default's (text if empty).
            item = default[0] if default else ""
            return tuple(_convert(f"{where}[{i}]", v, item) for i, v in enumerate(value))
    raise ConfigError(f"{where}: expected {type(default).__name__}, got {value!r}")


def _modes(where: str, value) -> tuple[Mode, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{where}: expected a list of tables")
    modes = []
    for i, item in enumerate(value):
        try:
            mode = Mode(**item)
        except TypeError as exc:
            raise ConfigError(f"{where}[{i}]: {exc}") from exc
        modes.append(Mode(
            name=_convert(f"{where}[{i}].name", mode.name, ""),
            f0_hz=None if mode.f0_hz is None else _convert(f"{where}[{i}].f0_hz", mode.f0_hz, 0.0),
            half_width_hz=_convert(f"{where}[{i}].half_width_hz", mode.half_width_hz, 0.0),
            check_snr=_convert(f"{where}[{i}].check_snr", mode.check_snr, False),
            conv_per_v=None if mode.conv_per_v is None
            else _convert(f"{where}[{i}].conv_per_v", mode.conv_per_v, 0.0),
            modal_mass=None if mode.modal_mass is None
            else _convert(f"{where}[{i}].modal_mass", mode.modal_mass, 0.0),
            q=None if mode.q is None else _convert(f"{where}[{i}].q", mode.q, 0.0),
        ))
    return tuple(modes)


def _levitations(where: str, value) -> tuple[Levitation, ...]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ConfigError(f"{where}: expected a list of tables")
    levitations = []
    for i, item in enumerate(value):
        here = f"{where}[{i}]"
        unknown = set(item) - {"name", "since", "note", "modes"}
        if unknown or not {"name", "since"} <= set(item):
            raise ConfigError(f"{here}: needs name and since, may have note and modes"
                              + (f"; unknown: {sorted(unknown)}" if unknown else ""))
        since = item["since"]
        if isinstance(since, str):
            try:
                since = datetime.fromisoformat(since)
            except ValueError as exc:
                raise ConfigError(f"{here}.since: {exc}") from exc
        if not isinstance(since, datetime) or since.tzinfo is None:
            raise ConfigError(f"{here}.since: expected a time with a zone, e.g. 2030-03-10T12:00:00Z, "
                              f"got {item['since']!r}")
        levitations.append(Levitation(
            name=_convert(f"{here}.name", item["name"], ""), since=since,
            note=None if item.get("note") is None else _convert(f"{here}.note", item["note"], ""),
            modes=_modes(f"{here}.modes", item.get("modes", []))))
    return tuple(levitations)


def _from_env(where: str, raw: str, default):
    """Turn the text of an environment variable into the type of the default."""
    try:
        if isinstance(default, bool):
            word = raw.strip().lower()
            if word in ("1", "true", "yes", "on"):
                return True
            if word in ("0", "false", "no", "off"):
                return False
            raise ValueError("not a boolean")
        if isinstance(default, int):
            return int(raw)
        if isinstance(default, float):
            return float(raw)
        if isinstance(default, tuple):
            item = default[0] if default else ""
            return tuple(_from_env(where, part.strip(), item) for part in raw.split(",") if part.strip())
        return raw
    except ValueError as exc:
        raise ConfigError(f"{where}: cannot read {raw!r} ({exc})") from exc


def _validate_modes(where: str, modes: tuple[Mode, ...]) -> None:
    names = [mode.name for mode in modes]
    if len(set(names)) != len(names) or "" in names:
        raise ConfigError(f"{where}: every mode needs its own non-empty name")
    for mode in modes:
        if not MODE_NAME.fullmatch(mode.name):
            raise ConfigError(f"{where} {mode.name!r}: a name may hold only the letters A-Z and a-z, "
                              "digits, '_', '.' and '-': the website form cannot edit any other")
        # not 0 < x < inf: NaN fails it too (TOML has nan and inf)
        if (mode.f0_hz is not None and not 0 < mode.f0_hz < math.inf) or not 0 < mode.half_width_hz < math.inf:
            raise ConfigError(f"{where} {mode.name}: f0_hz and half_width_hz must be positive and finite")
        if any(v is not None and not 0 < v < math.inf for v in (mode.conv_per_v, mode.modal_mass, mode.q)):
            raise ConfigError(f"{where} {mode.name}: conv_per_v, modal_mass and q must be positive and finite")


def _validate(cfg: Config) -> None:
    """Reject values that would only fail later, far from their cause."""
    m = cfg.metrics
    if not 0 < m.chunk_s < math.inf or not 0 < m.welch_segment_s < math.inf:
        raise ConfigError("metrics.chunk_s and metrics.welch_segment_s must be positive and finite")
    if m.spectrum_points < 1 or m.spectrogram_bands < 1:
        raise ConfigError("metrics.spectrum_points and metrics.spectrogram_bands must be at least 1")
    if not 0 < m.spectrogram_f_min < m.spectrogram_f_max < math.inf:
        raise ConfigError("metrics: need 0 < spectrogram_f_min < spectrogram_f_max")
    timeline = cfg.timeline()
    if (DEFAULT_LEVITATION in {l.name for l in cfg.levitations} or len({l.name for l in timeline}) != len(timeline)
            or len({l.since for l in timeline}) != len(timeline)):
        raise ConfigError(f"levitations: every levitation needs its own name (not {DEFAULT_LEVITATION!r}) and since")
    for levitation in timeline:
        where = "metrics.modes"
        if levitation.name != DEFAULT_LEVITATION:
            where = f"levitation {levitation.name!r}"
            if not MODE_NAME.fullmatch(levitation.name) or levitation.since < BEGINNING:
                raise ConfigError(f"{where}: a name may hold only the letters A-Z and a-z, digits, '_', '.' "
                                  "and '-', and since must be after 1970")
            where += " modes"
        _validate_modes(where, levitation.modes)
    if m.detect_lines < 1 or m.detect_window_hz <= 0:
        raise ConfigError("metrics.detect_lines and metrics.detect_window_hz must be positive")
    if len(m.detect_band_hz) != 2 or not 0 <= m.detect_band_hz[0] < m.detect_band_hz[1]:
        raise ConfigError("metrics.detect_band_hz: need [low, high] with 0 <= low < high")
    edges = m.band_edges_hz
    # not 0 < a < b < inf: NaN fails it too
    if len(edges) < 2 or not all(0 < a < b < math.inf for a, b in zip(edges, edges[1:])):
        raise ConfigError("metrics.band_edges_hz: need at least two edges, positive, finite and increasing")
    if not 0 <= m.pulse_tube_hz < math.inf:
        raise ConfigError("metrics.pulse_tube_hz must be 0 (no pulse tube) or a positive, finite frequency")
    if not 0 < m.jump_min_v < math.inf:
        raise ConfigError("metrics.jump_min_v must be positive and finite")
    if m.jump_min_v > JUMP_CAP_V / 2:
        raise ConfigError(f"metrics.jump_min_v must be at most {JUMP_CAP_V / 2:g} V: a step of more than about "
                          "that always counts as a jump, so a larger value would change nothing")
    if not 0 < m.fine_top_hz < math.inf or not 0 < m.fine_stretch_s < math.inf:
        raise ConfigError("metrics.fine_top_hz and metrics.fine_stretch_s must be positive and finite")
    if cfg.worker.jobs < 1:
        raise ConfigError("worker.jobs must be at least 1")
    if cfg.worker.scan_interval_s < 0 or cfg.archive.skip_recent_minutes < 0:
        raise ConfigError("worker.scan_interval_s and archive.skip_recent_minutes cannot be negative")
    # More than a day is no limit in practice (that is 0), and the worker's
    # wait for its children cannot take a timeout of more than 24 days.
    if not 0 <= cfg.worker.file_timeout_s <= 86400:
        raise ConfigError("worker.file_timeout_s must be from 0 (no limit) to 86400 (one day)")
    if cfg.compression.min_bytes < 0 or cfg.compression.min_free_bytes < 0:
        raise ConfigError("compression.min_bytes and compression.min_free_bytes cannot be negative")


def load(path: str | os.PathLike | None = None, env: dict[str, str] | None = None) -> Config:
    """Load the configuration.

    `path` is the value of --config (may be None). `env` defaults to the
    process environment; tests pass their own dictionary.
    """
    env = os.environ if env is None else env
    path = path or env.get("POLDQ_CONFIG") or None
    data: dict = {}
    if path:
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"cannot read config file {path}: {exc}") from exc

    sections = [f.name for f in dataclasses.fields(Config) if f.name != "levitations"]
    levitations = _levitations("levitations", data.pop("levitations", []))
    unknown = set(data) - set(sections)
    if unknown:
        raise ConfigError(f"unknown section(s) in {path}: {sorted(unknown)}")

    defaults = Config()
    built = {}
    for section in sections:
        default_section = getattr(defaults, section)
        given = data.get(section, {})
        if not isinstance(given, dict):
            raise ConfigError(f"[{section}] must be a table")
        keys = [f.name for f in dataclasses.fields(default_section)]
        unknown = set(given) - set(keys)
        if unknown:
            raise ConfigError(f"unknown key(s) in [{section}]: {sorted(unknown)}")
        values = {}
        for key in keys:
            where = f"{section}.{key}"
            default = getattr(default_section, key)
            is_modes = where == "metrics.modes"
            value = default
            if key in given:
                value = _modes(where, given[key]) if is_modes else _convert(where, given[key], default)
            env_name = f"POLDQ_{section}_{key}".upper()
            if env_name in env:
                if is_modes:
                    try:
                        value = _modes(env_name, json.loads(env[env_name]))
                    except json.JSONDecodeError as exc:
                        raise ConfigError(f"{env_name}: not valid JSON ({exc})") from exc
                else:
                    value = _from_env(env_name, env[env_name], default)
            values[key] = value
        built[section] = type(default_section)(**values)
    cfg = Config(**built, levitations=levitations)
    _validate(cfg)
    return cfg
