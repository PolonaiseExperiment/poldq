import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import SYNTH_MODES_JSON
from poldq import __version__, cli, store, synth
from poldq.config import Compression
from poldq.store import JsonlStore

COMMANDS = {"init-db", "run", "once", "file", "synth", "mock", "replay", "status", "check-sql"}


def test_commands():
    parser = cli._parser()
    (sub,) = [action for action in parser._actions if action.dest == "command"]
    assert set(sub.choices) == COMMANDS
    with pytest.raises(SystemExit):
        parser.parse_known_args(["no-such-command"])


def test_version_and_help(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0 and __version__ in capsys.readouterr().out
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    for command in COMMANDS:
        assert command in text


def test_unknown_arguments_are_an_error(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["status", "--bogus"])
    assert exit_info.value.code == 2
    assert "unrecognized arguments: --bogus" in capsys.readouterr().err


def test_synth(tmp_path, capsys):
    assert cli.main(["synth", str(tmp_path / "a"), "--run", "RunX", "--files", "3", "--seconds", "2",
                     "--fs", "1000", "--bad", "short, spiky", "--seed", "5"]) == 0
    printed = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert [kind for kind, _ in printed] == ["good", "short", "spiky"]
    assert all(Path(path).is_file() and Path(path).parent.name == "RunX" for _, path in printed)
    assert Path(printed[0][1]).stat().st_size > Path(printed[1][1]).stat().st_size

    assert cli.main(["synth", str(tmp_path / "b"), "--bad", "melted"]) == 1     # message, no traceback
    assert not (tmp_path / "b").exists() or not any((tmp_path / "b").rglob("*.tdms"))


def test_mock(tmp_path, capsys):
    before = datetime.now(timezone.utc)
    assert cli.main(["mock", str(tmp_path), "--minutes", "0.05", "--fs", "1000", "--seed", "3"]) == 0
    (kind, path), = [line.split() for line in capsys.readouterr().out.splitlines()]
    path = Path(path)
    assert kind == "good" and path.parent == tmp_path / "RunMock"
    assert abs(path.stat().st_mtime - before.timestamp()) < 30                # data end now

    for minutes in ("0.1", "0.05", "0.02"):                   # starts in different seconds
        assert cli.main(["mock", str(tmp_path), "--run", "RunB", "--minutes", minutes, "--fs", "1000",
                         "--bad-every", "3"]) == 0
    kinds = [line.split()[0] for line in capsys.readouterr().out.splitlines()]
    assert kinds == ["good", "good", "constant"]
    assert len(list((tmp_path / "RunB").iterdir())) == 3

    assert cli.main(["mock", str(tmp_path / "c"), "--minutes", "0"]) == 1   # message, no traceback
    assert not (tmp_path / "c").exists()


def run_cli(*argv, env=None):
    """Run the command line in a fresh process, as a user would."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("POLDQ_")}
    return subprocess.run([sys.executable, "-m", "poldq.cli", *argv], env={**clean, **(env or {})},
                          capture_output=True, text=True, timeout=120)


@pytest.fixture
def one_file(tmp_path, pipeline_repo):
    (f,) = synth.write_archive(tmp_path / "archive", files=1, seconds=20.0)
    env = {"POLDQ_COMPRESSION_PIPELINE_REPO": pipeline_repo,
           "POLDQ_COMPRESSION_OUTPUT_ROOT": str(tmp_path / "compressed"),
           "POLDQ_COMPRESSION_MIN_BYTES": "0",
           "POLDQ_METRICS_CHUNK_S": "10",
           "POLDQ_METRICS_MODES": SYNTH_MODES_JSON}
    return f.path, env


def test_file_to_stdout(one_file, tmp_path):
    path, env = one_file
    result = run_cli("file", str(path), "--jsonl", "-", env=env)
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]     # stdout is only JSON lines
    assert rows[0]["table"] == "files" and rows[0]["row"]["quality"] == "good"
    assert rows[0]["row"]["path"] == f"Run99_synthetic/{path.name}"
    assert {r["table"] for r in rows} == {"files", "checks", "chunks", "modes", "band_power", "spectra", "spectra_low",
                                          "spectra_fine", "spectrogram", "compression", "detected_lines"}
    compression = rows[-1]["row"]
    assert compression["status"] == "done" and compression["exact"] is True and compression["verified"] is True
    assert (tmp_path / "compressed" / compression["flac_path"]).is_file()
    assert rows[0]["row"]["data_xxh64"] == compression["data_xxh64"] is not None
    # omitted --jsonl also means stdout
    again = run_cli("file", str(path), env=env)
    assert again.returncode == 0 and len(again.stdout.splitlines()) == len(rows)


def test_file_no_compress_to_a_file(one_file, tmp_path):
    path, env = one_file
    out = tmp_path / "records.jsonl"
    result = run_cli("file", str(path), "--jsonl", str(out), "--no-compress", env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows[0]["table"] == "files" and rows[0]["row"]["n_samples"] == 100_000
    # No copy is written; the numbers still come from one, made in a scratch directory.
    assert rows[-1]["table"] == "compression"
    compression = rows[-1]["row"]
    assert (compression["status"], compression["reason"], compression["flac_path"], compression["verified"]) == (
        "skipped", "compression.enabled is false", None, True)
    assert not (tmp_path / "compressed").exists()


def test_file_reads_the_config_file(one_file, tmp_path):
    path, env = one_file
    config = tmp_path / "poldq.toml"
    config.write_text('[metrics]\nchunk_s = 5.0\n[compression]\nenabled = false\n')
    del env["POLDQ_METRICS_CHUNK_S"]
    by_flag = run_cli("--config", str(config), "file", str(path), env=env)
    by_env = run_cli("file", str(path), env={**env, "POLDQ_CONFIG": str(config)})
    for result in (by_flag, by_env):
        assert result.returncode == 0, result.stderr
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert [row["table"] for row in rows].count("chunks") == 4
        assert (rows[-1]["table"], rows[-1]["row"]["reason"]) == ("compression", "compression.enabled is false")
    assert not (tmp_path / "compressed").exists()


def test_file_refuses_to_compress_next_to_the_data(one_file, tmp_path):
    path, env = one_file
    env["POLDQ_ARCHIVE_ROOT"] = str(tmp_path / "archive")
    env["POLDQ_COMPRESSION_OUTPUT_ROOT"] = str(tmp_path / "archive" / "flac")
    result = run_cli("file", str(path), env=env)
    assert result.returncode == 1 and result.stdout == ""
    assert "inside archive.root" in result.stderr and "Traceback" not in result.stderr
    assert not (tmp_path / "archive" / "flac").exists()


def test_file_outside_the_archive_explains_why_it_will_not_compress(one_file, tmp_path):
    # archive.root is left at its default here, so the file is "somewhere
    # else" and the folder above its run folder stands in for the archive.
    # (For /tmp/x.tdms that folder is "/", which holds every output root.)
    path, env = one_file
    stand_in_root = (tmp_path / "archive").resolve()
    env["POLDQ_COMPRESSION_OUTPUT_ROOT"] = str(tmp_path / "archive" / "flac")
    result = run_cli("file", str(path), env=env)
    assert result.returncode == 1 and result.stdout == "" and "Traceback" not in result.stderr
    assert "is not in a run folder under archive.root (/data/polonaise)" in result.stderr
    assert f"so {stand_in_root} is taken as its archive" in result.stderr
    assert "--no-compress" in result.stderr
    assert f"archive.root ({stand_in_root})" not in result.stderr     # nobody configured that
    assert not (tmp_path / "archive" / "flac").exists()
    # and the way out that the message names works
    assert run_cli("file", str(path), "--no-compress", env=env).returncode == 0


def test_file_problems(one_file, tmp_path):
    path, env = one_file
    missing = run_cli("file", str(tmp_path / "absent.tdms"), env=env)
    assert missing.returncode == 1 and "absent.tdms" in missing.stderr and "Traceback" not in missing.stderr

    garbage = tmp_path / "archive" / "Run99_synthetic" / "garbage.tdms"
    garbage.write_bytes(b"not tdms")
    unreadable = run_cli("file", str(garbage), env=env)       # a bad file is a result, not a failure
    assert unreadable.returncode == 0
    rows = [json.loads(line) for line in unreadable.stdout.splitlines()]
    assert [r["table"] for r in rows] == ["files", "checks"] and rows[0]["row"]["error"]

    bad_config = run_cli("file", str(path), env={**env, "POLDQ_WORKER_JOBS": "zero"})
    assert bad_config.returncode == 1 and "POLDQ_WORKER_JOBS" in bad_config.stderr


def test_file_without_the_pipeline_checkout_says_how_to_name_it(tmp_path):
    # The TDMS reader is upstream's, so the checkout is needed even with
    # --no-compress. Somebody trying `poldq file` has usually set nothing.
    (f,) = synth.write_archive(tmp_path / "archive", files=1, seconds=2.0)
    nowhere = tmp_path / "no-checkout-here"
    config = tmp_path / "poldq.toml"
    config.write_text(f'[compression]\npipeline_repo = "{nowhere}"\n')
    attempts = [run_cli("file", str(f.path), "--no-compress", env={"POLDQ_COMPRESSION_PIPELINE_REPO": str(nowhere)}),
                run_cli("--config", str(config), "file", str(f.path), "--no-compress")]
    if not Path(Compression().pipeline_repo).exists():
        attempts.append(run_cli("file", str(f.path), "--no-compress"))      # nothing set at all
    for result in attempts:
        assert result.returncode == 1 and result.stdout == ""
        assert "Traceback" not in result.stderr
        assert "flaccodec.py not found" in result.stderr                    # what is missing, and where
        assert "compression.pipeline_repo in the configuration file" in result.stderr
        assert "POLDQ_COMPRESSION_PIPELINE_REPO" in result.stderr
    assert str(nowhere) in attempts[0].stderr and str(nowhere) in attempts[1].stderr


# -- commands that need a database, wired to a stand-in store ---------------------------------

class StandInStore(JsonlStore):
    """Takes the place of PostgresStore: same constructor, records in memory."""

    instances = []
    # What status() answers; the keys are the columns of store.STATUS_HEARTBEAT_SQL.
    heartbeats = [{"worker": "poldq", "version": "0.1.0", "age_s": 12.4, "n_pending": 0,
                   "last_path": None, "message": "idle", "ok": True}]

    def __init__(self, dsn, sleep=None):
        import io

        self.dsn, self.buffer, self.closed, self.schema_applied = dsn, io.StringIO(), False, False
        super().__init__(self.buffer)
        StandInStore.instances.append(self)

    def init_schema(self):
        self.schema_applied = True

    def status(self):
        return {"heartbeats": self.heartbeats, "verdicts": {"good": 5, "bad": 1}, "unreadable": 2}

    def beats(self):
        return [json.loads(line)["row"] for line in self.buffer.getvalue().splitlines()
                if json.loads(line)["table"] == "heartbeat"]

    def close(self):
        self.closed = True

    def stored(self):
        return [json.loads(line)["row"]["path"] for line in self.buffer.getvalue().splitlines()
                if json.loads(line)["table"] == "files"]


@pytest.fixture
def stand_in(monkeypatch, tmp_path, pipeline_repo):
    StandInStore.instances = []
    monkeypatch.setattr(store, "PostgresStore", StandInStore)
    synth.write_archive(tmp_path / "archive", files=2, seconds=4.0)
    for name, value in {"POLDQ_ARCHIVE_ROOT": tmp_path / "archive",
                        "POLDQ_ARCHIVE_SKIP_RECENT_MINUTES": 0,
                        "POLDQ_DATABASE_DSN": "postgresql:///stand-in",
                        "POLDQ_COMPRESSION_PIPELINE_REPO": pipeline_repo,
                        "POLDQ_COMPRESSION_OUTPUT_ROOT": tmp_path / "compressed",
                        "POLDQ_COMPRESSION_MIN_BYTES": 0}.items():
        monkeypatch.setenv(name, str(value))
    return StandInStore


def test_init_db(stand_in):
    from poldq.config import Config

    assert cli.main(["init-db"]) == 0
    (s,) = stand_in.instances
    assert s.dsn == "postgresql:///stand-in" and s.schema_applied and s.closed
    assert s.levitations() == Config().timeline()          # the configured modes are seeded


def test_log_times_are_utc(tmp_path):
    # In a fresh process, with a local time zone that is not UTC.
    result = run_cli("mock", str(tmp_path), "--minutes", "0", env={"TZ": "Europe/Berlin"})
    assert result.returncode == 1
    (line,) = result.stderr.splitlines()
    stamp, rest = line.split(" ", 1)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", stamp)
    assert rest.startswith("ERROR poldq: files must be at least one second long")
    logged = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - logged) < timedelta(minutes=2)


def test_once_and_once_all(stand_in, tmp_path):
    assert cli.main(["once"]) == 0
    (s,) = stand_in.instances
    assert len(s.stored()) == 2 and s.closed
    assert len(list((tmp_path / "compressed").rglob("*.flac"))) == 2

    # a new process knows nothing (the stand-in has no memory), --all is passed through
    assert cli.main(["once", "--all"]) == 0
    assert len(stand_in.instances[1].stored()) == 2


def test_once_exit_code_is_zero_for_bad_files_and_nonzero_for_a_failed_pass(stand_in, tmp_path, monkeypatch):
    garbage = tmp_path / "archive" / "Run99_synthetic" / "TDMS_20200101_000000.tdms"
    garbage.write_bytes(b"garbage")
    os.utime(garbage, (1_600_000_000, 1_600_000_000))
    assert cli.main(["once"]) == 0                              # a bad file is not a failed pass
    assert len(stand_in.instances[0].stored()) == 3
    assert all(beat["ok"] is True for beat in stand_in.instances[0].beats())

    monkeypatch.setenv("POLDQ_ARCHIVE_ROOT", str(tmp_path / "not-mounted"))
    assert cli.main(["once"]) == 1
    (beat,) = stand_in.instances[1].beats()                     # and the heartbeat row says so
    assert beat["ok"] is False and beat["n_pending"] is None
    assert beat["message"].startswith("pass failed: ConfigError: archive.root is not a directory")
    monkeypatch.setenv("POLDQ_ARCHIVE_ROOT", str(tmp_path / "archive"))
    monkeypatch.setenv("POLDQ_COMPRESSION_OUTPUT_ROOT", str(tmp_path / "archive" / "flac"))
    assert cli.main(["once"]) == 1                              # refused before anything is processed
    assert not (tmp_path / "archive" / "flac").exists()


def test_run_stops_cleanly_on_sigterm(stand_in, monkeypatch):
    import signal
    import threading
    import time

    def send():
        while not (stand_in.instances and '"idle;' in stand_in.instances[0].buffer.getvalue()):
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send, daemon=True).start()
    assert cli.main(["run"]) == 0                               # exit code 0 on a clean stop
    (s,) = stand_in.instances
    assert len(s.stored()) == 2 and s.closed
    assert json.loads(s.buffer.getvalue().splitlines()[-1])["row"]["message"] == "stopped"


def test_status(stand_in, capsys):
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "heartbeat: poldq version 0.1.0, 12 s ago, pending 0, idle",
        "files good: 5", "files warn: 0", "files bad: 1", "files unknown: 0", "files unreadable: 2"]


def test_status_says_when_the_last_pass_failed(stand_in, capsys, monkeypatch):
    message = "pass failed: ConfigError: archive.root is not a directory: /data/polonaise"
    monkeypatch.setattr(stand_in, "heartbeats", [{
        "worker": "poldq", "version": "0.1.0", "age_s": 40.0, "n_pending": None,
        "last_path": None, "message": message, "ok": False}])
    assert cli.main(["status"]) == 0                            # the command itself worked
    first = capsys.readouterr().out.splitlines()[0]
    # The line still starts the way the NixOS VM test expects.
    assert first == f"heartbeat: poldq version 0.1.0, 40 s ago, LAST PASS FAILED, pending unknown, {message}"


def test_status_without_a_heartbeat(stand_in, capsys, monkeypatch):
    monkeypatch.setattr(stand_in, "heartbeats", [])
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "heartbeat: none (the worker has never run)"


# -- check-sql ---------------------------------------------------------------------------------

def dashboard(tmp_path, sql):
    path = tmp_path / "dash.json"
    path.write_text(json.dumps({"title": "T", "panels": [{"title": "P", "targets": [{"rawSql": sql}]}]}))
    return str(path)


def test_check_sql_is_passed_through_to_sqlcheck(tmp_path, capsys):
    good = dashboard(tmp_path, "SELECT t_start AS time, rms FROM file_timeline "
                               "WHERE $__timeFilter(t_start) AND run IN (${run:sqlstring})")
    assert cli.main(["check-sql", "--var", "run=Run01", good]) == 0
    assert "1 queries parsed OK, 0 failed" in capsys.readouterr().out

    bad = dashboard(tmp_path, "SELECT * FROM no_such_table")
    assert cli.main(["check-sql", bad]) == 1
    assert "no_such_table" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["check-sql", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "--dsn" in text and "--var" in text                  # sqlcheck's own help
