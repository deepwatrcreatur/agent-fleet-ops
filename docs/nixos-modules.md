# Portable NixOS Modules (`nixosModules`)

`agent-fleet-ops` exports homelab-agnostic NixOS modules so any NixOS host, cloud VM, or Clan/Den aspect can run a PostgreSQL (`pgwire` + `jsonb`) control plane or multi-runtime Work Unit workers without hardcoding hostnames or secrets:

- `inputs.agent-fleet-ops.nixosModules.default` — imports both modules below
- `inputs.agent-fleet-ops.nixosModules.control-plane` — `services.afo-control-plane`
- `inputs.agent-fleet-ops.nixosModules.worker` — `services.afo-worker.instances.<name>`

## Example: Control Plane + Multi-Runtime Worker Node

```nix
{ inputs, ... }:
{
  imports = [ inputs.agent-fleet-ops.nixosModules.default ];

  services.afo-control-plane = {
    enable = true;
    databaseName = "afo_control";
    enableNodeAuth = true;
    reclaimInterval = "1min";
  };

  services.afo-worker.instances = {
    wasm = {
      runtime = "wasm";
      dsn = "postgresql:///afo_control?host=/run/postgresql";
      capabilities = [ "x86_64-linux" "wasm-component" ];
      ramMb = 1024;
      maxSlots = 4;
      cpuWeight = 40;
      memoryMax = "2G";
    };

    microvm = {
      runtime = "nixos-microvm";
      microvmDriver = "bwrap"; # or "incus" with extraGroups = [ "incus-admin" ]
      dsn = "postgresql:///afo_control?host=/run/postgresql";
      capabilities = [ "x86_64-linux" "nixos-microvm" ];
      ramMb = 8192;
      maxSlots = 2;
      cpuWeight = 20;
      memoryHigh = "8G";
      memoryMax = "12G";
    };

    # For remote workers, pass credentials via dsnFile (never in the Nix store or argv)
    # and use runtime = "node-auth" to bind nodes.node_id to a 0600 Ed25519 / iroh key.
  };
}
```
