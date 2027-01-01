# Disposable Linux Work Units

Save this as `build.json` outside a dedicated, secret-free source directory named `src`.

```json
{
  "work_unit_id": "linux-build-1",
  "runtime": "nixos-microvm",
  "metadata": {"sandbox": {"driver": "auto", "network": "none"}},
  "steps": [
    {"id": "build", "kind": "exec", "cmd": ["/bin/sh", "-ec", "cc main.c -o app"]},
    {"id": "audit", "kind": "policy", "deny_regex": "PRIVATE KEY"}
  ],
  "artifacts": ["app"]
}
```

```sh
bin/afo-microvm-worker run --spec build.json --cwd src --dry-run
bin/afo-microvm-worker run --spec build.json --cwd src --driver bwrap --log-dir logs --osc7501
bin/afo-microvm-worker pg-worker --dsn "$AFO_PG_DSN" --node node-kvm --cwd src --once
```

Provide a compiler on the guest PATH or use its absolute Nix store path. Register the node first and set `--lease-seconds` above the whole build time. The worker claims only `nixos-microvm`, then submits a fenced JSONB receipt. Omit `--once` to poll. Use `metadata.sandbox` for queue submissions. Local parsing also accepts top-level `sandbox` and normalizes it before serialization.

## Drivers

An explicit CLI driver overrides the spec. Auto selects Incus for an image, profile or VM request, then a configured microVM launcher, then Linux Bubblewrap when installed. Missing isolation tools fail the build.

* **Bubblewrap** requires Linux user namespaces. Each step gets private namespaces, fresh temporary storage, writable `/work` and read-only system tools including `/nix/store` when present. It shares the host kernel. Only explicit `network: "host"` shares networking.
* **Incus** requires a local daemon, a trusted image with `/usr/bin/env`, and an operator-created `afo-offline` profile with a root disk, no NIC, no credentials and no host shares. Use a local `nixos` image or set `"guest_os":"ubuntu","image":"images:ubuntu/24.04"` for Ubuntu Noble. Set `"vm":true` for KVM with a working guest agent and hot-pluggable virtiofs disks. Containers need shifted workspace mounts. The worker adds read-only store disks, runs the command and force-deletes the ephemeral instance before scanning. Host networking selects the operator's `afo-host` profile. Override profile names with `AFO_INCUS_NONE_PROFILE` and `AFO_INCUS_HOST_PROFILE`. Audit the profiles and images before admitting work.
* **microvm.nix** uses a trusted executable selected by `AFO_MICROVM_LAUNCHER` (default `afo-microvm-launch`). Its interface is `--workspace DIR --guest-os nixos|ubuntu --network none|host [--ro-bind PATH]... [--env KEY=VALUE]... -- COMMAND ARG...`. The adapter must boot a fresh guest, enforce networking and read-only shares, mount DIR at /work, run there with only the supplied environment, forward output and exit status, and guarantee teardown on exit or parent death. Launcher timeouts prevent sealing.

## Trust and sealing

Only trusted operators should submit specs, choose images and grant network access. Keep credentials out of images, source, logs, binds and explicit environment values. The worker supplies PATH, HOME=/work and TMPDIR=/tmp plus sandbox and step `env` overrides. It forwards no ambient guest credentials. Approve extra `ro_binds` individually in the colon-separated host variable `AFO_RO_BINDS`. Dry runs show explicit values.

By default every step shares a disposable source copy excluding Git metadata and common credential directories. Local `ephemeral_copy: false` permits source writes and is refused for queued jobs. After each guest exits, host policy steps scan prior logs or specified relative `paths`. Put the final audit after all builds. The host hashes artifacts and reports changed file count in `diff_stat.files` without executing Git. Export any needed outputs separately before disposal. Full logs remain outside the workspace in `--log-dir`, referenced by SHA-256 and line range using `--block-ref` or the log filename. Stdout carries JSON and optional OSC 7501 goes to stderr.
