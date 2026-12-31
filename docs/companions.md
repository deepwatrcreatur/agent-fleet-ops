# Optional fleet companions

Build the fleet CLIs from this checkout with `nix build .#default` and put
`$PWD/result/bin` on PATH. The companions are independent executables.

## Rex pane status

[rexboard](https://github.com/vanducng/rexboard) is MIT licensed. Install
with `brew install vanducng/tap/rexboard` or use the local Nix recipe below.
Keep `rex` on PATH and use the Rex app for pane jumps. With an existing
`demo` session, configured Codex and a prompt file, run in separate terminals:

```sh
afo-run --backend rex --session demo --harness codex --bead demo-1 --prompt-file prompt.md --json
afo-board --session demo --repo demo
rexboard
```

The launcher pipes worker events through `afo-osc7501-stream`. Rex receives
OSC 7501 status. rexboard watches Rex hosts and starts a background service
on first use. Use afo-board for queue context and add `--include-hc` for herdr.
For a manual worker inside a Rex pane:

```sh
codex exec --json - < prompt.md | afo-osc7501-stream --harness codex --id demo/demo-1
```

### Package a local release

Verify a native executable for your OS and CPU and its matching upstream
LICENSE before building. With a pinned nixpkgs checkout on NIX_PATH, set
RELEASE to the absolute unpacked directory and VERSION to the release tag.

```sh
nix-build --out-link result-rexboard -E '
  (import <nixpkgs> {}).callPackage ./nix/rexboard.nix {
    binary = /. + (builtins.getEnv "RELEASE" + "/rexboard");
    licenseFile = /. + (builtins.getEnv "RELEASE" + "/LICENSE");
    version = builtins.getEnv "VERSION";
  }'
./result-rexboard/bin/rexboard --help
```

Export both variables first. This recipe copies the supplied files into the
store and adds no flake inputs. Use a self-contained executable or one already
linked for your system. The recipe does not patch foreign dynamic loaders.

## Queue analysis

[beads_viewer_rust](https://github.com/Dicklesworthstone/beads_viewer_rust)
provides `bvr`. For a local build with a Rust toolchain, use
`cargo install --git https://github.com/Dicklesworthstone/beads_viewer_rust.git beads_viewer_rust`.
Run `bvr --help` and then `bvr --robot-triage` in the queue checkout containing
`.beads/`. Use beads-q for claims and updates.

Treat GitHub's **NOASSERTION** license result as unresolved. Review the actual
license and dependency terms at the chosen revision before redistribution,
including publication to a shared Nix cache. This project does not bundle bvr.
