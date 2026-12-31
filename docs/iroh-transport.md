# `afo-iroh`: Standalone `iroh` QUIC Transport Shim

> **Bead:** `afo-2ot`  
> **Status:** Architecture specification + Rust prototype (`iroh-shim/`, targeting `iroh` 1.7)

## 1. Problem & Why a Thin Standalone Shim Beats Hard-Forking

Interactive agent tooling—**Rex**, **T3 Code**, and **Darwinbox**—runs across laptops, desktops, Linux workstations, macOS hosts, and phones/tablets. Reaching those services remotely today usually forces one of two couplings:

1. **Layer-3 VPN coupling (Tailscale / WireGuard / NetBird):** ties application identity, TLS, and reachability to a system VPN daemon. On iOS only one VPN can be active at a time, so switching overlays breaks remote terminals; embedded `tsnet` nodes proliferate into ghost nodes; host resolver hooks (`/etc/resolver/ts.net`) can fail independently of the app.
2. **Cloud edge proxies (`cloudflared` / hosted relays):** requires an external account/control plane and terminates TLS at a third-party edge, breaking end-to-end confidentiality and adding per-service daemon plumbing.

Hard-forking upstream TUIs or servers (Rex, T3 Code) to embed custom networking creates permanent merge debt. Instead, **`afo-iroh`** is a thin, standalone **Layer-7 cryptographic transport shim** built on [`iroh`](https://iroh.computer) (QUIC over `noq`, TLS 1.3 mutual authentication, Ed25519 peer identity):

| Property | L3 VPN (Tailscale / NetBird) | Cloud Tunnel (`cloudflared`) | `afo-iroh` Standalone Shim |
| :--- | :--- | :--- | :--- |
| **Privilege & OS footprint** | TUN interface / VPN profile / resolver hooks | Outbound daemon + cloud account | Unprivileged userspace binary; zero TUN/VPN slot contention |
| **Encryption boundary** | WireGuard to host interface | Terminated at Cloudflare edge | End-to-end TLS 1.3 mutual auth (Ed25519 + ML-KEM via `iroh` 1.7) |
| **Addressing & authorization** | Synthetic IP + central ACL server | Public hostname + cloud auth | Ed25519 `EndpointId` (NodeId) + explicit local `--allow` allowlist |
| **1-bar Wi-Fi ↔ 5G roaming** | Outer UDP roams; inner TCP stalls on loss | TCP reconnect required | RFC 9000 QUIC connection migration + `iroh`/`noq` multipath selection |
| **Multiplexing** | Single inner TCP stream per socket (HOL blocking) | HTTP/2 or WebSocket over TCP | Independent QUIC bidi streams per local connection |
| **NAT/firewall fallback** | DERP / WireGuard relay | Always relayed via edge | Direct UDP hole-punching with automatic E2E-encrypted HTTPS/443 relay fallback |
| **Upstream code churn** | None | None | Zero forks of Rex, T3 Code, or Darwinbox |

> **Terminology note:** `iroh` 1.x renamed `NodeId` to `EndpointId` (the 32-byte Ed25519 public key identifying an endpoint). This document and `afo-iroh` treat `NodeId` and `EndpointId` as synonyms.

### Separating Discovery from Trust

Following the two-layer model from `agent-mesh-transport`, `afo-iroh` strictly separates **reachability** from **authorization**:

- **Layer A — Address Lookup (Untrusted Plumbing):** Finds where a public key currently lives via signed Pkarr/DNS records (default in `iroh` 1.7, publishing relay hints without exposing raw IPs by default), optional LAN mDNS, optional Mainline DHT, or an `EndpointTicket` passed out-of-band. Lookup infrastructure can delay or observe lookups, never impersonate a peer.
- **Layer B — Cryptographic Admission (Trusted Boundary):** Knowing a peer's `EndpointId` or ticket grants **zero** access. `afo-iroh serve` enforces an explicit `--allow <node-id>` allowlist immediately after TLS mutual authentication (`EndpointHooks::after_handshake`), closing unauthorized connections with QUIC application error `403` before any stream is accepted. (A future fleet iteration can replace static `--allow` lists with root-signed, short-lived enroller certificates.)

### ALPN Framing & Stream Preamble

`afo-iroh` pins explicit Application-Layer Protocol Negotiation (ALPN) identifiers per tunnel type:

- `afo/tcp-tunnel/v1` — bidirectional byte-stream forwarding to a local TCP target (`127.0.0.1:<port>` or `[::1]:<port>`).
- `afo/unix-tunnel/v1` — bidirectional byte-stream forwarding to a local Unix domain socket (`unix:/path/to.sock`).

Because QUIC streams are created lazily on the wire (the server's `accept_bi()` does not fire until the initiator writes at least one byte), `afo-iroh dial` immediately writes a **2-byte stream preamble** (`[b'A', 0x01]`) after `open_bi()`, and `serve` reads and validates it before dialing the local backend. This ensures server-speaks-first protocols (such as banners or event-push sockets) wake immediately without deadlocking.

---

## 2. Architecture & Integration Topologies

```mermaid
flowchart LR
    subgraph ClientHost["Client Host (Laptop / Workstation / Mobile)"]
        App["Rex / T3 Client / Wayland Presenter"]
        Dial["afo-iroh dial<br/>(127.0.0.1:port or 0600 unix socket)"]
        App <-->|"Loopback TCP / Unix"| Dial
    end

    subgraph Network["Untrusted Network (Wi-Fi / 5G / NAT)"]
        Direct["Direct UDP QUIC (hole-punched)"]
        Relay["Encrypted iroh-relay (TCP 443 fallback)"]
    end

    subgraph ServerHost["Server Host (Linux / macOS)"]
        Serve["afo-iroh serve<br/>(Allowlist + ALPN + Concurrency caps)"]
        Target["Rex Server / t3 serve / ScreenCaptureKit"]
        Serve <-->|"Loopback TCP / Unix"| Target
    end

    Dial <==>|"E2E TLS 1.3 QUIC (afo/*-tunnel/v1)"| Direct
    Direct <==>|"Ed25519 Mutual Auth"| Serve
    Dial -.->|"Fallback (still E2E encrypted)"| Relay
    Relay -.-> Serve
```

### 2.1 Rex (`rex -S http://127.0.0.1:<local_port>` ↔ Remote Rex Server)

Eliminates the multi-hop `tailscaled` + `tsnet` + `tailscale serve` coupling without modifying Rex:

```sh
# 1. On the remote workstation hosting Rex (Unix socket or loopback HTTP):
afo-iroh serve \
  --target unix:/run/user/1000/rex/server.sock \
  --allow <client-node-id> \
  --key-file ~/.config/afo-iroh/rex-server.key

# 2. On the client machine (bridging local loopback TCP -> remote Unix ALPN):
afo-iroh dial \
  --to <server-node-id-or-ticket> \
  --listen 127.0.0.1:7501 \
  --alpn unix \
  --key-file ~/.config/afo-iroh/client.key

# 3. Point unmodified Rex CLI at the local loopback shim:
rex -S http://127.0.0.1:7501
```

If the remote Rex listener is already on loopback TCP (`127.0.0.1:<port>`), omit `--alpn unix` so both sides default to `afo/tcp-tunnel/v1`.

> **Identity caveat:** Fronting a Rex Unix socket causes every allowlisted peer to appear to Rex as the local OS user running `afo-iroh serve`. Use this mode strictly on **single-user hosts** with explicit per-device `--allow` keys; multi-user hosts require per-caller application auth inside Rex.

### 2.2 T3 Code (`t3 serve` WebSocket/HTTP ↔ Desktop / Mobile Client)

Provides zero-Tailscale, zero-`cloudflared` remote access to `t3 serve` while preserving T3 Code's own application-layer ES256 DPoP / pairing authentication inside the tunnel:

```sh
# 1. Server host running `t3 serve` on loopback (127.0.0.1:3773):
afo-iroh serve \
  --target 127.0.0.1:3773 \
  --allow <desktop-node-id> \
  --allow <mobile-node-id> \
  --key-file ~/.config/afo-iroh/t3-server.key

# 2. Desktop / laptop client:
afo-iroh dial \
  --to <server-node-id-or-ticket> \
  --listen 127.0.0.1:3773 \
  --key-file ~/.config/afo-iroh/desktop.key
# Open desktop client or browser against http://127.0.0.1:3773
```

**Mobile & Browser constraints (honest boundary):**
- **Linux / macOS / Android:** can run `afo-iroh` directly as a local sidecar binary.
- **iOS:** iOS apps cannot spawn background helper executables. Mobile T3 Code / Rex clients should embed the same `iroh` Rust transport crate in-process (e.g., via UniFFI or Nitro native modules) rather than spawning `afo-iroh`.
- **Web browsers (`app.t3.codes`):** browser tabs cannot send raw UDP packets. Browser clients either connect through a local/anchor `afo-iroh` bridge or use `iroh` compiled to WebAssembly (which remains E2E encrypted, but is always relayed).

### 2.3 Darwinbox R05 (macOS ScreenCaptureKit Socket ↔ Linux Wayland Presenter Socket)

Bridges macOS frame capture to a Linux Wayland presenter directly over `afo/unix-tunnel/v1` with no VPN dependency between the Mac and Linux hosts:

```sh
# 1. macOS capture host exposing the ScreenCaptureKit Unix socket:
afo-iroh serve \
  --target unix:/tmp/darwinbox-sck.sock \
  --allow <linux-workstation-node-id> \
  --key-file ~/.config/afo-iroh/darwinbox-mac.key

# 2. Linux Wayland presenter host creating a 0600 local Unix socket:
afo-iroh dial \
  --to <mac-node-id-or-ticket> \
  --listen unix:/run/user/1000/darwinbox-sck.sock \
  --key-file ~/.config/afo-iroh/darwinbox-linux.key
```

Both ends default to `afo/unix-tunnel/v1`, bind/connect with strict `0600` local socket permissions, and benefit from direct LAN/WAN UDP datapaths when both hosts share a subnet or NAT-traversable network.

---

## 3. Threat Model & Security Boundaries

### Trust Assumptions
- **Untrusted:** Local Wi-Fi/5G networks, NAT gateways, public Pkarr/DNS resolvers, `iroh-relay` servers, and any unauthenticated host on the internet.
- **Trusted:** The local OS kernel and user account on both endpoints, the persisted Ed25519 key files (`0600`), and the explicit list of peer `EndpointId`s passed to `--allow`.

### Controls Enforced by `afo-iroh`

1. **Default-Deny Peer Allowlist (`--allow <node-id>`):**
   - `serve` refuses to start unless at least one valid `EndpointId` is provided via `--allow`.
   - Authorization is enforced inside `iroh`'s `EndpointHooks::after_handshake` (immediately closing unauthorized peers with QUIC application error `403` before `accept()` hands the connection to the stream handler) and double-checked in the accept loop.
   - *Honest limitation:* `iroh` NAT traversal begins before `after_handshake` completes, so an unauthorized caller that already knows the server's `EndpointId` may observe direct address candidates even though the connection is rejected before any application data flows.
2. **Loopback / `0600` Unix-Only Local Bind (`dial --listen`):**
   - `dial` **never** binds `0.0.0.0`, `[::]`, or any non-loopback IP address. TCP listeners are strictly validated to be loopback (`127.0.0.1`, `[::1]`, `localhost`).
   - Unix domain socket listeners are created with `0600` permissions (owner read/write only); stale socket paths are only unlinked if they are actually socket files (`S_IFSOCK`), preventing accidental deletion of regular files.
3. **Loopback-Only Target Guard (`serve --target`):**
   - By default, `serve` refuses non-loopback TCP targets so a compromised allowlisted peer cannot pivot across the host's LAN or cloud metadata endpoints (`169.254.169.254`). Non-loopback targets require explicit opt-in (`--allow-non-loopback-target`).
4. **Replay & DoS Limits:**
   - **No 0-RTT acceptance:** `serve` only accepts full 1-RTT TLS 1.3 handshakes, eliminating 0-RTT replay attacks on tunneled streams.
   - **Connection & stream caps:** `--max-conns` (default `64`) bounds active QUIC peer sessions via semaphore; `--max-streams-per-conn` (default `128`) is enforced both in QUIC `QuicTransportConfig::max_concurrent_bidi_streams` and via per-connection application permits; unidirectional streams are disabled (`max_concurrent_uni_streams = 0`).
   - **Timeouts:** 5 s stream-preamble read timeout, 10 s local target dial timeout, configurable QUIC `max_idle_timeout` (default `60 s`).
   - **Key hygiene:** `--key-file` writes the 32-byte Ed25519 secret key as hex with `0600` mode (Unix) and never prints secret material to logs.

---

## 4. Roaming, Relay & Mobile Battery Behavior

### What QUIC Migration Does—and Does Not—Solve
- **Handled cleanly:** Switching Wi-Fi ↔ 5G, IPv6 SLAAC privacy-address rotation, or transient NAT rebinding while the app is foregrounded. QUIC preserves session state via connection IDs and `iroh` probes direct and relayed paths concurrently.
- **Still requires reconnect + app resume:** iOS/Android background app suspension (the OS freezes the process and reclaims sockets) and complete zero-connectivity dead zones (elevators, subways) that outlive `max_idle_timeout`.

### Battery-Friendly Reconnect Strategy in `afo-iroh dial`
- **On-demand (lazy) dialing:** `dial` does not hold open an idle QUIC session before a local client connects; when local traffic arrives, it reuses a single shared `iroh::Connection` across all concurrent local sockets (avoiding per-socket handshakes).
- **Bounded exponential backoff with jitter:** On connection failure or disconnect, reconnection waits `min(base * 2^attempt, 30s)` with deterministic/pseudo-random jitter (starting at `250 ms`), resetting to `0` once a healthy connection is established. This prevents battery-draining tight retry loops on 1-bar cellular links.
- **Idle sleep vs active NAT keepalive:** While streams are active, QUIC `keep_alive_interval` (default `15 s`) keeps NAT bindings warm; if completely idle past `max_idle_timeout` (default `60 s`), the QUIC connection closes cleanly so mobile radios can sleep until the next local request.

### Relay & Network Caveats
- **Public relays are for dev/testing:** `iroh`'s default `n0` relays are shared and rate-limited. Production fleets should self-host `iroh-relay` and pass `--relay-url https://relay.example.com` (and optionally a sovereign Pkarr/DNS zone).
- **Strict enterprise networks:** Networks that block all UDP and WebSocket/HTTP upgrades on TCP 443, or perform TLS MITM without OS-trusted roots, will block `iroh` just as they block Tailscale DERP.
- **Coexisting with L3 VPNs:** Keep a Layer-3 overlay (NetBird or Tailscale) for break-glass SSH, NFS/SMB, and host administration. `afo-iroh` handles roaming-sensitive Layer-7 app links without competing with or depending on that overlay.
