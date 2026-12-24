-- poldq database schema (PostgreSQL 15+, no extensions required).
--
-- THIS FILE IS THE CONTRACT between the worker (writes) and the displays
-- (Grafana or anything else), which only read; but Grafana's forms write to
-- the tables levitations, mode_settings and logbook, as far as role
-- poldq_settings may (nix/module.nix). Change it deliberately.
--
-- Rules:
--   * Idempotent: the whole file can be re-run at any time (`poldq init-db`).
--     Tables use IF NOT EXISTS. A column added later needs its own
--     ALTER TABLE ... ADD COLUMN IF NOT EXISTS line, because CREATE TABLE IF
--     NOT EXISTS leaves an existing table as it is. Views are dropped and
--     created again every time (see "Views" below).
--   * The worker only ever writes rows keyed by file `path`; re-processing a
--     file replaces that file's rows. Nothing here depends on processing order.
--   * Anything that compares a file with its neighbours or with its run
--     (gaps, segments, "unusual for this run") is a VIEW, never stored.
--   * All times are timestamptz in UTC.

-- Levitations ----------------------------------------------------------------
-- The magnet settles in another place every time it is levitated anew, and its
-- mode frequencies and their calibration change with it. So these belong to a
-- levitation: the time from `since` until the next levitation begins. Change
-- `since` or add a levitation at any time: the worker processes the files
-- again that now belong to another one.
CREATE TABLE IF NOT EXISTS levitations (
    name        text PRIMARY KEY CHECK (name ~ '^[A-Za-z0-9_.-]+$'),
    since       timestamptz NOT NULL UNIQUE CHECK (isfinite(since)),
    note        text,
    updated_by  text,                        -- 'config', else the Grafana user login
    -- When the worker last gave one of its modes a frequency (store.auto_f0).
    -- A file measured with the modes from before is measured again.
    filled_at   timestamptz,
    -- Every file lies in some levitation: 'default' begins before all data
    -- (config.BEGINNING) and cannot move, every other one is later.
    CONSTRAINT default_first CHECK (CASE name WHEN 'default' THEN since = '1970-01-01 00:00:00+00'
                                    ELSE since > '1970-01-01 00:00:00+00' END)
);
-- What holds for all data as long as no other levitation is given. It comes
-- back if somebody has deleted it.
INSERT INTO levitations (name, since, note, updated_by)
VALUES ('default', '1970-01-01 00:00:00+00', 'all data before the first levitation', 'config')
ON CONFLICT DO NOTHING;

-- One row per raw data file ------------------------------------------------
CREATE TABLE IF NOT EXISTS files (
    path            text PRIMARY KEY,        -- relative to archive root, '/' separators
    run             text NOT NULL,           -- top-level folder, e.g. Run01_2026_April
    name            text NOT NULL,           -- base name, e.g. TDMS_20260401_100000.tdms
    size_bytes      bigint NOT NULL,
    mtime           timestamptz NOT NULL,
    -- acquisition (from TDMS channel properties)
    t_start         timestamptz,             -- wf_start_time
    t_end           timestamptz,             -- t_start + n_samples * wf_increment
    fs_hz           double precision,        -- 1 / wf_increment, rounded to 6 decimals
    n_samples       bigint,
    duration_s      double precision,
    -- whole-file statistics (volts)
    mean            double precision,
    std             double precision,
    rms             double precision,
    min             double precision,
    max             double precision,
    n_levels        integer,                 -- distinct sample values (ADC levels seen)
    adc_step        double precision,        -- smallest gap between levels
    effective_bits  real,                    -- log2((max-min)/adc_step + 1)
    n_nonfinite     bigint,                  -- NaN/Inf count
    trailing_zeros  bigint,                  -- exact zeros at the end (aborted acquisition)
    -- outcome of the per-file (intrinsic) checks; see table `checks`.
    -- 'unknown' = a kind of file the reader does not take (several channels,
    -- NI scaling); it is stored once and not looked at again.
    quality         text NOT NULL DEFAULT 'unknown'
                    CHECK (quality IN ('good', 'warn', 'bad', 'unknown')),
    props           jsonb,                   -- TDMS channel properties, verbatim
    -- Set when the file could not be read or analysed, when its data end in
    -- the future (a clock is wrong), or when twice in a row its worker process
    -- died or the database refused its rows. A file with `error` set is
    -- tried again every hour.
    error           text,
    processed_at    timestamptz NOT NULL DEFAULT now(),
    worker_version  text NOT NULL,
    -- xxh64 of the samples that every number of this file was computed
    -- from: the samples decoded from the file's FLAC copy, which matched
    -- the raw file bit for bit (table compression). NULL when no number
    -- was computed, and in rows stored before 0.3.0.
    data_xxh64      text,
    -- The levitation whose modes were looked for in this file: the one its
    -- start lies in; NULL in a file without a start time. And its filled_at
    -- as it was when the file's modes were read.
    levitation      text REFERENCES levitations (name) ON UPDATE CASCADE ON DELETE SET NULL,
    filled_at       timestamptz,
    -- True if these rows were computed from the file's kept FLAC copy alone,
    -- without reading the raw file again: the file was processed again with
    -- the size and time stored, and its copy decoded to the number of
    -- samples and the data_xxh64 stored. NULL in rows stored before this
    -- column was added.
    from_copy       boolean
);
ALTER TABLE files ADD COLUMN IF NOT EXISTS data_xxh64 text;
ALTER TABLE files ADD COLUMN IF NOT EXISTS levitation text
    REFERENCES levitations (name) ON UPDATE CASCADE ON DELETE SET NULL;
ALTER TABLE files ADD COLUMN IF NOT EXISTS filled_at timestamptz;
ALTER TABLE files ADD COLUMN IF NOT EXISTS from_copy boolean;
CREATE INDEX IF NOT EXISTS files_run_t_start ON files (run, t_start);
CREATE INDEX IF NOT EXISTS files_t_start ON files (t_start);

-- One row per (file, check). quality: good | warn | bad ----------------------
CREATE TABLE IF NOT EXISTS checks (
    path     text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    name     text NOT NULL,                  -- e.g. 'readable', 'not_constant', 'spikes'
    quality  text NOT NULL CHECK (quality IN ('good', 'warn', 'bad')),
    value    double precision,               -- the number that was tested, if any
    detail   text,                           -- human-readable reason
    PRIMARY KEY (path, name)
);

-- Time-resolved metrics: one row per fixed-length chunk of a file -------------
CREATE TABLE IF NOT EXISTS chunks (
    path   text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    t      timestamptz NOT NULL,             -- chunk start
    rms    double precision,                 -- volts, after mean removal
    p2p    double precision,                 -- max - min
    kurtosis double precision,               -- excess kurtosis; spikes/blips push it up
    -- The readout (view readout_state). NULL in rows stored before 0.3.0,
    -- and where the chunk holds NaN or infinity. In a chunk of a few samples
    -- n_jumps is NULL too, and max_step_v in a still shorter one
    -- (metrics.readout).
    min      double precision,               -- volts
    max      double precision,
    -- Largest change over 0.5 ms (at least one sample), volts.
    max_step_v double precision,
    -- Jumps: abrupt steps of the output, within about 0.5 ms, larger than
    -- about metrics.jump_min_v, seen in the third difference of the samples
    -- (metrics.readout): a flux jump, or a reset of the flux-locked loop.
    -- Steps less than about 2 ms apart count as one jump; what stays above
    -- the threshold longer counts once per 3.5 ms, so a readout that resets
    -- all the time, or oscillates fast and strongly, has thousands a minute.
    n_jumps  integer,
    flat_s   double precision,               -- longest run of identical samples, seconds
    -- V^2: the lines of the pulse-tube cooler, metrics.pulse_tube_hz and its
    -- harmonics below the top edge of metrics.band_edges_hz, each measured
    -- as modes.line_power_v2 is. NULL without metrics.pulse_tube_hz.
    pt_power_v2 double precision,
    PRIMARY KEY (path, t)
);
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS min double precision;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS max double precision;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS max_step_v double precision;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS n_jumps integer;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS flat_s double precision;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS pt_power_v2 double precision;
CREATE INDEX IF NOT EXISTS chunks_t ON chunks (t);

-- Tracked spectral lines (the sensor's modes), per chunk ---------------------
CREATE TABLE IF NOT EXISTS modes (
    path     text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    t        timestamptz NOT NULL,           -- chunk start
    mode     text NOT NULL,                  -- name from config, e.g. 'mode1'
    freq_hz  double precision,               -- peak frequency inside the search window
    psd_peak double precision,               -- V^2/Hz at the peak
    snr_db   double precision,               -- peak over median PSD in the window
    -- V^2, mean square of the line: PSD of the peak bin +/- 2 bins times the
    -- bin width (A^2/2 for a sine of amplitude A, wherever it falls between
    -- the bins); includes the noise in those 5 bins. NULL in rows stored
    -- before this column existed.
    line_power_v2 double precision,
    -- V^2/Hz: the detection noise near the mode, the mean PSD of the noise
    -- 2 to 6 half widths below and above f0, estimated from the median of
    -- each side over ln 2, the smaller side (metrics.detection_noise). NULL
    -- in rows stored before 0.4.0.
    noise_v2_hz double precision,
    -- V^2/s: how fast the force on the mode changes its motion, from the step
    -- of the line's complex amplitude since the chunk before, without the
    -- part of the detection noise (so it can be below zero). Proportional to
    -- the force noise (view mode_temperature). NULL in the first chunk of a
    -- file, next to a chunk whose snr_db is below 15 dB (the line may be lost
    -- there), and in rows stored before 0.4.0.
    drive_v2_per_s double precision,
    -- V^2/s: the part of the detection noise in that step, which was taken
    -- off drive_v2_per_s. A median must be taken of the whole step (the sum
    -- of both), and the mean of this part taken off afterwards. NULL where
    -- drive_v2_per_s is.
    step_noise_v2_per_s double precision,
    PRIMARY KEY (path, t, mode)
);
ALTER TABLE modes ADD COLUMN IF NOT EXISTS noise_v2_hz double precision;
ALTER TABLE modes ADD COLUMN IF NOT EXISTS drive_v2_per_s double precision;
ALTER TABLE modes ADD COLUMN IF NOT EXISTS step_noise_v2_per_s double precision;
ALTER TABLE modes ADD COLUMN IF NOT EXISTS line_power_v2 double precision;
CREATE INDEX IF NOT EXISTS modes_t ON modes (t);

-- Power in the low-frequency bands, per chunk ----------------------------------
-- The bands are metrics.band_edges_hz: by default 0.5 to 15 Hz, where the
-- springs of a vibration isolation resonate. The bins of known lines are
-- left out of every band: the pulse-tube lines (chunks.pt_power_v2 holds
-- them) and the tracked modes of the sample (table modes).
CREATE TABLE IF NOT EXISTS band_power (
    path     text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    t        timestamptz NOT NULL,           -- chunk start
    f_lo     double precision NOT NULL,      -- Hz; the band is f_lo <= f < f_hi
    f_hi     double precision NOT NULL,
    -- V^2: the chunk's one-sided PSD summed over the band's bins, times the
    -- bin width. NULL for a band above half the sample rate, and where the
    -- chunk holds NaN or infinity.
    power_v2 double precision,
    PRIMARY KEY (path, t, f_lo)
);
CREATE INDEX IF NOT EXISTS band_power_t ON band_power (t);

-- Whole-file Welch PSD, reduced to a manageable number of points -------------
CREATE TABLE IF NOT EXISTS spectra (
    path     text PRIMARY KEY REFERENCES files (path) ON DELETE CASCADE,
    freq_hz  real[] NOT NULL,                -- bin centres (log-spaced reduction)
    psd      real[] NOT NULL                 -- V^2/Hz, same length as freq_hz
);

-- The low end of the spectrum at the full resolution of a chunk (1/60 Hz):
-- the mean of the file's chunk periodograms, bin by bin from 0 Hz. The springs
-- of a vibration isolation and the lines of a cooler stand side by side there,
-- too close for `spectra`.
CREATE TABLE IF NOT EXISTS spectra_low (
    path     text PRIMARY KEY REFERENCES files (path) ON DELETE CASCADE,
    df_hz    double precision NOT NULL,      -- psd[i] is at (i - 1) * df_hz
    psd      real[] NOT NULL                 -- V^2/Hz
);

-- The spectrum at full resolution, in rows of 1 Hz ---------------------------
-- From 0 Hz to metrics.fine_top_hz: the mean PSD of the file's whole
-- stretches of metrics.fine_stretch_s, each through a Hann window, so the
-- bins are 1/600 Hz apart with the default 600 s; what the dashboard of one
-- mode zooms into. A file shorter than one stretch is padded with zeros to
-- its length: the same bins, wider lines. One-sided, as everywhere; db[i] is
-- round(1000 log10 PSD), PSD in V^2/Hz (hundredths of a decibel), at
-- f_hz + (i - 1) * df_hz, NULL where the PSD is 0. A file stored before this
-- table existed has no rows until it is processed again.
CREATE TABLE IF NOT EXISTS spectra_fine (
    path      text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    hz        integer NOT NULL,                -- the row holds hz <= f < hz + 1
    f_hz      double precision NOT NULL,       -- the frequency of db[1]
    df_hz     double precision NOT NULL,
    stretches integer NOT NULL,                -- averaged; 0 = shorter than one, padded
    db        smallint[] NOT NULL,
    PRIMARY KEY (path, hz)
);

-- Spectrogram: per chunk, PSD in dB on a fixed band grid ---------------------
-- Band edges live in `spectrogram_bands`; psd_db[i] belongs to band i (1-based).
CREATE TABLE IF NOT EXISTS spectrogram (
    path    text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    t       timestamptz NOT NULL,
    psd_db  real[] NOT NULL,                 -- 10*log10(V^2/Hz) per band
    PRIMARY KEY (path, t)
);
CREATE INDEX IF NOT EXISTS spectrogram_t ON spectrogram (t);

CREATE TABLE IF NOT EXISTS spectrogram_bands (
    band   integer PRIMARY KEY,              -- 1-based index into spectrogram.psd_db
    f_lo   real NOT NULL,
    f_hi   real NOT NULL
);

-- Compression service results ------------------------------------------------
CREATE TABLE IF NOT EXISTS compression (
    path            text PRIMARY KEY REFERENCES files (path) ON DELETE CASCADE,
    status          text NOT NULL            -- done | skipped | failed
                    CHECK (status IN ('done', 'skipped', 'failed')),
    reason          text,                    -- why skipped / failed
    encoding        text,                    -- indexed | affine_codes
    bits_per_sample integer,                 -- FLAC container depth (16 / 24)
    flac_bytes      bigint,
    sidecar_bytes   bigint,
    ratio           double precision,        -- size_bytes / (flac_bytes + sidecar_bytes)
    bits_on_disk    double precision,        -- flac_bytes * 8 / n_samples
    exact           boolean,                 -- decoded == original, bit for bit
    data_xxh64      text,                    -- hash of the float64 sample array
    encode_s        double precision,
    flac_path       text,                    -- relative to the compressed output root
    at              timestamptz NOT NULL DEFAULT now(),
    -- From 0.3.0 every number of a file is computed from its FLAC copy:
    -- the copy is read back from the disk and must equal the raw samples
    -- bit for bit. A copy that is not kept (status skipped or failed) is
    -- made in a scratch directory and deleted after the check; it has no
    -- flac_path and no sizes. NULL in rows stored before 0.3.0.
    verified        boolean,                 -- read back from the disk and equal bit for bit
    decode_s        double precision,        -- time to read the copy back
    codec           text                     -- name, version and source hash of the codec
);
ALTER TABLE compression ADD COLUMN IF NOT EXISTS verified boolean;
ALTER TABLE compression ADD COLUMN IF NOT EXISTS decode_s double precision;
ALTER TABLE compression ADD COLUMN IF NOT EXISTS codec text;

-- Strongest narrow lines of each file's whole-file PSD ----------------------
-- At most metrics.detect_lines per file, inside metrics.detect_band_hz; a
-- line stands at least metrics.detect_min_snr_db above the running median.
-- None in a file shorter than twice metrics.welch_segment_s (20 s by
-- default): its PSD averages fewer than three segments, too few to tell a
-- line from noise.
CREATE TABLE IF NOT EXISTS detected_lines (
    path    text NOT NULL REFERENCES files (path) ON DELETE CASCADE,
    rank    integer NOT NULL,                -- 1 = strongest (highest PSD at the peak)
    f_hz    double precision,                -- refined between the bins
    snr_db  double precision,                -- peak over the running median
    PRIMARY KEY (path, rank)
);

-- The modes of each levitation (table `modes`), one row per mode -------------
-- A row belongs to whoever wrote it last (updated_by):
--   'config'  it follows [[metrics.modes]] or [[levitations]] of the
--             configuration, also when that changes;
--   'poldq'   the worker made it or found its frequency ('auto', see below);
--             the configuration still wins where it gives a value;
--   a login   it was edited on the website, and nothing else changes it.
-- The worker reads this table at the start of every pass and after every
-- file it stores; a mode without f0_hz is not tracked. After storing a file
-- the worker gives the 'auto' rows without f0_hz of the file's levitation
-- the strongest detected lines of that file that no other mode tracks, the
-- lowest frequency to the first name. The strongest line need not be a mode:
-- only a mode answers to a drive at its frequency. Such a fill has the files
-- of the levitation measured again (levitations.filled_at); other edits
-- apply to files processed later, the calibration to every file at once.
-- PostgreSQL orders NaN above every number, so "> 0" alone would let NaN
-- (and infinity) in; "< 'Infinity'" keeps both out.
CREATE TABLE IF NOT EXISTS mode_settings (
    levitation    text NOT NULL DEFAULT 'default'
                  REFERENCES levitations (name) ON UPDATE CASCADE ON DELETE CASCADE,
    name          text NOT NULL,             -- mode1 .. modeN
    f0_hz         double precision           -- NULL = not known yet (auto will fill it)
                  CHECK (f0_hz > 0 AND f0_hz < 'Infinity'),
    half_width_hz double precision NOT NULL DEFAULT 0.5
                  CHECK (half_width_hz > 0 AND half_width_hz < 'Infinity'),
    check_snr     boolean NOT NULL DEFAULT false,
    source        text NOT NULL DEFAULT 'auto' CHECK (source IN ('auto', 'manual')),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    updated_by    text,
    -- Calibration (view mode_temperature); NULL = not known. conv_per_v: m/V
    -- (rad/V for a rotational mode); modal_mass: kg (moment of inertia in
    -- kg m^2 for a rotational mode). A rotational mode may also be given in
    -- m/V with the mass of the whole magnet, as if it were a translation:
    -- when the m/V comes from the energy put in by a drive, temperature and
    -- amplitude of the energy are the same. q: the quality factor.
    conv_per_v    double precision CHECK (conv_per_v > 0 AND conv_per_v < 'Infinity'),
    modal_mass    double precision CHECK (modal_mass > 0 AND modal_mass < 'Infinity'),
    q             double precision CHECK (q > 0 AND q < 'Infinity'),
    CONSTRAINT mode_settings_pkey PRIMARY KEY (levitation, name)
);
ALTER TABLE mode_settings ADD COLUMN IF NOT EXISTS conv_per_v double precision
    CHECK (conv_per_v > 0 AND conv_per_v < 'Infinity');
ALTER TABLE mode_settings ADD COLUMN IF NOT EXISTS modal_mass double precision
    CHECK (modal_mass > 0 AND modal_mass < 'Infinity');
ALTER TABLE mode_settings ADD COLUMN IF NOT EXISTS q double precision CHECK (q > 0 AND q < 'Infinity');
-- Before 0.4.0 the table had one row per name, for all data.
ALTER TABLE mode_settings ADD COLUMN IF NOT EXISTS levitation text NOT NULL DEFAULT 'default'
    REFERENCES levitations (name) ON UPDATE CASCADE ON DELETE CASCADE;
DO $$ BEGIN
    IF (SELECT array_length(conkey, 1) FROM pg_constraint
        WHERE conrelid = 'mode_settings'::regclass AND contype = 'p') = 1 THEN
        ALTER TABLE mode_settings DROP CONSTRAINT mode_settings_pkey;
        ALTER TABLE mode_settings ADD CONSTRAINT mode_settings_pkey PRIMARY KEY (levitation, name);
    END IF;
END $$;

-- Worker heartbeat: one row per worker name ----------------------------------
CREATE TABLE IF NOT EXISTS heartbeat (
    worker      text PRIMARY KEY,            -- always 'poldq': one machine runs one worker
    at          timestamptz NOT NULL,        -- written at every scan and after every finished file
    version     text NOT NULL,
    last_path   text,
    n_pending   integer,                     -- files still to process; NULL if not known
    message     text,
    -- false when the last pass failed as a whole (archive not mounted, codec
    -- checkout missing, ...). The worker is then alive and `at` is fresh, but
    -- no file is being processed. Single bad files do not make this false.
    -- The 'stopped' heartbeat keeps the value of the last pass.
    ok          boolean NOT NULL DEFAULT true
);
ALTER TABLE heartbeat ADD COLUMN IF NOT EXISTS ok boolean NOT NULL DEFAULT true;

-- The logbook: what people write about a time on the plots ------------------
-- Written through a form in Grafana, which may add an entry and cross it
-- out, and nothing else: what an entry says is never deleted or changed
-- there, so the logbook keeps what was written and when. Only the owner of
-- the database can delete an entry, by hand.
CREATE TABLE IF NOT EXISTS logbook (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    t           timestamptz NOT NULL CHECK (isfinite(t)),        -- when it happened
    -- NULL: a moment; else the end of a period that began at t.
    t_end       timestamptz CHECK (isfinite(t_end) AND t_end > t),
    -- At most 500 characters, and not only blanks; the form trims what is
    -- typed. The length of the whole text, so that blanks cannot fill it.
    text        text NOT NULL CHECK (length(text) <= 500 AND btrim(text, E' \t\r\n') <> ''),
    -- Who wrote it, as typed into the form; nothing checks it.
    who         text NOT NULL DEFAULT '' CHECK (length(who) <= 40),
    -- The Grafana login the browser sent with the entry; empty for a
    -- visitor who did not log in. Bounded, as the form's role may send
    -- anything here.
    entered_as  text NOT NULL CHECK (length(entered_as) <= 200),
    created_at  timestamptz NOT NULL DEFAULT now(),
    struck_at   timestamptz                  -- when it was crossed out; NULL: it stands
);
CREATE INDEX IF NOT EXISTS logbook_t ON logbook (t);

-- ===========================================================================
-- Views: everything that is relative to neighbours or to the run
-- ===========================================================================
-- All views are dropped and created again on every run of this file.
-- "CREATE OR REPLACE" cannot be used: it refuses a view whose columns have
-- moved, and file_timeline starts with files.*, so one new column in `files`
-- would break it. No CASCADE: if somebody built a view of their own on one of
-- these, this statement fails and says which, instead of deleting it.
-- Read access for role grafana comes back through default privileges.
DROP VIEW IF EXISTS spectra_long, spectrogram_long, livetime_daily,
                    unreadable_files, file_timeline, run_reference, mode_temperature,
                    readout_state;

-- Per-run reference values, over the files of the run that have a start time
-- and whose own quality is good or warn. A warn file (spikes, a weak line)
-- still measures the same signal; a bad one (constant, zeros at the end) does
-- not. Usual length and sample rate: the most common value. Usual RMS and ADC
-- step: the median. n_files is the number of these files.
CREATE VIEW run_reference AS
SELECT run,
       count(*) FILTER (WHERE quality IN ('good', 'warn'))         AS n_files,
       mode() WITHIN GROUP (ORDER BY n_samples)
           FILTER (WHERE quality IN ('good', 'warn'))              AS n_samples_mode,
       mode() WITHIN GROUP (ORDER BY round(fs_hz))
           FILTER (WHERE quality IN ('good', 'warn'))              AS fs_mode,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY rms)
           FILTER (WHERE quality IN ('good', 'warn'))              AS rms_ref,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY adc_step)
           FILTER (WHERE quality IN ('good', 'warn'))              AS adc_step_ref
FROM files
WHERE t_start IS NOT NULL
GROUP BY run;

-- Timeline: gaps, continuous segments, and the run-relative flags used by the
-- upstream compression analysis (DUR!=, FS!=, OVERLAP), plus the final verdict.
-- A new segment starts after a gap longer than 5.0 s, and at a file that
-- starts more than 1.0 s before the data before it ended (flag OVERLAP).
-- A file change usually takes about a second, and some seconds when the
-- recording computer is busy. The gap is counted from the latest end of all
-- files before, so that a short file inside a long one makes no gap.
CREATE VIEW file_timeline AS
WITH g AS (
    SELECT f.*,
           extract(epoch FROM f.t_start - max(f.t_end) OVER w) AS gap_before_s
    FROM files f
    WHERE f.t_start IS NOT NULL
    WINDOW w AS (PARTITION BY f.run ORDER BY f.t_start
                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
), s AS (
    SELECT g.*,
           -- GAP_TOLERANCE_S = 5.0, as in grafana/build.py (a test compares them).
           1 + count(*) FILTER (WHERE g.gap_before_s > 5.0 OR g.gap_before_s < -1.0)
               OVER (PARTITION BY g.run ORDER BY g.t_start) AS segment
    FROM g
), fl AS (
    SELECT s.*,
           array_remove(ARRAY[
               CASE WHEN s.n_samples <> r.n_samples_mode THEN 'DUR!=' END,
               CASE WHEN round(s.fs_hz) <> r.fs_mode THEN 'FS!=' END,
               CASE WHEN s.gap_before_s < -1.0 THEN 'OVERLAP' END,
               CASE WHEN r.rms_ref > 0 AND (s.rms < 0.2 * r.rms_ref OR s.rms > 5 * r.rms_ref)
                    THEN 'RMS_OUTLIER' END,
               CASE WHEN r.adc_step_ref > 0 AND abs(s.adc_step / r.adc_step_ref - 1) > 0.01
                    THEN 'ADC_STEP' END
           ], NULL) AS flags
    FROM s LEFT JOIN run_reference r USING (run)
)
SELECT fl.*,
       CASE
           WHEN fl.quality = 'bad' THEN 'bad'
           WHEN fl.quality = 'warn' OR cardinality(fl.flags) > 0 THEN 'warn'
           ELSE fl.quality
       END AS verdict                        -- good | warn | bad | unknown
FROM fl;

-- Files without a usable start time: they could not be read, or their time
-- base is broken. They are in no timeline, so list them separately. `reason`
-- is files.error if set, else the details of the file's bad checks.
CREATE VIEW unreadable_files AS
SELECT f.path, f.run, f.name, f.size_bytes, f.mtime, f.error, f.processed_at,
       coalesce(f.error,
                (SELECT string_agg(c.name || ': ' || coalesce(c.detail, ''), '; ' ORDER BY c.name)
                 FROM checks c
                 WHERE c.path = f.path AND c.quality = 'bad')) AS reason
FROM files f
WHERE f.t_start IS NULL;

-- Live time per run and UTC day. A file that runs over midnight is split, so
-- a day gets the seconds recorded in it and never more than 24 hours. (With
-- every file counted whole for the day it starts in, a 5 kHz run without
-- pauses reads 23.3 and 25.0 hours in turn: its files are 100 minutes long.)
-- n_files counts each file once, for the day it starts in.
-- generate_series gives the midnights from the one before the file's start
-- to its end, one row per day the file touches.
-- The third argument of date_trunc makes the day a UTC day whatever the
-- session time zone. The step is '24 hours' and not '1 day': a day is added
-- in the session time zone, where it has 23 or 25 hours when the clocks change.
CREATE VIEW livetime_daily AS
WITH piece AS (
    SELECT t.run,
           t.verdict,
           d.day,
           t.t_start >= d.day                                      AS starts_here,
           extract(epoch FROM least(t.t_end, d.day + interval '24 hours')
                            - greatest(t.t_start, d.day))::float8   AS live_s
    FROM file_timeline t
    CROSS JOIN LATERAL generate_series(date_trunc('day', t.t_start, 'UTC'), t.t_end,
                                       interval '24 hours') AS d (day)
    WHERE d.day < t.t_end
)
SELECT run,
       day,
       count(*) FILTER (WHERE starts_here)                     AS n_files,
       sum(live_s)                                             AS live_s,
       sum(live_s) FILTER (WHERE verdict = 'good')             AS good_live_s
FROM piece
GROUP BY run, day;

-- Spectrogram unrolled to (time, band, value) rows for heatmap panels.
CREATE VIEW spectrogram_long AS
SELECT s.path, f.run, s.t, b.band, b.f_lo, b.f_hi, u.psd_db
FROM spectrogram s
JOIN files f USING (path)
CROSS JOIN LATERAL unnest(s.psd_db) WITH ORDINALITY AS u (psd_db, band)
JOIN spectrogram_bands b USING (band);

-- Whole-file PSD unrolled to (path, freq, psd) rows for XY panels.
CREATE VIEW spectra_long AS
SELECT s.path, f.run, f.t_start, u.freq_hz, u.psd
FROM spectra s
JOIN files f USING (path)
CROSS JOIN LATERAL unnest(s.freq_hz, s.psd) AS u (freq_hz, psd);

-- What a mode does, per chunk, in the units of the laboratory. M is the modal
-- mass (moment of inertia for a rotational mode), c = conv_per_v, w = 2 pi
-- times the measured frequency; NULL where the calibration is not known.
--   amp_rms      rms motion (m, or rad): c sqrt(P), P = line_power_v2
--   t_k          temperature (K) by equipartition: the mean energy
--                M w^2 <x^2> is k_B T. The energy of a thermal mode changes
--                over half its ring-down time, hours for Q ~ 1e6, so a chunk
--                gives a noisy value: average over many hours. P includes the
--                noise of 5 bins, so a weak line reads high.
--   force_psd    force noise (one-sided, N^2/Hz; torque for a rotational
--                mode): 4 M times the power the force feeds into the mode,
--                M w^2 c^2 drive_v2_per_s. Every chunk is a new measurement.
--                Average it and take the square root.
--   force_psd_step, force_psd_noise  the whole step (force_psd and the
--                part of the detection noise in it) and that part, in the
--                same units. To leave kicks out: the median of
--                force_psd_step / ln 2, minus the mean of force_psd_noise
--                (the median must come before the noise is taken off).
--   t_k_per_force_psd  Q / (4 k_B M w): times a force_psd, the temperature
--                (K) that force noise keeps the mode at. Equal to t_k when
--                the mode is in equilibrium with what drives it; t_k far
--                above it means energy left from a kick.
--   noise_psd    detection noise near the mode (m^2/Hz): what can be seen of
--                a motion away from the resonance.
CREATE VIEW mode_temperature AS
SELECT m.path, m.t, m.mode, m.freq_hz, m.snr_db, m.line_power_v2, m.drive_v2_per_s,
       sqrt(m.line_power_v2)                                    AS amp_rms_v,
       s.conv_per_v * sqrt(m.line_power_v2)                     AS amp_rms,
       e.j_per_v2 * m.line_power_v2 / 1.380649e-23              AS t_k,
       4 * s.modal_mass * e.j_per_v2 * m.drive_v2_per_s         AS force_psd,
       4 * s.modal_mass * e.j_per_v2 * (m.drive_v2_per_s + m.step_noise_v2_per_s) AS force_psd_step,
       4 * s.modal_mass * e.j_per_v2 * m.step_noise_v2_per_s    AS force_psd_noise,
       s.q / (4 * 1.380649e-23 * s.modal_mass * 2 * pi() * m.freq_hz) AS t_k_per_force_psd,
       s.conv_per_v ^ 2 * m.noise_v2_hz                         AS noise_psd
FROM modes m
JOIN files f USING (path)
LEFT JOIN mode_settings s ON s.levitation = f.levitation AND s.name = m.mode
CROSS JOIN LATERAL (
    SELECT s.modal_mass * (2 * pi() * m.freq_hz) ^ 2 * s.conv_per_v ^ 2 AS j_per_v2
) e;

-- The state of the SQUID readout per chunk, INFERRED from the recorded
-- signal: no lock or reset signal is recorded. The first rule that holds:
--   'no data'      the chunk holds NaN or infinity (chunks.rms is NULL), or
--                  it lies in the zeros at the end of a file, if they last
--                  0.1 s or longer (an aborted acquisition, check
--                  no_trailing_zeros): the zeros are no readout at all.
--                  The chunk in which they begin reads 'no data' if its
--                  flat run fits into its part of them (its flat run is
--                  the zeros) and no other rule below holds; a longer flat
--                  run is a rail and reads 'out of lock'. The last stored
--                  chunk is taken to end with the file, also when the
--                  worker left out a rest shorter than half a chunk.
--   'unknown'      stored before 0.3.0, without the readout columns, or too
--                  few samples to count jumps (n_jumps is NULL: a chunk of
--                  at most three lags of the jump rule, metrics.readout)
--   'out of lock'  - the output stood still for 0.1 s or longer: a working
--                    readout always shows some noise, and an unlocked loop
--                    rails at a constant value;
--                  - or 10 or more jumps in the chunk;
--                  - or the low bands (table band_power) and the pulse-tube
--                    lines together hold less than a tenth of the chunk's
--                    variance without its tracked modes, which can swing far
--                    above everything else (lf_share). A working readout of a sensor in a
--                    cryostat sees the vibration of the cryostat, 0.5 to 15
--                    Hz with the default bands, and it dominates the signal;
--                    a readout that does not measure flux (loop open, out of
--                    range, switched off) shows noise without it.
--   'jump'         1 to 9 jumps: a flux jump or a reset of the loop. The
--                  step leaks into the spectrum, so the chunk's line powers
--                  (table modes) read high.
--   'in lock'      none of these
-- t_end is the start of the file's next chunk, or the end of the file.
-- reason says which rule decided, for every state but 'in lock'.
CREATE VIEW readout_state AS
SELECT c.path, f.run, c.t,
       coalesce(nxt.t, f.t_end) AS t_end,
       CASE
           WHEN c.rms IS NULL OR c.t >= zeros.t THEN 'no data'
           WHEN c.n_jumps IS NULL OR c.flat_s IS NULL THEN 'unknown'
           WHEN (c.flat_s >= 0.1 AND NOT flat.in_zeros) OR c.n_jumps >= 10 OR lf.share < 0.1 THEN 'out of lock'
           WHEN c.flat_s >= 0.1 THEN 'no data'
           WHEN c.n_jumps >= 1 THEN 'jump'
           ELSE 'in lock'
       END AS state,
       CASE
           WHEN c.rms IS NULL THEN 'NaN or infinity in the chunk'
           WHEN c.t >= zeros.t THEN zeros.reason
           WHEN c.flat_s IS NULL THEN 'stored before the readout was measured'
           WHEN c.n_jumps IS NULL THEN 'too few samples to count jumps'
           WHEN c.flat_s >= 0.1 AND NOT flat.in_zeros
               THEN format('the output stood still for %s s', round(c.flat_s::numeric, 2))
           WHEN c.n_jumps >= 10 THEN format('%s jumps', c.n_jumps)
           WHEN lf.share < 0.1
               THEN format('the low bands hold only %s %% of the variance', round(100 * lf.share::numeric, 1))
           WHEN c.flat_s >= 0.1 THEN zeros.reason
           WHEN c.n_jumps >= 1
               THEN format('%s jump(s), the largest change %s V', c.n_jumps, round(c.max_step_v::numeric, 3))
       END AS reason,
       c.n_jumps, c.flat_s, c.max_step_v, c.min, c.max, lf.share AS lf_share
FROM chunks c
JOIN files f USING (path)
-- not lead(): a window function would keep a condition on t out of the
-- view, and every query would read every chunk
LEFT JOIN LATERAL (SELECT min(n.t) AS t FROM chunks n WHERE n.path = c.path AND n.t > c.t) nxt ON true
-- Where the zeros at the end of the file begin, if they last 0.1 s or longer
-- (else NULL), and whether the chunk's flat run fits into its part of them;
-- 10 ms for the rounding of the times.
-- Expressions only, without WHERE, so that PostgreSQL pulls them up and a
-- join on (path, t) still reaches the chunks: with a WHERE it computed the
-- whole view for every row joined to it (PostgreSQL 17, no statistics).
CROSS JOIN LATERAL (
    SELECT CASE WHEN f.trailing_zeros / nullif(f.fs_hz, 0) >= 0.1
                THEN f.t_end - make_interval(secs => f.trailing_zeros / f.fs_hz) END AS t,
           format('the file ends in %s zeros (%s s)', f.trailing_zeros,
                  round((f.trailing_zeros / nullif(f.fs_hz, 0))::numeric, 2)) AS reason
) zeros
CROSS JOIN LATERAL (
    SELECT coalesce(c.t < zeros.t AND c.flat_s <= extract(epoch FROM coalesce(nxt.t, f.t_end) - zeros.t) + 0.01,
                    false) AS in_zeros
) flat
LEFT JOIN LATERAL (
    -- The line powers are weighted by the window and the rms is not, so beside
    -- a strong mode the rest can come out smaller than the bands: at most 1.
    SELECT low.power / nullif(greatest(low.power, c.rms ^ 2 - coalesce(
               (SELECT sum(m.line_power_v2) FROM modes m WHERE m.path = c.path AND m.t = c.t), 0)), 0) AS share
    FROM (SELECT sum(b.power_v2) + coalesce(c.pt_power_v2, 0) AS power
          FROM band_power b WHERE b.path = c.path AND b.t = c.t) low
) lf ON true;
