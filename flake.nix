{
  description = "poldq: data quality monitoring for POLONAISE (worker, PostgreSQL, Grafana)";

  # First steps on a machine that has Nix:
  #
  #   git add -A        a flake only sees files that git knows about
  #   nix flake lock    writes flake.lock (pins the two inputs); commit it
  #   nix flake check   builds the package, runs its tests, runs the VM test
  #
  # If Nix answers that the feature 'nix-command' or 'flakes' is disabled,
  # add to each command:  --extra-experimental-features 'nix-command flakes'

  inputs = {
    # NixOS 26.11, the only release the project is written for. flake.lock
    # pins a revision of it: Grafana
    # 13.3.2, Python 3.14; PostgreSQL 17 or 18, chosen by the machine's
    # system.stateVersion (the VM test runs both).
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

    # The transfer pipeline. We import pipeline/flaccodec.py from it and read
    # its archive_ignore.txt (the folders the worker skips by default), so it
    # is fetched as plain source, not as a flake.
    polonaise-data-pipeline = {
      url = "github:PolonaiseExperiment/polonaise_data_pipeline";
      flake = false;
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      polonaise-data-pipeline,
    }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      # forAllSystems (system: X)  ->  { x86_64-linux = X; aarch64-linux = X; }
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      # nix build .#poldq
      packages = forAllSystems (system: {
        poldq = nixpkgs.legacyPackages.${system}.callPackage ./nix/package.nix {
          pipelineRepo = polonaise-data-pipeline;
        };
      });

      # For a NixOS configuration:  imports = [ poldq.nixosModules.default ];
      # It is nix/module.nix plus the package built above.
      nixosModules.default =
        { lib, pkgs, ... }:
        {
          imports = [ ./nix/module.nix ];
          services.poldq.package = lib.mkDefault self.packages.${pkgs.stdenv.hostPlatform.system}.poldq;
        };

      # nix flake check      (or: nix build .#checks.x86_64-linux.vm -L)
      checks = forAllSystems (system: {
        vm = import ./nix/test.nix {
          pkgs = nixpkgs.legacyPackages.${system};
          poldqModule = self.nixosModules.default;
        };
      });

      # nix develop, then:  python -m pytest
      # The same Python packages as the build, with the working tree's src/
      # first on the path, so edits take effect without rebuilding.
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          poldq = self.packages.${system}.poldq;
        in
        {
          default = pkgs.mkShell {
            packages = [
              (pkgs.python3.withPackages (
                ps:
                # What pyproject.toml asks for: its dependencies as listed in
                # nix/package.nix (with the npTDMS built there), then its
                # "dev" extra.
                poldq.dependencies ++ [ ps.pytest ]
              ))
            ];
            # tests/conftest.py and the worker find the codec checkout here.
            POLDQ_COMPRESSION_PIPELINE_REPO = "${polonaise-data-pipeline}";
            shellHook = ''
              export PYTHONPATH="$PWD/src"
            '';
          };
        }
      );
    };
}
