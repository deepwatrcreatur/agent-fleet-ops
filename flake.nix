{
  description = "agent-fleet-ops: composable multi-agent orchestration, OSC 7501 adapters, beads-q sync, and iroh transport";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in {
      packages = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python3;
        in {
          default = pkgs.stdenvNoCC.mkDerivation {
            pname = "agent-fleet-ops";
            version = "0.1.0";
            src = ./.;
            nativeBuildInputs = [ pkgs.makeWrapper ];
            installPhase = ''
              mkdir -p $out/bin
              cp bin/afo-osc7501-stream $out/bin/afo-osc7501-stream
              cp bin/afo-board $out/bin/afo-board
              cp scripts/render_queue.py $out/bin/afo-render-queue
              cp scripts/sync_beads_to_github.py $out/bin/afo-sync-github
              chmod +x $out/bin/*
              for f in $out/bin/*; do
                substituteInPlace "$f" --replace-fail "#!/usr/bin/env python3" "#!${python}/bin/python3"
              done
            '';
          };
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
            python3 -B -m unittest discover -s tests -v
            touch $out
          '';
          syntax = pkgs.runCommand "afo-python-syntax" { nativeBuildInputs = [ pkgs.python3 ]; } ''
            export PYTHONPYCACHEPREFIX="$TMPDIR/pycache"
            python3 -m py_compile \
              ${./bin/afo-osc7501-stream} \
              ${./bin/afo-board} \
              ${./scripts/render_queue.py} \
              ${./scripts/sync_beads_to_github.py}
            touch $out
          '';
        });
    };
}
