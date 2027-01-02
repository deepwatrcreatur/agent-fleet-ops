{
  description = "agent-fleet-ops: composable multi-agent orchestration, OSC 7501 adapters, beads-q sync, and iroh transport";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
      nixosModules = import ./nix/nixos-modules.nix { inherit self; };
    in {
      inherit nixosModules;
      lib.mkNixosCiRunnerImage = import ./nix/nixos-ci-runner-image.nix;

      packages = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python3;
        in {
          default = pkgs.stdenvNoCC.mkDerivation {
            pname = "agent-fleet-ops";
            version = "0.1.0";
            src = ./.;
            installPhase = ''
              mkdir -p $out/bin $out/lib/python $out/share/grc $out/share/agent-fleet-ops/sql $out/share/agent-fleet-ops/skills $out/share/agent-fleet-ops/beam-worker
              # bin/afo-* look for the package in ../lib/python.
              cp -r afo $out/lib/python/afo
              cp bin/afo-osc7501-stream $out/bin/afo-osc7501-stream
              cp bin/afo-board $out/bin/afo-board
              cp bin/afo-run $out/bin/afo-run
              cp bin/afo-exec-block $out/bin/afo-exec-block
              cp bin/afo-dst $out/bin/afo-dst
              cp bin/afo-wasm-worker $out/bin/afo-wasm-worker
              cp bin/afo-beam-worker $out/bin/afo-beam-worker
              cp bin/afo-microvm-worker $out/bin/afo-microvm-worker
              cp bin/afo-node-auth $out/bin/afo-node-auth
              cp bin/afo-service $out/bin/afo-service
              cp bin/afo-cred-broker $out/bin/afo-cred-broker
              cp sql/work_units.sql $out/share/agent-fleet-ops/sql/work_units.sql
              cp sql/node_auth.sql $out/share/agent-fleet-ops/sql/node_auth.sql
              cp sql/services.sql $out/share/agent-fleet-ops/sql/services.sql
              cp -r skills/agent-fleet-ops $out/share/agent-fleet-ops/skills/agent-fleet-ops
              cp -r beam-worker/lib $out/share/agent-fleet-ops/beam-worker/lib
              cp beam-worker/mix.exs $out/share/agent-fleet-ops/beam-worker/mix.exs
              cp scripts/render_queue.py $out/bin/afo-render-queue
              cp scripts/sync_beads_to_github.py $out/bin/afo-sync-github
              cp share/grc/conf.afo-board $out/share/grc/conf.afo-board
              cp share/grc/conf.beads-q $out/share/grc/conf.beads-q
              chmod +x $out/bin/*
              for f in $out/bin/*; do
                substituteInPlace "$f" --replace-fail "#!/usr/bin/env python3" "#!${python}/bin/python3"
              done
            '';
          };
        } // nixpkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          nixos-ci-runner-image = import ./nix/nixos-ci-runner-image.nix { inherit pkgs; };
        });

      devShells = forAllSystems (system:
        let pkgs = import nixpkgs { inherit system; };
        in {
          default = pkgs.mkShell {
            packages = with pkgs; [ python3 jq git gh ];
          };
        });

      checks = forAllSystems (system:
        let pkgs = import nixpkgs { inherit system; };
        in {
          osc7501 = pkgs.runCommand "afo-osc7501-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            cd ${./.}
            test -f tests/test_osc7501_stream.py
            python3 -B -m unittest tests/test_osc7501_stream.py -v
            touch $out
          '';
          components = pkgs.runCommand "afo-component-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_components.py -v
            touch $out
          '';
          reap = pkgs.runCommand "afo-board-reap-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_reap.py -v
            touch $out
          '';
          osc7577 = pkgs.runCommand "afo-osc7577-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_osc7577.py -v
            touch $out
          '';
          # The installed tools must find the afo package and packaged SQL schemas on their own.
          installed = pkgs.runCommand "afo-installed-tools" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            cd ${self.packages.${system}.default}/bin
            for tool in afo-osc7501-stream afo-board afo-run afo-exec-block afo-dst afo-wasm-worker afo-beam-worker afo-microvm-worker afo-node-auth afo-service afo-cred-broker; do ./$tool --help; done
            python3 -c 'import sys; sys.path.insert(0, "${self.packages.${system}.default}/lib/python"); from afo.backends.postgres import default_schema_path; p = default_schema_path(); assert p.is_file() and p.with_name("node_auth.sql").is_file() and p.with_name("services.sql").is_file(), p'
            touch $out
          '';
          syntax = pkgs.runCommand "afo-python-syntax" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            export PYTHONPYCACHEPREFIX="$TMPDIR/pycache"
            python3 -m py_compile \
              ${./bin/afo-osc7501-stream} \
              ${./bin/afo-board} \
              ${./bin/afo-run} \
              ${./bin/afo-exec-block} \
              ${./bin/afo-dst} \
              ${./bin/afo-wasm-worker} \
              ${./bin/afo-beam-worker} \
              ${./bin/afo-microvm-worker} \
              ${./bin/afo-node-auth} \
              ${./bin/afo-service} \
              ${./bin/afo-cred-broker} \
              ${./scripts/render_queue.py} \
              ${./scripts/sync_beads_to_github.py} \
              ${./afo}/*.py ${./afo/backends}/*.py
            touch $out
          '';
          work-units = pkgs.runCommand "afo-work-unit-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.postgresql ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_work_units.py -v
            touch $out
          '';
          microvm-worker = pkgs.runCommand "afo-microvm-worker-tests" {
            nativeBuildInputs = [ pkgs.python3 pkgs.postgresql pkgs.bubblewrap ];
          } ''
            cp -r ${./bin} bin
            cp -r ${./afo} afo
            cp -r ${./sql} sql
            cp -r ${./tests} tests
            chmod -R u+w bin tests
            patchShebangs bin
            python3 -B -m unittest tests/test_microvm_worker.py tests/test_microvm_bench.py -v
            touch $out
          '';
          node-auth = pkgs.runCommand "afo-node-auth-tests" {
            nativeBuildInputs = [ pkgs.python3 pkgs.postgresql pkgs.openssl ];
          } ''
            cp -r ${./bin} bin
            cp -r ${./afo} afo
            cp -r ${./sql} sql
            cp -r ${./tests} tests
            chmod -R u+w bin tests
            patchShebangs bin
            python3 -B -m unittest tests/test_node_auth.py -v
            touch $out
          '';
          board-pg = pkgs.runCommand "afo-board-pg-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.postgresql ]; } ''
            cp -r ${./bin} bin
            cp -r ${./afo} afo
            cp -r ${./sql} sql
            cp -r ${./tests} tests
            chmod -R u+w bin tests
            patchShebangs bin
            python3 -B -m unittest tests/test_board_pg.py -v
            touch $out
          '';
          dst = pkgs.runCommand "afo-dst-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.postgresql ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_dst.py -v
            touch $out
          '';
          wasm-worker = pkgs.runCommand "afo-wasm-worker-tests" {
            nativeBuildInputs = [ pkgs.python3 pkgs.postgresql pkgs.wasmtime pkgs.wabt ];
          } ''
            cd ${./.}
            python3 -B -m unittest tests/test_wasm_worker.py -v
            touch $out
          '';
          beam-worker = pkgs.runCommand "afo-beam-worker-tests" {
            nativeBuildInputs = [ pkgs.python3 pkgs.postgresql pkgs.beamPackages.elixir ];
          } ''
            export HOME="$TMPDIR/home"
            export MIX_HOME="$TMPDIR/mix"
            mkdir -p "$HOME" "$MIX_HOME"
            cp -r ${./beam-worker} beam-worker
            cp -r ${./bin} bin
            cp -r ${./sql} sql
            cp -r ${./tests} tests
            chmod -R u+w beam-worker bin tests
            patchShebangs bin
            (cd beam-worker && mix test)
            python3 -B -m unittest tests/test_beam_worker.py -v
            touch $out
          '';
          # Copies the tree so the scripts' shebangs can be patched for the sandbox.
          herdr-backend = pkgs.runCommand "afo-herdr-backend-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.git ]; } ''
            cp -r ${./bin} bin
            cp -r ${./afo} afo
            cp -r ${./tests} tests
            chmod -R u+w bin tests
            patchShebangs bin
            python3 -m unittest tests/test_herdr_backend.py -v
            touch $out
          '';
          services = pkgs.runCommand "afo-services-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.postgresql ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_services.py -v
            touch $out
          '';
          credential-broker = pkgs.runCommand "afo-credential-broker-tests" { nativeBuildInputs = [ pkgs.python3 pkgs.openssl ]; } ''
            cd ${./.}
            python3 -B -m unittest tests/test_credential_broker.py -v
            touch $out
          '';
        } // nixpkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          nixos-modules =
            let
              eval = nixpkgs.lib.nixosSystem {
                inherit system;
                modules = [
                  nixosModules.default
                  {
                    boot.loader.grub.enable = false;
                    fileSystems."/" = { device = "/dev/vda"; fsType = "ext4"; };
                    networking.hostName = "afo-eval-host";
                    system.stateVersion = "25.05";
                    services.afo-control-plane.enable = true;
                    services.afo-worker.instances = {
                      wasm = {
                        runtime = "wasm";
                        dsn = "postgresql:///afo?host=/run/postgresql";
                        capabilities = [ system "wasm-component" ];
                        ramMb = 1024;
                        maxSlots = 4;
                      };
                      beam = {
                        runtime = "beam";
                        dsn = "postgresql:///afo?host=/run/postgresql";
                        capabilities = [ system "beam" ];
                        ramMb = 1024;
                        maxSlots = 2;
                      };
                      microvm = {
                        runtime = "nixos-microvm";
                        microvmDriver = "incus";
                        extraGroups = [ "incus-admin" ];
                        dsnFile = "/run/secrets/afo-dsn";
                        capabilities = [ system "nixos-microvm" "incus-kvm" ];
                        ramMb = 8192;
                        maxSlots = 2;
                        memoryHigh = "8G";
                        memoryMax = "12G";
                      };
                      auth = {
                        runtime = "node-auth";
                        dsnFile = "/run/secrets/afo-dsn";
                        capabilities = [ system "signed-receipts" ];
                        ramMb = 2048;
                        maxSlots = 2;
                      };
                    };
                  }
                ];
              };
              workerOnlyEval = nixpkgs.lib.nixosSystem {
                inherit system;
                modules = [
                  nixosModules.worker
                  {
                    boot.loader.grub.enable = false;
                    fileSystems."/" = { device = "/dev/vda"; fsType = "ext4"; };
                    networking.hostName = "afo-worker-only";
                    system.stateVersion = "25.05";
                    services.afo-worker.instances = {
                      wasm = {
                        runtime = "wasm";
                        dsnFile = "/run/secrets/afo-dsn";
                      };
                      microvm = {
                        runtime = "nixos-microvm";
                        microvmDriver = "incus";
                        extraGroups = [ "incus-admin" ];
                        dsnFile = "/run/secrets/afo-dsn";
                      };
                    };
                  }
                ];
              };
              svcs = eval.config.systemd.services;
              timers = eval.config.systemd.timers;
              failedAssertions = cfg: builtins.filter (a: !a.assertion) cfg.assertions;
            in
            assert failedAssertions eval.config == [ ];
            assert failedAssertions workerOnlyEval.config == [ ];
            assert eval.config.services.postgresql.enable;
            assert builtins.elem "incus-admin" eval.config.users.users.afo-worker.extraGroups;
            assert builtins.elem "incus-admin" workerOnlyEval.config.users.users.afo-worker.extraGroups;
            assert workerOnlyEval.config.systemd.services.afo-worker-wasm.after == [ "network-online.target" ];
            assert svcs ? afo-control-plane-init;
            assert timers ? afo-lease-reclaim;
            assert svcs ? afo-worker-wasm;
            assert svcs ? afo-worker-beam;
            assert svcs ? afo-worker-microvm;
            assert svcs ? afo-worker-auth;
            assert svcs.afo-worker-microvm.serviceConfig.MemoryMax == "12G";
            pkgs.runCommand "afo-nixos-modules-check" { } ''
              test -x ${svcs.afo-control-plane-init.serviceConfig.ExecStart}
              test -x ${svcs.afo-worker-wasm.serviceConfig.ExecStart}
              test -x ${svcs.afo-worker-beam.serviceConfig.ExecStart}
              test -x ${svcs.afo-worker-microvm.serviceConfig.ExecStart}
              test -x ${svcs.afo-worker-auth.serviceConfig.ExecStart}
              test -x ${workerOnlyEval.config.systemd.services.afo-worker-microvm.serviceConfig.ExecStart}
              touch $out
            '';
          nixos-ci-runner-image =
            let
              img = self.packages.${system}.nixos-ci-runner-image;
            in
            pkgs.runCommand "afo-nixos-ci-runner-image-check" { nativeBuildInputs = [ pkgs.gnutar pkgs.xz ]; } ''
              set -euo pipefail
              test -f "${img}/metadata.tar.xz"
              test -f "${img}/rootfs.tar.xz"
              test -x "${img}/bin/afo-import-nixos-ci-image"
              tar -tJf "${img}/metadata.tar.xz" | grep -qx 'metadata.yaml'
              tar -xO -Jf "${img}/metadata.tar.xz" metadata.yaml | grep -q 'os: "nixos"'
              tar -tJf "${img}/rootfs.tar.xz" > rootfs.list
              grep -qx './sbin/init' rootfs.list
              grep -qx './bin/sh' rootfs.list
              grep -qx './usr/bin/env' rootfs.list
              grep -qx './run/current-system/sw' rootfs.list
              grep -qx './etc/os-release' rootfs.list
              ! grep -q '/etc/ssh' rootfs.list
              ! grep -q 'systemd' rootfs.list || true
              touch $out
            '';
        });
    };
}
