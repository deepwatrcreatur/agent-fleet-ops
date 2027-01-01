# Stripped NixOS Incus CI runner image with a minimal zero-daemon C PID 1
# (no systemd, no sshd, zero standing secrets) and pre-populated /bin/sh,
# /usr/bin/env, and /run/current-system/sw from frame 0.
{
  pkgs,
  lib ? pkgs.lib,
  extraPackages ? [ ],
}:
let
  arch =
    if pkgs.stdenv.hostPlatform.isx86_64 then
      "x86_64"
    else if pkgs.stdenv.hostPlatform.isAarch64 then
      "aarch64"
    else
      throw "Unsupported Incus architecture: ${pkgs.stdenv.hostPlatform.system}";

  # Minimal POSIX C PID 1: reaps zombie children on SIGCHLD and drains/flushes
  # the entire guest process tree + syncs filesystems on SIGTERM/SIGINT/SIGPWR
  # before host-side out-of-guest provenance sealing.
  guestInit = pkgs.stdenv.mkDerivation {
    pname = "afo-guest-init";
    version = "0.1.0";
    dontUnpack = true;
    buildPhase = ''
      cat > init.c <<'EOF'
      #define _DEFAULT_SOURCE
      #define _POSIX_C_SOURCE 200809L
      #include <errno.h>
      #include <signal.h>
      #include <stdbool.h>
      #include <stdio.h>
      #include <stdlib.h>
      #include <sys/types.h>
      #include <sys/wait.h>
      #include <time.h>
      #include <unistd.h>

      static volatile sig_atomic_t g_shutdown = 0;

      static void handle_signal(int sig) {
        if (sig == SIGTERM || sig == SIGINT || sig == SIGPWR) {
          g_shutdown = 1;
        }
      }

      static void reap_all(void) {
        int status = 0;
        while (waitpid(-1, &status, WNOHANG) > 0) {
          /* reap every exited child */
        }
      }

      int main(void) {
        struct sigaction sa;
        sa.sa_handler = handle_signal;
        sigemptyset(&sa.sa_mask);
        sa.sa_flags = 0;
        sigaction(SIGCHLD, &sa, NULL);
        sigaction(SIGTERM, &sa, NULL);
        sigaction(SIGINT, &sa, NULL);
        sigaction(SIGPWR, &sa, NULL);

        while (!g_shutdown) {
          pause();
          reap_all();
        }

        /* Drain remaining guest processes cleanly before host-side sealing. */
        kill(-1, SIGTERM);
        struct timespec step = { .tv_sec = 0, .tv_nsec = 100000000L };
        for (int i = 0; i < 20; i++) {
          reap_all();
          if (waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD) {
            break;
          }
          nanosleep(&step, NULL);
        }
        kill(-1, SIGKILL);
        reap_all();
        sync();
        return 0;
      }
      EOF
      $CC -O2 -Wall -Wextra -Werror init.c -o afo-guest-init
    '';
    installPhase = ''
      mkdir -p $out/bin
      cp afo-guest-init $out/bin/afo-guest-init
    '';
  };

  swEnv = pkgs.buildEnv {
    name = "afo-ci-runner-sw";
    paths = [
      pkgs.bashInteractive
      pkgs.coreutils
      pkgs.findutils
      pkgs.gnugrep
      pkgs.gnused
      pkgs.gawk
      pkgs.diffutils
      pkgs.git
      pkgs.python3
      pkgs.jq
      pkgs.curl
      pkgs.cacert
      pkgs.iproute2
      pkgs.gnutar
      pkgs.gzip
      pkgs.xz
      pkgs.bzip2
      pkgs.which
      pkgs.patch
      pkgs.file
      pkgs.nix
    ] ++ extraPackages;
  };

  closure = pkgs.closureInfo {
    rootPaths = [
      guestInit
      swEnv
      pkgs.bashInteractive
      pkgs.coreutils
      pkgs.cacert
    ];
  };

  importHelper = pkgs.writeShellApplication {
    name = "afo-import-nixos-ci-image";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      set -euo pipefail
      alias_name="''${1:-nixos-ci-runner}"
      img_dir="$(cd "$(dirname "$0")/.." && pwd)"
      if ! command -v incus >/dev/null 2>&1; then
        echo "afo-import-nixos-ci-image: incus not found on PATH" >&2
        exit 1
      fi
      if incus image info "$alias_name" >/dev/null 2>&1; then
        incus image delete "$alias_name"
      fi
      incus image import "$img_dir/metadata.tar.xz" "$img_dir/rootfs.tar.xz" --alias "$alias_name"
      echo "Imported stripped NixOS CI runner image as alias '$alias_name'"
    '';
  };
in
pkgs.runCommand "afo-nixos-ci-runner-image"
  {
    nativeBuildInputs = [
      pkgs.gnutar
      pkgs.xz
      pkgs.coreutils
    ];
    passthru = {
      inherit guestInit swEnv;
    };
  }
  ''
    set -euo pipefail
    mkdir -p "$out/bin" work/meta work/rootfs

    # 1. Build Incus image metadata tarball.
    cat > work/meta/metadata.yaml <<EOF
    architecture: "${arch}"
    creation_date: 1767225600
    properties:
      description: "Stripped NixOS CI runner (afo minimal PID 1, zero systemd, zero standing secrets)"
      os: "nixos"
      release: "ci-runner"
      variant: "afo-minimal"
    EOF
    tar -C work/meta -cJf "$out/metadata.tar.xz" metadata.yaml

    # 2. Populate stripped rootfs with frame-0 /sbin/init, /bin/sh, /usr/bin/env, and /run/current-system/sw.
    root="$PWD/work/rootfs"
    mkdir -p \
      "$root/bin" \
      "$root/sbin" \
      "$root/usr/bin" \
      "$root/etc/nix" \
      "$root/etc/ssl/certs" \
      "$root/nix/store" \
      "$root/run/current-system" \
      "$root/proc" \
      "$root/sys" \
      "$root/dev" \
      "$root/tmp" \
      "$root/var/tmp" \
      "$root/var/empty" \
      "$root/root" \
      "$root/work"

    chmod 1777 "$root/tmp" "$root/var/tmp"
    chmod 0555 "$root/var/empty"
    chmod 0700 "$root/root"

    ln -s "${guestInit}/bin/afo-guest-init" "$root/sbin/init"
    ln -s "${pkgs.bashInteractive}/bin/sh" "$root/bin/sh"
    ln -s "${pkgs.bashInteractive}/bin/bash" "$root/bin/bash"
    ln -s "${pkgs.coreutils}/bin/env" "$root/usr/bin/env"
    ln -s "${swEnv}" "$root/run/current-system/sw"
    ln -s "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt" "$root/etc/ssl/certs/ca-bundle.crt"
    ln -s "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt" "$root/etc/ssl/certs/ca-certificates.crt"

    cat > "$root/etc/os-release" <<'EOF'
    NAME=NixOS
    ID=nixos
    VERSION="ci-runner"
    PRETTY_NAME="NixOS CI Runner (afo minimal PID 1)"
    EOF

    cat > "$root/etc/passwd" <<'EOF'
    root:x:0:0:root:/root:/bin/sh
    nobody:x:65534:65534:nobody:/var/empty:/bin/false
    EOF

    cat > "$root/etc/group" <<'EOF'
    root:x:0:
    nogroup:x:65534:
    EOF

    cat > "$root/etc/hosts" <<'EOF'
    127.0.0.1 localhost
    ::1 localhost
    EOF

    cat > "$root/etc/nsswitch.conf" <<'EOF'
    passwd: files
    group: files
    hosts: files dns
    EOF

    cat > "$root/etc/nix/nix.conf" <<'EOF'
    experimental-features = nix-command flakes
    sandbox = false
    build-users-group =
    EOF

    while IFS= read -r storePath; do
      cp -a "$storePath" "$root/nix/store/"
    done < "${closure}/store-paths"

    tar -C "$root" --numeric-owner --owner=0 --group=0 -cJf "$out/rootfs.tar.xz" .
    cp "${importHelper}/bin/afo-import-nixos-ci-image" "$out/bin/afo-import-nixos-ci-image"
    chmod +x "$out/bin/afo-import-nixos-ci-image"
  ''
