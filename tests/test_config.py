import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from poldq import config
from poldq.config import BEGINNING, Config, ConfigError, load

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "poldq.example.toml"


def test_example_file_equals_builtin_defaults():
    # The example file documents the defaults. If this fails, one of the two
    # was changed without the other.
    assert config.load(EXAMPLE, env={}) == Config()


def test_no_file_gives_defaults():
    assert config.load(None, env={}) == Config()


def test_file_values_override_defaults(tmp_path):
    path = tmp_path / "poldq.toml"
    path.write_text("""
[archive]
root = "/mnt/x"
runs = ["Run01_2026_April"]
[metrics]
chunk_s = 30
[[metrics.modes]]
name = "only"
f0_hz = 64.1875
half_width_hz = 0.25
""")
    cfg = config.load(path, env={})
    assert cfg.archive.root == "/mnt/x"
    assert cfg.archive.runs == ("Run01_2026_April",)
    assert cfg.metrics.chunk_s == 30.0 and isinstance(cfg.metrics.chunk_s, float)
    # check_snr not given: the default of column mode_settings.check_snr
    assert cfg.metrics.modes == (config.Mode("only", 64.1875, 0.25, False),)
    assert cfg.checks == Config().checks  # untouched sections keep defaults


def test_a_mode_without_a_frequency_is_left_to_detection(tmp_path):
    path = tmp_path / "poldq.toml"
    path.write_text('[[metrics.modes]]\nname = "m"\n[[metrics.modes]]\nname = "n"\nf0_hz = 12\n')
    assert config.load(path, env={}).metrics.modes == (config.Mode("m", None, 0.5, False),
                                                       config.Mode("n", 12.0, 0.5, False))
    modes = [{"name": "m", "f0_hz": None}]
    assert config.load(None, env={"POLDQ_METRICS_MODES": json.dumps(modes)}).metrics.modes == (
        config.Mode("m"),)
    # By default six modes whose frequencies the worker looks for.
    assert Config().metrics.modes == tuple(config.Mode(f"mode{i}") for i in range(1, 7))
    path.write_text('[[metrics.modes]]\nname = "m"\nf0_hz = 41.3125\nconv_per_v = 1e-7\nmodal_mass = 1.0e-6\n'
                    'q = 1000000\n')                                   # a whole number is a float
    assert config.load(path, env={}).metrics.modes == (config.Mode("m", 41.3125, conv_per_v=1e-7,
                                                                   modal_mass=1.0e-6, q=1.0e6),)


def test_detection_band_is_a_list_of_two_numbers(tmp_path):
    path = tmp_path / "poldq.toml"
    path.write_text("[metrics]\ndetect_band_hz = [20, 300.5]\n")
    assert config.load(path, env={}).metrics.detect_band_hz == (20.0, 300.5)
    env = {"POLDQ_METRICS_DETECT_BAND_HZ": "5, 50"}
    assert config.load(None, env=env).metrics.detect_band_hz == (5.0, 50.0)


def test_config_path_from_environment(tmp_path):
    path = tmp_path / "poldq.toml"
    path.write_text('[database]\ndsn = "postgresql:///other"\n')
    assert config.load(None, env={"POLDQ_CONFIG": str(path)}).database.dsn == "postgresql:///other"
    # --config wins over POLDQ_CONFIG
    assert config.load(EXAMPLE, env={"POLDQ_CONFIG": str(path)}).database.dsn == Config().database.dsn


def test_environment_overrides_every_type(tmp_path):
    path = tmp_path / "poldq.toml"
    path.write_text('[database]\ndsn = "from-file"\n')
    modes = [{"name": "m", "f0_hz": 10.0, "half_width_hz": 1, "check_snr": False}]
    cfg = config.load(path, env={
        "POLDQ_DATABASE_DSN": "from-env",                    # text
        "POLDQ_WORKER_JOBS": "7",                            # int
        "POLDQ_METRICS_CHUNK_S": "12.5",                     # float
        "POLDQ_COMPRESSION_ENABLED": "false",                # bool
        "POLDQ_ARCHIVE_RUNS": "Run 1, Run2",                 # list of text
        "POLDQ_METRICS_MODES": json.dumps(modes),            # modes as JSON
    })
    assert cfg.database.dsn == "from-env"
    assert cfg.worker.jobs == 7
    assert cfg.metrics.chunk_s == 12.5
    assert cfg.compression.enabled is False
    assert cfg.archive.runs == ("Run 1", "Run2")
    assert cfg.metrics.modes == (config.Mode("m", 10.0, 1.0, False),)


@pytest.mark.parametrize("text, message", [
    ('[archive]\nrot = "/x"\n', "unknown key"),
    ('[nonsense]\na = 1\n', "unknown section"),
    ('[worker]\njobs = "two"\n', "worker.jobs"),
    ('[worker]\njobs = 0\n', "worker.jobs"),
    ('[worker]\nfile_timeout_s = -1\n', "worker.file_timeout_s must be from 0"),
    ('[worker]\nfile_timeout_s = 86401\n', "worker.file_timeout_s must be from 0"),
    ('[metrics]\nchunk_s = -1\n', "chunk_s"),
    ('[compression]\nmin_free_bytes = -1\n', "min_free_bytes cannot be negative"),
    ('[[metrics.modes]]\nname = "a"\nf0_hz = -1.0\n', "metrics.modes a"),
    ('[[metrics.modes]]\nname = "a"\nf0_hz = nan\n', "metrics.modes a: .* positive and finite"),
    ('[[metrics.modes]]\nname = "a"\nf0_hz = inf\n', "metrics.modes a: .* positive and finite"),
    ('[[metrics.modes]]\nname = "a"\nhalf_width_hz = nan\n', "metrics.modes a: .* positive and finite"),
    ('[[metrics.modes]]\nname = "a"\nhalf_width_hz = inf\n', "metrics.modes a: .* positive and finite"),
    ('[[metrics.modes]]\nname = "mode 4"\n', "'mode 4': .* the website form cannot edit any other"),
    ('[[metrics.modes]]\nname = "a"\nconv_per_v = 0.0\n', "metrics.modes a: conv_per_v, modal_mass and q"),
    ('[[metrics.modes]]\nname = "a"\nmodal_mass = inf\n', "metrics.modes a: conv_per_v, modal_mass and q"),
    ('[[metrics.modes]]\nname = "a"\nq = -1.0\n', "metrics.modes a: conv_per_v, modal_mass and q"),
    ('[[metrics.modes]]\nname = "a"\nq = nan\n', "metrics.modes a: conv_per_v, modal_mass and q"),
    ('[[metrics.modes]]\nname = "a"\nmodal_mass = "heavy"\n', r"metrics.modes\[0\].modal_mass"),
    ('[[metrics.modes]]\nname = "a"\nq = "high"\n', r"metrics.modes\[0\].q"),
    ('[[metrics.modes]]\nname = "a"\ncolour = "red"\n', "metrics.modes"),
    ('[metrics]\ndetect_band_hz = [500.0, 10.0]\n', "detect_band_hz"),
    ('[metrics]\ndetect_band_hz = [10.0]\n', "detect_band_hz"),
    ('[metrics]\ndetect_band_hz = ["low", "high"]\n', r"detect_band_hz\[0\]"),
    ('[metrics]\ndetect_lines = 0\n', "detect_lines"),
    ('[metrics]\nband_edges_hz = [0.5]\n', "band_edges_hz"),
    ('[metrics]\nband_edges_hz = [0.0, 1.0]\n', "band_edges_hz"),
    ('[metrics]\nband_edges_hz = [1.0, 2.0, 2.0]\n', "band_edges_hz"),
    ('[metrics]\nband_edges_hz = [1.0, nan]\n', "band_edges_hz"),
    ('[metrics]\npulse_tube_hz = -1.2\n', "pulse_tube_hz"),
    ('[metrics]\npulse_tube_hz = inf\n', "pulse_tube_hz"),
    ('[metrics]\njump_min_v = 0.0\n', "jump_min_v"),
    ('[metrics]\njump_min_v = 0.51\n', "jump_min_v must be at most 0.5 V"),
    ('[[metrics.modes]]\nname = "a"\nf0_hz = 1.0\nhalf_width_hz = 0.1\n'
     '[[metrics.modes]]\nname = "a"\nf0_hz = 2.0\nhalf_width_hz = 0.1\n', "own non-empty name"),
    ('[archive\n', "cannot read"),
])
def test_bad_files_are_rejected_with_the_key_named(tmp_path, text, message):
    path = tmp_path / "poldq.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=message):
        config.load(path, env={})


def test_jump_min_v_may_be_half_the_cap():
    assert config.load(None, env={"POLDQ_METRICS_JUMP_MIN_V": "0.5"}).metrics.jump_min_v == config.JUMP_CAP_V / 2


def test_mode_names_are_those_the_website_form_can_edit():
    modes = [{"name": name} for name in ("mode4", "Mode_4.b-c", "4")]
    cfg = config.load(None, env={"POLDQ_METRICS_MODES": json.dumps(modes)})
    assert [m.name for m in cfg.metrics.modes] == ["mode4", "Mode_4.b-c", "4"]
    for name in ("mode4\n", "mode4;", "mode'4", "modé4"):
        with pytest.raises(ConfigError, match="website form"):
            config.load(None, env={"POLDQ_METRICS_MODES": json.dumps([{"name": name}])})
    # The same rule as the form's (grafana/build.py), which edits no other name.
    build = (Path(__file__).resolve().parents[1] / "grafana" / "build.py").read_text()
    assert f"/^{config.MODE_NAME.pattern}$/.test(name)" in build


@pytest.mark.parametrize("name, value", [
    ("POLDQ_WORKER_JOBS", "many"),
    ("POLDQ_COMPRESSION_ENABLED", "maybe"),
    ("POLDQ_METRICS_MODES", "not json"),
    ("POLDQ_METRICS_DETECT_BAND_HZ", "10, high"),
])
def test_bad_environment_values_are_rejected(name, value):
    with pytest.raises(ConfigError, match=name):
        config.load(None, env={name: value})


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        config.load(tmp_path / "absent.toml", env={})


def test_config_is_frozen():
    with pytest.raises(Exception):
        Config().worker.jobs = 3


# -- levitations ---------------------------------------------------------------------------------

LEVITATIONS = """
[[metrics.modes]]
name = "a"
f0_hz = 40.0
[[levitations]]
name = "L2"
since = 2030-03-20T12:00:00Z
modes = [{ name = "a", f0_hz = 42.0, conv_per_v = 1e-7, modal_mass = 1e-6, q = 1e6 }, { name = "b" }]
[[levitations]]
name = "L1"
since = "2030-03-10T12:00:00+01:00"
note = "first one"
"""


def test_levitations_follow_the_default_one_in_order_of_time(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(LEVITATIONS)
    cfg = load(path, env={})
    assert [l.name for l in cfg.timeline()] == ["default", "L1", "L2"]
    assert [m.f0_hz for m in cfg.timeline()[0].modes] == [40.0]
    assert [m.q for m in cfg.timeline()[2].modes] == [1e6, None]
    at = lambda text: cfg.levitation_at(datetime.fromisoformat(text)).name
    assert at("2030-03-10T10:59:59+00:00") == "default" and at("2030-03-10T11:00:00+00:00") == "L1"
    assert at("2030-03-20T12:00:00+00:00") == at("2031-01-01T00:00:00+00:00") == "L2"
    assert cfg.levitation_at(None) is None
    assert cfg.with_timeline(cfg.timeline()).timeline() == cfg.timeline()
    assert load(None, env={}).levitations == ()
    # The store's levitations are taken as they are, the default one too.
    stored = cfg.with_timeline((*cfg.timeline()[1:], replace(cfg.timeline()[0], modes=(), filled_at=BEGINNING)))
    assert stored.timeline() == (replace(cfg.timeline()[0], modes=(), filled_at=BEGINNING), *cfg.timeline()[1:])
    assert stored.levitation_at(datetime.fromisoformat("2026-01-01T00:00:00+00:00")).filled_at == BEGINNING


@pytest.mark.parametrize("text, message", [
    ('name = "L1"', "needs name and since"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00Z\ncolour = 1', "unknown: .*colour"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00', "a time with a zone"),
    ('name = "L1"\nsince = "soon"', "since"),
    ('name = "default"\nsince = 2030-03-10T12:00:00Z', "its own name"),
    ('name = "default"\nsince = 1960-01-01T00:00:00Z', "its own name"),
    ('name = "L0"\nsince = 1970-01-01T00:00:00Z', "its own name"),
    ('name = "L0"\nsince = 1969-12-31T23:59:59Z', "after 1970"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00Z\nfilled_at = 2030-03-11T12:00:00Z', "unknown: .*filled_at"),
    ('name = "L 1"\nsince = 2030-03-10T12:00:00Z', "a name may hold only"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00Z\nmodes = [{ name = "a", f0_hz = -1.0 }]', "positive and finite"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00Z\nmodes = [{ name = "a", q = 0.0 }]', "modal_mass and q must be"),
    ('name = "L1"\nsince = 2030-03-10T12:00:00Z\n[[levitations]]\nname = "L2"\nsince = 2030-03-10T13:00:00+01:00',
     "its own name"),
])
def test_wrong_levitations_are_refused(tmp_path, text, message):
    path = tmp_path / "c.toml"
    path.write_text("[[levitations]]\n" + text + "\n")
    with pytest.raises(ConfigError, match=message):
        load(path, env={})
