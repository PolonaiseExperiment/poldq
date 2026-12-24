# poldq

Data-quality monitoring for the POLONAISE experiment. A worker, `poldq`,
reads every raw data file once, makes a lossless FLAC copy of it, and
stores in PostgreSQL what it finds in the samples read back from that copy;
Grafana shows the results on dashboards, in alerts and on a wall display.

```
raw TDMS files ──> poldq ──> PostgreSQL ──> Grafana
  (read-only)        │                      dashboards, alerts, wall display
                     └──> lossless FLAC copies
```

## What it does

- **Checks every file:** readable, a sane time base, no NaN or infinite
  values, not constant, no zeros left at the end, no spikes, the chosen
  mode lines above the noise; and against its run: length, sample rate,
  gaps, overlaps, RMS and ADC step. Verdict: good, warn or bad; unknown
  for a kind of file the reader does not take.
- **Summarises every minute of data:** RMS, peak-to-peak, kurtosis, a
  spectrogram; and per file a spectrum, its lowest 20 Hz at the resolution
  of a minute, the spectrum up to 250 Hz at the resolution of 600 s, and
  its strongest narrow lines.
- **Infers the state of the SQUID readout** from the signal alone, minute
  by minute: in lock, a jump (a step of the flux-locked loop), or out of
  lock (stuck at one value, many jumps, or a signal without its usual
  low-frequency content), with the reason.
- **Measures the low-frequency bands** (by default 0.5 to 15 Hz in
  octaves), where the vibration isolation's resonances lie: the power in
  each band, without the lines of a pulse-tube cooler and of the tracked
  modes, which are measured on their own.
- **Tracks the modes** of the levitated mass (narrow lines in the signal).
  Each minute, for every mode: its frequency, its rms amplitude, the
  detection noise near it, and how far its motion has moved since the
  minute before. With
  a calibration (volts to displacement, modal mass) these give
  - its temperature, T = M (2πf)² ⟨x²⟩ / k_B;
  - the force noise that drives it, S_F = 4 M × the power fed into it, and
    with the quality factor the temperature it keeps the mode at,
    S_F Q / (4 k_B M 2πf). A
    mode with a long ring-down remembers old kicks for hours in its
    temperature, but not in its force noise;
  - the detection noise in displacement; and kicks, marked on the plots.
- **Knows when the mass was levitated anew.** Frequencies and calibrations
  change then. Each levitation has modes of its own, in the configuration or
  on the website; a mode without a frequency gets the strongest line that no
  other mode tracks, and files already measured are measured again.
- **Copies the raw files to FLAC,** losslessly and checked bit for bit,
  with the codec of
  [polonaise_data_pipeline](https://github.com/PolonaiseExperiment/polonaise_data_pipeline).
  Every number above is computed from the copy, read back from the disk
  once it has matched the raw samples bit for bit. A copy that is not kept
  (copies off, a small file, a wrong clock, no room) is made in a scratch
  directory and deleted afterwards. A file processed again whose raw file
  is unchanged is computed from its kept copy alone, without reading the
  archive again.
- **Shows it in Grafana:** eight dashboards (Overview, Signal, Mode,
  Timeline, Storage, Modes, Pre-calibration, Calibration; Mode shows one
  mode at full resolution, reached from a point of a mode on the others)
  and four alert rules (worker
  stopped, bad file, no new data, SQUID readout out of lock as inferred from
  the signal); their alerts also go to Slack if the option
  `services.poldq.slackWebhookFile` names a file with a webhook.
  Times are stored in UTC and shown in Central European time. Where the
  option `services.poldq.grafana.anonymousViewer` is on, anyone who reaches
  Grafana may look without logging in; the mode settings and the levitations
  change, and the logbook is written, only on pages of their own, after a
  login or from a network the machine trusts (the machine itself too, if it
  trusts itself). The logbook's entries show as marks on the plots.
- **Runs as NixOS services** (`services.poldq`): worker, PostgreSQL and
  Grafana, with no need for the internet, and a daily copy of what people
  typed into the forms (`/var/lib/poldq/backup`). Options add a wall
  display (one dashboard full screen on the machine's monitor), a replay of
  old data as if it were being taken now, and synthetic data for demos.

## Layout

| Path | What |
|---|---|
| `src/poldq/` | the worker and the `poldq` command |
| `src/poldq/schema.sql` | tables and views: the contract between the worker and any display |
| `config/poldq.example.toml` | every setting, with its default |
| `grafana/build.py` | writes `grafana/dashboards/`, `grafana/alerting/` and `grafana/settings/`; never edit that JSON by hand |
| `nix/` | package, NixOS module, NixOS VM test, an example machine |
| `tests/` | the tests |

## Try it

Needs Python 3.11 or newer. The TDMS reader and the FLAC codec come from
polonaise_data_pipeline: the worker finds it through
`POLDQ_COMPRESSION_PIPELINE_REPO`, the tests also in `../upstream/`.

```
git clone https://github.com/PolonaiseExperiment/polonaise_data_pipeline ../upstream/polonaise_data_pipeline
export POLDQ_COMPRESSION_PIPELINE_REPO=$PWD/../upstream/polonaise_data_pipeline
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/poldq synth /tmp/demo --files 3 --seconds 120
export POLDQ_METRICS_MODES='[{"name": "mode1", "f0_hz": 41.3125, "conv_per_v": 1e-7, "modal_mass": 1e-6}]'
.venv/bin/poldq file /tmp/demo/Run99_synthetic/TDMS_20260401_100000.tdms --no-compress
```

`poldq synth` writes a small synthetic archive with lines at 41.3125,
64.1875 and 89.5625 Hz; `poldq file` prints everything the worker finds in
one file as JSON lines, without a database. The modes of the default
configuration have no frequency (with a database the worker fills one in),
so only `POLDQ_METRICS_MODES` gives rows of table `modes`. Their
calibration and mass (invented here) are used in the database, where view
`mode_temperature` turns each row into a temperature.

The input: TDMS files in run folders below one root folder, each file with
one float64 channel whose properties `wf_increment` (seconds per sample) and
`wf_start_time` (UTC) give its time base. A file of another kind (several
channels, NI scaling) gets a row in table `files`, but no numbers.

Times are stored in UTC. The dashboards show Central European time
(`DISPLAY_TIMEZONE` in `grafana/build.py`). The file names carry the same
local time, as the experiment's DAQ writes them; `poldq synth` and
`poldq replay` do the same (`DAQ_TIMEZONE` in `src/poldq/synth.py`).

To run the worker itself, give it a database, an archive and a folder for
the copies (`POLDQ_DATABASE_DSN`, `POLDQ_ARCHIVE_ROOT`,
`POLDQ_COMPRESSION_OUTPUT_ROOT`, or a TOML file passed with `--config`),
then `poldq init-db` and `poldq run`. `poldq --help` lists every command.

On NixOS, import the flake's `nixosModules.default`; `nix/example-host.nix`
shows what a machine adds to its configuration.

## Test

```
.venv/bin/python -m pytest -q
.venv/bin/python grafana/build.py --check
.venv/bin/poldq check-sql grafana/dashboards grafana/alerting grafana/settings
nix flake check
```

The tests that need PostgreSQL run only when `POLDQ_TEST_DSN` names a
database made for them (they create tables in it). With PostgreSQL 15 or
newer, for example:

```
initdb -D /tmp/poldq-pg --auth=trust
pg_ctl -D /tmp/poldq-pg -o "-k /tmp/poldq-pg -c listen_addresses=''" -w start
createdb -h /tmp/poldq-pg poldq_test
POLDQ_TEST_DSN="host=/tmp/poldq-pg dbname=poldq_test" .venv/bin/python -m pytest -q
pg_ctl -D /tmp/poldq-pg stop
```

`grafana/build.py --check` fails if the committed dashboards are stale, and
`check-sql` parses every dashboard and alert query with PostgreSQL's own
parser. `nix flake check` builds the package, runs all tests against a
throw-away PostgreSQL, and boots NixOS virtual machines that run the whole
system: worker, database roles, Grafana with its alerts and without
internet, synthetic data, the replay, the wall display.

## Status

Version 0.6.0. Tested with Python 3.14, PostgreSQL 17 and 18,
Grafana 13.3 and NixOS 26.11, and on real experiment data: the FLAC copies
are bit-exact, and amplitudes and temperatures agree with an independent
computation from the raw files. What to know when reading the numbers:

- a temperature is a mean over the time bucket and contains the noise under
  the line, which matters only for a mode close to the detection noise;
- the force noise assumes a mode that rings much longer than a chunk lasts;
  for one that does not it reads a little low, and while a strongly excited
  mode decays it reads high; it is not valid with feedback cooling;
- the readout state is inferred from the signal. Its limits for a flat output
  and for the low-frequency content were checked on the logged readout events
  of one run, the latter while the tracked modes still counted in the total
  (before version 0.4.0); the rule that counts jumps was checked on other
  data, without such a log. The number of jumps is not a rate of resets: two
  jumps less than about 2 ms apart count as one, and a fast, strong
  oscillation can count as thousands.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE). Two libraries it works with are
under the GPL, version 3: the FLAC codec of polonaise_data_pipeline and
pglast.
