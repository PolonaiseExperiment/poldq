# End-to-end test of the whole system in one NixOS virtual machine.
#
#   nix flake check                              runs it with everything else
#   nix build .#checks.x86_64-linux.vm -L        runs only this, with the log
#
# What it does: boots a machine with nix/module.nix enabled and an archive
# that is still empty, and checks that the worker and Grafana say so. Then it
# writes a synthetic archive (with deliberately bad files, and one folder
# that the transfer pipeline's ignore list names), lets the real worker
# process it into the real PostgreSQL, and checks that the ignored folder is
# passed over, the views, the FLAC copies, the sandbox, the database roles,
# the daily backup of what people typed and a restore from it, every
# dashboard query, the unit that processes everything again (from the
# FLAC copies, while the raw files cannot be read), and Grafana itself: data
# sources, plugins, dashboards, the organisation of the forms, and the alert
# rules actually being evaluated. At the end it switches the machine to mock
# mode (a specialisation) and checks that the mock timer writes files that
# the worker processes, while the worker still cannot write there, and that
# old synthetic files and their copies are deleted. Before the machine boots
# it checks the module's warning about anonymous viewers.
#
# A second server, "wall", is a computer beside an experiment: first
# installed with NixOS 26.05 (so PostgreSQL 17, where "machine" has 18),
# Grafana for anonymous viewers on every network, on port 3000 and 80, a
# WireGuard VPN that it trusts, and the wall display on its monitor
# (services.poldq.kiosk). Two small machines look at it: "hub", the VPN's
# hub, and "lab", a neighbour on the local network. The test checks the
# worker's resource limits there; that everyone may read, the alert rules
# the wall display lists among it; that only the VPN, the machine itself
# (the wall display), or a login of a member of organisation Settings, may
# change the mode settings, whatever headers, ports or host names a request
# tries; that the wall display shows the dashboard and writes its picture
# of the screen; that a person at the display, in its own Firefox, changes
# a mode, writes the logbook on its page and from a point of a plot, and
# crosses an entry out (forms-browser-test.py); and, last, that it goes
# back to its own page a minute after a key, and not again untouched. It
# keeps that picture (kiosk-screen.png), the browser's (forms-browser/) and
# one taken by the test driver (wall.png) in its output, for a person to
# look at.
#
# This is the first place where the three parts of the project (worker,
# Grafana files, NixOS module) run together. Read a failure here as "one of
# the two is wrong, the system or this test".
#
# The test script is Python. The NixOS test driver type-checks it (ty) and
# lints it (ruff) before the machine boots.
{
  pkgs,
  poldqModule, # the flake's nixosModules.default
}:

let
  run = "Run99_synthetic";
  # With a space, as the folders of a file server may have.
  archive = "/srv/polonaise archive";
  compressed = "/var/lib/poldq/compressed"; # the module's default compressedRoot
  mockArchive = "/srv/data/mock";
  mockCompressed = "/srv/data/flac";
  dsn = "postgresql:///poldq?host=/run/postgresql";
  adminPassword = "vm-test-only";

  # The modes of the synthetic data, the first with a calibration, so that
  # the wall display has a temperature to show, and three whose frequency the
  # worker looks for. In chunks of 10 s a window of 1.5 Hz has enough bins
  # beside the line for the noise there.
  mode = name: f0_hz: {
    inherit name f0_hz;
    half_width_hz = 1.5;
    check_snr = true;
  };
  modes = [
    (
      mode "mode1" 41.3125
      // {
        conv_per_v = 1.0e-7;
        modal_mass = 1.0e-6;
        q = 1.0e6;
      }
    )
    (mode "mode2" 64.1875)
    (mode "mode3" 89.5625)
    { name = "mode4"; }
    { name = "mode5"; }
    { name = "mode6"; }
  ];

  # What "machine" and "wall" have in common: the worker on a synthetic
  # archive, with PostgreSQL and Grafana.
  poldqNode =
    { pkgs, ... }:
    {
      imports = [ poldqModule ];

      virtualisation.cores = 2;

      services.poldq = {
        enable = true;
        archiveRoot = archive;
        settings = {
          # Synthetic files carry modification times from April 2026, and
          # are far smaller than real ones.
          archive.skip_recent_minutes = 0;
          worker.scan_interval_s = 5;
          metrics = {
            inherit modes;
            chunk_s = 10.0;
          };
          compression.min_bytes = 0;
          # The VM's disk is smaller than the module's 10 GiB reserve.
          compression.min_free_bytes = 0;
        };
        # Files in the Nix store are readable by everybody. That is fine
        # for a test and wrong for a real machine.
        grafana.adminPasswordFile = "${pkgs.writeText "grafana-admin-password" adminPassword}";
      };

      # The archive belongs to user poldq here ON PURPOSE: file permissions
      # would then let the worker write to it, so the test shows that the
      # sandbox alone keeps it read-only.
      systemd.tmpfiles.rules = [ "d \"${archive}\" 0755 poldq poldq -" ];
    };

  # Keys of nixpkgs' own WireGuard tests: published, for tests only.
  wgKeys = import "${pkgs.path}/nixos/tests/wireguard/snakeoil-keys.nix";
  hubVpn = "10.100.0.1";
  wallVpn = "10.100.0.2";

  # The same store copies of the Grafana files that the module provisions.
  dashboards = builtins.path {
    path = ../grafana/dashboards;
    name = "poldq-dashboards";
  };
  alertRules = builtins.path {
    path = ../grafana/alerting/rules.json;
    name = "poldq-alert-rules.json";
  };
  settingsPages = builtins.path {
    path = ../grafana/settings;
    name = "poldq-settings-pages";
  };

  # The module's warnings on a machine with anonymous viewers. Only
  # evaluated, never built or booted.
  anonymousWarnings =
    (pkgs.nixos {
      imports = [ poldqModule ];
      services.poldq = {
        enable = true;
        archiveRoot = archive;
        grafana.anonymousViewer = true;
      };
      system.stateVersion = "26.11";
    }).config.warnings;

  # example-host.nix on a machine of its own. Only evaluated: that shows its
  # options exist and the module accepts them.
  example =
    (pkgs.nixos {
      imports = [
        poldqModule
        ./example-host.nix
      ];
      fileSystems."/" = {
        device = "/dev/sda1";
        fsType = "ext4";
      };
      boot.loader.grub.device = "/dev/sda";
      system.stateVersion = "26.11";
    }).config.system.build.toplevel;
in

pkgs.testers.runNixOSTest {
  name = "poldq";

  nodes.machine =
    { lib, pkgs, ... }:
    {
      imports = [ poldqNode ];

      # PostgreSQL, Grafana and two worker processes with numpy and scipy.
      virtualisation.memorySize = 3072;
      virtualisation.diskSize = 4096;

      # Nothing listens on port 9; the test only checks that the contact
      # point and the policy exist.
      services.poldq.slackWebhookFile = "${pkgs.writeText "slack-webhook" "http://127.0.0.1:9/poldq-vm-test"}";

      # The same machine in mock mode. The test switches to it at the end.
      # Files of one minute keep the test short.
      specialisation.mock.configuration.services.poldq = {
        mock = {
          enable = true;
          intervalMinutes = 1;
          dataDisk = "/srv/data";
        };
        archiveRoot = lib.mkForce mockArchive;
        compressedRoot = mockCompressed;
      };
    };

  # A computer beside an experiment (see the top of this file).
  nodes.wall =
    { lib, pkgs, ... }:
    {
      imports = [ poldqNode ];

      # First installed with NixOS 26.05: PostgreSQL 17.
      system.stateVersion = "26.05";

      # PostgreSQL, Grafana, the worker and Firefox.
      virtualisation.memorySize = 4096;
      # cage needs a graphics device that QEMU's default (-vga std) does not
      # give it; the same as in nixpkgs' own test of cage.
      virtualisation.qemu.options = [ "-vga none -device virtio-gpu-pci" ];

      # What programs.firefox.enable makes on a desktop: with this file there,
      # Firefox ignores the policies of its own package.
      environment.etc."firefox/policies/policies.json".text = builtins.toJSON { policies = { }; };
      environment.systemPackages = [
        pkgs.netcat
        # A person at the wall display, in its Firefox (forms-browser-test.py).
        pkgs.geckodriver
        (pkgs.writers.writePython3Bin "forms-browser-test" {
          libraries = [ pkgs.python3Packages.selenium ];
          flakeIgnore = [
            "E501"
            "W503"
          ];
        } (builtins.readFile ./forms-browser-test.py))
      ];

      services.poldq = {
        # The synthetic files of the source, written again with their time
        # moved back (start before from): all of them are due at once.
        replay = {
          enable = true;
          source = "/srv/replay-source/Run01_test";
          from = "2026-04-01T08:00:00Z";
          hours = 1;
          start = "2026-01-01T08:00:00Z";
        };
        grafana = {
          # Every address, also port 80, open on every network (below).
          addr = "0.0.0.0";
          extraPorts = [ 80 ];
          anonymousViewer = true;
          trustedNetworks = [ "10.100.0.0/24" ];
          # The wall display may change the settings too.
          trustThisMachine = true;
        };
        kiosk.enable = true;
        kiosk.dashboard = "poldq-modes";
      };
      # The same machine with the other wall dashboard, the one for a run
      # without calibration. The test switches to it at the end.
      specialisation.precalibration.configuration.services.poldq.kiosk.dashboard =
        lib.mkForce "poldq-precalibration";
      # That machine again, whose display goes back to its own page a
      # minute after someone used it. The test switches to it last: a return
      # in the middle of the other subtests would break them.
      specialisation.returning.configuration.services.poldq.kiosk = {
        dashboard = lib.mkForce "poldq-precalibration";
        returnAfter = 1;
      };

      networking.firewall.allowedTCPPorts = [
        80
        3000
      ];
      networking.wireguard.interfaces.wg0 = {
        ips = [ "${wallVpn}/24" ];
        inherit (wgKeys.peer1) privateKey;
        peers = [
          {
            inherit (wgKeys.peer0) publicKey;
            allowedIPs = [ "10.100.0.0/24" ];
            endpoint = "hub:51820";
            persistentKeepalive = 25;
          }
        ];
      };
    };

  # The VPN's hub.
  nodes.hub = {
    virtualisation.memorySize = 512;
    networking.firewall.allowedUDPPorts = [ 51820 ];
    networking.wireguard.interfaces.wg0 = {
      ips = [ "${hubVpn}/24" ];
      listenPort = 51820;
      inherit (wgKeys.peer0) privateKey;
      peers = [
        {
          inherit (wgKeys.peer1) publicKey;
          allowedIPs = [ "${wallVpn}/32" ];
        }
      ];
    };
  };

  # A neighbour on the lab network, outside the VPN.
  nodes.lab = {
    virtualisation.memorySize = 512;
  };

  # For the wall display: the test reads the monitor's text.
  enableOCR = true;

  testScript =
    { nodes, ... }:
    let
      pluginVersions = builtins.listToAttrs (
        map (plugin: {
          name = plugin.pname;
          value = plugin.version;
        }) nodes.machine.services.grafana.declarativePlugins
      );
    in
    ''
    import json
    import shlex
    import tomllib

    RUN = "${run}"
    ARCHIVE = shlex.quote("${archive}")  # only ever part of a shell command
    COMPRESSED = "${compressed}"
    DSN = "${dsn}"
    DASHBOARDS = "${dashboards}"
    ALERT_RULES = "${alertRules}"
    SETTINGS_PAGE = "${settingsPages}/settings.json"
    LOGBOOK_PAGE = "${settingsPages}/logbook.json"
    VERSION = "${nodes.machine.services.poldq.package.version}"
    MOCK_SYSTEM = "${nodes.machine.system.build.toplevel}/specialisation/mock"
    MOCK_ARCHIVE = "${mockArchive}"
    # The run folder of the synthetic files, and that of their FLAC copies.
    MOCK_RUN = f"{MOCK_ARCHIVE}/RunMock"
    MOCK_COPIES = "${mockCompressed}/RunMock"
    # The module's warnings, which nixos-rebuild prints: on this machine,
    # and on one with grafana.anonymousViewer (anonymousWarnings above).
    WARNINGS = ${builtins.toJSON nodes.machine.warnings}
    # Evaluated and not built: without the string's context.
    EXAMPLE = "${builtins.unsafeDiscardStringContext example.drvPath}"
    ANONYMOUS_WARNINGS = ${builtins.toJSON anonymousWarnings}
    # Plugin id -> version, as the module hands the plugins to Grafana.
    PLUGIN_VERSIONS = ${builtins.toJSON pluginVersions}
    GRAFANA = "http://127.0.0.1:3000"
    WALL_GRAFANA = "http://${wallVpn}:3000"
    # Grafana's organisation of the forms (SETTINGS_ORG_ID of grafana/build.py).
    IN_SETTINGS = "--header 'X-Grafana-Org-Id: 2'"
    KIOSK_PICTURE = "/var/lib/poldq-kiosk/screen.png"
    # The program that cage shows on the wall display.
    KIOSK_PROGRAM = "${nodes.wall.services.cage.program}"
    PRECALIBRATION_WALL = "${nodes.wall.system.build.toplevel}/specialisation/precalibration"
    RETURNING_WALL = "${nodes.wall.system.build.toplevel}/specialisation/returning"
    CURL = "curl --silent --show-error --fail-with-body --user admin:${adminPassword}"
    # poldq as an operator types it, with the configuration the units use.
    POLDQ = "cd /tmp && sudo -u poldq poldq --config /etc/poldq/poldq.toml"

    N_FILES = 10
    # Files 2 to 6 of the archive, in this order; the other five are good.
    BAD = ["constant", "trailing_zeros", "short", "pause", "spiky"]
    DASHBOARD_UIDS = [
        "poldq-overview", "poldq-signal", "poldq-mode", "poldq-timeline", "poldq-storage", "poldq-modes",
        "poldq-precalibration", "poldq-calibration"]
    RULE_UIDS = ["poldq-bad-file", "poldq-heartbeat", "poldq-no-new-file", "poldq-readout"]


    def psql_command(query: str, user: str, role: str | None = None) -> str:
        """Shell command that runs one SQL statement as system user `user`.

        Peer authentication makes that the database role of the same name,
        or `role` if the module's pg_ident map allows it.
        """
        return (
            f"cd /tmp && sudo -u {user} psql --no-psqlrc --tuples-only --no-align"
            f" --set ON_ERROR_STOP=1 --dbname {shlex.quote(DSN)}"
            + (f" --username {role}" if role else "")
            + f" --command {shlex.quote(query)}"
        )


    def sql(query: str, user: str = "grafana", role: str | None = None) -> str:
        """Result of a query: one line per row, columns separated by '|'."""
        return machine.succeed(psql_command(query, user, role)).strip()


    def refusal(query: str, user: str, role: str | None = None) -> str:
        """Error message of a statement that must fail."""
        return machine.fail(psql_command(query, user, role) + " 2>&1")


    # A mode of table mode_settings that only this test uses. It is
    # "manual" so that the worker never fills it in by itself.
    TEST_MODE = "mode99"


    ADD_TEST_MODE = (
        "INSERT INTO mode_settings (name, f0_hz, source, updated_by)"
        f" VALUES ('{TEST_MODE}', 10.0, 'manual', 'vm-test')"
    )


    def add_test_mode() -> None:
        sql(ADD_TEST_MODE, "poldq")


    def remove_test_mode() -> None:
        sql(f"DELETE FROM mode_settings WHERE name = '{TEST_MODE}'", "poldq")


    # Free text in the logbook's requests: a quote, a backslash, a line break,
    # a macro of the PostgreSQL data source and a letter outside ASCII.
    LOGBOOK_TEXT = "it's a \\ test\nof $__timeFilter(t) at 5 µK"


    def logbook_write(text: str, login: str = "vm-test", t: str = "now()", t_end: str = "NULL") -> str:
        """The logbook's request for an entry (LOGBOOK_WRITE in
        tests/conftest.py) with the form's values in place: the times as SQL
        literals, free text as the hex of its UTF-8 bytes."""
        return (
            "INSERT INTO logbook (t, t_end, text, who, entered_as)"
            f" VALUES ({t}, {t_end},"
            f" convert_from(decode('{text.encode().hex()}', 'hex'), 'UTF8'),"
            f" convert_from(decode('{login.encode().hex()}', 'hex'), 'UTF8'),"
            f" '{login}')"
            " RETURNING id"
        )


    def logbook_strike(entry: str) -> str:
        """The logbook's request that crosses out an entry (LOGBOOK_STRIKE)."""
        return f"UPDATE logbook SET struck_at = now() WHERE id = {entry} AND struck_at IS NULL RETURNING id"


    def logbook_text(entry: str) -> str:
        """The text of an entry as the hex of its UTF-8 bytes, read as role grafana."""
        return sql(f"SELECT encode(convert_to(text, 'UTF8'), 'hex') FROM logbook WHERE id = {entry}")


    def wait_for_heartbeat(condition: str, timeout: int = 120) -> None:
        """Wait until the worker's heartbeat row fulfils an SQL condition."""
        query = f"SELECT 1 FROM heartbeat WHERE worker = 'poldq' AND {condition}"
        try:
            machine.wait_until_succeeds(psql_command(query, "grafana") + " | grep -q 1", timeout=timeout)
        except Exception:
            show_logs("poldq.service")
            print(machine.execute(psql_command("SELECT * FROM heartbeat", "grafana"))[1])
            raise


    def unit_property(unit: str, name: str) -> str:
        return machine.succeed(f"systemctl show --property {name} --value {unit}").strip()


    def api(path: str):
        """GET a Grafana API path as admin; returns the decoded JSON."""
        return json.loads(machine.succeed(f"{CURL} {GRAFANA}{path}"))


    def poldq_rules() -> dict[str, dict]:
        """The alert rules of group poldq as Grafana reports them, by uid."""
        groups = api("/api/prometheus/grafana/api/v1/rules")["data"]["groups"]
        return {rule["uid"]: rule for group in groups if group["name"] == "poldq" for rule in group["rules"]}


    def view_ids() -> dict[str, str]:
        """Name and object id of every view. A view that is dropped and
        created again gets a new id."""
        rows = sql(
            "SELECT c.relname, c.oid FROM pg_class c"
            " WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'v' ORDER BY c.relname"
        )
        ids: dict[str, str] = {}
        for row in rows.splitlines():
            name, oid = row.split("|")
            ids[name] = oid
        return ids


    def archive_listing() -> str:
        """Checksum of every file, then size, modification time, owner and
        mode of every file and directory. Compared before and after."""
        return machine.succeed(
            f"cd {ARCHIVE} && find . -type f -exec sha256sum {{}} + | sort"
            " && find . -exec stat --format '%n %s %Y %U %a' {} + | sort"
        )


    def show_logs(unit: str) -> None:
        print(machine.execute(f"journalctl --no-pager --lines 100 --unit {unit}")[1])


    with subtest("the module warns that anonymous viewers can read every table"):
        # Every Grafana user may query every data source of its organisation.
        about_anonymous = [warning for warning in ANONYMOUS_WARNINGS if "anonymousViewer" in warning]
        t.assertEqual(len(about_anonymous), 1, ANONYMOUS_WARNINGS)
        t.assertIn("read every table", about_anonymous[0])
        t.assertEqual([warning for warning in WARNINGS if "anonymousViewer" in warning], [], "anonymousViewer is off here")

    start_all()

    with subtest("database, schema and worker start"):
        machine.wait_for_unit("postgresql.target")
        machine.wait_for_unit("poldq-init-db.service")
        machine.wait_for_unit("poldq.service")

    with subtest("an archive without a run folder: the worker stays up and reports a failed pass"):
        # The archive directory exists and is empty, which is what a mount
        # point looks like when the share is not mounted. (The long wait is
        # for the worker's first start, when Python loads numpy and scipy.)
        wait_for_heartbeat("NOT ok AND n_pending IS NULL AND message LIKE 'pass failed: %'", timeout=300)
        # A failed pass is reported and tried again; the worker does not
        # exit. So the next such heartbeat comes from the same process.
        pid = unit_property("poldq.service", "MainPID")
        t.assertNotEqual(pid, "0", "poldq.service has no main process")
        seen = sql("SELECT at FROM heartbeat WHERE worker = 'poldq'")
        wait_for_heartbeat(f"NOT ok AND at > '{seen}'")
        t.assertEqual(unit_property("poldq.service", "MainPID"), pid, "the worker did not survive a failed pass")
        status = machine.succeed(f"{POLDQ} status")
        print(status)
        t.assertIn("heartbeat: poldq version ", status)

    with subtest("the worker's unit: how it is stopped, and what happens when memory runs out"):
        # A misspelt setting would only be a warning in the journal.
        t.assertEqual(unit_property("poldq.service", "KillMode"), "control-group")
        t.assertEqual(unit_property("poldq.service", "OOMPolicy"), "continue")

    with subtest("the timer that starts the worker again is set up"):
        # What it is for (file server down at boot) cannot be shown here
        # without a file server, and it fires only every 10 minutes.
        machine.succeed("systemctl is-active poldq-start.timer")
        t.assertEqual(unit_property("poldq-start.timer", "Unit"), "poldq.service")

    with subtest("poldq once fails on such an archive, and the worker is started again"):
        # poldq-reprocess runs "poldq once --all", which must end with an
        # error here. The unit stopped the worker and the timer; systemd
        # starts both again although the unit failed.
        machine.fail("systemctl start poldq-reprocess.service")
        ended_at = sql("SELECT now()")
        show_logs("poldq-reprocess.service")
        t.assertEqual(unit_property("poldq-reprocess.service", "ExecMainStatus"), "1")
        machine.wait_until_succeeds("systemctl is-active poldq.service", timeout=120)
        machine.wait_until_succeeds("systemctl is-active poldq-start.timer", timeout=120)
        # The first heartbeat of the new worker. Later the test stops the
        # worker and looks at how it ended; a worker that is still loading
        # Python modules would simply be killed by the signal.
        wait_for_heartbeat(f"NOT ok AND at > '{ended_at}'", timeout=300)

    with subtest("Grafana is up"):
        machine.wait_for_unit("grafana.service")
        machine.wait_for_unit("nginx.service")
        machine.wait_for_open_port(3000, "127.0.0.1")
        machine.wait_until_succeeds(f"{CURL} {GRAFANA}/api/health", timeout=300)
        t.assertEqual(api("/api/health")["database"], "ok")
        # No anonymous access by default.
        machine.fail(f"curl --silent --fail {GRAFANA}/api/dashboards/uid/poldq-overview")
        # The secret key was created on first start, for user grafana only.
        t.assertEqual(machine.succeed("stat --format '%U %a' /var/lib/grafana/poldq-secret-key").strip(), "grafana 600")

    with subtest("Grafana: rule poldq-heartbeat reacts to a failed pass"):
        # The heartbeat is fresh here; only its "ok" is false. The rule
        # waits 5 minutes ("pending") before it fires.
        wait_for_heartbeat("NOT ok AND at > now() - interval '1 minute'")

        def heartbeat_rule_reacts(last_try: bool) -> bool:
            # Empty until Grafana has loaded its provisioning files.
            rule = poldq_rules().get("poldq-heartbeat", {})
            states = [alert["state"] for alert in rule.get("alerts", [])]
            fine = (
                rule.get("state") in ["pending", "firing"]
                # A query that fails would also make the rule pending, as
                # "Pending (Error)" with health "error".
                and rule.get("health") == "ok"
                and len(states) > 0
                and all(state in ["Pending", "Alerting"] for state in states)
            )
            if last_try and not fine:
                print(rule)
            return fine

        # The rules run once a minute.
        retry(heartbeat_rule_reacts, 420)

    with subtest("the worker's configuration names the transfer pipeline's ignore list"):
        # Without a list the worker would take every folder of the archive.
        # The module sets archive.ignore_file; nothing in this test does.
        settings = tomllib.loads(machine.succeed("cat /etc/poldq/poldq.toml"))
        ignore_file = settings["archive"].get("ignore_file", "")
        t.assertTrue(ignore_file.endswith("/archive_ignore.txt"), f"archive.ignore_file is {ignore_file!r}")
        # One folder name per line; blank lines and # comments do not count.
        lines = [line.strip() for line in machine.succeed(f"cat {shlex.quote(ignore_file)}").splitlines()]
        ignored_runs = [line for line in lines if line and not line.startswith("#")]
        t.assertGreater(len(ignored_runs), 0, f"{ignore_file} names no folder")
        ignored_run = ignored_runs[0]
        print(f"{len(ignored_runs)} folders in {ignore_file}; this test uses {ignored_run!r}")

    with subtest("write the synthetic archive"):
        # The worker is stopped meanwhile so that it never sees a file that
        # is only half written. The timer is stopped with it, or it could
        # start the worker again in the middle.
        machine.succeed("systemctl stop poldq-start.timer poldq.service")
        # What a worker leaves behind when it is told to stop. "ok" is still
        # false: "stopped" keeps the result of the last pass, and every pass
        # so far failed on the empty archive.
        t.assertEqual(sql("SELECT message, ok, n_pending IS NULL FROM heartbeat WHERE worker = 'poldq'"), "stopped|f|t")
        t.assertEqual(unit_property("poldq.service", "Result"), "success")
        t.assertEqual(unit_property("poldq.service", "ExecMainStatus"), "0")
        listing = machine.succeed(
            f"cd /tmp && sudo -u poldq poldq synth {ARCHIVE} --run {RUN}"
            f" --files {N_FILES} --seconds 20 --bad {','.join(BAD)}"
        )
        print(listing)
        # poldq synth prints one line per file: "<kind> <path>".
        name_of: dict[str, str] = {}  # kind -> file name (for "good": the last one)
        names: list[str] = []
        for line in listing.splitlines():
            kind, path = line.split(maxsplit=1)
            name_of[kind] = path.rsplit("/", 1)[-1]
            names.append(path.rsplit("/", 1)[-1])
        t.assertEqual(len(names), N_FILES, "poldq synth did not write the expected number of files")
        t.assertEqual(sorted(name_of), sorted(BAD + ["good"]))
        # One more file, in a folder that is on the ignore list.
        machine.succeed(
            f"cd /tmp && sudo -u poldq poldq synth {ARCHIVE} --run={shlex.quote(ignored_run)}"
            " --files 1 --seconds 20"
        )
        archive_before = archive_listing()
        machine.succeed("systemctl start poldq-start.timer poldq.service")
        machine.wait_for_unit("poldq.service")

    with subtest("every file gets a row in table files, and the heartbeat is ok again"):
        def all_processed(_last_try: bool) -> bool:
            return sql("SELECT count(*) FROM files") == str(N_FILES)

        try:
            retry(all_processed, 600)
        except Exception:
            show_logs("poldq.service")
            print(sql("SELECT path, quality, error FROM files ORDER BY path"))
            raise
        # A pass that ran: ok, and the worker knows that nothing is left.
        # (After "stopped" n_pending is NULL.)
        wait_for_heartbeat("ok AND n_pending = 0")

    with subtest("the folder on the ignore list was passed over"):
        # The pass is over and nothing is pending: a file in scope would have
        # its row and its FLAC copy by now.
        t.assertEqual(sql("SELECT run, count(*) FROM files GROUP BY run ORDER BY run"), f"{RUN}|{N_FILES}")
        machine.fail(f"test -e {shlex.quote(COMPRESSED + '/' + ignored_run)}")

    with subtest("views: verdicts, flags and segments"):
        # Queried as role grafana, so this also shows that grafana can read views.
        rows = sql(
            "SELECT name, verdict, array_to_string(flags, ','), segment"
            f" FROM file_timeline WHERE run = '{RUN}' ORDER BY t_start"
        )
        print(rows)
        verdict: dict[str, str] = {}
        flags: dict[str, list[str]] = {}
        segment: dict[str, int] = {}
        for row in rows.splitlines():
            name, a_verdict, a_flags, a_segment = row.split("|")
            verdict[name] = a_verdict
            flags[name] = a_flags.split(",") if a_flags else []
            segment[name] = int(a_segment)
        t.assertEqual(sorted(verdict), sorted(names), "file_timeline does not list every file")

        t.assertEqual(verdict[name_of["constant"]], "bad", "constant signal")
        t.assertEqual(verdict[name_of["trailing_zeros"]], "bad", "zeros at the end")
        t.assertIn("DUR!=", flags[name_of["short"]], "the short file")
        # names is in time order: the pause is before the fifth file.
        t.assertEqual(
            [segment[name] for name in names],
            [1, 1, 1, 1, 2, 2, 2, 2, 2, 2],
            "a new segment must start at the file after the pause",
        )
        t.assertEqual(names[4], name_of["pause"])
        t.assertEqual(verdict[name_of["good"]], "good", "an ordinary file")

    with subtest("compression: exact, and the FLAC copies are on disk"):
        t.assertEqual(
            sql("SELECT count(*), count(*) FILTER (WHERE status = 'done' AND exact) FROM compression"),
            f"{N_FILES}|{N_FILES}",
            "expected every file compressed with exact = true:\n"
            + sql("SELECT path, status, exact, reason FROM compression ORDER BY path"),
        )
        for suffix in ["flac", "json"]:
            found = machine.succeed(f"find {COMPRESSED}/{RUN} -name '*.{suffix}' | wc -l").strip()
            t.assertEqual(found, str(N_FILES), f"number of .{suffix} files under {COMPRESSED}/{RUN}")

    with subtest("poldq status, as an operator would run it"):
        status = machine.succeed(f"{POLDQ} status")
        print(status)
        # The version in nix/package.nix is the one the worker reports.
        t.assertIn(f"heartbeat: poldq version {VERSION},", status)
        t.assertIn("files bad: 2", status)
        # Every synthetic file has a usable start time.
        t.assertIn("files unreadable: 0", status)

    with subtest("role grafana can read and cannot write"):
        t.assertEqual(sql("SELECT count(*) FROM file_timeline"), str(N_FILES))
        refused = machine.fail(
            psql_command("INSERT INTO heartbeat (worker, at, version) VALUES ('intruder', now(), '0')", "grafana")
            + " 2>&1"
        )
        t.assertIn("permission denied", refused)
        t.assertEqual(sql("SELECT count(*) FROM heartbeat WHERE worker = 'intruder'"), "0")
        add_test_mode()
        t.assertIn("permission denied", refusal(f"UPDATE mode_settings SET f0_hz = 1 WHERE name = '{TEST_MODE}'", "grafana"))
        remove_test_mode()
        # A time limit for each statement, set with the role; none for the worker.
        t.assertEqual(sql("SHOW statement_timeout"), "2min")
        t.assertEqual(sql("SHOW statement_timeout", "poldq"), "0")

    with subtest("role poldq_settings: only system user grafana, only what the two forms change"):
        add_test_mode()
        update = (
            "UPDATE mode_settings SET f0_hz = 12.5, half_width_hz = 0.25, check_snr = true,"
            " conv_per_v = 1e-7, modal_mass = 1e-6, q = 1e6,"
            " source = 'manual', updated_at = now(), updated_by = 'vm-test-form'"
            f" WHERE name = '{TEST_MODE}'"
        )
        sql(update, "grafana", "poldq_settings")
        t.assertEqual(
            sql(f"SELECT f0_hz, half_width_hz, check_snr, updated_by FROM mode_settings WHERE name = '{TEST_MODE}'"),
            "12.5|0.25|t|vm-test-form",
        )
        # A levitation that no file lies in. The worker gives it modes.
        begin = "INSERT INTO levitations (name, since, updated_by) VALUES ('vm-test', '2100-01-01', 'vm-test-form')"
        sql(begin, "grafana", "poldq_settings")
        for statement in [
            f"UPDATE mode_settings SET name = 'mode98' WHERE name = '{TEST_MODE}'",
            "INSERT INTO mode_settings (name) VALUES ('mode98')",
            "UPDATE levitations SET name = 'other' WHERE name = 'vm-test'",
            "DELETE FROM levitations WHERE name = 'vm-test'",
            f"DELETE FROM mode_settings WHERE name = '{TEST_MODE}'",
            "INSERT INTO files (path) VALUES ('intruder')",
            "SELECT count(*) FROM files",
            "SELECT count(*) FROM file_timeline",
            "CREATE TABLE intruder (x int)",
            "SELECT lo_from_bytea(0, 'x')",
            "SELECT lo_creat(-1)",
        ]:
            t.assertIn("permission denied", refusal(statement, "grafana", "poldq_settings"), statement)
        # Peer authentication without the map: no other system user may
        # take the role.
        for user in ["poldq", "root"]:
            t.assertIn("authentication failed", refusal("SELECT 1", user, "poldq_settings"), user)
        t.assertEqual(sql("SHOW statement_timeout", "grafana", "poldq_settings"), "30s")
        remove_test_mode()
        sql("DELETE FROM levitations WHERE name = 'vm-test'", "poldq")

    with subtest("role poldq_settings writes an entry in the logbook and crosses it out, and nothing else"):
        # psql prints the command's tag after the rows it returns.
        entry, tag = sql(logbook_write(LOGBOOK_TEXT), "grafana", "poldq_settings").splitlines()
        t.assertEqual(tag, "INSERT 0 1")
        # Role grafana, of the dashboards, reads it.
        t.assertEqual(logbook_text(entry), LOGBOOK_TEXT.encode().hex())
        t.assertEqual(sql(f"SELECT who, entered_as, struck_at IS NULL FROM logbook WHERE id = {entry}"), "vm-test|vm-test|t")
        t.assertEqual(sql(logbook_strike(entry), "grafana", "poldq_settings").splitlines(), [entry, "UPDATE 1"])
        t.assertEqual(sql(logbook_strike(entry), "grafana", "poldq_settings"), "UPDATE 0")
        for statement in [
            f"DELETE FROM logbook WHERE id = {entry}",
            f"UPDATE logbook SET text = 'changed' WHERE id = {entry}",
            "INSERT INTO logbook (id, t, text, entered_as) OVERRIDING SYSTEM VALUE VALUES (999, now(), 'x', 'x')",
            "INSERT INTO logbook (t, text, entered_as, created_at) VALUES (now(), 'x', 'x', now())",
        ]:
            t.assertIn("permission denied", refusal(statement, "grafana", "poldq_settings"), statement)
        t.assertEqual(logbook_text(entry), LOGBOOK_TEXT.encode().hex())
        t.assertIn("permission denied", refusal(logbook_write("x"), "grafana"))

    with subtest("poldq-backup copies what people typed, and a restore brings back what was lost"):
        kept = sql(logbook_write("kept"), "grafana", "poldq_settings").splitlines()[0]
        machine.succeed("systemctl start poldq-backup.service")
        # Today's file, by name: the timer may have written another day's.
        backup = f"/var/lib/poldq/backup/settings-{machine.succeed('date +%d').strip()}.sql"
        t.assertEqual(machine.succeed(f"stat --format '%U %a' {backup}").strip(), "poldq 644")
        t.assertIn(f"OVERRIDING SYSTEM VALUE VALUES ({kept}, ", machine.succeed(f"cat {backup}"))
        later = sql(logbook_write("written after the backup"), "grafana", "poldq_settings").splitlines()[0]
        sql(f"DELETE FROM logbook WHERE id = {kept}", "poldq")
        # The restore as the comment at poldq-backup in nix/module.nix says.
        restored = machine.succeed(f"cd /tmp && sudo -u poldq psql -d poldq -f {backup} 2>&1")
        t.assertNotIn("ERROR", restored)
        next_id = "SELECT setval(pg_get_serial_sequence('logbook', 'id'), max(id)) FROM logbook"
        machine.succeed(f"cd /tmp && sudo -u poldq psql -d poldq -c {shlex.quote(next_id)}")
        t.assertEqual(logbook_text(kept), "kept".encode().hex())
        # The file set the next id back to before `later`; it is past it again.
        newer = sql(logbook_write("written after the restore"), "grafana", "poldq_settings").splitlines()[0]
        t.assertGreater(int(newer), int(later))

    with subtest("every dashboard and alert query runs as role grafana, on stored data"):
        # Values for the dashboard variables run, file and mode that exist
        # in the database, so that the queries using them return rows.
        first_file = f"{RUN}/{names[0]}"
        t.assertEqual(sql("SELECT DISTINCT run FROM files"), RUN)
        t.assertNotEqual(
            sql(f"SELECT count(*) FROM spectra_long WHERE path = '{first_file}'"), "0", "no spectrum of the first file"
        )
        modes = sql("SELECT DISTINCT mode FROM modes ORDER BY mode").splitlines()
        print(modes)
        t.assertGreater(len(modes), 0, "table modes is empty")
        # The fine spectrum of a file: 250 rows of 1 Hz, from 20 s padded to
        # 600 s (stretches 0), its strongest bin of 41 to 42 Hz within 1/60 Hz
        # of the first line of the synthetic files.
        t.assertEqual(sql(f"SELECT count(*), max(stretches) FROM spectra_fine WHERE path = '{first_file}'"), "250|0")
        strongest = sql(
            "SELECT r.f_hz + (u.i - 1) * r.df_hz FROM spectra_fine r"
            " CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)"
            f" WHERE r.path = '{first_file}' AND r.hz = 41 ORDER BY u.db DESC NULLS LAST LIMIT 1"
        )
        t.assertLess(abs(float(strongest) - 41.3125), 1 / 60, strongest)
        # Variables of dashboard mode too: its Mode variable is `focus`.
        variables = " ".join(
            "--var " + shlex.quote(variable)
            for variable in [f"run={RUN}", f"file={first_file}", "mode=" + ",".join(modes), f"focus={modes[0]}"]
        )
        print(machine.succeed(
            f"cd /tmp && sudo -u grafana poldq check-sql --dsn {shlex.quote(DSN)} {variables}"
            f" {DASHBOARDS} {ALERT_RULES} {SETTINGS_PAGE} {LOGBOOK_PAGE}"
        ))

    with subtest("the worker's sandbox cannot write to the archive"):
        pid = unit_property("poldq.service", "MainPID")
        t.assertNotEqual(pid, "0", "poldq.service has no main process")
        # nsenter runs a command inside the worker's view of the file system.
        # Even root gets "Read-only file system" there.
        refused = machine.fail(f"nsenter --target {pid} --mount touch {ARCHIVE}/{RUN}/written-by-the-worker 2>&1")
        t.assertIn("Read-only file system", refused)
        # The same call succeeds where the worker is allowed to write, so the
        # refusal above is the sandbox and not a mistake in this test.
        machine.succeed(f"nsenter --target {pid} --mount touch {COMPRESSED}/write-test")
        machine.succeed(f"rm {COMPRESSED}/write-test")

    with subtest("init-db makes the views again, and role grafana can read them at once"):
        before = view_ids()
        t.assertIn("file_timeline", before)
        # By hand, so no GRANT follows: the new views must be readable
        # through the default privileges that poldq-init-db.service set.
        machine.succeed(f"{POLDQ} init-db")
        after = view_ids()
        t.assertEqual(sorted(after), sorted(before))
        for view in before:
            t.assertNotEqual(after[view], before[view], f"view {view} was not created again")
            sql(f"SELECT count(*) FROM {view}")
        t.assertEqual(sql("SELECT DISTINCT viewowner FROM pg_views WHERE schemaname = 'public'"), "poldq")
        t.assertEqual(sql("SELECT count(*) FROM files"), str(N_FILES), "init-db must keep the tables")

    with subtest("schema and grants can be applied again; the worker comes back"):
        restarted_at = sql("SELECT now()")
        # poldq.service requires poldq-init-db.service, so systemd restarts
        # the worker along with it.
        machine.succeed("systemctl restart poldq-init-db.service")
        machine.wait_for_unit("poldq.service")
        # The worker writes "stopped" when it shuts down; wait for the first
        # heartbeat of the new process.
        wait_for_heartbeat(f"at > '{restarted_at}' AND message <> 'stopped'", timeout=180)
        t.assertEqual(sql("SELECT count(*) FROM files"), str(N_FILES), "rows were lost or duplicated")
        t.assertEqual(sql("SELECT count(*) FROM file_timeline"), str(N_FILES), "role grafana lost its rights")

    with subtest("poldq-reprocess processes every file again from its FLAC copy, then the worker is back"):
        # The worker is stopped first, so that no row changes between the
        # look at the rows below and the reprocess. The unit starts it again.
        machine.succeed("systemctl stop poldq-start.timer poldq.service")
        t.assertEqual(sql("SELECT message FROM heartbeat WHERE worker = 'poldq'"), "stopped")
        # Every file has a kept copy and the size and time stored, so no raw
        # file may be opened: none can be read meanwhile. chmod changes
        # neither the size nor the modification time.
        raw_files = f"{ARCHIVE}/{RUN}/*.tdms"
        (mode,) = set(machine.succeed(f"stat --format %a {raw_files}").split())
        # A checksum of each table a file has rows in: of every row, but for
        # when and how its files row was made.
        stored = " UNION ALL ".join(
            f"SELECT '{table}', md5(string_agg(row_text, ',' ORDER BY row_text))"
            f" FROM (SELECT (to_jsonb(a_row) - 'processed_at' - 'from_copy')::text AS row_text FROM {table} a_row) AS r"
            for table in ["files", "checks", "chunks", "modes", "band_power", "spectra", "spectra_low",
                          "spectra_fine", "spectrogram", "detected_lines", "compression"]
        )
        stored_before = sql(stored)
        machine.succeed(f"chmod a-r {raw_files}")
        started_at = sql("SELECT now()")
        # Returns when "poldq once --all" has ended, and fails if it failed.
        try:
            machine.succeed("systemctl start poldq-reprocess.service")
        except Exception:
            show_logs("poldq-reprocess.service")
            raise
        finally:
            machine.succeed(f"chmod {mode} {raw_files}")
        t.assertEqual(
            sql(f"SELECT count(*) FROM files WHERE processed_at > '{started_at}' AND from_copy"),
            str(N_FILES),
            "not every file was processed again from its copy",
        )
        t.assertEqual(sql(stored), stored_before, "a stored row changed, or a compression row was made anew")
        t.assertEqual(sql("SELECT count(*) FROM files"), str(N_FILES), "rows were lost or duplicated")
        # What the unit wrote at the end says so too.
        summary = f"pass done: {N_FILES} stored ({N_FILES} from their FLAC copies), 0 failed"
        machine.wait_until_succeeds(
            "journalctl --no-pager --unit poldq-reprocess.service"
            f" | grep --fixed-strings --quiet {shlex.quote(summary)}",
            timeout=60,
        )
        # The unit stopped the worker and the timer while it ran; systemd
        # starts both again when it ends.
        machine.wait_until_succeeds("systemctl is-active poldq.service", timeout=120)
        machine.wait_until_succeeds("systemctl is-active poldq-start.timer", timeout=120)

    with subtest("Grafana: data source reaches PostgreSQL over the unix socket"):
        machine.wait_until_succeeds(f"{CURL} {GRAFANA}/api/datasources/uid/poldq-pg/health", timeout=120)
        health = api("/api/datasources/uid/poldq-pg/health")
        print(health)
        t.assertEqual(health["status"], "OK")
        # One real query through Grafana, the way a panel sends it.
        request = {
            "from": "now-1h",
            "to": "now",
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"type": "grafana-postgresql-datasource", "uid": "poldq-pg"},
                    "format": "table",
                    "rawSql": "SELECT count(*)::float8 AS n FROM file_timeline",
                }
            ],
        }
        reply = json.loads(machine.succeed(
            f"{CURL} --header 'Content-Type: application/json'"
            f" --data {shlex.quote(json.dumps(request))} {GRAFANA}/api/ds/query"
        ))
        print(reply)
        t.assertEqual(reply["results"]["A"]["frames"][0]["data"]["values"], [[N_FILES]])

    with subtest("Grafana: the two plugins from the Nix store are loaded, in the versions the module pins"):
        t.assertEqual(sorted(PLUGIN_VERSIONS), ["grafana-postgresql-datasource", "volkovlabs-form-panel"])
        for plugin_id, version in PLUGIN_VERSIONS.items():
            found = api(f"/api/plugins/{plugin_id}/settings")
            print(plugin_id, found.get("info", {}).get("version"), found.get("signature"))
            t.assertEqual(found["id"], plugin_id)
            t.assertEqual(found["info"]["version"], version, plugin_id)
        # The form's options in the pages of the forms are written for one
        # version of Business Forms (FORM_PANEL_VERSION in grafana/build.py).
        pages = [json.loads(machine.succeed(f"cat {path}")) for path in (SETTINGS_PAGE, LOGBOOK_PAGE)]
        form_versions = {panel["pluginVersion"] for page in pages for panel in page["panels"]
                         if panel["type"] == "volkovlabs-form-panel"}
        t.assertEqual(form_versions, {PLUGIN_VERSIONS["volkovlabs-form-panel"]})
        # With key download off (no internet), the signatures are checked
        # against Grafana's built-in key: both plugins must still be valid.
        for plugin_id in PLUGIN_VERSIONS:
            t.assertEqual(api(f"/api/plugins/{plugin_id}/settings").get("signature"), "valid", plugin_id)

    with subtest("Grafana: nothing that needs the internet is switched on"):
        # Everything must work without internet. The
        # test machine has no network to the outside either, so the steps
        # around this one already run offline; this checks the settings
        # that would otherwise make Grafana call out.
        settings = api("/api/admin/settings")
        expected = {
            ("analytics", "reporting_enabled"): "false",
            ("analytics", "check_for_updates"): "false",
            ("analytics", "check_for_plugin_updates"): "false",
            ("analytics", "feedback_links_enabled"): "false",
            ("news", "news_feed_enabled"): "false",
            ("security", "disable_gravatar"): "true",
            ("snapshots", "external_enabled"): "false",
            ("plugins", "plugin_admin_enabled"): "false",
            ("plugins", "public_key_retrieval_disabled"): "true",
            ("plugins", "preinstall_disabled"): "true",
            ("public_dashboards", "enabled"): "false",
            ("cloud_migration", "enabled"): "false",
        }
        for (section, key), value in expected.items():
            t.assertEqual(settings.get(section, {}).get(key), value, f"[{section}] {key}")

    with subtest("Grafana: the forms and their data source are in organisation Settings, and only there"):
        machine.wait_for_unit("poldq-grafana-settings.service")
        t.assertEqual(api("/api/orgs/2")["name"], "Settings")
        for uid, path in (("poldq-settings", SETTINGS_PAGE), ("poldq-logbook", LOGBOOK_PAGE)):
            page = json.loads(machine.succeed(f"{CURL} {IN_SETTINGS} {GRAFANA}/api/dashboards/uid/{uid}"))
            t.assertEqual(page["dashboard"]["title"], json.loads(machine.succeed(f"cat {path}"))["title"])
            # Not in the main organisation, the one of anonymous visitors.
            machine.fail(f"{CURL} {GRAFANA}/api/dashboards/uid/{uid}")
        machine.fail(f"{CURL} {GRAFANA}/api/datasources/uid/poldq-settings")
        # No trusted networks here, so no user of theirs.
        members = json.loads(machine.succeed(f"{CURL} {GRAFANA}/api/orgs/2/users"))
        t.assertEqual([member["login"] for member in members], ["admin"])

    with subtest("Grafana: data source poldq-settings can change mode_settings, write the logbook, and nothing else"):
        health = f"{CURL} {IN_SETTINGS} {GRAFANA}/api/datasources/uid/poldq-settings/health"
        machine.wait_until_succeeds(health, timeout=120)
        t.assertEqual(json.loads(machine.succeed(health))["status"], "OK")

        def query_settings(raw_sql: str) -> dict:
            """One query through data source poldq-settings, the way the
            form sends it; returns the result of refId A."""
            request = {
                "from": "now-1h",
                "to": "now",
                "queries": [
                    {
                        "refId": "A",
                        "datasource": {"type": "grafana-postgresql-datasource", "uid": "poldq-settings"},
                        "format": "table",
                        "rawSql": raw_sql,
                    }
                ],
            }
            # Not --fail-with-body: a refused statement comes back as an
            # error inside the JSON, possibly with an HTTP error status.
            reply = machine.succeed(
                f"curl --silent --show-error --user admin:${adminPassword} --header 'Content-Type: application/json'"
                f" {IN_SETTINGS} --data {shlex.quote(json.dumps(request))} {GRAFANA}/api/ds/query"
            )
            print(reply)
            return json.loads(reply)["results"]["A"]

        add_test_mode()
        result = query_settings(
            "UPDATE mode_settings SET f0_hz = 33.5, source = 'manual', updated_at = now(),"
            f" updated_by = 'vm-test-grafana' WHERE name = '{TEST_MODE}' RETURNING name"
        )
        t.assertNotIn("error", result)
        t.assertEqual(sql(f"SELECT f0_hz, updated_by FROM mode_settings WHERE name = '{TEST_MODE}'"), "33.5|vm-test-grafana")
        result = query_settings("SELECT count(*)::float8 AS n FROM files")
        t.assertIn("permission denied", result.get("error", ""))
        remove_test_mode()
        # An entry in the logbook, with a time as the form sends it. The data
        # source expands its macros even inside a string, but finds none in hex.
        result = query_settings(logbook_write(LOGBOOK_TEXT, "vm-test-grafana", t="'2026-03-01T10:00:00+01:00'"))
        t.assertNotIn("error", result)
        (entry,) = result["frames"][0]["data"]["values"][0]
        t.assertEqual(logbook_text(str(entry)), LOGBOOK_TEXT.encode().hex())
        t.assertEqual(sql(f"SELECT t = '2026-03-01T09:00:00Z' FROM logbook WHERE id = {entry}"), "t")

    with subtest("Grafana: the eight dashboards are in folder POLONAISE"):
        folder_uids = set()
        for uid in DASHBOARD_UIDS:
            machine.wait_until_succeeds(f"{CURL} {GRAFANA}/api/dashboards/uid/{uid}", timeout=120)
            found = api(f"/api/dashboards/uid/{uid}")
            t.assertEqual(found["dashboard"]["uid"], uid)
            t.assertEqual(found["meta"]["folderTitle"], "POLONAISE", uid)
            folder_uids.add(found["meta"]["folderUid"])
        t.assertEqual(len(folder_uids), 1, "the dashboards are spread over several folders")

    with subtest("Grafana: the four alert rules are provisioned"):
        rules = api("/api/v1/provisioning/alert-rules")
        t.assertEqual(sorted(rule["uid"] for rule in rules), RULE_UIDS)
        for rule in rules:
            t.assertEqual(rule["ruleGroup"], "poldq", rule["uid"])
            t.assertIn(rule["folderUID"], folder_uids, "alert rule is not in folder POLONAISE")

    with subtest("Grafana: every alert rule is evaluated, without error"):
        # "Provisioned" only means that Grafana has stored the rules. Here
        # Grafana must also have run each of them: the query in PostgreSQL,
        # then the comparison with the threshold. Two of the rules keep
        # their last state when the query fails (execErrState KeepLast in
        # rules.json); a broken one would stay silent for ever.
        def rule_problems() -> list[str]:
            rules = poldq_rules()
            if sorted(rules) != RULE_UIDS:
                return [f"rules in group poldq: {sorted(rules)}"]
            problems = []
            for uid, rule in rules.items():
                # Year 1 is how Grafana writes "never".
                if rule["lastEvaluation"].startswith("0001-"):
                    problems.append(f"{uid}: not evaluated yet")
                # Grafana also says "ok" for a rule it has not run yet, and
                # for a KeepLast rule whose query failed; hence the checks
                # before and after this one.
                if rule["health"] != "ok":
                    problems.append(f"{uid}: health {rule['health']}: {rule.get('lastError')}")
                # One entry per result row of the query. A failed query
                # shows here, for example as "Normal (Error, KeepLast)".
                states = [alert["state"] for alert in rule.get("alerts", [])]
                if not states or any(state not in ["Normal", "Pending", "Alerting"] for state in states):
                    problems.append(f"{uid}: alert states {states}")
            # What the rules must say about this machine by now: the worker
            # is alive and its passes succeed again, and the newest
            # synthetic file is from April 2026.
            if rules["poldq-heartbeat"]["state"] != "inactive":
                problems.append(f"poldq-heartbeat: {rules['poldq-heartbeat']['state']}, expected inactive")
            if rules["poldq-no-new-file"]["state"] not in ["pending", "firing"]:
                problems.append(f"poldq-no-new-file: {rules['poldq-no-new-file']['state']}, expected pending or firing")
            # The readout rule counts only files with data of the last 7
            # days, and the synthetic files are older.
            if rules["poldq-readout"]["state"] != "inactive":
                problems.append(f"poldq-readout: {rules['poldq-readout']['state']}, expected inactive")
            return problems

        def all_rules_fine(last_try: bool) -> bool:
            problems = rule_problems()
            if last_try:
                print("\n".join(problems))
            return not problems

        t.assertEqual(sql("SELECT ok FROM heartbeat WHERE worker = 'poldq'"), "t")
        # The rules run once a minute; poldq-heartbeat was pending or firing
        # earlier in this test and goes back at its next run.
        retry(all_rules_fine, 300)

    with subtest("Grafana: Slack contact point and notification policy"):
        contact_points = api("/api/v1/provisioning/contact-points")
        t.assertIn(("poldq-slack", "slack"), [(c["name"], c["type"]) for c in contact_points])
        t.assertEqual(api("/api/v1/provisioning/policies")["receiver"], "poldq-slack")

    with subtest("the archive is unchanged"):
        t.assertEqual(archive_listing(), archive_before)

    with subtest("mock mode: a timer writes files, the worker processes them and cannot write there"):
        switched_at = sql("SELECT now()")
        machine.succeed(f"{MOCK_SYSTEM}/bin/switch-to-configuration test")
        settings = tomllib.loads(machine.succeed("cat /etc/poldq/poldq.toml"))
        t.assertEqual(settings["archive"]["root"], MOCK_ARCHIVE)
        # The run folder is there before the first file: an archive without
        # a run folder would fail every pass.
        t.assertEqual(machine.succeed(f"stat --format '%U %a' {MOCK_RUN}").strip(), "poldq 755")
        machine.succeed("systemctl is-active poldq-mock.timer")
        t.assertEqual(unit_property("poldq-mock.timer", "Unit"), "poldq-mock.service")
        # The only unit that may write to the mock archive, and only into
        # its run folder; it waits for the mock archive's file system.
        t.assertEqual(unit_property("poldq-mock.service", "ReadWritePaths"), MOCK_RUN)
        t.assertIn(MOCK_ARCHIVE, unit_property("poldq-mock.service", "RequiresMountsFor").split())
        # The worker's own read-only bind of the mock archive. (Under /srv
        # ProtectSystem=strict alone would refuse writes as well, so the
        # refusal further down does not show the bind by itself.)
        t.assertIn(MOCK_ARCHIVE, unit_property("poldq.service", "BindReadOnlyPaths"))
        # The timer fires once a minute; this does not wait for it.
        try:
            machine.succeed("systemctl start poldq-mock.service")
        except Exception:
            show_logs("poldq-mock.service")
            raise
        written = machine.succeed(f"find {MOCK_ARCHIVE} -name '*.tdms'").split()
        print(written)
        t.assertGreater(len(written), 0, "poldq-mock.service wrote no file")
        # No temporary file is left behind.
        t.assertEqual(machine.succeed(f"find {MOCK_ARCHIVE} -name '.*' -type f").strip(), "")

        # The switch restarted the worker with the new archive.
        machine.wait_until_succeeds("systemctl is-active poldq.service", timeout=120)

        def mock_file_stored(_last_try: bool) -> bool:
            return sql(f"SELECT count(*) FROM files WHERE processed_at > '{switched_at}' AND error IS NULL") != "0"

        try:
            retry(mock_file_stored, 300)
        except Exception:
            show_logs("poldq.service")
            print(sql(f"SELECT path, quality, error FROM files WHERE processed_at > '{switched_at}'"))
            raise
        print(sql(f"SELECT path FROM files WHERE processed_at > '{switched_at}'"))

        pid = unit_property("poldq.service", "MainPID")
        t.assertNotEqual(pid, "0", "poldq.service has no main process")
        refused_write = machine.fail(f"nsenter --target {pid} --mount touch {MOCK_ARCHIVE}/written-by-the-worker 2>&1")
        t.assertIn("Read-only file system", refused_write)

    with subtest("mock mode: old synthetic files and their copies are deleted, the run folder stays"):
        # systemd-tmpfiles-clean.service runs once a day. It deletes the
        # files of the two run folders RunMock whose modification time is
        # more than a day old, and nothing else.
        machine.succeed("systemctl is-active systemd-tmpfiles-clean.timer")
        # No new file from here on, none half written, none pending.
        machine.succeed("systemctl stop poldq-mock.timer")
        # A run in progress is "activating"; afterwards the unit is inactive.
        machine.wait_until_succeeds(
            "systemctl show --property ActiveState --value poldq-mock.service | grep -qx inactive", timeout=120
        )
        stopped_at = sql("SELECT now()")
        wait_for_heartbeat(f"ok AND n_pending = 0 AND at > '{stopped_at}'")
        mock_files = machine.succeed(f"find {MOCK_RUN} {MOCK_COPIES} -type f").split()
        print(mock_files)
        t.assertTrue(any(path.endswith(".flac") for path in mock_files), "no FLAC copy of a mock file")
        # An old file beside RunMock in the same folder must stay.
        elsewhere = "${mockCompressed}/OtherRun/old-file"
        machine.succeed(f"mkdir -p $(dirname {elsewhere}) && touch {elsewhere}")
        # In one command, so that the worker does not take the files whose
        # time was changed for new ones before they are gone. The rules of
        # everything under /srv/data, where mock mode writes.
        machine.succeed(
            f"touch --date '2 days ago' {' '.join(mock_files)} {elsewhere}"
            " && systemd-tmpfiles --clean --prefix=/srv/data"
        )
        cleaned_at = sql("SELECT now()")
        t.assertEqual(machine.succeed(f"find {MOCK_RUN} {MOCK_COPIES} -type f").strip(), "")
        machine.succeed(f"test -f {elsewhere}")
        # The worker's passes over the empty run folder succeed.
        wait_for_heartbeat(f"ok AND at > '{cleaned_at}'")

    with subtest("wall: PostgreSQL 17 (system.stateVersion 26.05), with the schema and grants"):
        wall.wait_for_unit("poldq-init-db.service")
        version = wall.succeed(psql_command("SHOW server_version_num", "grafana")).strip()
        t.assertTrue(version.startswith("17"), version)

    with subtest("wall: the worker gives way to everything else and has a memory limit"):
        wall.wait_for_unit("poldq.service")
        shown = wall.succeed(
            "systemctl show --property MemoryMax,MemorySwapMax,Nice,CPUWeight,IOSchedulingClass,Environment poldq.service"
        )
        unit: dict[str, str] = {}
        for line in shown.splitlines():
            key, _, value = line.partition("=")
            unit[key] = value
        print(unit)
        # worker.jobs is 2 (the default): 1 GiB + 2 x 2.5 GiB, and no swap.
        t.assertEqual(unit["MemoryMax"], str(6144 * 1024 * 1024))
        t.assertEqual(unit["MemorySwapMax"], "0")
        t.assertEqual(unit["Nice"], "10")
        t.assertEqual(unit["CPUWeight"], "20")
        t.assertIn(unit["IOSchedulingClass"], ["3", "idle"])
        for variable in ["OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "NUMPY_MADVISE_HUGEPAGE=0"]:
            t.assertIn(variable, unit["Environment"].split())

    with subtest("wall: a few synthetic files, for the wall display to show"):
        wall.succeed("systemctl stop poldq-start.timer poldq.service")
        wall.succeed(f"cd /tmp && sudo -u poldq poldq synth {ARCHIVE} --run {RUN} --files 3 --seconds 20")
        wall.succeed("systemctl start poldq-start.timer poldq.service")
        wall.wait_until_succeeds(psql_command("SELECT count(*) FROM files", "grafana") + " | grep -qx 3", timeout=300)

    with subtest("wall: the replay writes the old files with their time moved, and they are processed"):
        # A source run folder laid out like the real ones (files in TDMS/),
        # of files as long as one stretch of the fine spectrum.
        wall.succeed(
            "cd /tmp && poldq synth /srv/replay-source --run Run01_test --files 3 --seconds 600"
            " && mkdir /srv/replay-source/Run01_test/TDMS"
            " && mv /srv/replay-source/Run01_test/*.tdms /srv/replay-source/Run01_test/TDMS/"
        )
        wall.succeed("systemctl list-timers poldq-replay.timer | grep -q poldq-replay")
        wall.succeed("systemctl start poldq-replay.service")
        replayed = f"{ARCHIVE}/Replay_Run01_test/TDMS"
        t.assertEqual(wall.succeed(f"ls {replayed} | grep -c '^TDMS_.*[.]tdms$'").strip(), "3")
        # Written by the replay's unit, which can write nowhere else.
        t.assertEqual(wall.succeed(f"stat --format %U {replayed}/$(ls {replayed} | head -1)").strip(), "poldq")
        wall.succeed("systemctl start poldq-replay.service")      # again: nothing new
        t.assertEqual(wall.succeed(f"ls -A {replayed} | wc -l").strip(), "3")
        wall.wait_until_succeeds(
            psql_command("SELECT count(*) FROM files WHERE run = 'Replay_Run01_test'", "grafana") + " | grep -qx 3",
            timeout=300)
        # Amplitude and temperature of the calibrated mode, as the wall display reads them.
        rows = wall.succeed(psql_command(
            "SELECT count(*) FILTER (WHERE t_k > 0), count(*) FILTER (WHERE amp_rms_v > 0.05) "
            "FROM mode_temperature WHERE mode = 'mode1' AND path LIKE 'Replay_Run01_test/%'", "grafana")).strip().split("|")
        t.assertNotEqual(rows[0], "0")
        t.assertEqual(rows[0], rows[1])
        # The fine spectrum of a file of 600 s: one whole stretch, and the 5
        # bins around its strongest of 41 to 42 Hz hold the mean square of the
        # synthetic line at 41.3125 Hz (half way between two bins), 0.1^2/2 V^2,
        # which is what dashboard mode takes for the line's power.
        stretches, power = wall.succeed(psql_command(
            "WITH b AS (SELECT r.stretches, r.df_hz, u.i, 10 ^ (u.db / 1000.0::float8) AS psd"
            " FROM spectra_fine r CROSS JOIN LATERAL unnest(r.db) WITH ORDINALITY AS u (db, i)"
            " WHERE r.path = (SELECT min(path) FROM files WHERE run = 'Replay_Run01_test') AND r.hz = 41),"
            " top AS (SELECT i FROM b ORDER BY psd DESC NULLS LAST LIMIT 1)"
            " SELECT max(b.stretches), sum(b.psd * b.df_hz) FROM b, top WHERE abs(b.i - top.i) <= 2",
            "grafana")).strip().split("|")
        t.assertEqual(stretches, "1")
        t.assertLess(abs(float(power) / 0.005 - 1), 0.02, power)

    def query_request(uid: str, raw_sql: str) -> dict:
        """One query as a panel or a form sends it to Grafana's /api/ds/query."""
        return {
            "from": "now-1h",
            "to": "now",
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"type": "grafana-postgresql-datasource", "uid": uid},
                    "format": "table",
                    "rawSql": raw_sql,
                }
            ],
        }


    def wall_sql(query: str, user: str = "grafana") -> str:
        return wall.succeed(psql_command(query, user)).strip()


    def f0_after(client, url: str, f0: float, *options: str) -> float:
        """Ask Grafana at url (its /api/ds/query) to set the f0 of the test
        mode on wall through data source poldq-settings, as the forms do,
        with more curl options; then the f0 that the database holds."""
        request = query_request(
            "poldq-settings", f"UPDATE mode_settings SET f0_hz = {f0} WHERE name = '{TEST_MODE}' RETURNING name"
        )
        print(client.execute(
            "curl --silent --show-error --max-time 30 --header 'Content-Type: application/json' "
            + " ".join(shlex.quote(option) for option in options)
            + f" --data {shlex.quote(json.dumps(request))} {shlex.quote(url)}"
        )[1])
        return float(wall_sql(f"SELECT f0_hz FROM mode_settings WHERE name = '{TEST_MODE}'"))


    # The organisation of the forms, as the browser names it in every request.
    ORG = ["--header", "X-Grafana-Org-Id: 2"]
    VPN_QUERY = f"{WALL_GRAFANA}/api/ds/query"
    LAB_QUERY = "http://wall:3000/api/ds/query"

    with subtest("wall: everyone may read Grafana, on port 3000 and 80"):
        wall.wait_for_unit("grafana.service")
        wall.wait_for_unit("nginx.service")
        wall.wait_for_open_port(3000)
        wall.wait_for_open_port(80)
        hub.wait_for_unit("wireguard-wg0.service")
        wall.wait_for_unit("wireguard-wg0.service")
        hub.wait_until_succeeds("ping -c 1 -W 2 ${wallVpn}", timeout=120)
        hub.wait_until_succeeds(f"curl --silent --fail {WALL_GRAFANA}/api/health", timeout=300)
        # The dashboards, on the VPN and, for anonymous visitors, on the lab
        # network, on either port ...
        for client, base in [(hub, WALL_GRAFANA), (lab, "http://wall:3000"), (lab, "http://wall")]:
            overview = json.loads(client.succeed(f"curl --silent --fail {base}/api/dashboards/uid/poldq-overview"))
            t.assertEqual(overview["dashboard"]["uid"], "poldq-overview")
        # ... read through the read-only data source, as a panel does ...
        count = query_request("poldq-pg", "SELECT count(*)::float8 AS n FROM files")
        reply = json.loads(lab.succeed(
            "curl --silent --fail --header 'Content-Type: application/json'"
            f" --data {shlex.quote(json.dumps(count))} {LAB_QUERY}"
        ))
        t.assertGreater(reply["results"]["A"]["frames"][0]["data"]["values"][0][0], 0)
        # ... and the alert rules with their states, which the wall display's
        # list of alerts reads. Grafana provisions them after it answers.
        def anonymous_rules(_last_try: bool) -> bool:
            status, out = lab.execute("curl --silent --fail http://wall:3000/api/prometheus/grafana/api/v1/rules")
            if status != 0:
                return False
            found = json.loads(out)
            return sorted(rule["uid"] for group in found["data"]["groups"] for rule in group["rules"]) == RULE_UIDS

        retry(anonymous_rules, 120)
        # ... but not Grafana's administration.
        hub.fail(f"curl --silent --fail {WALL_GRAFANA}/api/admin/settings")
        lab.fail("curl --silent --fail http://wall:3000/api/admin/settings")
        # The mode settings and the levitations are on page Calibration, for
        # everyone to read; only the forms are kept from anonymous visitors.
        page = json.loads(lab.succeed("curl --silent --fail http://wall:3000/api/dashboards/uid/poldq-calibration"))
        t.assertIn("Mode settings", [panel["title"] for panel in page["dashboard"]["panels"]])
        # The machine itself (the wall display) uses 127.0.0.1.
        wall.succeed("curl --silent --fail http://127.0.0.1:3000/api/health")
        # The bare address leads to the display's dashboard.
        home = json.loads(lab.succeed("curl --silent --fail http://wall:3000/api/dashboards/home"))
        t.assertEqual(home["redirectUri"], "/d/poldq-modes?orgId=1")
        # Grafana Live is off: browsers open no websocket.
        frontend = json.loads(lab.succeed("curl --silent --fail http://wall:3000/api/frontend/settings"))
        t.assertFalse(frontend["liveEnabled"])

    with subtest("wall: only the VPN, the machine itself, or a member of organisation Settings, changes the mode settings"):
        wall.wait_for_unit("poldq-grafana-settings.service")
        wall_sql(ADD_TEST_MODE, "poldq")
        clients = {"lab": lab, "hub": hub, "wall": wall}
        refused = [
            # Anonymous, from the lab network: in the main organisation, which
            # has no data source poldq-settings, whatever organisation the
            # request names, on either port.
            ("lab", LAB_QUERY, []),
            ("lab", LAB_QUERY + "?orgId=2", ORG),
            ("lab", "http://wall/api/ds/query", ORG),
            # Headers that would make it the user of the VPN, or a visitor from
            # it or from the machine itself.
            ("lab", LAB_QUERY, [*ORG, "--header", "X-Poldq-User: trusted-network",
                                "--header", "X-Forwarded-For: ${hubVpn}", "--header", "X-Real-IP: ${hubVpn}"]),
            ("lab", LAB_QUERY, [*ORG, "--header", "X-Poldq-User: admin"]),
            ("lab", LAB_QUERY, [*ORG, "--header", "Host: 127.0.0.1",
                                "--header", "X-Forwarded-For: 127.0.0.1", "--header", "X-Real-IP: 127.0.0.1"]),
            # hub, but not through the VPN.
            ("hub", LAB_QUERY, ORG),
            # Through the VPN, but under a name that is not this machine's: what
            # a page of another site in a browser on the VPN sends (DNS rebinding) ...
            ("hub", VPN_QUERY, [*ORG, "--header", "Host: grafana.example.org"]),
            # ... from a page of another site (Grafana's check of Origin) ...
            ("hub", VPN_QUERY, [*ORG, "--header", "Origin: http://grafana.example.org"]),
            # ... or with a login cookie that is not valid: a login counts, not the VPN.
            ("hub", VPN_QUERY, [*ORG, "--cookie", "grafana_session=0123456789abcdef"]),
            # The machine itself, but from its address on the VPN to 127.0.0.1,
            # under a name that is not its own, or with a login cookie.
            ("wall", f"{GRAFANA}/api/ds/query", [*ORG, "--interface", "${wallVpn}"]),
            ("wall", f"{GRAFANA}/api/ds/query", [*ORG, "--header", "Host: grafana.example.org"]),
            ("wall", f"{GRAFANA}/api/ds/query", [*ORG, "--cookie", "grafana_session=0123456789abcdef"]),
        ]
        for n, (name, url, options) in enumerate(refused):
            t.assertEqual(f0_after(clients[name], url, 20.0 + n, *options), 10.0, f"{name} {url} {options}")
        # The first of those three does reach Grafana, which takes it for an anonymous visitor.
        code = wall.succeed(
            f"curl --silent --output /dev/null --write-out '%{{http_code}}' --interface ${wallVpn} {GRAFANA}/api/user"
        )
        t.assertEqual(code, "401")

        # Through the VPN, without a login, as Grafana's user trusted-network;
        # on port 80 too.
        user = json.loads(hub.succeed(f"curl --silent --fail {WALL_GRAFANA}/api/user"))
        t.assertEqual(user["login"], "trusted-network")
        t.assertEqual(f0_after(hub, VPN_QUERY, 11.0, *ORG), 11.0)
        t.assertEqual(f0_after(hub, "http://${wallVpn}/api/ds/query", 12.0, *ORG), 12.0)
        # The machine to itself, as the wall display: the same user, to
        # 127.0.0.1 and to its own address on the VPN.
        for base in [GRAFANA, WALL_GRAFANA]:
            user = json.loads(wall.succeed(f"curl --silent --fail {base}/api/user"))
            t.assertEqual(user["login"], "trusted-network", base)
        t.assertEqual(f0_after(wall, f"{GRAFANA}/api/ds/query", 13.0, *ORG), 13.0)
        t.assertEqual(f0_after(wall, VPN_QUERY, 14.0, *ORG), 14.0)
        # trusted-network is one user for every visitor from the VPN. Grafana
        # keeps the organisation a user switches to, which a link on any web
        # page can do; but for this user a request that names no organisation
        # stays in the main one, where the others find the dashboards.
        hub.succeed(f"curl --silent --output /dev/null {WALL_GRAFANA}/profile/switch-org/2")
        switched = json.loads(wall.succeed(f"{CURL} '{GRAFANA}/api/users/lookup?loginOrEmail=trusted-network'"))
        t.assertEqual(switched["orgId"], 2)
        hub.succeed(f"curl --silent --fail {WALL_GRAFANA}/api/dashboards/uid/poldq-overview")
        # The page of the forms: there on the VPN; for an anonymous visitor
        # Grafana asks for a login first.
        hub.succeed(f"curl --silent --fail {IN_SETTINGS} {WALL_GRAFANA}/api/dashboards/uid/poldq-settings")
        lab.fail(f"curl --silent --fail {IN_SETTINGS} http://wall:3000/api/dashboards/uid/poldq-settings")
        to_login = lab.succeed(
            "curl --silent --output /dev/null --write-out '%{http_code} %{redirect_url}'"
            " 'http://wall:3000/d/poldq-settings?orgId=2'"
        )
        t.assertRegex(to_login, r"^302 http://wall:3000/login")

        # People with an account, which the admin makes: a member of
        # organisation Settings changes the settings from anywhere, on either
        # port (a login cookie belongs to the host name, not the port); a
        # login alone changes nothing.
        def log_in(login: str) -> None:
            """Log in on lab as a browser does; the cookie goes to /tmp/<login>."""
            form = {"user": login, "password": login + "-password"}
            lab.succeed(
                f"curl --silent --fail --cookie-jar /tmp/{login} --header 'Content-Type: application/json'"
                f" --data {shlex.quote(json.dumps(form))} http://wall:3000/login"
            )

        for login in ["member", "outsider"]:
            account = {"name": login, "login": login, "password": login + "-password"}
            wall.succeed(
                f"{CURL} --header 'Content-Type: application/json'"
                f" --data {shlex.quote(json.dumps(account))} {GRAFANA}/api/admin/users"
            )
            log_in(login)
        membership = {"loginOrEmail": "member", "role": "Viewer"}
        wall.succeed(
            f"{CURL} --header 'Content-Type: application/json'"
            f" --data {shlex.quote(json.dumps(membership))} {GRAFANA}/api/orgs/2/users"
        )
        t.assertEqual(f0_after(lab, LAB_QUERY, 15.0, *ORG, "--cookie", "/tmp/member"), 15.0)
        t.assertEqual(f0_after(lab, "http://wall/api/ds/query", 16.0, *ORG, "--cookie", "/tmp/member"), 16.0)
        t.assertEqual(f0_after(lab, LAB_QUERY, 30.0, *ORG, "--cookie", "/tmp/outsider"), 16.0)
        members = json.loads(wall.succeed(f"{CURL} {GRAFANA}/api/orgs/2/users"))
        t.assertEqual(sorted(member["login"] for member in members), ["admin", "member", "trusted-network"])

        # Grafana starts again, and poldq-grafana-settings with it, over what
        # it made before: the same rules.
        def settings_run() -> str:
            return wall.succeed("systemctl show --property InvocationID --value poldq-grafana-settings.service").strip()

        before = settings_run()
        wall.succeed("systemctl restart grafana.service")
        wall.wait_until_succeeds(
            "systemctl is-active poldq-grafana-settings.service"
            " && systemctl show --property InvocationID --value poldq-grafana-settings.service"
            f" | grep -vqx {before}",
            timeout=300,
        )
        t.assertNotEqual(settings_run(), before)
        hub.wait_until_succeeds(f"curl --silent --fail {WALL_GRAFANA}/api/health", timeout=300)
        t.assertEqual(f0_after(hub, VPN_QUERY, 17.0, *ORG), 17.0)
        log_in("member")
        t.assertEqual(f0_after(lab, LAB_QUERY, 18.0, *ORG, "--cookie", "/tmp/member"), 18.0)
        t.assertEqual(f0_after(lab, LAB_QUERY, 31.0, *ORG), 18.0)
        wall_sql(f"DELETE FROM mode_settings WHERE name = '{TEST_MODE}'", "poldq")

    with subtest("wall: an anonymous visitor cannot write the logbook"):
        def wall_logbook(text: str, uid: str, *options: str) -> str:
            """Grafana's reply to an entry sent from the lab network."""
            request = query_request(uid, logbook_write(text, ""))
            return lab.execute(
                "curl --silent --show-error --max-time 30 --header 'Content-Type: application/json' "
                + " ".join(shlex.quote(option) for option in options)
                + f" --data {shlex.quote(json.dumps(request))} {LAB_QUERY}"
            )[1]

        # A member of organisation Settings can, the same way.
        wall_logbook("member", "poldq-settings", *ORG, "--cookie", "/tmp/member")
        t.assertEqual(wall_sql("SELECT count(*) FROM logbook WHERE text = 'member'"), "1")
        # Not through the forms' data source, which is not in the main
        # organisation, and not through the dashboards' one, which only reads.
        wall_logbook("anonymous", "poldq-settings", *ORG)
        t.assertIn("permission denied", wall_logbook("anonymous", "poldq-pg"))
        t.assertEqual(wall_sql("SELECT count(*) FROM logbook WHERE text = 'anonymous'"), "0")

    with subtest("wall: page Logbook is there for the VPN; its own request stores an entry as the visitor's login"):
        hub.succeed(f"curl --silent --fail {IN_SETTINGS} {WALL_GRAFANA}/api/dashboards/uid/poldq-logbook")
        lab.fail(f"curl --silent --fail {IN_SETTINGS} http://wall:3000/api/dashboards/uid/poldq-logbook")
        to_login = lab.succeed(
            "curl --silent --output /dev/null --write-out '%{http_code} %{redirect_url}'"
            " 'http://wall:3000/d/poldq-logbook?orgId=2&var-at=1893456000000&var-about=x'"
        )
        t.assertRegex(to_login, r"^302 http://wall:3000/login")
        # The request of the page's form, with what its script makes of a
        # typed entry, and the login that Grafana's page puts in its place.
        (form,) = [panel for panel in json.loads(wall.succeed(f"cat {LOGBOOK_PAGE}"))["panels"]
                   if panel["title"] == "Write in the logbook"]
        login = json.loads(hub.succeed(f"curl --silent --fail {WALL_GRAFANA}/api/user"))["login"]
        t.assertEqual(login, "trusted-network")
        text_hex = LOGBOOK_TEXT.encode().hex()
        filled = {
            "''${payload.t}": "'2030-03-10 14:00:00 Europe/Berlin'",
            "''${payload.t_end}": "NULL",
            "''${payload.text}": f"'{text_hex}'",
            "''${payload.who}": "'" + "AB".encode().hex() + "'",
            "''${__user.login:sqlstring}": f"'{login}'",
        }
        raw_sql = form["options"]["update"]["payload"]["rawSql"]
        for name, literal in filled.items():
            t.assertIn(name, raw_sql)
            raw_sql = raw_sql.replace(name, literal)
        request = shlex.quote(json.dumps(query_request("poldq-settings", raw_sql)))
        reply = json.loads(hub.succeed(
            f"curl --silent --fail --header 'Content-Type: application/json' {IN_SETTINGS}"
            f" --data {request} {VPN_QUERY}"
        ))
        (entry,) = reply["results"]["A"]["frames"][0]["data"]["values"][0]
        t.assertEqual(
            wall_sql("SELECT entered_as, who, encode(convert_to(text, 'UTF8'), 'hex'), t = '2030-03-10T13:00:00Z'"
                     f" FROM logbook WHERE id = {entry}"),
            f"trusted-network|AB|{text_hex}|t",
        )
        # The same request from the lab network, anonymous, stores nothing.
        lab.execute(
            f"curl --silent --show-error --max-time 30 --header 'Content-Type: application/json' {IN_SETTINGS}"
            f" --data {request} {LAB_QUERY}"
        )
        t.assertEqual(wall_sql(
            f"SELECT count(*) FROM logbook WHERE encode(convert_to(text, 'UTF8'), 'hex') = '{text_hex}'"
        ), "1")

    with subtest("wall: the wall display shows the dashboard and writes a picture of the screen"):
        wall.wait_for_unit("cage-tty1.service")
        wall.wait_until_succeeds("pgrep -u poldq-kiosk firefox", timeout=300)
        # Panel titles of the modes dashboard, read off the monitor.
        wall.wait_for_text("Mode amplitude|Mode temperature|Runs shown", timeout=600)
        # The time picker is on the screen, with the dashboard's own range.
        # The address hides the links, but neither the time picker nor the
        # variables.
        wall.wait_for_text("Last 24 hours", timeout=600)
        wall.succeed("pgrep -u poldq-kiosk -f 'firefox.*hideLinks=true'")
        wall.fail("pgrep -u poldq-kiosk -f 'firefox.*(hideTimePicker|hideVariables)'")
        wall.screenshot("wall")
        # A timer takes one every minute.
        wall.wait_for_file(KIOSK_PICTURE, timeout=300)
        t.assertEqual(wall.succeed(f"stat --format '%U %a' {KIOSK_PICTURE}").strip(), "poldq-kiosk 644")
        # A PNG, and not an empty screen (that would be a few kB).
        t.assertEqual(wall.succeed(f"head --bytes 4 {KIOSK_PICTURE} | od -An -c").split(), ["211", "P", "N", "G"])
        size = int(wall.succeed(f"stat --format %s {KIOSK_PICTURE}"))
        t.assertGreater(size, 20000, "the picture of the wall display is nearly empty")
        # Any user may read it, for example over ssh.
        wall.succeed(f"sudo -u nobody cat {KIOSK_PICTURE} > /dev/null")
        wall.succeed(f"cp {KIOSK_PICTURE} /tmp/kiosk-screen.png")
        wall.copy_from_machine("/tmp/kiosk-screen.png", "")

    with subtest("wall: if the browser ends, the wall display comes back by itself"):
        # In place of the proxy that does not exist, one that writes down what
        # the new browser asks it for.
        wall.succeed("systemd-run --unit=proxy-9 --property=StandardOutput=file:/tmp/proxy-9 nc -lk 127.0.0.1 9")
        wall.succeed("pkill -u poldq-kiosk firefox")
        wall.wait_until_succeeds("systemctl show --property NRestarts --value cage-tty1.service | grep -qx 1", timeout=120)
        wall.wait_until_succeeds("pgrep -u poldq-kiosk firefox", timeout=300)
        wall.wait_for_text("Mode amplitude|Mode temperature|Runs shown", timeout=600)
        # The pictures go on: the timer's service finds the new cage.
        wall.succeed(f"rm -f {KIOSK_PICTURE}; systemctl start poldq-kiosk-screenshot.service; test -s {KIOSK_PICTURE}")
        wall.screenshot("wall-after-restart")
        # Firefox's own services go to that proxy, not around it.
        wall.wait_until_succeeds("grep --text '^CONNECT ' /tmp/proxy-9", timeout=120)
        wall.succeed("systemctl stop proxy-9.service")

    with subtest("wall: at the wall display, in its Firefox, a person changes a mode, writes the logbook, crosses out"):
        # The display's Firefox and address, from the line of its program "exec <firefox> --kiosk <address>".
        (program,) = [line for line in wall.succeed(f"cat {KIOSK_PROGRAM}").splitlines() if line.startswith("exec ")]
        _, firefox, _, kiosk_url = shlex.split(program)
        # As a user without rights, with a home of its own; the pictures go to forms-browser/ of the output.
        pictures, home = "/tmp/forms-browser", "/tmp/forms-browser-home"
        wall.succeed(f"install -d -o nobody {pictures} {home}")

        def person(step: str, *what: str, address: str = kiosk_url) -> str:
            """One step of nix/forms-browser-test.py; what it printed."""
            status, out = wall.execute(
                f"cd {home} && sudo -u nobody env HOME={home} forms-browser-test --firefox {firefox}"
                f" --pictures {pictures} {shlex.quote(address)} {step} {shlex.join(what)} 2>&1"
            )
            print(out)
            t.assertEqual(status, 0, f"the person did not get through step {step}: its last line above says why")
            return out

        try:
            mode = "levitation = 'default' AND name = 'mode2'"
            row = f"SELECT row_to_json(s) FROM mode_settings s WHERE {mode}"
            before = wall_sql(row)
            person("settings", "default/mode2", "0.75")
            t.assertEqual(wall_sql(f"SELECT half_width_hz, updated_by FROM mode_settings WHERE {mode}"),
                          "0.75|trusted-network", "mode2's half width is not the one saved at the display")
            wall_sql(
                "UPDATE mode_settings s SET (half_width_hz, source, updated_at, updated_by) ="
                " (SELECT o.half_width_hz, o.source, o.updated_at, o.updated_by"
                f" FROM json_populate_record(s, '{before}') o) WHERE {mode}", "poldq")
            t.assertEqual(wall_sql(row), before, "mode2's settings are not back as before")

            # Byte for byte as typed: what the requests and Grafana's macros could change.
            text = "it's a \\ test\nof $__timeFilter(t), ''${run} and <b>bold</b> in the café"
            person("logbook", text, "wall tester")
            t.assertEqual(wall_sql(
                "SELECT encode(convert_to(who, 'UTF8'), 'hex'), entered_as FROM logbook"
                f" WHERE encode(convert_to(text, 'UTF8'), 'hex') = '{text.encode().hex()}'"
            ), "wall tester".encode().hex() + "|trusted-network",
                "the logbook has no entry with the typed text and who, byte for byte, as trusted-network")

            # The display's page over the half hour of the replay's files: points across the whole plot.
            span = wall_sql(
                "SELECT (extract(epoch FROM min(t)) * 1000)::bigint, (extract(epoch FROM max(t)) * 1000)::bigint"
                " FROM mode_temperature WHERE t_k IS NOT NULL AND path LIKE 'Replay_Run01_test/%'"
            ).split("|")
            panel = "Mode temperature (equipartition, kelvin)"
            out = person("point", panel, "checked", address=f"{kiosk_url}&from={span[0]}&to={span[1]}")
            at = int(out.rsplit("at=", 1)[1].split()[0])
            entry, t_ms, entered_as = wall_sql(
                "SELECT id, (extract(epoch FROM t) * 1000)::bigint, entered_as FROM logbook"
                f" WHERE text LIKE '{panel}, %: checked'"
            ).split("|")
            # When has whole seconds.
            t.assertEqual(int(t_ms), at // 1000 * 1000, "the entry's time is not that of the point")
            t.assertEqual(entered_as, "trusted-network", "the entry from the point is not entered as trusted-network")

            person("strike", entry)
            t.assertEqual(wall_sql(f"SELECT struck_at IS NOT NULL FROM logbook WHERE id = {entry}"), "t",
                          f"entry {entry} is not crossed out")
        finally:
            wall.copy_from_machine(pictures, "")

    with subtest("wall: a switch leaves the wall display on, and shows what it changed"):
        def cage_unit(name: str) -> str:
            return wall.succeed(f"systemctl show --property {name} --value cage-tty1.service").strip()

        pid = cage_unit("MainPID")
        t.assertNotEqual(pid, "0", "the wall display is not running")
        # A switch starts every active target again, in an order that differs
        # from run to run. A login prompt on tty1 ends the display unless
        # graphical.target comes last, so one switch may miss the fault. Here
        # in the order that always shows it:
        for target in ["graphical.target", "multi-user.target", "getty.target"]:
            wall.succeed(f"systemctl start {target}")
        t.assertEqual(cage_unit("MainPID"), pid, "starting the active targets ended the wall display")
        # A switch that changes nothing leaves the display alone.
        wall.succeed("/run/current-system/bin/switch-to-configuration test")
        t.assertEqual(cage_unit("MainPID"), pid, "a switch that changes nothing restarted the wall display")
        # One that changes the dashboard shows the new one.
        wall.succeed(f"{PRECALIBRATION_WALL}/bin/switch-to-configuration test")
        wall.wait_until_succeeds("pgrep -u poldq-kiosk -f 'firefox.*/d/poldq-precalibration'", timeout=300)
        t.assertEqual(cage_unit("ActiveState"), "active")
        wall.fail("systemctl is-active getty@tty1.service")
        # For a person to look at. (Not read by the test: the text
        # recognition of a whole dashboard takes many minutes.)
        wall.sleep(30)
        wall.screenshot("wall-after-switch")

    with subtest("wall: after the switch, changes still need the VPN, the machine itself or a login"):
        wall_sql(ADD_TEST_MODE, "poldq")
        t.assertEqual(f0_after(hub, VPN_QUERY, 19.0, *ORG), 19.0)
        t.assertEqual(f0_after(wall, f"{GRAFANA}/api/ds/query", 20.0, *ORG), 20.0)
        t.assertEqual(f0_after(lab, LAB_QUERY, 32.0, *ORG), 20.0)
        wall_sql(f"DELETE FROM mode_settings WHERE name = '{TEST_MODE}'", "poldq")

    with subtest("wall: a display left after use goes back to its own page, an untouched one stays"):
        # The same dashboard as before: the switch only adds the unit.
        wall.succeed(f"{RETURNING_WALL}/bin/switch-to-configuration test")
        wall.wait_for_unit("poldq-kiosk-return.service")
        wall.wait_until_succeeds("pgrep -u poldq-kiosk swayidle", timeout=60)
        restarts = int(cage_unit("NRestarts"))
        # A key counts after 10 s without input, swayidle's first timeout.
        wall.sleep(15)
        wall.send_key("shift")
        wall.wait_for_file("/run/poldq-kiosk-return/used", timeout=30)
        # A minute later the browser ends, and cage with it.
        wall.wait_until_succeeds(
            f"test $(systemctl show --property NRestarts --value cage-tty1.service) -gt {restarts}", timeout=150
        )
        t.assertEqual(int(cage_unit("NRestarts")), restarts + 1)
        wall.wait_until_succeeds("pgrep -u poldq-kiosk -f 'firefox.*/d/poldq-precalibration'", timeout=300)
        # Nobody touches the new display: it stays, past the minute.
        wall.sleep(130)
        t.assertEqual(int(cage_unit("NRestarts")), restarts + 1)
        wall.succeed("systemctl is-active poldq-kiosk-return.service")
        # Not because nothing watched it: swayidle is on the new cage, and
        # the use before the return is forgotten.
        wall.succeed("pgrep -u poldq-kiosk swayidle")
        wall.fail("test -e /run/poldq-kiosk-return/used")
  '';
}
