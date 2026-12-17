"""Command line: `poldq [--config PATH] COMMAND`."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
import threading
import time
from pathlib import Path

from . import __version__, config
from .store import StoreUnavailable

log = logging.getLogger("poldq")

UTC_FORMATTER = logging.Formatter("%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s: %(message)s",
                                  datefmt="%Y-%m-%dT%H:%M:%S")
UTC_FORMATTER.converter = time.gmtime


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="poldq", description="POLONAISE data quality worker")
    ap.add_argument("--config", metavar="PATH",
                    help="TOML configuration file (default: $POLDQ_CONFIG, else built-in defaults)")
    ap.add_argument("--version", action="version", version=f"poldq {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sub.add_parser("init-db", help="apply schema.sql and add missing modes to mode_settings "
                                   "(safe to run repeatedly)")
    sub.add_parser("run", help="daemon: scan, process, store, heartbeat, sleep")

    p = sub.add_parser("once", help="process what is pending, then exit")
    p.add_argument("--all", action="store_true", dest="reprocess_all",
                   help="re-process every file even if unchanged")

    p = sub.add_parser("file", help="process one file and write its records as JSON lines")
    p.add_argument("path", metavar="PATH")
    p.add_argument("--jsonl", metavar="OUT", default="-", help="output file ('-' = stdout, the default)")
    p.add_argument("--no-compress", action="store_true",
                   help="do not keep a FLAC copy (the checkout of polonaise_data_pipeline is "
                        "still needed: its reader reads the file)")

    p = sub.add_parser("synth", help="write a synthetic archive for tests and demos")
    p.add_argument("outdir", metavar="OUTDIR")
    p.add_argument("--run", default="Run99_synthetic", metavar="NAME", help="run folder name")
    p.add_argument("--files", type=int, default=6, metavar="N")
    p.add_argument("--seconds", type=float, default=60.0, metavar="S", help="length of one file")
    p.add_argument("--fs", type=float, default=5000.0, metavar="HZ", help="sampling rate")
    p.add_argument("--bad", default="", metavar="LIST",
                   help="comma-separated from constant,trailing_zeros,short,pause,spiky")
    p.add_argument("--seed", type=int, default=0, metavar="N")

    p = sub.add_parser("mock", help="write one new synthetic file whose data end now, as the DAQ does")
    p.add_argument("outdir", metavar="OUTDIR")
    p.add_argument("--run", default="RunMock", metavar="NAME", help="run folder name")
    p.add_argument("--minutes", type=float, default=10.0, metavar="M", help="length of the file")
    p.add_argument("--fs", type=float, default=5000.0, metavar="HZ", help="sampling rate")
    p.add_argument("--bad-every", type=int, default=0, metavar="N",
                   help="make every Nth file of the run bad, of one kind after the other (0 = never)")
    p.add_argument("--seed", type=int, default=0, metavar="N")

    p = sub.add_parser("replay", help="write the files of an old run again, with their time moved, "
                                      "each when its moved end has passed (as the DAQ would)")
    p.add_argument("source", metavar="RUN_DIR", help="run folder of old data; only read")
    p.add_argument("outdir", metavar="ARCHIVE_ROOT")
    p.add_argument("--run", required=True, metavar="NAME", help="run folder to write into")
    p.add_argument("--from", dest="t_from", required=True, metavar="TIME",
                   help="start of the old data to replay, ISO 8601 with a zone, e.g. 2030-03-10T06:00:00Z")
    p.add_argument("--hours", type=float, default=24.0, metavar="H", help="how much old data (default 24)")
    p.add_argument("--start", required=True, metavar="TIME",
                   help="the time the data of --from are given, ISO 8601 with a zone")

    sub.add_parser("status", help="print heartbeat age and file counts by verdict")

    # check-sql has its own parser in poldq.sqlcheck; its arguments are passed
    # through untouched (see main), so they are not declared here.
    sub.add_parser("check-sql", add_help=False,
                   help="validate all rawSql in Grafana JSON: [--dsn DSN] [--var NAME=VALUE] PATH...")
    return ap


def _init_db(cfg) -> int:
    from .store import PostgresStore

    store = PostgresStore(cfg.database.dsn)
    try:
        store.init_schema()
        store.seed(cfg.timeline())
    finally:
        store.close()
    log.info("schema applied")
    return 0


def _daemon(cfg, once: bool, reprocess_all: bool = False) -> int:
    from . import worker
    from .store import PostgresStore

    worker.startup_checks(cfg)
    stop = threading.Event()
    # The store's retry pauses end early when we are asked to stop.
    store = PostgresStore(cfg.database.dsn, sleep=stop.wait)
    daemon = worker.Daemon(cfg, store, stop)
    try:
        with worker.stop_on_signals(stop):
            if not once:
                daemon.run_forever()
                return 0
            stored, failed = daemon.run_once(reprocess_all)
            log.info("pass done: %d stored, %d failed", stored, failed)
            # Files of bad quality are a normal result. Only files that could
            # not be processed at all make the pass a failure.
            return 1 if failed else 0
    finally:
        store.close()


def _file(cfg, args) -> int:
    from . import compress, scan, worker
    from .store import JsonlStore

    configured_root = Path(cfg.archive.root).resolve()
    candidate, root = scan.single_file(args.path, cfg.archive.root)
    cfg = dataclasses.replace(
        cfg,
        archive=dataclasses.replace(cfg.archive, root=str(root)),
        compression=dataclasses.replace(
            cfg.compression, enabled=cfg.compression.enabled and not args.no_compress))
    compress.check_scratch_root(configured_root)
    if cfg.compression.enabled:
        try:
            compress.check_output_root(root, cfg.compression.output_root)
        except config.ConfigError:
            if root == configured_root:
                raise
            # The standard message would call a folder archive.root that
            # nobody configured ("/" for a file in /tmp). Say how we got there.
            raise config.ConfigError(
                f"{args.path} is not in a run folder under archive.root ({configured_root}), "
                f"so {root} is taken as its archive, and compression.output_root "
                f"({cfg.compression.output_root}) lies inside that. A FLAC copy is never "
                "written into an archive: use --no-compress, or set "
                "POLDQ_COMPRESSION_OUTPUT_ROOT to a folder elsewhere") from None
    records = worker.process_file(cfg, candidate)
    if args.jsonl == "-":
        JsonlStore(sys.stdout).write_file(records)
    else:
        with open(args.jsonl, "w", encoding="utf-8") as out:
            JsonlStore(out).write_file(records)
    return 0


def _synth(args) -> int:
    from . import synth

    bad = tuple(name.strip() for name in args.bad.split(",") if name.strip())
    try:
        written = synth.write_archive(args.outdir, run=args.run, files=args.files,
                                      seconds=args.seconds, fs=args.fs, bad=bad, seed=args.seed)
    except ValueError as exc:  # arguments that do not fit together
        log.error("%s", exc)
        return 1
    for item in written:
        print(f"{item.kind:<15}{item.path}")
    return 0


def _mock(args) -> int:
    from . import synth

    try:
        item = synth.write_mock(args.outdir, run=args.run, minutes=args.minutes, fs=args.fs,
                                bad_every=args.bad_every, seed=args.seed)
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    print(f"{item.kind:<15}{item.path}")
    return 0


def _replay(args) -> int:
    from datetime import datetime

    from . import replay

    try:
        t_from, start = (datetime.fromisoformat(value) for value in (args.t_from, args.start))
        if t_from.tzinfo is None or start.tzinfo is None:
            raise ValueError("--from and --start need a time zone, e.g. 2030-03-10T06:00:00Z")
        if not 0 < args.hours < 24 * 366:
            raise ValueError("--hours must be positive")
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    try:
        for path in replay.replay(args.source, args.outdir, args.run, t_from, args.hours, start):
            print(path)
    except replay.ReplayError as exc:
        for path in exc.written:
            print(path)
        log.error("%s", exc)
        return 1
    return 0


def _status(cfg) -> int:
    from .store import PostgresStore

    store = PostgresStore(cfg.database.dsn)
    try:
        status = store.status()
    finally:
        store.close()
    if not status["heartbeats"]:
        print("heartbeat: none (the worker has never run)")
    for beat in status["heartbeats"]:
        # The start of this line is read by the NixOS VM test (nix/test.nix).
        failed = "" if beat["ok"] else ", LAST PASS FAILED"
        pending = "unknown" if beat["n_pending"] is None else beat["n_pending"]
        print(f"heartbeat: {beat['worker']} version {beat['version']}, "
              f"{float(beat['age_s']):.0f} s ago{failed}, pending {pending}, {beat['message']}")
    for verdict in ("good", "warn", "bad", "unknown"):
        print(f"files {verdict}: {status['verdicts'].get(verdict, 0)}")
    print(f"files unreadable: {status['unreadable']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args, extra = parser.parse_known_args(argv)
    if args.command == "check-sql":
        from . import sqlcheck

        return sqlcheck.main(extra)
    if extra:
        parser.error("unrecognized arguments: " + " ".join(extra))

    # Log to stderr; stdout is kept for results (`poldq file`, `poldq status`).
    # Times in UTC, as everything the worker writes.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(UTC_FORMATTER)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        if args.command == "synth":
            return _synth(args)
        if args.command == "mock":
            return _mock(args)
        if args.command == "replay":
            return _replay(args)
        cfg = config.load(args.config)
        if args.command == "init-db":
            return _init_db(cfg)
        if args.command == "run":
            return _daemon(cfg, once=False)
        if args.command == "once":
            return _daemon(cfg, once=True, reprocess_all=args.reprocess_all)
        if args.command == "file":
            return _file(cfg, args)
        if args.command == "status":
            return _status(cfg)
    except (config.ConfigError, StoreUnavailable, OSError) as exc:
        # Expected kinds of failure: say what is wrong without a traceback.
        log.error("%s", exc)
        return 1
    except Exception:
        log.exception("%s failed", args.command)
        return 1
    parser.error(f"unknown command {args.command}")


if __name__ == "__main__":
    sys.exit(main())
