# What a NixOS machine ADDS to its configuration to run
# poldq: worker, PostgreSQL and Grafana. An example: copy it
# beside the machine's configuration.nix, change the paths, and import it.
# Boot loader, users, SSH, time zone and system.stateVersion stay in the
# machine's own configuration. The VM test (test.nix) builds a machine with
# this file, so it is valid.
#
# In the machine's flake:
#
#   inputs.poldq.url = "github:PolonaiseExperiment/poldq";
#   inputs.poldq.inputs.nixpkgs.follows = "nixpkgs";
#   ...
#   modules = [ ./configuration.nix poldq.nixosModules.default ./example-host.nix ];
#
# After the first switch:
#
#   systemctl status poldq-init-db poldq grafana
#   sudo -u poldq poldq --config /etc/poldq/poldq.toml status
#   systemctl stop poldq-start.timer poldq       keep the worker stopped
#   systemctl start --no-block poldq-reprocess   process every file again
{
  # The raw data, mounted read-only. "nofail": the machine boots without the
  # file server, and poldq-start.timer tries again every 10 minutes.
  fileSystems."/data/raw" = {
    device = "//fileserver.example.org/raw-data";
    fsType = "cifs";
    options = [
      "ro"
      "nofail"
      "uid=poldq"
      "credentials=/root/raw-data-credentials" # username=..., password=...
    ];
  };

  services.poldq = {
    enable = true;
    archiveRoot = "/data/raw"; # holds one folder per run
    # About a fourteenth of the raw data. Not on the disk of PostgreSQL.
    compressedRoot = "/data/flac";

    # All keys are in config/poldq.example.toml.
    settings = {
      worker.jobs = 2; # 2.5 GiB of memory for each
      metrics.pulse_tube_hz = 1.2;
      levitations = [
        {
          name = "first";
          since = "2030-01-01T12:00:00Z";
          modes = [
            {
              name = "mode1";
              f0_hz = 40.0;
              check_snr = true;
              conv_per_v = 1.0e-7; # m/V
              modal_mass = 1.0e-6; # kg
              q = 1.0e6; # quality factor
            }
            { name = "mode2"; } # the worker looks for its frequency
          ];
        }
      ];
    };

    grafana = {
      # Every address, with the port open on the VPN only (below).
      addr = "0.0.0.0";
      # Whoever reaches Grafana sees the dashboards without logging in; the
      # wall display needs it.
      anonymousViewer = true;
      # The VPN may change the mode settings without logging in. Anyone
      # else logs in, with an account that Grafana's admin made a member of
      # organisation Settings.
      trustedNetworks = [ "10.100.0.0/24" ];
      # The wall display too, and with it every account on this machine:
      # for a monitor whose keyboard and mouse people use.
      # trustThisMachine = true;
      # One line, readable by root only, made BEFORE the first switch: the
      # admin's first password, and the one poldq-grafana-settings logs in
      # with. Whoever changes it in Grafana changes this file too.
      adminPasswordFile = "/var/lib/poldq-secrets/grafana-admin-password";
    };
    # A file readable by user grafana only.
    # slackWebhookFile = "/var/lib/poldq-secrets/slack-webhook";

    # The machine's monitor shows one dashboard; needs a machine without a
    # display manager.
    kiosk.enable = true;
    kiosk.dashboard = "poldq-modes";
    # Back to that dashboard 30 minutes after someone last used the display.
    # kiosk.returnAfter = 30;
  };
  networking.firewall.interfaces.wg0.allowedTCPPorts = [ 3000 ];
}
