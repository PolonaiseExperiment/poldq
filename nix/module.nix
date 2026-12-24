# NixOS module: poldq worker + PostgreSQL + Grafana on one machine.
#
# Written for NixOS 26.11, and tested (nix/test.nix) with the nixpkgs of
# ../flake.lock: Grafana 13.3.2, Python 3.14, and PostgreSQL 18 on a machine
# whose system.stateVersion is "26.11" or 17 for "25.11" to "26.05", 16 for
# "24.11" to "25.05" (services.postgresql.package in nixpkgs release-26.11).
#
# Use it through the flake (nixosModules.default in ../flake.nix), which
# sets services.poldq.package. example-host.nix shows what a machine adds to
# its configuration.
#
# How the pieces start, in order:
#
#   postgresql.target      PostgreSQL is up; database poldq (owner: role
#                          poldq) and the roles grafana and poldq_settings
#                          exist. The NixOS PostgreSQL module does this from
#                          ensureDatabases and ensureUsers below.
#   poldq-init-db.service  As role poldq: role grafana is given SELECT on
#                          whatever poldq creates from then on, "poldq
#                          init-db" creates the tables and views, and role
#                          poldq_settings gets its rights on mode_settings,
#                          levitations and logbook.
#   poldq.service          The worker, "poldq run", in a sandbox.
#   grafana.service        Reads the database as role grafana; its forms
#                          write as role poldq_settings. It listens
#                          only on a unix socket, for nginx.
#   poldq-grafana-settings.service
#                          After Grafana: makes its organisation Settings,
#                          with the forms and their data source (see
#                          "Grafana" below).
#   nginx.service          Grafana on grafana.addr and grafana.port.
#
# More units, not part of that chain:
#
#   poldq-start.timer        Every 10 minutes: start poldq.service if it is
#                            not running. To keep the worker stopped:
#                              systemctl stop poldq-start.timer poldq
#                            and to let it run again:
#                              systemctl start poldq-start.timer poldq
#   poldq-reprocess.service  "poldq once --all" in the worker's sandbox, only
#                            when asked:
#                              systemctl start --no-block poldq-reprocess
#   poldq-backup.timer       Every day: a copy of what people typed into
#                            Grafana's forms (poldq-backup.service).
#   poldq-mock.timer         Only with services.poldq.mock.enable: writes one
#                            synthetic file into the mock archive every
#                            mock.intervalMinutes (poldq-mock.service).
#   poldq-replay.timer       Only with services.poldq.replay.enable: every
#                            minute, writes the files of the replay that are
#                            due (poldq-replay.service).
#
# All roles log in with PostgreSQL "peer" authentication: over the unix
# socket in /run/postgresql, a process running as system user X may be
# database role X, with no password. That is the NixOS default
# ("local all all peer" in services.postgresql.authentication). The one
# exception is role poldq_settings, which only system user grafana may use
# (a pg_ident map, see "PostgreSQL" below).
{
  config,
  lib,
  pkgs,
  utils,
  ...
}:

let
  inherit (lib)
    mkIf
    mkOption
    types
    ;

  cfg = config.services.poldq;

  stateDir = "/var/lib/poldq";
  # Where poldq-backup.service writes what people typed (see there).
  backupDir = "${stateDir}/backup";
  # Without a trailing "/", so that the prefix checks below hold for every
  # spelling ("/data/polonaise/" would otherwise slip past them).
  withoutSlash =
    path:
    let
      s = toString path;
    in
    if s == "/" then s else lib.removeSuffix "/" s;
  # A path as one word of a unit setting or of a tmpfiles.d line: in quotes,
  # because a folder on a file server may have a space in its name, which
  # would end the word. A backslash would begin an escape and a double quote
  # would end the quotes, so each gets a backslash before it; "%" is
  # doubled, because it would begin a specifier.
  quoted = path: "\"${lib.replaceStrings [ "\\" "\"" "%" ] [ "\\\\" "\\\"" "%%" ] path}\"";
  archiveRoot = withoutSlash cfg.archiveRoot;
  compressedRoot = withoutSlash cfg.compressedRoot;
  # The run folder that services.poldq.mock writes into, under archiveRoot;
  # the worker puts the FLAC copies of those files into the folder of the
  # same name under compressedRoot.
  mockRun = "RunMock";
  # The run folder that services.poldq.replay writes into.
  replaySource = withoutSlash cfg.replay.source;
  replayRun = "Replay_${baseNameOf replaySource}";

  # ---- the worker's configuration file ------------------------------------

  settingsFormat = pkgs.formats.toml { };

  # Keys the module fills in itself. services.poldq.settings is laid over
  # them; every key not mentioned keeps the default built into poldq
  # (../config/poldq.example.toml).
  defaultSettings = {
    archive.root = archiveRoot;
    # The transfer pipeline's list of the top-level folders it does not sync:
    # the old runs. Without a list the worker would process and compress
    # every folder of the archive.
    archive.ignore_file = "${cfg.package.pipelineRepo}/archive_ignore.txt";
    database.dsn = "postgresql:///poldq?host=/run/postgresql";
    compression.output_root = compressedRoot;
    # Write no FLAC copy while less than 10 GiB are free there. By default
    # the copies share a file system with PostgreSQL and Grafana, which stop
    # working when it is full.
    compression.min_free_bytes = 10737418240;
    # The codec checkout the package's own tests ran against.
    compression.pipeline_repo = "${cfg.package.pipelineRepo}";
  };
  finalSettings = lib.recursiveUpdate defaultSettings cfg.settings;
  configFile = settingsFormat.generate "poldq.toml" finalSettings;

  poldq = "${cfg.package}/bin/poldq --config ${configFile}";

  # ---- database grants -----------------------------------------------------

  # poldq-init-db.service runs two files of SQL as role poldq, one before
  # and one after "poldq init-db". Role poldq may issue the statements
  # because it owns the database (ensureDBOwnership below) and, since
  # PostgreSQL 15, with it the schema "public". Every statement can be
  # repeated, so the unit can run at every boot and after every upgrade.
  # "TABLES" includes views.

  # psql on the worker's database, stopping at the first error. The program
  # itself comes from the unit's "path".
  psql = "psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 --dbname ${lib.escapeShellArg finalSettings.database.dsn}";

  # BEFORE "poldq init-db". The last statement is the one that matters: from
  # then on every table and view that role poldq creates can be read by
  # role grafana from the moment it exists. "poldq init-db" drops all views
  # and creates them again each time it runs (see schema.sql), and a GRANT
  # issued afterwards would leave a moment in which Grafana gets "permission
  # denied" for the new views.
  grantsBeforeSql = pkgs.writeText "poldq-grants-before.sql" ''
    GRANT CONNECT ON DATABASE poldq TO grafana;
    GRANT USAGE ON SCHEMA public TO grafana;
    ALTER DEFAULT PRIVILEGES FOR ROLE poldq IN SCHEMA public GRANT SELECT ON TABLES TO grafana;
  '';

  # AFTER "poldq init-db".
  #
  # The first statement does nothing on a database that this unit set up.
  # It is for tables that were there before the statements above first ran:
  # "poldq init-db" typed by hand before this module was enabled, or a
  # database restored from a dump without its privileges.
  #
  # The rest is for role poldq_settings, the role of the Grafana forms that
  # edit the modes, begin a levitation and write the logbook: it may read
  # tables mode_settings, levitations and logbook, change these columns of
  # the first, add a levitation or move its start, and add an entry to the
  # logbook or cross one out. It cannot delete anything, cannot change what
  # an entry says, and cannot read any other table or view. In the logbook
  # it can do more than the form does (check-sql holds only our own
  # dashboards to that): set struck_at of any entry to any time or back to
  # NULL, and write any entered_as. The tables must exist first, hence
  # after init-db. init-db never drops a table, so these rights stay.
  grantsAfterSql = pkgs.writeText "poldq-grants-after.sql" ''
    GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana;
    GRANT CONNECT ON DATABASE poldq TO poldq_settings;
    GRANT USAGE ON SCHEMA public TO poldq_settings;
    GRANT SELECT, UPDATE (f0_hz, half_width_hz, check_snr, conv_per_v, modal_mass, q, source, updated_at, updated_by) ON mode_settings TO poldq_settings;
    GRANT SELECT, INSERT (name, since, updated_by), UPDATE (since, updated_by) ON levitations TO poldq_settings;
    GRANT SELECT, INSERT (t, t_end, text, who, entered_as), UPDATE (struck_at) ON logbook TO poldq_settings;
  '';

  # ---- sandbox shared by all poldq services --------------------------------

  # Not used, on purpose:
  #   PrivateUsers            peer authentication needs the real user id.
  #   MemoryDenyWriteExecute  soundfile loads libsndfile through cffi, which
  #                           may need memory that is writable and executable.
  #   ProtectHome             the archive or the compressed copy may live
  #                           under /home; ProtectSystem=strict already makes
  #                           /home read-only.
  #   ProcSubset=pid          it hides /proc/cpuinfo, which numpy's linear
  #                           algebra library may read to recognise the CPU.
  hardening = {
    User = "poldq";
    Group = "poldq";
    # The whole file system is read-only (except /dev, /proc and /sys).
    # archiveSandbox below adds the two directories the worker may write to.
    ProtectSystem = "strict";
    PrivateTmp = true;
    # Keeps /dev/null, /dev/urandom and /dev/shm, which is all Python and its
    # multiprocessing module need.
    PrivateDevices = true;
    NoNewPrivileges = true;
    CapabilityBoundingSet = "";
    LockPersonality = true;
    ProtectClock = true;
    ProtectControlGroups = true;
    ProtectHostname = true;
    ProtectKernelLogs = true;
    ProtectKernelModules = true;
    ProtectKernelTunables = true;
    ProtectProc = "invisible";
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    # AF_UNIX for the PostgreSQL socket. The other two only matter if
    # settings.database.dsn is pointed at a TCP host.
    RestrictAddressFamilies = [
      "AF_UNIX"
      "AF_INET"
      "AF_INET6"
    ];
    SystemCallArchitectures = "native";
    # The same filter the NixOS Grafana unit uses.
    SystemCallFilter = [
      "@system-service"
      "~@privileged"
    ];
    # A system call outside the filter returns an error ("operation not
    # permitted") instead of killing the worker in the middle of a file.
    SystemCallErrorNumber = "EPERM";
  };

  # ---- shared by the two units that read the archive -----------------------
  # (poldq.service and poldq-reprocess.service)

  # Both need the database with its schema applied (Grafana wants it too).
  databaseUnits = [
    "postgresql.target"
    "poldq-init-db.service"
  ];

  # The worker and the timer that starts it again; poldq-reprocess.service
  # stops both and starts them again when it ends.
  workerUnits = [
    "poldq.service"
    "poldq-start.timer"
  ];

  # Start only after the file systems holding these paths are mounted, which
  # matters when the archive is a network mount. Without the mount the unit
  # does not start, and systemd does not try again by itself: that is what
  # poldq-start.timer is for.
  # The unit's view of the archive is set up when it starts: if the archive
  # is unmounted and mounted again later, run "systemctl restart poldq".
  archiveMounts = map quoted [
    archiveRoot
    compressedRoot
  ];

  # archiveRoot is a mount point of this machine: probably the real archive,
  # which the mock and the replay must not write into.
  archiveIsMounted = lib.any (fileSystem: fileSystem.mountPoint == archiveRoot) (
    lib.attrValues config.fileSystems
  );

  archiveSandbox = hardening // {
    WorkingDirectory = stateDir;
    # The archive is mounted read-only into the unit's private view of the
    # file system; not even root inside it could write there. That holds for
    # an archive inside one of the writable paths below too: systemd sets up
    # a path inside another after it (mount_path_compare in
    # src/core/namespace.c), so this read-only mount lies over them.
    BindReadOnlyPaths = [ (quoted archiveRoot) ];
    # The only places the unit can write to.
    ReadWritePaths = [
      stateDir
      (quoted compressedRoot)
    ];
    # Stopping. systemd sends SIGTERM to every process of the unit; that is
    # KillMode=control-group, the default, written out because the worker is
    # built for it. The worker then starts no new file and waits for the
    # files in progress, whose processes ignore the signal: about 10 s for a
    # file of 240 MB, and at most worker.jobs files are in progress. Whatever
    # still runs after TimeoutStopSec is killed (the default would be 90 s).
    # Nothing is lost by that: those files are processed again on the next
    # start, and a FLAC copy gets its final name only when it is complete.
    KillMode = "control-group";
    TimeoutStopSec = "5min";
    # Memory. A file of 240 MB in progress takes about 1.8 GiB with its FLAC
    # copy, so the unit gets 2.5 GiB for each
    # of worker.jobs files plus 1 GiB for the main process, and no swap: a
    # file too large for that (several GB, say) has its process
    # killed at once, instead of the machine swapping until it no longer
    # answers. The worker expects that: it tries
    # the file again and, if its process dies a second time, records the file
    # as failed. systemd's default (OOMPolicy=stop) would instead stop the
    # whole worker each time, and the file would never be recorded.
    # For another limit on a machine:
    #   systemd.services.poldq.serviceConfig.MemoryMax = "8G";
    MemoryMax = lib.mkDefault "${toString (1024 + 2560 * finalSettings.worker.jobs or 2)}M";
    MemorySwapMax = lib.mkDefault "0";
    OOMPolicy = "continue";
    # The worker gives way to everything else on the machine (PostgreSQL,
    # Grafana, the wall display, a person at the keyboard): lower CPU
    # priority, a fifth of the default CPU weight, and disk access only
    # when no one else needs the disk.
    Nice = 10;
    CPUWeight = 20;
    IOSchedulingClass = "idle";
  };

  # The environment of the same two units. One thread per process for
  # NumPy's linear algebra (OpenBLAS), and no advice from NumPy to use huge
  # pages. With the defaults each file's process runs a thread for every
  # core, and on a machine with many cores the threads compete: a 240 MB
  # file took nine times as long. Each file has a process of its own, so the
  # worker still uses worker.jobs cores.
  workerEnvironment = {
    OPENBLAS_NUM_THREADS = "1";
    OMP_NUM_THREADS = "1";
    NUMPY_MADVISE_HUGEPAGE = "0";
  };

  # ---- Grafana -------------------------------------------------------------

  # Copies of the generated Grafana files in the Nix store.
  dashboardsDir = builtins.path {
    path = ../grafana/dashboards;
    name = "poldq-dashboards";
  };
  alertRulesFile = builtins.path {
    path = ../grafana/alerting/rules.json;
    name = "poldq-alert-rules.json";
  };

  # Who may change what. Grafana lets every user of an organisation, an
  # anonymous one too, send any query to any data source of that
  # organisation (permissions per data source exist only in Grafana
  # Enterprise and Cloud). So the forms and their data source poldq-settings
  # are in an organisation of their own, Settings. Its members are the
  # people the admin made members, after logging in, and visitors from
  # grafana.trustedNetworks, and with grafana.trustThisMachine the machine
  # itself, without logging in: nginx names them to Grafana as user
  # trustedLogin (Grafana's auth proxy), a member that
  # poldq-grafana-settings makes. Anonymous visitors, the wall display
  # among them unless the machine trusts itself, are in the main
  # organisation (id 1), which has the read-only data source alone, and so
  # change nothing.
  #
  # Id and name: SETTINGS_ORG_ID and SETTINGS_ORG_NAME of grafana/build.py,
  # whose links name the id; trustedLogin is its TRUSTED_LOGIN.
  settingsOrg = {
    id = 2;
    name = "Settings";
  };
  trustedLogin = "trusted-network";
  # Whether nginx ever names trustedLogin.
  anyoneTrusted = cfg.grafana.trustedNetworks != [ ] || cfg.grafana.trustThisMachine;
  # The pages of the forms (settings and logbook), made by grafana/build.py
  # for that organisation.
  settingsPages = builtins.path {
    path = ../grafana/settings;
    name = "poldq-settings-pages";
  };
  # Role poldq_settings may change mode_settings, add or move a levitation,
  # and add an entry to the logbook or cross one out, and nothing else
  # (grantsAfterSql above). See the data source poldq below for url,
  # sslmode and maxOpenConns.
  settingsDatasource = pkgs.writeText "poldq-settings-datasource.json" (
    builtins.toJSON {
      name = "poldq-settings";
      uid = "poldq-settings";
      type = "grafana-postgresql-datasource";
      access = "proxy";
      url = "/run/postgresql";
      user = "poldq_settings";
      isDefault = true;
      jsonData = {
        database = "poldq";
        sslmode = "disable";
        maxOpenConns = 2;
      };
    }
  );

  # Grafana listens only on this unix socket, which belongs to nginx's
  # group: no other user of the machine reaches Grafana but through nginx.
  grafanaSocket = config.services.grafana.settings.server.socket;
  # The header in which nginx names the Grafana user of a visitor from a
  # trusted network. nginx sets it on every request, empty (that is: not
  # sent) for every other visitor, so that the same header from a browser
  # never reaches Grafana.
  userHeader = "X-Poldq-User";
  # The admin's password, handed to Grafana and to poldq-grafana-settings by
  # systemd, which reads the file as root.
  adminCredential = "admin-password:${toString cfg.grafana.adminPasswordFile}";

  # Organisation Settings through Grafana's HTTP API, as admin: Grafana
  # cannot make an organisation from a file, and stops if a provisioning
  # file names one that does not exist. Every step can be done again.
  settingsSetup = pkgs.writeShellScript "poldq-grafana-settings" ''
    set -euo pipefail
    PATH=${
      lib.makeBinPath [
        pkgs.coreutils
        pkgs.curl
        pkgs.jq
      ]
    }
    url=http://localhost
    org=${toString settingsOrg.id}
    jar=$(mktemp)
    # One request as admin; the answer on standard output.
    grafana() {
      curl --silent --show-error --fail-with-body --unix-socket ${grafanaSocket} \
        --cookie "$jar" --cookie-jar "$jar" --header 'Content-Type: application/json' "$@"
    }
    in_org() { grafana --header "X-Grafana-Org-Id: $org" "$@"; }

    until curl --silent --fail --output /dev/null --unix-socket ${grafanaSocket} $url/api/health; do
      sleep 1
    done
    jq --null-input --rawfile password "$CREDENTIALS_DIRECTORY/admin-password" \
      '{user: ${builtins.toJSON config.services.grafana.settings.security.admin_user}, password: ($password | trim)}' \
      | grafana --data @- --output /dev/null $url/login

    if ! grafana --output /dev/null $url/api/orgs/$org 2>/dev/null; then
      grafana --data '{"name": "${settingsOrg.name}"}' --output /dev/null $url/api/orgs
    fi
    if [ "$(grafana $url/api/orgs/$org | jq --raw-output .name)" != ${settingsOrg.name} ]; then
      echo "Grafana's organisation $org is not ${settingsOrg.name}; the dashboards link to it by that id" >&2
      exit 1
    fi

    if in_org --output /dev/null $url/api/datasources/uid/poldq-settings 2>/dev/null; then
      in_org --request PUT --data @${settingsDatasource} --output /dev/null $url/api/datasources/uid/poldq-settings
    else
      in_org --data @${settingsDatasource} --output /dev/null $url/api/datasources
    fi
    for page in ${settingsPages}/*.json; do
      jq --null-input --slurpfile page "$page" '{dashboard: $page[0], overwrite: true}' \
        | in_org --data @- --output /dev/null $url/api/dashboards/db
    done
    ${lib.optionalString anyoneTrusted ''

      # The first request in its name makes the user (Grafana's auth proxy,
      # auto_sign_up), in the main organisation only.
      curl --silent --show-error --fail --output /dev/null --unix-socket ${grafanaSocket} \
        --header '${userHeader}: ${trustedLogin}' $url/api/user
      if ! grafana $url/api/orgs/$org/users | jq --exit-status 'any(.login == "${trustedLogin}")' > /dev/null; then
        grafana --data '{"loginOrEmail": "${trustedLogin}", "role": "Viewer"}' --output /dev/null $url/api/orgs/$org/users
      fi
    ''}
  '';

  # Where Grafana's secret key is read from. If the operator gives no file,
  # grafana.service creates one on its first start (see preStart below).
  generatedSecretKey = "${config.services.grafana.dataDir}/poldq-secret-key";
  secretKeyFile =
    if cfg.grafana.secretKeyFile != null then toString cfg.grafana.secretKeyFile else generatedSecretKey;

  slack = cfg.slackWebhookFile != null;

  # Grafana plugins, both handed to Grafana from the Nix store
  # (services.grafana.declarativePlugins), so the machine needs no internet
  # access when Grafana starts and every file is checked against a hash.
  #
  # grafana-postgresql-datasource: from Grafana 13.2 on the PostgreSQL data
  # source is no longer part of Grafana but a separate plugin, with the same
  # id, from the same maker. nixpkgs has no package for it (grafanaPlugins
  # on release-26.11, 15 Dec 2026), so one release is pinned here with
  # grafanaPlugin, the function nixpkgs builds its own Grafana plugins with
  # (pkgs/servers/monitoring/grafana/plugins/grafana-plugin.nix). The zip
  # holds plugin.json, the web files and one statically linked program per
  # platform.
  #
  # volkovlabs-form-panel (Business Forms): the forms that edit tables
  # mode_settings and levitations and write the logbook. Pinned the same
  # way, and not taken from nixpkgs, because the forms' options in the
  # dashboards are written for this one version (FORM_PANEL_VERSION in
  # grafana/build.py; the VM test compares the two). nixpkgs release-26.11
  # has the same version from the same download.
  #
  # Both declare "grafanaDependency >=12.3.0" in their plugin.json. The VM
  # test (nix/test.nix) loads both into Grafana 13.3.2 (nixpkgs of
  # ../flake.lock).
  #
  # To update a plugin: version and sha256 (hex) of each package are listed
  # at https://grafana.com/api/plugins/<plugin id>/versions (packages ->
  # linux-amd64 / linux-arm64 / any -> sha256). hash below is the same
  # sha256 in SRI form: "sha256-" + base64 of the 32 bytes. For Business
  # Forms, change FORM_PANEL_VERSION with it and check the form's options.
  postgresPlugin =
    let
      version = "13.0.7"; # 4 Nov 2026
      download = "https://grafana.com/api/plugins/grafana-postgresql-datasource/versions/${version}/download";
    in
    pkgs.grafanaPlugins.grafanaPlugin {
      # The NixOS Grafana module names the plugin's directory after pname.
      pname = "grafana-postgresql-datasource";
      inherit version;
      packages = {
        linux-amd64 = {
          url = "${download}?os=linux&arch=amd64";
          hash = "sha256-vHIvwZQHM5CsX7+KSyRwlj6m+0mwrFyeRfpgNnnNEbg=";
        };
        linux-arm64 = {
          url = "${download}?os=linux&arch=arm64";
          hash = "sha256-ncU5nyrSm8gbqpWf4kZxbjFGhB8xyvvmO6lKjzpUzH8=";
        };
      };
      meta.license = lib.licenses.agpl3Only;
    };

  formPlugin =
    let
      version = "6.3.6"; # 3 Nov 2026
    in
    pkgs.grafanaPlugins.grafanaPlugin {
      pname = "volkovlabs-form-panel";
      inherit version;
      # grafana.com has one zip for every platform.
      packages.any = {
        url = "https://grafana.com/api/plugins/volkovlabs-form-panel/versions/${version}/download";
        hash = "sha256-Tp2LBbXM7iL8ukf1GKNIiKlvCgyITM0hiwrkvd+hGjQ=";
      };
      meta.license = lib.licenses.asl20;
    };

  # ---- wall display (services.poldq.kiosk) ---------------------------------

  kioskDir = "/var/lib/poldq-kiosk";
  kioskPicture = "${kioskDir}/screen.png";
  grafanaUrl = "http://127.0.0.1:${toString cfg.grafana.port}";
  # ?kiosk hides Grafana's menus but not the row of the dashboard's own
  # controls (time picker, variables, links). Grafana 13 reads these URL
  # keys to hide them one by one (DashboardControls of its Scenes code).
  # The time picker and the variables stay: with a mouse at the monitor,
  # anyone can set the time range, the runs and modes shown and, on the
  # pre-calibration wall, the frequency window of its spectra, and see what
  # the screen shows. The variables (and the switch of the Kicks markers)
  # stand left of the time picker, in its row of about 40 pixels. The screen
  # starts with the time range, the automatic refresh and the values saved
  # in the dashboard.
  kioskUrl = "${grafanaUrl}/d/${cfg.kiosk.dashboard}?kiosk&_dash.hideLinks=true";

  # Firefox for a screen nobody types on: nothing that asks a question,
  # nothing that waits for the internet, and no "restore the last session?"
  # page after a crash. Locked preferences, not policies: Firefox ignores the
  # policies of its package where /etc/firefox/policies exists, and
  # programs.firefox.enable makes that file.
  kioskFirefox = pkgs.wrapFirefox pkgs.firefox-unwrapped {
    extraPrefs = ''
      // Everything but this machine goes to a proxy that does not exist
      // (port 9, nothing listens there): no connection leaves the machine.
      lockPref("network.proxy.type", 1);
      lockPref("network.proxy.http", "127.0.0.1");
      lockPref("network.proxy.http_port", 9);
      lockPref("network.proxy.ssl", "127.0.0.1");
      lockPref("network.proxy.ssl_port", 9);
      lockPref("network.proxy.no_proxies_on", "127.0.0.1");
      // Firefox's own requests would go around a proxy that does not answer:
      // the first for pages, the second for its services (settings, add-ons).
      lockPref("network.proxy.failover_direct", false);
      lockPref("network.proxy.allow_bypass", false);
      // What would only try, again and again.
      lockPref("network.captive-portal-service.enabled", false);
      lockPref("network.connectivity-service.enabled", false);
      lockPref("dom.push.connection.enabled", false);
      lockPref("app.normandy.enabled", false);
      lockPref("datareporting.healthreport.uploadEnabled", false);
      lockPref("browser.safebrowsing.malware.enabled", false);
      lockPref("browser.safebrowsing.phishing.enabled", false);
      // Pages and questions in front of the dashboard.
      lockPref("browser.sessionstore.resume_from_crash", false);
      lockPref("browser.shell.checkDefaultBrowser", false);
      lockPref("browser.aboutwelcome.enabled", false);
      lockPref("browser.startup.homepage_override.mstone", "ignore");
      lockPref("startup.homepage_welcome_url", "");
      lockPref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);
      lockPref("datareporting.policy.firstRunURL", "");
      // A link that would open a new tab (the rule links of the list of
      // alerts) opens in this one: kiosk mode shows no tabs to go back to.
      lockPref("browser.link.open_newwindow", 1);
    '';
  };

  # The one program cage shows. When Firefox ends, cage ends (it waits for a
  # pipe that it hands to this program, so nothing else may be started from
  # here: it would hold the pipe open), and systemd starts both again.
  kioskProgram = pkgs.writeShellScript "poldq-kiosk" ''
    # A browser that finds no Grafana, or not the dashboard, shows an error
    # page and stays on it.
    until ${pkgs.curl}/bin/curl --silent --fail --max-time 10 --output /dev/null \
      ${grafanaUrl}/api/dashboards/uid/${cfg.kiosk.dashboard}; do
      sleep 5
    done
    exec ${kioskFirefox}/bin/firefox --kiosk ${lib.escapeShellArg kioskUrl}
  '';

  # A picture of exactly what the monitor shows, taken by grim through
  # cage's screencopy protocol, as the user cage runs as (its Wayland socket
  # is that user's alone). Without one the old picture goes, so that it
  # cannot pass for a display that is on.
  kioskScreenshot = pkgs.writeShellScript "poldq-kiosk-screenshot" ''
    export XDG_RUNTIME_DIR=/run/user/$(id -u)
    for socket in "$XDG_RUNTIME_DIR"/wayland-*; do
      if [ -S "$socket" ]; then
        export WAYLAND_DISPLAY=''${socket##*/}
        ${pkgs.grim}/bin/grim -t png ${kioskPicture}.new \
          && exec mv -f ${kioskPicture}.new ${kioskPicture}
      fi
    done
    rm -f ${kioskPicture} ${kioskPicture}.new
  '';

  # kiosk.returnAfter: swayidle on cage's socket ends the browser after that
  # many minutes without a key or the mouse, if someone used the display
  # since this unit started. swayidle runs a "resume" command only after its
  # own timeout: the first, 10 s, makes the next input after a pause leave a
  # mark; the second finds the mark, takes it and ends the browser.
  # "Failed to parse get BlockInhibited property" at each start is harmless:
  # swayidle asks logind for inhibitors even when, as here, it has no bus.
  kioskReturnMark = "/run/poldq-kiosk-return/used";
  kioskReturn = pkgs.writeShellScript "poldq-kiosk-return" ''
    export XDG_RUNTIME_DIR=/run/user/$(id -u)
    # No socket while cage starts again.
    while true; do
      for socket in "$XDG_RUNTIME_DIR"/wayland-*; do
        if [ -S "$socket" ]; then
          export WAYLAND_DISPLAY=''${socket##*/}
          exec ${pkgs.swayidle}/bin/swayidle \
            timeout 10 true resume ${lib.escapeShellArg "touch ${kioskReturnMark}"} \
            timeout ${toString (cfg.kiosk.returnAfter * 60)} \
            ${lib.escapeShellArg "rm ${kioskReturnMark} 2>/dev/null && pkill -u poldq-kiosk firefox"}
        fi
      done
      sleep 2
    done
  '';
in
{
  options.services.poldq = {
    enable = lib.mkEnableOption "the POLONAISE data quality worker (poldq) with its PostgreSQL database and Grafana";

    package = mkOption {
      type = types.package;
      description = ''
        The poldq package (nix/package.nix). The flake's
        `nixosModules.default` sets this; there is no other default.
      '';
    };

    archiveRoot = mkOption {
      type = types.path;
      example = "/data/polonaise";
      description = ''
        Root of the raw data archive: the directory that holds the run
        folders (`Run01_2026_April/` ...). The units `poldq.service` and
        `poldq-reprocess.service` see it read-only, whatever the permissions
        on the files are. A `poldq` command typed by hand does not run in
        that sandbox, so mount the archive read-only as well.

        If it is a network mount, the worker starts only while it is
        mounted. If the mount is missing (file server down when this machine
        boots), `poldq-start.timer` tries again every 10 minutes.

        A directory without a single run folder is taken for a share that
        is not mounted: the worker keeps running, reports a failed pass on
        every scan, and the Grafana alert `poldq-heartbeat` fires. That is
        also what happens on a new machine until the first run folder is
        there.

        An absolute path, written as a string in quotes. With
        {option}`services.poldq.mock.enable` it is the mock archive; see
        there.
      '';
    };

    mock = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Mock mode, for a demo or test machine without the real archive:
          a timer writes one synthetic TDMS file into the run folder
          `RunMock` of {option}`services.poldq.archiveRoot` every
          {option}`services.poldq.mock.intervalMinutes`, with data that end
          at the moment it is written. The worker processes those files
          like real ones. `RunMock` exists from the start, so the worker's
          passes succeed before the first file.

          Set {option}`services.poldq.archiveRoot` to a directory of its
          own on a large data disk, and
          {option}`services.poldq.compressedRoot` too; see
          {option}`services.poldq.mock.dataDisk`. The build stops if
          archiveRoot is a mount point listed in `fileSystems` (probably
          the real archive). Only the
          unit `poldq-mock.service` may write to archiveRoot, and only
          into `RunMock`; the worker sees it read-only.

          The synthetic files take about 3.5 GB a day, their FLAC copies
          (in `RunMock` under {option}`services.poldq.compressedRoot`)
          about 0.4 GB. Once a day `systemd-tmpfiles-clean.service` deletes
          the files of both folders that were written more than a day ago,
          so at most about two days of them are kept, about 8 GB. Their
          rows in the database stay.
        '';
      };

      dataDisk = mkOption {
        type = types.nullOr types.str;
        default = null;
        example = "/data";
        description = ''
          The data disk that must hold everything mock mode writes: if set,
          the build stops unless {option}`services.poldq.archiveRoot` and
          {option}`services.poldq.compressedRoot` both lie inside it. Not
          the disk of PostgreSQL and Grafana, which it would fill.
        '';
      };

      intervalMinutes = mkOption {
        type = types.ints.positive;
        default = 10;
        description = ''
          Minutes between two mock files, and the length of the data in
          each, so that one file follows the other. It must divide 60
          (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60): the timer fires at
          fixed minutes of the hour, which keeps the files evenly spaced.
        '';
      };
    };

    replay = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Replay of old data, for a demo or a test with real signals.
          Every minute a timer writes the DAQ files (`TDMS/TDMS_*.tdms`) of
          the run folder {option}`services.poldq.replay.source` whose data
          start in [from, from + hours) into the run folder
          `Replay_<name of the source folder>` of
          {option}`services.poldq.archiveRoot`: every sample unchanged,
          the start time moved by (start - from), each file once the moved
          end of its data has passed, as the DAQ writes a full file. The
          worker processes them like new files. A start in the past writes
          the files of the past at once; the rest follow in real time.
          When all are written, nothing more happens.

          Only `poldq-replay.service` may write to archiveRoot, and only
          into that run folder; the source is only read. Give archiveRoot a
          directory of its own, not the real archive. The copies take as
          much space as the old files (8 bytes a sample: about 35 GB for a
          day at 50 kHz), their FLAC copies a fraction of that; nothing is
          deleted.
        '';
      };

      source = mkOption {
        type = types.str;
        default = "";
        example = "/srv/old-data/Run01";
        description = "The run folder of the old data, outside archiveRoot. An absolute path, written as a string in quotes.";
      };

      from = mkOption {
        type = types.str;
        default = "";
        example = "2030-03-10T06:00:00Z";
        description = "Start of the old data to replay: ISO 8601 with a time zone.";
      };

      hours = mkOption {
        type = types.ints.positive;
        default = 24;
        description = "How many hours of old data to replay.";
      };

      start = mkOption {
        type = types.str;
        default = "";
        example = "2026-03-02T06:00:00Z";
        description = ''
          The time the data of `from` are given: ISO 8601 with a time zone.
          A fixed time, so that after a reboot the replay goes on where it
          was. A whole number of days after `from` keeps the time of day.
        '';
      };
    };

    compressedRoot = mkOption {
      type = types.path;
      default = "/var/lib/poldq/compressed";
      description = ''
        Where the FLAC copies are written, mirroring the layout of the
        archive. Created if missing, owned by user `poldq`. Must not be
        inside {option}`services.poldq.archiveRoot`.

        Put this on a file system of its own. The default shares one with
        PostgreSQL and Grafana (all three are under `/var/lib`), and when
        the copies fill it, those two stop working as well. Size: a copy
        takes a small part of its raw file; how small depends on the noise in
        the data.

        The module keeps 10 GiB free there: with less, no copy is written
        (`compression.min_free_bytes`). On a file system that holds only
        the copies, that reserve can be set to 0 with
        `settings.compression.min_free_bytes = 0`.

        If that file system is one of this machine's `fileSystems`, the
        worker starts only while it is mounted, so no copy lands on the
        system disk instead.
      '';
    };

    settings = mkOption {
      type = settingsFormat.type;
      default = { };
      example = lib.literalExpression ''
        {
          archive.runs = [ "Run01_2026_April" ];
          worker.jobs = 4;
        }
      '';
      description = ''
        Worker configuration, written to the TOML file passed to `poldq`.
        The keys and their defaults are in `config/poldq.example.toml`.

        The module sets `archive.root`, `compression.output_root`,
        `database.dsn`, `compression.pipeline_repo`, `archive.ignore_file`
        and `compression.min_free_bytes` (10 GiB; built-in default 0)
        itself. The first two can only be changed through
        {option}`services.poldq.archiveRoot` and
        {option}`services.poldq.compressedRoot`, because the sandbox of the
        service is built from those options.

        Which folders are processed: the module sets `archive.ignore_file`
        to `archive_ignore.txt` of the transfer pipeline (flake input
        `polonaise-data-pipeline`). The worker skips the top-level folders
        named there, which are the old runs the pipeline does not sync, and
        processes every other folder; a new run folder is picked up by
        itself. Without a list the worker processes and compresses the
        whole archive. The list is the one in the pinned checkout: it
        changes only when that flake input is updated.

        To choose the folders yourself, set `archive.runs`: only these
        folders are processed, and a new run must then be added by hand. A
        folder in the list is skipped even if `archive.runs` names it; to
        process one, also set `archive.ignore_file` to `""` (no list) or to
        a list of your own in the same format.
      '';
    };

    extraGroups = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "polonaise-data" ];
      description = ''
        Extra groups for the system user `poldq`, so that it can read the
        archive mount.
      '';
    };

    slackWebhookFile = mkOption {
      type = types.nullOr types.path;
      default = null;
      example = "/run/secrets/poldq-slack-webhook";
      description = ''
        File holding a Slack incoming-webhook URL, readable by user
        `grafana`. If set, Grafana gets the contact point `poldq-slack` and
        a notification policy that sends every alert to it. If it was never
        set, alerts are only visible inside Grafana.

        An absolute path, written as a string in quotes, to a file outside
        the Nix store (every user can read the store) and not under `/home`,
        `/root` or `/run/user` (the Grafana service cannot see those
        directories). Grafana does not start if the file cannot be read.

        Setting this back to null does NOT stop the Slack messages: Grafana
        keeps the contact point and the policy in its own database, and its
        web interface refuses to edit what came from a file. Grafana's way
        to remove them is again a provisioning file (its documentation,
        "Use configuration files to provision alerting resources"; not
        tried on a machine yet). With this option null, add these two lines
        to the machine's configuration for one `nixos-rebuild switch`, then
        delete the lines and switch again:

            services.grafana.provision.alerting.policies.settings.resetPolicies = [ 1 ];
            services.grafana.provision.alerting.contactPoints.settings.deleteContactPoints = [ { uid = "poldq-slack"; } ];
      '';
    };

    grafana = {
      addr = mkOption {
        type = types.str;
        default = "127.0.0.1";
        example = "0.0.0.0";
        description = ''
          Address on which nginx serves Grafana (Grafana itself listens
          only on a unix socket, for nginx). The default is reachable only
          from this machine. To serve one network only, for example a
          WireGuard VPN, listen on every address and open the port only on
          that network's interface:

              services.poldq.grafana.addr = "0.0.0.0";
              networking.firewall.interfaces.wg0.allowedTCPPorts = [ 3000 ];

          (This machine itself, the wall display included, then still uses
          127.0.0.1; the firewall keeps every other network out.)
        '';
      };

      port = mkOption {
        type = types.port;
        default = 3000;
        description = ''
          TCP port on which nginx serves Grafana. Grafana's links (in its
          alert messages, for example) name it, with
          {option}`services.poldq.grafana.domain`.
        '';
      };

      extraPorts = mkOption {
        type = types.listOf types.port;
        default = [ ];
        example = [ 80 ];
        description = ''
          More TCP ports on which nginx serves the same Grafana, on the same
          address and under the same rules: 80, for example, so that a
          browser needs no port number. Nothing else on the machine may
          listen there. The firewall is not opened for them.
        '';
      };

      trustedNetworks = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "10.100.0.0/24" ];
        description = ''
          Networks (an address, or a range like 10.100.0.0/24) whose
          visitors may change the mode settings and the levitations, and
          write the logbook, without logging in. Everyone else changes
          nothing without a login: only members of Grafana's organisation
          Settings reach the pages of the forms (Settings and Logbook) and
          their data source. See
          "Who may change what" in module.nix.

          A visitor from such a network who is not logged in is Grafana's
          user `trusted-network`, a member of organisation Settings with
          role Viewer; `updated_by` then holds that name. That needs all of:
          the TCP connection comes from an address in such a network to
          this machine's own address in it, and not from that address
          itself, so that this option lets in no user of this machine,
          whichever of its addresses it connects from or to (headers such
          as X-Forwarded-For do not count either); the browser names this
          machine by an IP address or by
          {option}`services.poldq.grafana.domain` (so that a web page under
          another name cannot use a visitor's browser, DNS rebinding); and
          it sends no Grafana login cookie (a visitor who logs in is
          themselves). All such visitors share that one user, so for them a
          page that names no organisation is always in the main one:
          Grafana's switch of organisation does not stay, and the link on
          dashboard Calibration leads to the forms.

          Only for networks whose every address is a person allowed to
          change the settings, such as a WireGuard VPN whose peers each
          have their own key, and in which this machine has one address
          only: a user of this machine could connect from one of its
          addresses there to another. So never 127.0.0.0/8: for the machine
          itself there is {option}`services.poldq.grafana.trustThisMachine`.
          A relay on a machine of such a network (an ssh tunnel, a TCP
          relay) lets in everyone who can use it.
        '';
      };

      trustThisMachine = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Let the machine itself change the mode settings and the
          levitations, and write the logbook, without logging in, as
          Grafana's user `trusted-network`, whatever
          {option}`services.poldq.grafana.trustedNetworks` holds. That
          needs a TCP connection from one of this machine's addresses to
          the same address, such as the wall display's from 127.0.0.1 to
          127.0.0.1; a browser that names this machine by an IP address or
          by {option}`services.poldq.grafana.domain`; and no Grafana login
          cookie, as for a trusted network.

          Then every account on this machine may change the settings
          without a login, and so may everyone who can use a relay running
          on it (an ssh tunnel that ends here, a TCP relay), from wherever
          they come. Meant for a wall display whose keyboard and mouse
          people use.
        '';
      };

      domain = mkOption {
        type = types.str;
        default = "localhost";
        example = "poldq.example.org";
        description = ''
          Host name (or address) that people type into a browser to reach
          Grafana. Grafana builds the links in its alert messages from it:
          with the default, a link in a Slack message opens only on this
          machine itself.
        '';
      };

      anonymousViewer = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Let anyone who can reach Grafana see every dashboard without
          logging in, with Grafana's role Viewer in its main organisation.
          They change nothing: the forms and their data source are in
          organisation Settings, which they cannot reach (see
          {option}`services.poldq.grafana.trustedNetworks`). But a Viewer
          may send any query to the data source `poldq`: anyone who can
          reach Grafana can read every table of the database, through
          Grafana's HTTP API too, and send queries that keep the machine
          busy. The build warns while this is on.
        '';
      };

      secretKeyFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        example = "/run/secrets/grafana-secret-key";
        description = ''
          File holding Grafana's secret key (it encrypts secrets in
          Grafana's own database), readable by user `grafana`. If null, a
          random key is created on the first start and kept in
          `/var/lib/grafana/poldq-secret-key`.

          An absolute path, written as a string in quotes, to a file
          outside the Nix store (every user can read the store) and not
          under `/home`, `/root` or `/run/user` (the Grafana service cannot
          see those directories).
        '';
      };

      adminPasswordFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        example = "/run/secrets/grafana-admin-password";
        description = ''
          File holding the password of Grafana's `admin` user, which must
          be set. At every start of Grafana, poldq-grafana-settings.service
          logs in as admin with it to set up organisation Settings. So it
          must hold the admin's current password: whoever changes that in
          Grafana changes the file too.

          Grafana also takes it as the first password, when it creates the
          admin user on its very first start on this machine; so on a new
          machine the file must exist before the first `nixos-rebuild
          switch` that enables this module (example-host.nix shows how).
          On a machine where Grafana has run, it must hold the password
          admin has now.

          An absolute path, written as a string in quotes, to a file
          outside the Nix store (every user can read the store). systemd
          reads it as root and hands it to the two services, so it may be
          anywhere else, also under `/home`. Grafana does not start without
          it.
        '';
      };
    };

    kiosk = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          The wall display: from boot on, this machine's monitor shows one
          Grafana dashboard full screen, without a login: Firefox in kiosk
          mode in the Wayland compositor cage, on the first virtual
          terminal, as user `poldq-kiosk`. There is no login screen on the
          monitor; Ctrl+Alt+F2 leads to a text console.

          The dashboard's time picker and its variables stay on the
          screen, in one row at the top: a mouse at the monitor sets the
          time range, the runs and modes shown and, on the pre-calibration
          dashboard, the frequency window of its spectra. What is set
          there stays until someone sets it again, or until the display
          starts again (see {option}`services.poldq.kiosk.returnAfter`).

          Every minute a picture of exactly what the monitor shows is
          written to `/var/lib/poldq-kiosk/screen.png`, readable by every
          user of the machine (for example over ssh, by someone who cannot
          see the monitor).

          Needs {option}`services.poldq.grafana.anonymousViewer` (the
          browser does not log in) and no display manager on the machine
          (both want the first virtual terminal); the build stops
          otherwise.
        '';
      };

      dashboard = mkOption {
        type = types.str;
        default = "poldq-overview";
        description = ''
          uid of the Grafana dashboard that the wall display shows, and
          that the bare address of Grafana opens, with or without a display.
          `poldq-modes` is made for it: mode amplitude and temperature, the
          inferred state of the SQUID readout, and whether data still come
          in, on one screen of 1920 x 1200 without scrolling.
          `poldq-precalibration` is the same for a run without calibration,
          in volts and hertz, with the spectrum and the modes marked on it.
        '';
      };

      returnAfter = mkOption {
        type = types.nullOr types.ints.positive;
        default = null;
        example = 30;
        description = ''
          Minutes without a key or the mouse after which a wall display
          that someone used goes back to its own dashboard, with the time
          range, the refresh and the values saved in it: the browser ends,
          and cage with it, and systemd starts both again, as after a crash
          (unit `poldq-kiosk-return`, with swayidle). The monitor is dark
          for some seconds meanwhile (cage starts again after 10 s, then the
          browser loads the page). This return never restarts a display that
          nobody touched since it started; the browser starts afresh once a
          day all the same. NRestarts of `cage-tty1.service` counts the
          returns, the daily starts and crashes alike. A page that keeps
          the screen awake (a video, the Screen Wake Lock API) counts as
          use, and while it does, the display does not return.

          `null`: the display stays where it was left until it starts again,
          at the latest after a day.
        '';
      };
    };
  };

  config = mkIf cfg.enable {
    assertions = [
      {
        assertion = !(lib.hasAttrByPath [ "archive" "root" ] cfg.settings);
        message = "services.poldq: set archiveRoot, not settings.archive.root.";
      }
      {
        assertion = !(lib.hasAttrByPath [ "compression" "output_root" ] cfg.settings);
        message = "services.poldq: set compressedRoot, not settings.compression.output_root.";
      }
      {
        assertion = !(lib.hasPrefix "${archiveRoot}/" "${compressedRoot}/");
        message = "services.poldq: compressedRoot (${compressedRoot}) must not be inside archiveRoot (${archiveRoot}); the archive is never written to.";
      }
      {
        # schema.sql is written for PostgreSQL 15 or newer, and the read-only
        # role depends on it: before 15 every role may create tables in
        # schema "public". NixOS picks the version from system.stateVersion.
        # nixpkgs 26.11 itself has nothing older than 15: a stateVersion
        # before "23.11" stops the build there with nixpkgs' own message.
        # This catches an older nixpkgs, where such a machine still gets
        # PostgreSQL 14, or an old package set by hand.
        assertion = lib.versionAtLeast config.services.postgresql.package.version "15";
        message = ''
          services.poldq: PostgreSQL ${config.services.postgresql.package.version} is too old, version 15 or newer is needed.
          This machine's system.stateVersion selects that version. Set services.postgresql.package
          (for example pkgs.postgresql_17). If PostgreSQL already holds data on this machine,
          first read "Upgrading" in the PostgreSQL chapter of the NixOS manual.
        '';
      }
      {
        # poldq-mock.service writes into archiveRoot (into its run folder
        # only). A mount point there is the real archive, mounted as
        # example-host.nix shows.
        assertion = cfg.mock.enable -> !archiveIsMounted;
        message = "services.poldq: mock.enable writes synthetic files into archiveRoot (${archiveRoot}), which is a mount point in fileSystems, so probably the real archive. Give the mock a directory of its own, such as /srv/mock.";
      }
      {
        # Mock mode writes about 4 GB a day.
        assertion =
          cfg.mock.enable && cfg.mock.dataDisk != null
          -> lib.all (lib.hasPrefix "${withoutSlash cfg.mock.dataDisk}/") [
            archiveRoot
            compressedRoot
          ];
        message = "services.poldq: mock.enable writes about 4 GB a day into archiveRoot (${archiveRoot}) and compressedRoot (${compressedRoot}); both must be inside mock.dataDisk (${toString cfg.mock.dataDisk}).";
      }
      {
        assertion =
          cfg.replay.enable
          -> lib.hasPrefix "/" replaySource
          && !(lib.hasPrefix "${archiveRoot}/" "${replaySource}/")
          && !(lib.hasPrefix "${replaySource}/" "${archiveRoot}/");
        message = "services.poldq: replay.source (${cfg.replay.source}) must be an absolute path outside archiveRoot (${archiveRoot}), and archiveRoot not inside it.";
      }
      {
        assertion = cfg.replay.enable -> !archiveIsMounted;
        message = "services.poldq: replay.enable writes files into archiveRoot (${archiveRoot}), which is a mount point in fileSystems, so probably the real archive. Give the replay a directory of its own.";
      }
      {
        assertion = cfg.replay.enable -> cfg.replay.from != "" && cfg.replay.start != "";
        message = "services.poldq: replay.enable needs replay.from and replay.start.";
      }
      {
        assertion = cfg.mock.enable -> lib.mod 60 cfg.mock.intervalMinutes == 0;
        message = "services.poldq: mock.intervalMinutes (${toString cfg.mock.intervalMinutes}) must divide 60.";
      }
      {
        assertion = cfg.grafana.adminPasswordFile != null;
        message = "services.poldq: set grafana.adminPasswordFile, a file with the password of Grafana's admin: poldq-grafana-settings logs in with it to set up the organisation of the forms.";
      }
      {
        # People log in to change the settings, and so does
        # poldq-grafana-settings.
        assertion = !(config.services.grafana.settings.auth.disable_login_form or false);
        message = "services.poldq: Grafana needs its login form; remove services.grafana.settings.auth.disable_login_form.";
      }
      {
        assertion = cfg.kiosk.enable -> cfg.grafana.anonymousViewer;
        message = "services.poldq: kiosk.enable needs grafana.anonymousViewer; the wall display's browser does not log in.";
      }
      {
        # SDDM, GDM, LightDM (the default of services.xserver.enable) and
        # greetd all set this.
        assertion = cfg.kiosk.enable -> !config.services.displayManager.enable;
        message = "services.poldq: kiosk.enable puts the wall display on the first virtual terminal, where the display manager (login screen) would run. Switch it off, for example: services.displayManager.sddm.enable = false; services.xserver.enable = false;";
      }
    ];

    # See the option's description.
    warnings = lib.optional cfg.grafana.anonymousViewer "services.poldq: grafana.anonymousViewer lets anyone who can reach Grafana read every table of database poldq without logging in, through the data source poldq (also with Grafana's HTTP API), and send it queries that keep the machine busy. Changing the mode settings and the levitations, and writing the logbook, needs a login, a network in grafana.trustedNetworks, or the machine itself with grafana.trustThisMachine.";

    # ---- user --------------------------------------------------------------

    # A fixed system user, not systemd's DynamicUser:
    #   * peer authentication maps the user NAME to the database role, and
    #     the name must also exist for people: an operator runs
    #     "sudo -u poldq poldq ... status";
    #   * the FLAC copies in compressedRoot (possibly on another disk) and
    #     read access to the archive (often granted by numeric user or group
    #     id on a file server) need an id that never changes.
    users.users.poldq = {
      isSystemUser = true;
      group = "poldq";
      extraGroups = cfg.extraGroups;
      description = "POLONAISE data quality worker";
    };
    users.groups.poldq = { };

    # For operators:  sudo -u poldq poldq --config /etc/poldq/poldq.toml status
    # A command typed like this runs OUTSIDE the sandbox of the units below.
    # That is fine for "status", which only reads the database. To process
    # the archive again use poldq-reprocess.service, not "poldq once --all"
    # by hand.
    environment.systemPackages = [ cfg.package ];
    environment.etc."poldq/poldq.toml".source = configFile;

    # The two directories the worker may write to, the backup's, and the
    # mock's run folders. Order matters: a directory inside another comes
    # after it.
    systemd.tmpfiles.rules = [
      "d ${stateDir} 0755 poldq poldq -"
      "d ${quoted compressedRoot} 0755 poldq poldq -"
      "d ${backupDir} 0755 poldq poldq -"
    ]
    # The mock's run folder exists from the start: an archive without a run
    # folder fails every pass (see archiveRoot). Only it is given to user
    # poldq; a missing archiveRoot is created for root. "mM:1d": once a day
    # systemd-tmpfiles-clean.service deletes the files in these two folders
    # whose modification time is more than a day old, the synthetic files
    # and their FLAC copies. Reading a file does not keep it.
    ++ lib.optionals cfg.mock.enable [
      "d ${quoted "${archiveRoot}/${mockRun}"} 0755 poldq poldq mM:1d"
      "d ${quoted "${compressedRoot}/${mockRun}"} 0755 poldq poldq mM:1d"
    ]
    # The replay's run folder, likewise from the start; never cleaned.
    ++ lib.optionals cfg.replay.enable [ "d ${quoted "${archiveRoot}/${replayRun}"} 0755 poldq poldq -" ]
    # Where the wall display writes its picture of the screen, for everyone
    # to read.
    ++ lib.optionals cfg.kiosk.enable [ "d ${kioskDir} 0755 poldq-kiosk users -" ];

    # ---- PostgreSQL --------------------------------------------------------

    services.postgresql = {
      enable = true;
      ensureDatabases = [ "poldq" ];
      ensureUsers = [
        {
          name = "poldq";
          ensureDBOwnership = true;
        }
        # Read-only role for Grafana. It gets its rights in poldq-init-db.
        { name = "grafana"; }
        # Grafana's role for the forms; its rights are in grantsAfterSql
        # above.
        { name = "poldq_settings"; }
      ];
      # System user grafana may log in as role poldq_settings, and no other
      # system user may. The line goes above the NixOS defaults ("local all
      # all peer", which still lets grafana be role grafana); PostgreSQL
      # takes the first line that matches database and role.
      authentication = "local poldq poldq_settings peer map=poldq-settings";
      identMap = "poldq-settings grafana poldq_settings";
    };
    # Every role may create large objects, which stay until deleted: through
    # Grafana anyone could fill the disk as role poldq_settings. Only the
    # superuser can take that back; postgresql-setup runs as the superuser,
    # at every start, after the database exists.
    # Anyone who can open Grafana can also send it SQL of their own: a time
    # limit for each statement of its two roles (the dashboards' and the
    # forms'), which PostgreSQL keeps with the role and applies from the
    # next connection on. The worker's role has none.
    systemd.services.postgresql-setup.script = lib.mkAfter ''
      psql -d poldq -tAc 'REVOKE EXECUTE ON FUNCTION lo_creat(integer), lo_create(oid), lo_from_bytea(oid, bytea) FROM PUBLIC'
      psql -tAc "ALTER ROLE grafana SET statement_timeout = '120s'"
      psql -tAc "ALTER ROLE poldq_settings SET statement_timeout = '30s'"
    '';

    systemd.services.poldq-init-db = {
      description = "poldq: create tables and views, grant Grafana its access";
      wantedBy = [ "multi-user.target" ];
      # postgresql.target is reached when the server accepts connections AND
      # postgresql-setup.service has created the database and the roles.
      after = [ "postgresql.target" ];
      requires = [ "postgresql.target" ];
      path = [ config.services.postgresql.finalPackage ]; # psql
      # When "nixos-rebuild switch" brings a new version, restart this unit
      # in one step. The NixOS default is to stop it before the switch and
      # start it afterwards; poldq-start.timer could fire in between and
      # start the OLD version, which the switch would then leave running.
      # The same line is in poldq.service.
      stopIfChanged = false;
      serviceConfig = hardening // {
        Type = "oneshot";
        # "active" after success, so that poldq.service can depend on it.
        RemainAfterExit = true;
      };
      # NixOS runs this with "sh -e": the first failing command fails the
      # unit. The order of the three commands is explained at grantsBeforeSql
      # above.
      #
      # "poldq init-db" applies schema.sql in one transaction: a Grafana
      # query that arrives meanwhile waits for it and then reads the new
      # views; it never finds a view missing. Then, in a second transaction,
      # it brings the rows that belong to the configuration (levitations and
      # their modes) up to date; those edited on the website stay as they are.
      # If that second step fails, the schema is applied already.
      script = ''
        ${psql} --file ${grantsBeforeSql}
        ${poldq} init-db
        ${psql} --file ${grantsAfterSql}
      '';
    };

    # ---- the worker --------------------------------------------------------

    systemd.services.poldq = {
      description = "poldq: POLONAISE data quality worker";
      wantedBy = [ "multi-user.target" ];
      after = databaseUnits;
      requires = databaseUnits;
      unitConfig.RequiresMountsFor = archiveMounts;
      stopIfChanged = false; # see poldq-init-db above
      environment = workerEnvironment;
      serviceConfig = archiveSandbox // {
        ExecStart = "${poldq} run";
        # Covers a worker that exits with an error or is killed. It does NOT
        # cover a start that fails because the archive is not mounted or the
        # database units failed; see the timer below.
        Restart = "on-failure";
        RestartSec = "30s";
      };
    };

    # If the file server is down when this machine boots, the archive mount
    # fails, poldq.service is not started, and systemd tries neither of them
    # again. This timer does: every 10 minutes it starts poldq.service, which
    # also tries the mount again. Starting a unit that is running does
    # nothing.
    #
    # The other side of it: "systemctl stop poldq" alone lasts at most 10
    # minutes. To keep the worker stopped:  systemctl stop poldq-start.timer poldq
    # and afterwards:                       systemctl start poldq-start.timer poldq
    # (A reboot or a "nixos-rebuild switch" also starts both again.)
    systemd.timers.poldq-start = {
      description = "poldq: start the worker if it is not running";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*:0/10";
        Unit = "poldq.service";
      };
    };

    # "poldq once --all": process every file again, needed after a change of
    # [metrics] or [checks] in the settings. A file with a kept FLAC copy and
    # an unchanged raw file is computed from its copy; only the others are
    # read from the archive. (So a change of how raw files are read reaches
    # those files only once their copies are moved away.) Not started at boot:
    #
    #   systemctl start --no-block poldq-reprocess     (can take many hours)
    #   journalctl -fu poldq-reprocess                 (to watch it)
    #   systemctl stop poldq-reprocess                 (to give up)
    #
    # It is a unit, and not a command typed by hand, for two reasons: it runs
    # in the same sandbox as the worker (archive read-only), and it never
    # runs at the same time as the worker (one machine runs one worker, see
    # src/poldq/worker.py). systemd does the second part:
    #   conflicts             starting this unit stops the worker and the
    #                         timer that would start the worker again;
    #   after poldq.service   ... and waits until the worker has finished
    #                         the files it was working on;
    #   onSuccess, onFailure  when this unit ends, however it ends, the
    #                         worker and the timer are started again.
    # "conflicts" works both ways: whatever starts the worker ends a run of
    # this unit. A reboot does, and so does every "nixos-rebuild switch"
    # (NixOS then starts all units that should be running). Start the unit
    # again afterwards; files that were already done are simply done again.
    systemd.services.poldq-reprocess = {
      description = "poldq: process every file of the archive again";
      after = databaseUnits ++ [ "poldq.service" ];
      requires = databaseUnits;
      conflicts = workerUnits;
      onSuccess = workerUnits;
      onFailure = workerUnits;
      unitConfig.RequiresMountsFor = archiveMounts;
      environment = workerEnvironment;
      serviceConfig = archiveSandbox // {
        # systemd sets no time limit on the start of a "oneshot" unit.
        Type = "oneshot";
        ExecStart = "${poldq} once --all";
      };
    };

    # ---- backup --------------------------------------------------------------

    # What people typed into Grafana's forms is the only data here that
    # cannot be made again from the archive or the configuration. Once a
    # day the rows of levitations, mode_settings and logbook go, as INSERT
    # statements, into backupDir/settings-DD.sql, DD the day of the month:
    # 31 files of a few kilobytes, each overwritten a month later. They are
    # readable by every user of the machine (the default umask), as Grafana
    # shows the same rows to everyone. Copy the folder off the machine to
    # keep them when its disk is lost.
    #
    # To restore what was lost: the first line adds the rows that are
    # missing and changes none; the file also sets the logbook's next id
    # back to that day's, and the second line moves it past the highest id
    # there is.
    #   sudo -u poldq psql -d poldq -f /var/lib/poldq/backup/settings-DD.sql
    #   sudo -u poldq psql -d poldq -c "SELECT setval(pg_get_serial_sequence('logbook', 'id'), max(id)) FROM logbook"
    # Into a new database, after a lost disk, these two lines alone would
    # keep the rows the worker has already made from the configuration in
    # place of the modes people edited. So stop what writes, empty those
    # two tables, run the two lines, and start again. Do it before anyone
    # writes in the new logbook: an entry written there first takes the id
    # of one in the file, which is then left out.
    #   systemctl stop poldq-start.timer poldq grafana
    #   sudo -u poldq psql -d poldq -c "DELETE FROM levitations WHERE name <> 'default'; DELETE FROM mode_settings"
    #   sudo -u poldq psql -d poldq -f /var/lib/poldq/backup/settings-DD.sql
    #   sudo -u poldq psql -d poldq -c "SELECT setval(pg_get_serial_sequence('logbook', 'id'), max(id)) FROM logbook"
    #   systemctl start grafana poldq-start.timer poldq
    systemd.services.poldq-backup = {
      description = "poldq: copy what people typed into Grafana";
      after = databaseUnits;
      requires = [ "postgresql.target" ];
      path = [ config.services.postgresql.finalPackage ]; # pg_dump
      serviceConfig = hardening // {
        Type = "oneshot";
        ReadWritePaths = [ backupDir ];
      };
      # Written whole under another name, then renamed: a dump that fails
      # leaves the file of a month ago as it was.
      script = ''
        file=${backupDir}/settings-$(date +%d).sql
        pg_dump --dbname ${lib.escapeShellArg finalSettings.database.dsn} --data-only --column-inserts \
          --on-conflict-do-nothing --table levitations --table mode_settings --table logbook --file "$file.tmp"
        mv "$file.tmp" "$file"
      '';
    };

    systemd.timers.poldq-backup = {
      description = "poldq: copy what people typed into Grafana, every day";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "daily";
        # A day missed while the machine was off is made up when it starts.
        Persistent = true;
      };
    };

    # ---- mock archive ------------------------------------------------------

    # One synthetic file every mock.intervalMinutes, at fixed minutes of the
    # hour ("*:0/10" for 10). Its data end when it is written and last as
    # long as the interval, so one file starts where the one before ended,
    # give or take the variation in how long the program takes to start.
    # "poldq mock" writes under a hidden temporary name and renames the
    # finished file, so the worker never reads half a file. Old files are
    # deleted by systemd-tmpfiles (see systemd.tmpfiles.rules above).
    systemd.services.poldq-mock = mkIf cfg.mock.enable {
      description = "poldq: write one synthetic file into the mock archive";
      # If the mock archive is on a disk of its own that is not mounted, write
      # nothing, rather than onto the disk below it.
      unitConfig.RequiresMountsFor = [ (quoted archiveRoot) ];
      serviceConfig = hardening // {
        Type = "oneshot";
        # The only place this unit can write to: the run folder, which
        # systemd-tmpfiles creates. The worker's units see it read-only
        # (archiveSandbox).
        ReadWritePaths = [ (quoted "${archiveRoot}/${mockRun}") ];
        ExecStart = utils.escapeSystemdExecArgs [
          "${cfg.package}/bin/poldq"
          "mock"
          archiveRoot
          "--run"
          mockRun
          "--minutes"
          cfg.mock.intervalMinutes
        ];
      };
    };

    systemd.timers.poldq-mock = mkIf cfg.mock.enable {
      description = "poldq: write a synthetic file into the mock archive";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*:0/${toString cfg.mock.intervalMinutes}";
        # systemd's default lets a timer fire up to a minute late.
        AccuracySec = "1s";
        Unit = "poldq-mock.service";
      };
    };

    # ---- replay of old data -------------------------------------------------

    # Every minute: write the files of the replay whose moved end has passed
    # (see services.poldq.replay). "poldq replay" writes under a hidden
    # temporary name and renames the finished file, and sets its
    # modification time to the end of its data, as the DAQ would.
    systemd.services.poldq-replay = mkIf cfg.replay.enable {
      description = "poldq: write the files of the replay that are due";
      unitConfig.RequiresMountsFor = map quoted [
        archiveRoot
        replaySource
      ];
      serviceConfig = hardening // {
        Type = "oneshot";
        # The only place this unit can write to. The source is read-only
        # like the rest of the file system (ProtectSystem = strict).
        ReadWritePaths = [ (quoted "${archiveRoot}/${replayRun}") ];
        ExecStart = utils.escapeSystemdExecArgs [
          "${cfg.package}/bin/poldq"
          "replay"
          replaySource
          archiveRoot
          "--run"
          replayRun
          "--from"
          cfg.replay.from
          "--hours"
          cfg.replay.hours
          "--start"
          cfg.replay.start
        ];
        Nice = 10;
        IOSchedulingClass = "idle";
      };
    };

    systemd.timers.poldq-replay = mkIf cfg.replay.enable {
      description = "poldq: write the files of the replay that are due";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "minutely";
        AccuracySec = "1s";
        Unit = "poldq-replay.service";
      };
    };

    # ---- Grafana -----------------------------------------------------------

    services.grafana = {
      enable = true;

      # See "Grafana plugins" above. With this list Grafana has no other
      # plugin than these two and those built into it.
      declarativePlugins = [
        postgresPlugin
        formPlugin
      ];

      settings = {
        server = {
          # Only on the socket (grafanaSocket above), which nginx's group may
          # open (socket_mode 0660); nginx serves it on grafana.addr.
          protocol = "socket";
          socket_gid = config.ids.gids.nginx;
          domain = cfg.grafana.domain;
          # Grafana's own address, for its links.
          root_url = "http://${cfg.grafana.domain}:${toString cfg.grafana.port}/";
        };

        security = {
          # "$__file{PATH}" is Grafana's file provider: Grafana reads the
          # value from PATH when it starts, so the secret never enters the
          # Nix store. The NixOS Grafana module refuses to build without a
          # secret key.
          secret_key = "$__file{${secretKeyFile}}";
          # adminCredential above.
          admin_password = "$__file{/run/credentials/grafana.service/admin-password}";
          # No avatar images from gravatar.com (see "without internet" below).
          disable_gravatar = true;
          # A change must come from a page of this Grafana, also without a
          # login cookie (from a trusted network): Grafana refuses it if the
          # browser says it comes from a page under another host name
          # (header Origin, compared with Host).
          csrf_always_check = true;
        };

        "auth.anonymous" = mkIf cfg.grafana.anonymousViewer {
          enabled = true;
          org_role = "Viewer";
        };

        # The user that nginx names for a visitor from a trusted network or
        # the machine itself (userHeader, trustedLogin above). Grafana makes
        # it on its first request, in the main organisation with role Viewer.
        "auth.proxy" = mkIf anyoneTrusted {
          enabled = true;
          header_name = userHeader;
          header_property = "username";
          auto_sign_up = true;
        };

        # The bare address opens the display's dashboard, not Grafana's own
        # start page, which says nothing about the experiment. In the main
        # organisation by name, also for a login last used in another.
        users.home_page = "/d/${cfg.kiosk.dashboard}?orgId=1";

        # Grafana Live, its websockets, off: nothing here uses them, and
        # Grafana would refuse every one, because nginx gives it the host
        # name without the port the browser's Origin has.
        live.max_connections = 0;

        # Grafana must not download plugins by itself. Without this, Grafana
        # 13.3 fetches nineteen plugins from grafana.com when it starts, the
        # PostgreSQL data source among them (defaultPreinstallPlugins in
        # pkg/setting/setting_plugins.go). The NixOS module already sets this
        # when declarativePlugins is used; written out because it matters.
        plugins.preinstall_disabled = true;

        # Everything must work without internet. Grafana
        # 13.3 by default calls grafana.com and other hosts: usage reports,
        # update checks, the news feed, avatar images (security above), the
        # plugin catalogue, the plugin signing key (the built-in key,
        # statickey.publicKeyText, is used instead), external snapshots. All
        # of it off, so that the pages load the same with or without a
        # connection.
        analytics = {
          reporting_enabled = false;
          check_for_updates = false;
          check_for_plugin_updates = false;
          feedback_links_enabled = false;
        };
        news.news_feed_enabled = false;
        snapshots.external_enabled = false;
        plugins.plugin_admin_enabled = false;
        plugins.public_key_retrieval_disabled = true;
        public_dashboards.enabled = false;
        cloud_migration.enabled = false;
      };

      provision = {
        enable = true;

        # The data source of the main organisation; the dashboards and
        # alert rules refer to it by uid.
        #
        #   poldq (uid poldq-pg)  role grafana, reads everything, writes
        #                         nothing. The default data source.
        #
        # The forms' data source, poldq-settings, is in organisation
        # Settings (settingsDatasource above), and not here: every user of
        # this organisation, an anonymous one too, could use it. It used to
        # be here as well; deleteDatasources removes that copy.
        #
        # url: a value starting with "/" is the DIRECTORY of the PostgreSQL
        # unix socket (plugin 13.0.7, pkg/postgresql/postgres.go; Grafana
        # docs, "Provisioning with a Unix socket"). Grafana runs as system
        # user grafana, which peer authentication accepts as role grafana,
        # and as role poldq_settings through the map in services.postgresql
        # above; so there is no password. TLS has no meaning on a unix
        # socket; sslmode = "disable" is what Grafana's own unix-socket
        # example uses.
        #
        # maxOpenConns: Grafana's default is 100 connections for one data
        # source, and 100 is also all that PostgreSQL accepts by default
        # (max_connections). Slow panel queries from a few browsers could
        # then take every connection and lock the worker out.
        datasources.settings = {
          apiVersion = 1;
          datasources = [
            {
              name = "poldq";
              uid = "poldq-pg";
              type = "grafana-postgresql-datasource";
              access = "proxy";
              url = "/run/postgresql";
              user = "grafana";
              isDefault = true;
              editable = false;
              jsonData = {
                database = "poldq";
                sslmode = "disable";
                maxOpenConns = 10;
              };
            }
          ];
          deleteDatasources = [
            {
              name = "poldq-settings";
              orgId = 1;
            }
          ];
        };

        dashboards.settings = {
          apiVersion = 1;
          providers = [
            {
              name = "poldq";
              type = "file";
              folder = "POLONAISE";
              options.path = dashboardsDir;
            }
          ];
        };

        alerting = {
          # The NixOS module links this file into Grafana's provisioning
          # directory as rules.yaml. Grafana reads it with a YAML parser,
          # and JSON is valid YAML.
          rules.path = alertRulesFile;

          contactPoints.settings = mkIf slack {
            apiVersion = 1;
            contactPoints = [
              {
                orgId = 1;
                name = "poldq-slack";
                receivers = [
                  {
                    uid = "poldq-slack";
                    type = "slack";
                    settings.url = "$__file{${toString cfg.slackWebhookFile}}";
                  }
                ];
              }
            ];
          };

          # Grafana has ONE policy tree per organisation, and this replaces
          # it: every alert goes to Slack. The alert rules name no contact
          # point themselves (see grafana/build.py for why).
          policies.settings = mkIf slack {
            apiVersion = 1;
            policies = [
              {
                orgId = 1;
                receiver = "poldq-slack";
                group_by = [
                  "grafana_folder"
                  "alertname"
                ];
              }
            ];
          };
        };
      };
    };

    systemd.services.grafana = {
      # "wants", not "requires": if the database is down Grafana should
      # still come up and show the errors.
      after = databaseUnits;
      wants = databaseUnits;
      # Runs as user grafana before Grafana itself. /dev/urandom is the
      # kernel's random source; the key is 32 random bytes, base64 encoded,
      # readable by user grafana only.
      preStart = mkIf (cfg.grafana.secretKeyFile == null) ''
        if [ ! -s ${generatedSecretKey} ]; then
          (umask 077 && head -c 32 /dev/urandom | base64 > ${generatedSecretKey})
        fi
      '';
      serviceConfig = {
        LoadCredential = [ adminCredential ];
        # nixpkgs restarts Grafana on failure after systemd's default of
        # 100 ms, and systemd gives up after 5 starts in 10 s: a short crash
        # loop would leave it failed for good, the wall display dark and no
        # alert evaluated. 5 s apart, 5 starts take longer than 10 s.
        RestartSec = "5s";
      };
    };
    # Grafana gives its socket to nginx's group, of which it must be a member.
    users.users.grafana.extraGroups = [ "nginx" ];

    # After every start of Grafana (partOf: a restart of Grafana runs it again).
    systemd.services.poldq-grafana-settings = {
      description = "poldq: Grafana's organisation Settings, with the forms";
      after = [ "grafana.service" ];
      requires = [ "grafana.service" ];
      partOf = [ "grafana.service" ];
      wantedBy = [
        "grafana.service"
        "multi-user.target"
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = settingsSetup;
        # The owner of the socket.
        User = "grafana";
        LoadCredential = [ adminCredential ];
        # Grafana's first start creates its database.
        TimeoutStartSec = "10min";
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        NoNewPrivileges = true;
      };
    };

    # Grafana for browsers. Every request goes to Grafana with userHeader
    # set: to trustedLogin for a visitor from a trusted network (see the
    # option trustedNetworks: the addresses at both ends of the TCP
    # connection, a host name that cannot be a stranger's, no login
    # cookie) or, with trustThisMachine, from the machine to itself; empty
    # for every other, and empty on the login form, where such a visitor
    # logs in as themselves. An empty value is not sent, and a header of
    # that name from the browser never is.
    # trustedLogin is one user for all those visitors, and Grafana keeps
    # the organisation a user last switched to, so for it a request that
    # names no organisation is in the main one.
    services.nginx = {
      enable = true;
      commonHttpConfig =
        let
          trusted = lib.concatMapStrings (network: "\n  ${network} 1;") cfg.grafana.trustedNetworks;
          # This machine to itself, whether or not that address is in a
          # trusted network.
          here = lib.optionalString cfg.grafana.trustThisMachine "\n  0011 ${trustedLogin};\n  1111 ${trustedLogin};";
        in
        ''
          geo $poldq_from_trusted {
            default 0;${trusted}
          }
          geo $server_addr $poldq_to_trusted {
            default 0;${trusted}
          }
          # This machine to itself.
          map "$remote_addr $server_addr" $poldq_from_here {
            default 0;
            "~^(\S+) \1$" 1;
          }
          map $host $poldq_known_name {
            default 0;
            "~^[0-9.]+$" 1;
            ${builtins.toJSON (lib.toLower cfg.grafana.domain)} 1;
          }
          # Grafana's login cookie (its default login_cookie_name).
          map "$poldq_from_trusted$poldq_to_trusted$poldq_from_here$poldq_known_name$cookie_grafana_session" $poldq_user {
            default "";
            1101 ${trustedLogin};${here}
          }
          map "$poldq_user:$http_x_grafana_org_id" $poldq_org_id {
            default $http_x_grafana_org_id;
            "${trustedLogin}:" 1;
          }
        '';
      virtualHosts.poldq-grafana = {
        listen = map (port: {
          # nginx writes an IPv6 address in brackets.
          addr = if lib.hasInfix ":" cfg.grafana.addr then "[${cfg.grafana.addr}]" else cfg.grafana.addr;
          inherit port;
        }) ([ cfg.grafana.port ] ++ cfg.grafana.extraPorts);
        locations =
          let
            toGrafana = user: org: {
              proxyPass = "http://unix:${grafanaSocket}";
              recommendedProxySettings = false;
              # Host: Grafana compares it with Origin (csrf_always_check).
              # A slow panel query gets ten minutes, not nginx's one.
              extraConfig = ''
                proxy_set_header Host $host;
                proxy_set_header X-Real-IP $remote_addr;
                proxy_set_header X-Forwarded-For $remote_addr;
                proxy_set_header ${userHeader} ${user};
                proxy_set_header X-Grafana-Org-Id ${org};
                proxy_read_timeout 10m;
              '';
            };
          in
          {
            "/" = toGrafana "$poldq_user" "$poldq_org_id";
            "= /login" = toGrafana ''""'' "$http_x_grafana_org_id";
          };
      };
    };

    # ---- wall display ------------------------------------------------------

    # A normal user without password or key: nobody logs in as it, but
    # logind gives its session the monitor as it would to a person.
    users.users.poldq-kiosk = mkIf cfg.kiosk.enable {
      isNormalUser = true;
      description = "POLONAISE wall display";
    };

    services.cage = mkIf cfg.kiosk.enable {
      enable = true;
      user = "poldq-kiosk";
      program = kioskProgram;
      # "-s": Ctrl+Alt+F2 and so on still switch to a text console.
      extraArguments = [ "-s" ];
      # A switch that changes the display shows the change at once.
      restartIfChanged = true;
    };

    # No login prompt on the display's terminal. getty.target wants
    # autovt@tty1 (an alias of getty@tty1, which conflicts with cage-tty1),
    # and every "nixos-rebuild switch" starts getty.target again: that would
    # end the display. The same line as in nixpkgs' greetd module.
    systemd.services."autovt@tty1" = mkIf cfg.kiosk.enable { enable = false; };

    systemd.services.cage-tty1 = mkIf cfg.kiosk.enable {
      after = [
        "grafana.service"
        "nginx.service"
      ];
      wants = [
        "grafana.service"
        "nginx.service"
      ];
      # A page that is open keeps the dashboard and the Grafana it loaded, so
      # load it again when a switch changes either (both are in this command).
      restartTriggers = [ config.systemd.services.grafana.serviceConfig.ExecStart ];
      stopIfChanged = false; # dark for seconds, not for the whole switch
      serviceConfig = {
        # The NixOS unit has no Restart: a browser that crashed would leave
        # the monitor dark until the next boot.
        Restart = "always";
        RestartSec = "10s";
        # A browser left running for weeks grows: start afresh once a day. (A
        # MemoryMax here would limit nothing: PAM moves cage and Firefox into
        # a session scope of logind, outside this unit's control group.)
        RuntimeMaxSec = "1d";
      };
    };

    systemd.services.poldq-kiosk-screenshot = mkIf cfg.kiosk.enable {
      description = "POLONAISE wall display: a picture of the screen";
      serviceConfig = {
        Type = "oneshot";
        User = "poldq-kiosk";
        ExecStart = kioskScreenshot;
        TimeoutStartSec = "30s"; # a oneshot unit has no limit by default
        UMask = "0022";
        Nice = 10;
      };
    };
    systemd.timers.poldq-kiosk-screenshot = mkIf cfg.kiosk.enable {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "minutely";
        AccuracySec = "5s";
      };
    };

    # kiosk.returnAfter (kioskReturn above). It comes and goes with the
    # display: cage-tty1 wants it at each of its starts, and a stop or
    # restart of cage-tty1 (a switch, by hand) reaches it through partOf.
    # partOf, not bindsTo: this unit never starts or holds the display. When
    # cage ends by itself, swayidle loses its socket and ends, and Restart
    # starts it afresh on the new cage.
    # graphical.target wants it too: the switch that first brings this unit
    # leaves cage-tty1 running, so nothing would start it before the next
    # boot; a switch does start what the active targets want.
    systemd.services.poldq-kiosk-return = mkIf (cfg.kiosk.enable && cfg.kiosk.returnAfter != null) {
      description = "POLONAISE wall display: back to its own page when left";
      wantedBy = [ "graphical.target" "cage-tty1.service" ];
      after = [ "cage-tty1.service" ];
      partOf = [ "cage-tty1.service" ];
      path = [ pkgs.procps ];
      serviceConfig = {
        User = "poldq-kiosk";
        ExecStart = kioskReturn;
        # Holds the mark: empty at every start, removed at every stop, so a
        # use before a restart never counts after it.
        RuntimeDirectory = "poldq-kiosk-return";
        Restart = "always";
        # Five starts take more than systemd's 10 s, so a socket that is
        # not there yet never stops the unit for good.
        RestartSec = "5s";
        # Not used, on purpose: ProtectHome hides /run/user, where cage's
        # socket is; ProtectProc=invisible hides a process that is not
        # dumpable even from its own user, and pkill must find the browser.
        # The read-only file system does not keep it from the socket.
        ProtectSystem = "strict";
        PrivateTmp = true;
        PrivateDevices = true;
        PrivateNetwork = true; # the socket is a file
        NoNewPrivileges = true;
        CapabilityBoundingSet = "";
        LockPersonality = true;
        MemoryDenyWriteExecute = true;
        ProtectClock = true;
        ProtectControlGroups = true;
        ProtectHostname = true;
        ProtectKernelLogs = true;
        ProtectKernelModules = true;
        ProtectKernelTunables = true;
        RestrictAddressFamilies = "AF_UNIX";
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = [
          "@system-service"
          "~@privileged"
        ];
        SystemCallErrorNumber = "EPERM";
      };
    };

    # For what Grafana does not bring fonts of its own (an error page).
    fonts.packages = mkIf cfg.kiosk.enable [ pkgs.dejavu_fonts ];
  };
}
