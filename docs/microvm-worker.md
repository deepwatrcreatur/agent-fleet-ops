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

## Boot time

`bench` times each phase of a spec's first exec step, using the command lists the worker itself builds:

```sh
afo-microvm-worker bench --spec build.json --cwd src --reps 10 [--samples]
```

For Incus the phases are launch, attach (workspace disks), ready (first `true` that runs in the guest), exec and delete. bwrap and microvm.nix report one exec phase. Every run uses a fresh copy of `--cwd`, one warm-up run is discarded, and guests are named `afo-bench-*` and always deleted. Nothing is sealed or enqueued. Run it as a member of `incus-admin` (e.g. `sg incus-admin -c '…'`).

Measured on emerald (Ryzen 9 7950X3D, Incus containers on a `dir` storage pool, `afo-offline` profile), 1 January 2027. Seconds, median:

| Driver / image | Command | Launch | Attach | Ready | Exec | Delete | Total | Overhead |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| bwrap | `true` | | | | 0.01 | | 0.01 | ~0 |
| Incus `nixos-ci-runner` (C PID 1) | `true` | 3.20 | 0.03 | 0.06 | 0.06 | 1.07 | 4.42 | 4.36 |
| Incus `nixos` (systemd) | `true` | 3.35 | 0.03 | 0.12 | 0.03 | 3.27 | 6.79 | 6.76 |
| Incus `ubuntu-noble` (systemd) | `true` | 2.17 | 0.03 | 0.06 | 0.03 | 1.59 | 3.89 | 3.86 |
| bwrap | repo unit tests | | | | 6.12 | | 6.12 | ~0 |
| Incus `nixos-ci-runner` | repo unit tests | 4.17 | 0.41 | 0.16 | 6.83 | 1.07 | 12.65 | 5.82 |
| Incus `ubuntu-noble` | repo unit tests | 2.67 | 0.03 | 0.06 | 5.32 | 1.82 | 9.91 | 4.59 |

10 runs for `true`, 3 for the unit tests (this repo's `python3 -m unittest discover -s tests`; the stock `nixos` image has no Python, and the guests lack `openssl`, so the node-auth tests error there). Exec-level timings are quantized at about 32 ms by `incus exec`.

What this says:

- **PID 1 is not what makes a guest slow to start.** Guest init adds 50–100 ms of ready time. Launch, which on a `dir` pool copies the image's whole rootfs, is 2–4 s and dominates. A copy-on-write pool (btrfs or ZFS, as on quartz) should shrink it; measure there before tuning anything else.
- **PID 1 matters at teardown.** systemd's shutdown makes the stock `nixos` image take 3.3 s to delete, against 1.1 s for `nixos-ci-runner`. The worker waits for teardown before sealing, so this counts toward every Work Unit.
- **Overhead is 4–7 s per exec step**, about half of a 10 s test run and a small share of a multi-minute build. Keep short checks on Wasm or bwrap, or batch them into one step; steps in the same Work Unit each get a fresh guest.
- microvm.nix and Incus VMs (`"vm": true`) are not measured: emerald has no `afo-microvm-launch` and no VM images.
