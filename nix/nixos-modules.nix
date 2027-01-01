# Portable, homelab-agnostic NixOS modules for agent-fleet-ops:
# - services.afo-control-plane: PostgreSQL (pgwire + jsonb) schema init + lease reaper timer
# - services.afo-worker.instances.<name>: multi-runtime Work Unit workers (exec-block, wasm, beam, microvm, node-auth)
{ self }:
let
  controlPlaneModule =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      cfg = config.services.afo-control-plane;
      afoPkg = cfg.package;
      dsn = "postgresql:///${cfg.databaseName}?host=/run/postgresql";
      initScript = pkgs.writeShellApplication {
        name = "afo-control-plane-init";
        runtimeInputs = [
          afoPkg
          pkgs.postgresql
        ];
        text = ''
          set -euo pipefail
          ${
            if cfg.enableNodeAuth then
              ''afo-node-auth pg-init --dsn ${lib.escapeShellArg dsn}''
            else
              ''afo-exec-block pg-init --dsn ${lib.escapeShellArg dsn}''
          }
        '';
      };
      reclaimScript = pkgs.writeShellApplication {
        name = "afo-lease-reclaim";
        runtimeInputs = [
          afoPkg
          pkgs.postgresql
        ];
        text = ''
          set -euo pipefail
          exec afo-exec-block pg-reclaim --dsn ${lib.escapeShellArg dsn}
        '';
      };
    in
    {
      options.services.afo-control-plane = {
        enable = lib.mkEnableOption "agent-fleet-ops PostgreSQL (pgwire + jsonb) control plane";

        package = lib.mkOption {
          type = lib.types.package;
          default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
          description = "The agent-fleet-ops package supplying CLI tools and SQL schemas.";
        };

        enablePostgresql = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Enable and manage a local PostgreSQL instance for the control plane.";
        };

        databaseName = lib.mkOption {
          type = lib.types.str;
          default = "afo";
          description = "PostgreSQL database name holding nodes, work_units, and work_unit_events (must match databaseUser when enablePostgresql = true due to NixOS ensureDBOwnership).";
        };

        databaseUser = lib.mkOption {
          type = lib.types.str;
          default = "afo";
          description = "PostgreSQL role owning the control-plane database (local peer auth by default).";
        };

        enableNodeAuth = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Apply sql/node_auth.sql alongside sql/work_units.sql for Ed25519/iroh NodeId signed receipts.";
        };

        reclaimInterval = lib.mkOption {
          type = lib.types.str;
          default = "1min";
          description = "systemd timer interval for reclaiming expired worker leases.";
        };
      };

      config = lib.mkIf cfg.enable {
        services.postgresql = lib.mkIf cfg.enablePostgresql {
          enable = true;
          ensureDatabases = [ cfg.databaseName ];
          ensureUsers = [
            {
              name = cfg.databaseUser;
              ensureDBOwnership = true;
            }
          ];
        };

        users.users.${cfg.databaseUser} = {
          isSystemUser = true;
          group = cfg.databaseUser;
        };
        users.groups.${cfg.databaseUser} = { };

        systemd.services.afo-control-plane-init = {
          description = "Initialize agent-fleet-ops PostgreSQL (pgwire + jsonb) schema";
          wantedBy = [ "multi-user.target" ];
          after = lib.optionals cfg.enablePostgresql [ "postgresql.service" ];
          requires = lib.optionals cfg.enablePostgresql [ "postgresql.service" ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            User = cfg.databaseUser;
            Group = cfg.databaseUser;
            ExecStart = lib.getExe initScript;
            NoNewPrivileges = true;
            PrivateTmp = true;
            ProtectSystem = "strict";
            ProtectHome = true;
          };
        };

        systemd.services.afo-lease-reclaim = {
          description = "Reclaim expired agent-fleet-ops Work Unit leases";
          after = [ "afo-control-plane-init.service" ];
          requires = [ "afo-control-plane-init.service" ];
          serviceConfig = {
            Type = "oneshot";
            User = cfg.databaseUser;
            Group = cfg.databaseUser;
            ExecStart = lib.getExe reclaimScript;
            NoNewPrivileges = true;
            PrivateTmp = true;
            ProtectSystem = "strict";
            ProtectHome = true;
          };
        };

        systemd.timers.afo-lease-reclaim = {
          description = "Periodic expired-lease reclamation for agent-fleet-ops";
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "30s";
            OnUnitActiveSec = cfg.reclaimInterval;
            AccuracySec = "5s";
          };
        };
      };
    };

  workerModule =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      cfg = config.services.afo-worker;
      afoPkg = cfg.package;

      instanceOpts =
        { name, ... }:
        {
          options = {
            enable = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "Whether to enable this worker instance.";
            };

            runtime = lib.mkOption {
              type = lib.types.enum [
                "exec-block"
                "wasm"
                "beam"
                "nixos-microvm"
                "node-auth"
              ];
              default = "exec-block";
              description = "Work Unit worker implementation to run.";
            };

            nodeId = lib.mkOption {
              type = lib.types.str;
              default = "${config.networking.hostName}-${name}";
              description = "Node identifier registered in Postgres (derived from Ed25519 key when runtime = 'node-auth').";
            };

            dsn = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Non-secret PostgreSQL DSN (e.g. local Unix socket). Use dsnFile for credentials.";
            };

            dsnFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "Path to a file containing the PostgreSQL DSN (never stored in the Nix store or argv).";
            };

            capabilities = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ pkgs.stdenv.hostPlatform.system ];
              description = "Declarative capability tags advertised in PostgreSQL nodes.capabilities.";
            };

            ramMb = lib.mkOption {
              type = lib.types.ints.positive;
              default = 2048;
              description = "Available RAM budget in MiB advertised to the placement scheduler.";
            };

            maxSlots = lib.mkOption {
              type = lib.types.ints.positive;
              default = 2;
              description = "Maximum concurrent Work Units this worker instance may hold.";
            };

            microvmDriver = lib.mkOption {
              type = lib.types.enum [
                "auto"
                "bwrap"
                "incus"
                "microvm"
              ];
              default = "auto";
              description = "Sandbox driver used when runtime = 'nixos-microvm'.";
            };

            pollSeconds = lib.mkOption {
              type = lib.types.ints.positive;
              default = 2;
              description = "Seconds between idle queue polls.";
            };

            leaseSeconds = lib.mkOption {
              type = lib.types.ints.positive;
              default = 300;
              description = "Lease TTL in seconds for claimed Work Units.";
            };

            user = lib.mkOption {
              type = lib.types.str;
              default = "afo-worker";
              description = "System user running this worker instance.";
            };

            extraGroups = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              description = "Additional groups for the worker user (e.g. incus-admin for the incus driver).";
            };

            cpuWeight = lib.mkOption {
              type = lib.types.ints.between 1 10000;
              default = 50;
              description = "systemd CPUWeight to protect interactive desktop or core host services.";
            };

            memoryHigh = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Optional systemd MemoryHigh ceiling (e.g. '8G').";
            };

            memoryMax = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Optional systemd MemoryMax ceiling (e.g. '12G').";
            };
          };
        };

      enabledInstances = lib.filterAttrs (_: inst: inst.enable) cfg.instances;

      mkWorkerScript =
        name: inst:
        let
          capFlags = lib.concatMapStringsSep " " (c: "--cap ${lib.escapeShellArg c}") inst.capabilities;
          extraBins =
            [
              afoPkg
              pkgs.postgresql
              pkgs.coreutils
              pkgs.git
            ]
            ++ lib.optionals (inst.runtime == "wasm") [ pkgs.wasmtime ]
            ++ lib.optionals (inst.runtime == "beam") [ pkgs.beamPackages.elixir ]
            ++ lib.optionals (inst.runtime == "nixos-microvm") [ pkgs.bubblewrap ]
            ++ lib.optionals (inst.runtime == "node-auth") [ pkgs.openssl ];
          stateDir = "/var/lib/afo-worker/${name}";
          keyPath = "${stateDir}/node.key";
          runCmd =
            if inst.runtime == "wasm" then
              ''
                afo-exec-block pg-register --node ${lib.escapeShellArg inst.nodeId} ${capFlags} --ram-mb ${toString inst.ramMb} --max-slots ${toString inst.maxSlots}
                exec afo-wasm-worker pg-worker --node ${lib.escapeShellArg inst.nodeId} --cwd "$WORKDIR" --log-dir "$LOGDIR" --lease-seconds ${toString inst.leaseSeconds} --poll-seconds ${toString inst.pollSeconds}
              ''
            else if inst.runtime == "beam" then
              ''
                exec afo-beam-worker pg-worker --node ${lib.escapeShellArg inst.nodeId} ${capFlags} --ram-mb ${toString inst.ramMb} --max-slots ${toString inst.maxSlots} --cwd "$WORKDIR" --log-dir "$LOGDIR" --lease-seconds ${toString inst.leaseSeconds} --poll-seconds ${toString inst.pollSeconds}
              ''
            else if inst.runtime == "nixos-microvm" then
              ''
                afo-exec-block pg-register --node ${lib.escapeShellArg inst.nodeId} ${capFlags} --ram-mb ${toString inst.ramMb} --max-slots ${toString inst.maxSlots}
                exec afo-microvm-worker pg-worker --node ${lib.escapeShellArg inst.nodeId} --driver ${lib.escapeShellArg inst.microvmDriver} --cwd "$WORKDIR" --log-dir "$LOGDIR" --lease-seconds ${toString inst.leaseSeconds} --poll-seconds ${toString inst.pollSeconds}
              ''
            else if inst.runtime == "node-auth" then
              ''
                if [ ! -f ${lib.escapeShellArg keyPath} ]; then
                  afo-node-auth keygen --out ${lib.escapeShellArg keyPath} >/dev/null
                fi
                afo-node-auth pg-register --key ${lib.escapeShellArg keyPath} ${capFlags} --ram-mb ${toString inst.ramMb} --max-slots ${toString inst.maxSlots}
                exec afo-node-auth pg-worker --key ${lib.escapeShellArg keyPath} --cwd "$WORKDIR" --log-dir "$LOGDIR" --lease-seconds ${toString inst.leaseSeconds} --poll-seconds ${toString inst.pollSeconds}
              ''
            else
              ''
                afo-exec-block pg-register --node ${lib.escapeShellArg inst.nodeId} ${capFlags} --ram-mb ${toString inst.ramMb} --max-slots ${toString inst.maxSlots}
                exec afo-exec-block pg-worker --node ${lib.escapeShellArg inst.nodeId} --cwd "$WORKDIR" --log-dir "$LOGDIR" --lease-seconds ${toString inst.leaseSeconds} --poll-seconds ${toString inst.pollSeconds}
              '';
        in
        pkgs.writeShellApplication {
          name = "afo-worker-${name}";
          runtimeInputs = extraBins;
          text = ''
            set -euo pipefail
            ${
              if inst.dsnFile != null then
                ''
                  AFO_PG_DSN="$(tr -d '\r\n' < ${lib.escapeShellArg (toString inst.dsnFile)})"
                  export AFO_PG_DSN
                ''
              else
                ''export AFO_PG_DSN=${lib.escapeShellArg inst.dsn}''
            }
            WORKDIR="${stateDir}/work"
            LOGDIR="${stateDir}/logs"
            export HOME="${stateDir}/home"
            export XDG_CACHE_HOME="${stateDir}/cache"
            mkdir -p "$WORKDIR" "$LOGDIR" "$HOME" "$XDG_CACHE_HOME"
            ${runCmd}
          '';
        };
    in
    {
      options.services.afo-worker = {
        package = lib.mkOption {
          type = lib.types.package;
          default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
          description = "The agent-fleet-ops package supplying the worker CLIs.";
        };

        instances = lib.mkOption {
          type = lib.types.attrsOf (lib.types.submodule instanceOpts);
          default = { };
          description = "Named agent-fleet-ops Work Unit worker instances on this host.";
        };
      };

      config = lib.mkIf (enabledInstances != { }) {
        assertions = lib.mapAttrsToList (name: inst: {
          assertion = (inst.dsn != null) != (inst.dsnFile != null);
          message = "services.afo-worker.instances.${name} must set exactly one of dsn or dsnFile";
        }) enabledInstances;

        users.users = lib.mapAttrs (
          user: insts: {
            isSystemUser = true;
            group = user;
            extraGroups = lib.unique (lib.concatMap (i: i.extraGroups) insts);
          }
        ) (lib.groupBy (inst: inst.user) (lib.attrValues enabledInstances));

        users.groups = lib.mapAttrs' (_: inst: lib.nameValuePair inst.user { }) enabledInstances;

        systemd.services = lib.mapAttrs' (
          name: inst:
          lib.nameValuePair "afo-worker-${name}" {
            description = "agent-fleet-ops Work Unit worker (${name}, runtime=${inst.runtime})";
            wantedBy = [ "multi-user.target" ];
            after = [
              "network-online.target"
            ]
            ++ lib.optionals (config.services.afo-control-plane.enable or false) [
              "afo-control-plane-init.service"
            ];
            wants = [ "network-online.target" ];
            serviceConfig = {
              User = inst.user;
              Group = inst.user;
              StateDirectory = "afo-worker/${name}";
              StateDirectoryMode = "0750";
              ExecStart = lib.getExe (mkWorkerScript name inst);
              Restart = "on-failure";
              RestartSec = "5s";
              CPUWeight = inst.cpuWeight;
              NoNewPrivileges = inst.runtime != "nixos-microvm";
              PrivateTmp = true;
              ProtectHome = true;
            }
            // lib.optionalAttrs (inst.memoryHigh != null) { MemoryHigh = inst.memoryHigh; }
            // lib.optionalAttrs (inst.memoryMax != null) { MemoryMax = inst.memoryMax; };
          }
        ) enabledInstances;
      };
    };
in
{
  control-plane = controlPlaneModule;
  worker = workerModule;
  default = {
    imports = [
      controlPlaneModule
      workerModule
    ];
  };
}
