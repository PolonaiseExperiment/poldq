# The poldq application, built from ../pyproject.toml with the Python
# packages of nixpkgs. Written for NixOS 26.11 (Python 3.14).
#
# Called from ../flake.nix:
#   pkgs.callPackage ./nix/package.nix { pipelineRepo = <checkout>; }
{
  lib,
  python3Packages,
  fetchPypi,
  postgresql,
  postgresqlTestHook,

  # A checkout of PolonaiseExperiment/polonaise_data_pipeline (flake input
  # `polonaise-data-pipeline`). poldq imports pipeline/flaccodec.py from it at
  # run time; it is not copied into this package.
  pipelineRepo,
}:

let
  # npTDMS reads and writes the TDMS files. nixpkgs does not package it
  # (no attribute containing "tdms" in pkgs/top-level/python-packages.nix on
  # release-26.11, 15 Dec 2026), so it is built here from the source release
  # on PyPI. 1.14.0 is the newest release there on that day (requires
  # Python 3.11 or newer).
  nptdms = python3Packages.buildPythonPackage rec {
    # Lower case on purpose: fetchPypi builds the download URL from pname,
    # and the file on PyPI is nptdms-<version>.tar.gz.
    pname = "nptdms";
    version = "1.14.0";
    pyproject = true;

    src = fetchPypi {
      inherit pname version;
      # sha256 of nptdms-1.14.0.tar.gz as published in PyPI's JSON API
      # (32a24627da13d1c8c323df4fc1e5e001ba56c3da2f358b7b05175e3a6495c32b).
      hash = "sha256-MqJGJ9oT0cjDI99PweXgAbpWw9ovNYt7BRdeOmSVwys=";
    };

    build-system = [ python3Packages.setuptools ];
    dependencies = [ python3Packages.numpy ];

    # npTDMS's own tests need hypothesis, pytest-benchmark and
    # thermocouples_reference. What we use of it (one float64 channel, read
    # and write) is covered by poldq's tests below.
    doCheck = false;
    pythonImportsCheck = [ "nptdms" ];

    meta = {
      description = "NumPy based reader and writer for NI TDMS files";
      homepage = "https://github.com/adamreeve/npTDMS";
      license = lib.licenses.lgpl3Only;
    };
  };
in

python3Packages.buildPythonApplication {
  pname = "poldq";
  version = "0.6.0"; # keep equal to pyproject.toml and src/poldq/__init__.py
  pyproject = true;

  # Only what the build and the tests read, so that editing flake.nix or
  # nix/ does not rebuild the package. If a test starts to read another
  # top-level file or directory, add it here.
  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      # pyproject.toml names both; the build stops without them.
      ../README.md
      ../LICENSE
      ../src
      ../tests
      ../config # tests read config/poldq.example.toml
      ../grafana # tests check the dashboards and run grafana/build.py --check
    ];
  };

  build-system = [ python3Packages.setuptools ];

  # [project] dependencies of pyproject.toml, one for one. The build checks
  # the list against the wheel it has made (pythonRuntimeDepsCheckHook) and
  # stops if one is missing here.
  dependencies = [
    python3Packages.numpy
    python3Packages.scipy
    nptdms
    python3Packages.soundfile # wraps libsndfile, which nixpkgs builds with FLAC
    python3Packages.xxhash
    # psycopg version 3. pyproject.toml asks for "psycopg[binary]"; nixpkgs
    # has no separate binary package, its psycopg already contains the C
    # implementation and the path of libpq.
    python3Packages.psycopg
    # The PostgreSQL parser. `poldq check-sql` checks the dashboard queries
    # with it; the NixOS VM test runs that command on the machine.
    python3Packages.pglast
  ];

  nativeCheckInputs = [
    # The "dev" extra of pyproject.toml: pytest, through its hook.
    python3Packages.pytestCheckHook
    # Not in pyproject.toml: a throw-away PostgreSQL inside the build
    # sandbox, started before the tests and stopped after them. With it the
    # database tests run on every build. Remove these two lines if the
    # hook ever gets in the way: those tests then skip themselves.
    # postgresqlTestSetupPost below can stay; without the hook nothing
    # runs it.
    postgresql
    postgresqlTestHook
  ];

  # tests/conftest.py looks for the codec checkout in this variable.
  preCheck = ''
    export POLDQ_COMPRESSION_PIPELINE_REPO=${pipelineRepo}
  '';

  # postgresqlTestHook runs this once its server is up. It cannot go into
  # preCheck: stdenv runs preCheck BEFORE the hook, when PGHOST, PGUSER and
  # PGDATABASE are not set yet (runHook in pkgs/stdenv/generic/setup.sh).
  postgresqlTestSetupPost = ''
    export POLDQ_TEST_DSN="host=$PGHOST dbname=$PGDATABASE user=$PGUSER"
  '';
  # The hook's user owns that server, as the tests expect: the test of the
  # forms' rights makes a role of its own and takes it.
  postgresqlTestUserOptions = "LOGIN SUPERUSER";

  pythonImportsCheck = [ "poldq" ];

  passthru = {
    # nix/module.nix reads pipelineRepo, so the service runs the same codec
    # checkout the tests above ran against. nptdms is here so that it can be
    # built by itself: nix build .#poldq.nptdms
    inherit nptdms pipelineRepo;
  };

  meta = {
    description = "POLONAISE data quality worker: file metrics, checks, lossless FLAC compression -> PostgreSQL";
    license = lib.licenses.gpl3Plus;
    mainProgram = "poldq";
    platforms = lib.platforms.linux;
  };
}
