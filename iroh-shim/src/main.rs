use std::collections::HashSet;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result, anyhow, bail};
use clap::{Parser, Subcommand, ValueEnum};
use iroh::endpoint::{
    AfterHandshakeOutcome, Connection, EndpointHooks, IdleTimeout, QuicTransportConfig, VarInt,
    presets,
};
use iroh::{Endpoint, EndpointAddr, EndpointId, RelayMap, RelayMode, RelayUrl, SecretKey};
use iroh_tickets::endpoint::EndpointTicket;
use tokio::io::{AsyncRead, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Mutex, Semaphore};
use tracing::{debug, info, warn};

/// ALPN for bidirectional TCP byte-stream tunneling.
pub const ALPN_TCP: &[u8] = b"afo/tcp-tunnel/v1";
/// ALPN for bidirectional Unix domain socket byte-stream tunneling.
pub const ALPN_UNIX: &[u8] = b"afo/unix-tunnel/v1";

/// Two-byte preamble sent immediately on every new QUIC bidi stream so the server's
/// `accept_bi()` wakes immediately even for server-speaks-first protocols.
const STREAM_PREAMBLE: [u8; 2] = [b'A', 1];

const ERR_UNAUTHORIZED: u32 = 403;
const ERR_OVERLOADED: u32 = 503;
const PREAMBLE_TIMEOUT: Duration = Duration::from_secs(5);
const TARGET_DIAL_TIMEOUT: Duration = Duration::from_secs(10);
const ONLINE_WAIT_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Debug, Parser)]
#[command(
    name = "afo-iroh",
    version,
    about = "Standalone iroh QUIC transport shim for zero-Tailscale/zero-Cloudflare agent-fleet links"
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Serve a local loopback TCP port or Unix domain socket to allowlisted iroh peers.
    Serve(ServeArgs),
    /// Listen on a local loopback TCP port or 0600 Unix socket and tunnel over iroh QUIC.
    Dial(DialArgs),
    /// Generate (or inspect) a persistent 0600 Ed25519 key file and print its public NodeId.
    Keygen(KeygenArgs),
}

#[derive(Debug, Parser)]
struct ServeArgs {
    /// Local target to forward streams to: `<host:port>` (loopback by default) or `unix:/path`.
    #[arg(long)]
    target: String,

    /// Authorized peer NodeId / EndpointId (repeatable; at least one required).
    #[arg(long = "allow", required = true)]
    allow: Vec<String>,

    /// Path to persistent Ed25519 secret key file (created with 0600 permissions if absent).
    #[arg(long)]
    key_file: Option<PathBuf>,

    /// Custom sovereign iroh-relay URL (defaults to n0 public relays for dev/testing).
    #[arg(long)]
    relay_url: Option<String>,

    /// Disable relay fallback (direct UDP only, useful on LAN or offline tests).
    #[arg(long, default_value_t = false)]
    no_relay: bool,

    /// Explicitly allow forwarding to non-loopback TCP targets (disabled by default to block LAN pivoting).
    #[arg(long, default_value_t = false)]
    allow_non_loopback_target: bool,

    /// Maximum concurrent peer QUIC connections.
    #[arg(long, default_value_t = 64)]
    max_conns: usize,

    /// Maximum concurrent bidirectional streams per peer connection.
    #[arg(long, default_value_t = 128)]
    max_streams_per_conn: u32,

    /// QUIC connection idle timeout in seconds.
    #[arg(long, default_value_t = 60)]
    idle_timeout_secs: u64,

    /// Active QUIC NAT keepalive interval in seconds (0 disables).
    #[arg(long, default_value_t = 15)]
    keep_alive_secs: u64,
}

#[derive(Debug, Parser)]
struct DialArgs {
    /// Remote server NodeId (EndpointId) or `endpoint...` ticket printed by `afo-iroh serve`.
    #[arg(long)]
    to: String,

    /// Local listener address: loopback `<127.0.0.1:port|[::1]:port|localhost:port>` or `unix:/path`.
    #[arg(long)]
    listen: String,

    /// Override remote tunnel ALPN (`tcp` -> afo/tcp-tunnel/v1, `unix` -> afo/unix-tunnel/v1).
    /// Defaults to matching `--listen`. Use `--alpn unix` when bridging local TCP to a remote Unix socket.
    #[arg(long, value_enum)]
    alpn: Option<AlpnChoice>,

    /// Path to persistent Ed25519 secret key file (created with 0600 permissions if absent).
    #[arg(long)]
    key_file: Option<PathBuf>,

    /// Custom sovereign iroh-relay URL.
    #[arg(long)]
    relay_url: Option<String>,

    /// Disable relay fallback (direct UDP only).
    #[arg(long, default_value_t = false)]
    no_relay: bool,

    /// QUIC connection idle timeout in seconds.
    #[arg(long, default_value_t = 60)]
    idle_timeout_secs: u64,

    /// Active QUIC NAT keepalive interval in seconds (0 disables).
    #[arg(long, default_value_t = 15)]
    keep_alive_secs: u64,
}

#[derive(Debug, Parser)]
struct KeygenArgs {
    /// Key file path to create (0600) or read; prints only the public NodeId.
    #[arg(long)]
    key_file: PathBuf,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
enum AlpnChoice {
    Tcp,
    Unix,
}

impl AlpnChoice {
    fn as_bytes(self) -> &'static [u8] {
        match self {
            Self::Tcp => ALPN_TCP,
            Self::Unix => ALPN_UNIX,
        }
    }
}

/// Parsed backend target for `afo-iroh serve`.
#[derive(Debug, Clone, PartialEq, Eq)]
enum TargetAddr {
    Tcp { host: String, port: u16 },
    Unix(PathBuf),
}

impl TargetAddr {
    fn parse(raw: &str) -> Result<Self> {
        let trimmed = raw.trim();
        if let Some(unix_path) = trimmed.strip_prefix("unix:") {
            let path = unix_path.trim();
            if path.is_empty() {
                bail!("unix target path must not be empty");
            }
            return Ok(Self::Unix(PathBuf::from(path)));
        }

        let (host, port) = split_host_port(trimmed)
            .with_context(|| format!("invalid TCP target '{raw}' (expected host:port or unix:/path)"))?;
        Ok(Self::Tcp { host, port })
    }

    fn is_loopback_or_unix(&self) -> bool {
        match self {
            Self::Unix(_) => true,
            Self::Tcp { host, .. } => is_loopback_host(host),
        }
    }

    fn alpn(&self) -> &'static [u8] {
        match self {
            Self::Tcp { .. } => ALPN_TCP,
            Self::Unix(_) => ALPN_UNIX,
        }
    }

    fn display(&self) -> String {
        match self {
            Self::Tcp { host, port } => {
                if host.contains(':') {
                    format!("[{host}]:{port}")
                } else {
                    format!("{host}:{port}")
                }
            }
            Self::Unix(p) => format!("unix:{}", p.display()),
        }
    }
}

/// Parsed local listener address for `afo-iroh dial`.
/// Strictly rejects non-loopback TCP addresses (never binds `0.0.0.0` or `[::]`).
#[derive(Debug, Clone, PartialEq, Eq)]
enum ListenAddr {
    Tcp(SocketAddr),
    Unix(PathBuf),
}

impl ListenAddr {
    fn parse_loopback_only(raw: &str) -> Result<Self> {
        let trimmed = raw.trim();
        if let Some(unix_path) = trimmed.strip_prefix("unix:") {
            let path = unix_path.trim();
            if path.is_empty() {
                bail!("unix listen path must not be empty");
            }
            return Ok(Self::Unix(PathBuf::from(path)));
        }

        let (host, port) = split_host_port(trimmed)
            .with_context(|| format!("invalid listen address '{raw}' (expected 127.0.0.1:port, [::1]:port, localhost:port, or unix:/path)"))?;

        if host.eq_ignore_ascii_case("localhost") {
            return Ok(Self::Tcp(SocketAddr::new(
                IpAddr::V4(Ipv4Addr::LOCALHOST),
                port,
            )));
        }

        let ip: IpAddr = host.parse().with_context(|| {
            format!(
                "listen host '{host}' must be a loopback IP (127.0.0.1 or [::1]) or 'localhost'"
            )
        })?;
        if !ip.is_loopback() {
            bail!(
                "refusing non-loopback listen address '{raw}': afo-iroh dial only binds loopback TCP or 0600 Unix sockets"
            );
        }
        Ok(Self::Tcp(SocketAddr::new(ip, port)))
    }

    fn default_alpn(&self) -> AlpnChoice {
        match self {
            Self::Tcp(_) => AlpnChoice::Tcp,
            Self::Unix(_) => AlpnChoice::Unix,
        }
    }
}

/// Remote peer specified to `afo-iroh dial --to`, accepting either an `EndpointTicket`
/// or a bare `EndpointId` (NodeId).
#[derive(Debug, Clone, PartialEq, Eq)]
struct PeerTarget {
    addr: EndpointAddr,
}

impl PeerTarget {
    fn parse(raw: &str) -> Result<Self> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            bail!("--to peer NodeId or ticket must not be empty");
        }
        if let Ok(ticket) = EndpointTicket::from_str(trimmed) {
            return Ok(Self {
                addr: ticket.endpoint_addr().clone(),
            });
        }
        if let Ok(id) = EndpointId::from_str(trimmed) {
            return Ok(Self {
                addr: EndpointAddr::from(id),
            });
        }
        bail!("invalid --to value '{trimmed}': expected an iroh EndpointId (NodeId) or EndpointTicket")
    }

    fn endpoint_id(&self) -> EndpointId {
        self.addr.id
    }

    fn endpoint_addr(&self) -> EndpointAddr {
        self.addr.clone()
    }
}

/// Explicit default-deny peer allowlist.
#[derive(Debug, Clone)]
struct Allowlist {
    peers: HashSet<EndpointId>,
}

impl Allowlist {
    fn parse(raw_ids: &[String]) -> Result<Self> {
        if raw_ids.is_empty() {
            bail!("refusing to start serve without at least one --allow <node-id>");
        }
        let mut peers = HashSet::with_capacity(raw_ids.len());
        for raw in raw_ids {
            let trimmed = raw.trim();
            let id = EndpointId::from_str(trimmed)
                .with_context(|| format!("invalid NodeId/EndpointId in --allow: '{trimmed}'"))?;
            peers.insert(id);
        }
        Ok(Self { peers })
    }

    fn is_allowed(&self, id: &EndpointId) -> bool {
        self.peers.contains(id)
    }

    fn len(&self) -> usize {
        self.peers.len()
    }
}

/// `iroh` endpoint hook enforcing the allowlist immediately after TLS mutual auth.
#[derive(Debug, Clone)]
struct AllowlistHook {
    allowlist: Arc<Allowlist>,
}

impl EndpointHooks for AllowlistHook {
    async fn after_handshake(&self, conn: &Connection) -> AfterHandshakeOutcome {
        let remote = conn.remote_id();
        if self.allowlist.is_allowed(&remote) {
            AfterHandshakeOutcome::Accept
        } else {
            warn!(peer = %remote, "rejecting unauthorized peer after TLS handshake");
            AfterHandshakeOutcome::Reject {
                error_code: VarInt::from_u32(ERR_UNAUTHORIZED),
                reason: b"peer not allowlisted".to_vec(),
            }
        }
    }
}

/// Bounded exponential backoff with lightweight jitter for mobile/roaming reconnects.
#[derive(Debug, Clone)]
struct Backoff {
    base: Duration,
    max: Duration,
    attempt: u32,
}

impl Backoff {
    fn new(base: Duration, max: Duration) -> Self {
        Self {
            base,
            max,
            attempt: 0,
        }
    }

    fn reset(&mut self) {
        self.attempt = 0;
    }

    fn next_delay(&mut self) -> Duration {
        let shift = self.attempt.min(16);
        let exp = self
            .base
            .checked_mul(1u32 << shift)
            .unwrap_or(self.max)
            .min(self.max);
        self.attempt = self.attempt.saturating_add(1);

        // Add up to +25% deterministic-ish jitter from subsec nanos to avoid thundering herds.
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        let jitter_range_ms = (exp.as_millis() as u64 / 4).max(1);
        let jitter_ms = (nanos as u64) % jitter_range_ms;
        (exp + Duration::from_millis(jitter_ms)).min(self.max)
    }
}

fn split_host_port(input: &str) -> Result<(String, u16)> {
    if let Some(rest) = input.strip_prefix('[') {
        let (host, port_part) = rest
            .split_once("]:")
            .ok_or_else(|| anyhow!("expected '[ipv6]:port'"))?;
        if host.is_empty() {
            bail!("empty IPv6 host");
        }
        let port: u16 = port_part.parse().context("invalid TCP port")?;
        return Ok((host.to_string(), port));
    }

    let (host, port_part) = input
        .rsplit_once(':')
        .ok_or_else(|| anyhow!("missing ':port'"))?;
    if host.is_empty() || host.contains(':') {
        bail!("ambiguous host '{host}' (wrap IPv6 addresses in brackets, e.g. [::1]:{port_part})");
    }
    let port: u16 = port_part.parse().context("invalid TCP port")?;
    Ok((host.to_string(), port))
}

fn is_loopback_host(host: &str) -> bool {
    if host.eq_ignore_ascii_case("localhost") {
        return true;
    }
    host.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())
}

fn encode_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn decode_hex_32(hex: &str) -> Result<[u8; 32]> {
    let s = hex.trim();
    if s.len() != 64 {
        bail!("expected 64 hex characters (32 bytes), got {} chars", s.len());
    }
    let mut out = [0u8; 32];
    let bytes = s.as_bytes();
    for i in 0..32 {
        let hi = from_hex_nibble(bytes[i * 2])?;
        let lo = from_hex_nibble(bytes[i * 2 + 1])?;
        out[i] = (hi << 4) | lo;
    }
    Ok(out)
}

fn from_hex_nibble(b: u8) -> Result<u8> {
    match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        b'A'..=b'F' => Ok(b - b'A' + 10),
        _ => bail!("invalid hex character '{}'", b as char),
    }
}

fn load_or_create_secret_key(path: Option<&Path>) -> Result<SecretKey> {
    let Some(path) = path else {
        return Ok(SecretKey::generate());
    };

    if path.exists() {
        let contents = std::fs::read_to_string(path)
            .with_context(|| format!("failed reading key file {}", path.display()))?;
        let bytes = decode_hex_32(&contents)
            .with_context(|| format!("invalid key file {}", path.display()))?;
        return Ok(SecretKey::from_bytes(&bytes));
    }

    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("failed creating key directory {}", parent.display()))?;
    }

    let key = SecretKey::generate();
    let encoded = format!("{}\n", encode_hex(&key.to_bytes()));

    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut file = opts
        .open(path)
        .with_context(|| format!("failed creating key file {}", path.display()))?;
    std::io::Write::write_all(&mut file, encoded.as_bytes())
        .with_context(|| format!("failed writing key file {}", path.display()))?;

    Ok(key)
}

fn build_transport_config(
    max_bidi_streams: u32,
    idle_timeout_secs: u64,
    keep_alive_secs: u64,
) -> Result<QuicTransportConfig> {
    let mut builder = QuicTransportConfig::builder()
        .max_concurrent_bidi_streams(VarInt::from_u32(max_bidi_streams))
        .max_concurrent_uni_streams(VarInt::from_u32(0));

    if idle_timeout_secs > 0 {
        let idle = IdleTimeout::try_from(Duration::from_secs(idle_timeout_secs))
            .context("invalid --idle-timeout-secs")?;
        builder = builder.max_idle_timeout(Some(idle));
    }
    if keep_alive_secs > 0 {
        builder = builder.keep_alive_interval(Duration::from_secs(keep_alive_secs));
    }
    Ok(builder.build())
}

fn parse_relay_mode(relay_url: Option<&str>, no_relay: bool) -> Result<RelayMode> {
    if no_relay {
        return Ok(RelayMode::Disabled);
    }
    if let Some(raw) = relay_url {
        let url = RelayUrl::from_str(raw.trim())
            .with_context(|| format!("invalid --relay-url '{raw}'"))?;
        return Ok(RelayMode::Custom(RelayMap::from(url)));
    }
    Ok(RelayMode::Default)
}

async fn pump_bidirectional<L>(
    local: L,
    mut iroh_send: iroh::endpoint::SendStream,
    mut iroh_recv: iroh::endpoint::RecvStream,
) -> Result<(u64, u64)>
where
    L: AsyncRead + AsyncWrite + Unpin,
{
    let (mut local_read, mut local_write) = tokio::io::split(local);

    let local_to_remote = async {
        let n = tokio::io::copy(&mut local_read, &mut iroh_send).await?;
        let _ = iroh_send.finish();
        Ok::<u64, std::io::Error>(n)
    };

    let remote_to_local = async {
        let n = tokio::io::copy(&mut iroh_recv, &mut local_write).await?;
        let _ = local_write.shutdown().await;
        Ok::<u64, std::io::Error>(n)
    };

    let (tx, rx) = tokio::try_join!(local_to_remote, remote_to_local)?;
    Ok((tx, rx))
}

async fn handle_serve_stream(
    mut send: iroh::endpoint::SendStream,
    mut recv: iroh::endpoint::RecvStream,
    target: Arc<TargetAddr>,
    peer: EndpointId,
) -> Result<()> {
    let mut preamble = [0u8; 2];
    tokio::time::timeout(PREAMBLE_TIMEOUT, recv.read_exact(&mut preamble))
        .await
        .context("timed out waiting for stream preamble")?
        .context("failed reading stream preamble")?;
    if preamble != STREAM_PREAMBLE {
        let _ = send.reset(VarInt::from_u32(400));
        bail!("unsupported stream preamble: {preamble:?}");
    }

    match target.as_ref() {
        TargetAddr::Tcp { host, port } => {
            let stream = tokio::time::timeout(
                TARGET_DIAL_TIMEOUT,
                TcpStream::connect((host.as_str(), *port)),
            )
            .await
            .with_context(|| format!("timed out connecting to TCP target {host}:{port}"))?
            .with_context(|| format!("failed connecting to TCP target {host}:{port}"))?;
            let _ = stream.set_nodelay(true);
            let (tx, rx) = pump_bidirectional(stream, send, recv).await?;
            debug!(%peer, tx, rx, "closed TCP tunnel stream");
        }
        TargetAddr::Unix(path) => {
            #[cfg(unix)]
            {
                let stream = tokio::time::timeout(
                    TARGET_DIAL_TIMEOUT,
                    tokio::net::UnixStream::connect(path),
                )
                .await
                .with_context(|| format!("timed out connecting to Unix socket {}", path.display()))?
                .with_context(|| format!("failed connecting to Unix socket {}", path.display()))?;
                let (tx, rx) = pump_bidirectional(stream, send, recv).await?;
                debug!(%peer, tx, rx, "closed Unix tunnel stream");
            }
            #[cfg(not(unix))]
            {
                let _ = (path, send, recv);
                bail!("unix domain socket targets are only supported on Unix platforms");
            }
        }
    }
    Ok(())
}

async fn handle_serve_connection(
    conn: Connection,
    allowlist: Arc<Allowlist>,
    target: Arc<TargetAddr>,
    max_streams_per_conn: usize,
) {
    let peer = conn.remote_id();
    if !allowlist.is_allowed(&peer) {
        warn!(%peer, "closing unauthorized peer in accept loop");
        conn.close(VarInt::from_u32(ERR_UNAUTHORIZED), b"peer not allowlisted");
        return;
    }

    info!(%peer, alpn = %String::from_utf8_lossy(conn.alpn()), "accepted allowlisted peer");
    let stream_sem = Arc::new(Semaphore::new(max_streams_per_conn));

    loop {
        let (send, recv) = match conn.accept_bi().await {
            Ok(pair) => pair,
            Err(err) => {
                debug!(%peer, %err, "peer connection closed");
                break;
            }
        };

        let Ok(permit) = stream_sem.clone().try_acquire_owned() else {
            warn!(%peer, "stream concurrency limit reached; resetting stream");
            let mut send = send;
            let _ = send.reset(VarInt::from_u32(ERR_OVERLOADED));
            continue;
        };

        let target = target.clone();
        tokio::spawn(async move {
            let _permit = permit;
            if let Err(err) = handle_serve_stream(send, recv, target, peer).await {
                debug!(%peer, %err, "tunnel stream ended with error");
            }
        });
    }
}

async fn run_serve_loop(
    endpoint: Endpoint,
    allowlist: Arc<Allowlist>,
    target: Arc<TargetAddr>,
    max_conns: usize,
    max_streams_per_conn: usize,
) {
    let conn_sem = Arc::new(Semaphore::new(max_conns));
    while let Some(incoming) = endpoint.accept().await {
        let Ok(permit) = conn_sem.clone().try_acquire_owned() else {
            warn!("max concurrent connections reached; refusing incoming peer");
            incoming.refuse();
            continue;
        };

        let allowlist = allowlist.clone();
        let target = target.clone();
        tokio::spawn(async move {
            let _permit = permit;
            match incoming.accept() {
                Ok(accepting) => match accepting.await {
                    Ok(conn) => {
                        handle_serve_connection(conn, allowlist, target, max_streams_per_conn).await
                    }
                    Err(err) => debug!(%err, "incoming handshake rejected or failed"),
                },
                Err(err) => debug!(%err, "incoming connection could not be accepted"),
            }
        });
    }
}

async fn run_serve(args: ServeArgs) -> Result<()> {
    let target = Arc::new(TargetAddr::parse(&args.target)?);
    if !target.is_loopback_or_unix() && !args.allow_non_loopback_target {
        bail!(
            "refusing non-loopback TCP target '{}'; pass --allow-non-loopback-target to opt in",
            args.target
        );
    }
    if args.max_conns == 0 || args.max_streams_per_conn == 0 {
        bail!("--max-conns and --max-streams-per-conn must be >= 1");
    }

    let allowlist = Arc::new(Allowlist::parse(&args.allow)?);
    let secret_key = load_or_create_secret_key(args.key_file.as_deref())?;
    let relay_mode = parse_relay_mode(args.relay_url.as_deref(), args.no_relay)?;
    let transport = build_transport_config(
        args.max_streams_per_conn,
        args.idle_timeout_secs,
        args.keep_alive_secs,
    )?;

    let alpn = target.alpn();
    let builder = if args.no_relay {
        Endpoint::builder(presets::Minimal)
    } else {
        Endpoint::builder(presets::N0)
    };
    let endpoint = builder
        .secret_key(secret_key)
        .relay_mode(relay_mode)
        .transport_config(transport)
        .alpns(vec![alpn.to_vec()])
        .hooks(AllowlistHook {
            allowlist: allowlist.clone(),
        })
        .bind()
        .await
        .context("failed binding iroh serve endpoint")?;

    if !args.no_relay {
        let _ = tokio::time::timeout(ONLINE_WAIT_TIMEOUT, endpoint.online()).await;
    }

    let ticket = EndpointTicket::new(endpoint.addr());
    let alpn_str = String::from_utf8_lossy(alpn);
    println!("NodeId: {}", endpoint.id());
    println!("ALPN:   {alpn_str}");
    println!("Target: {}", target.display());
    println!("Allow:  {} peer(s)", allowlist.len());
    println!("Ticket: {ticket}");
    if matches!(target.as_ref(), TargetAddr::Unix(_)) {
        println!(
            "Hint:   afo-iroh dial --to {ticket} --listen 127.0.0.1:<port> --alpn unix"
        );
    }

    tokio::select! {
        _ = run_serve_loop(
            endpoint.clone(),
            allowlist,
            target,
            args.max_conns,
            args.max_streams_per_conn as usize,
        ) => {}
        _ = tokio::signal::ctrl_c() => {
            info!("received Ctrl-C; shutting down serve endpoint");
        }
    }

    endpoint.close().await;
    Ok(())
}

/// Manages a lazily established, auto-reconnecting shared QUIC connection for `dial`.
struct DialSession {
    endpoint: Endpoint,
    target: PeerTarget,
    alpn: Vec<u8>,
    state: Mutex<DialState>,
}

struct DialState {
    conn: Option<Connection>,
    backoff: Backoff,
}

impl DialSession {
    fn new(endpoint: Endpoint, target: PeerTarget, alpn: Vec<u8>) -> Self {
        Self {
            endpoint,
            target,
            alpn,
            state: Mutex::new(DialState {
                conn: None,
                backoff: Backoff::new(Duration::from_millis(250), Duration::from_secs(30)),
            }),
        }
    }

    async fn get_or_connect(&self, force_reconnect: bool) -> Result<Connection> {
        let mut guard = self.state.lock().await;
        if !force_reconnect
            && let Some(conn) = guard.conn.as_ref()
            && conn.close_reason().is_none()
        {
            return Ok(conn.clone());
        }

        // Drop stale handle if any.
        guard.conn = None;

        const MAX_ATTEMPTS: usize = 4;
        let mut last_err = None;
        for attempt in 1..=MAX_ATTEMPTS {
            match self
                .endpoint
                .connect(self.target.endpoint_addr(), &self.alpn)
                .await
            {
                Ok(conn) => {
                    info!(peer = %self.target.endpoint_id(), "connected over iroh QUIC");
                    guard.backoff.reset();
                    guard.conn = Some(conn.clone());
                    return Ok(conn);
                }
                Err(err) => {
                    warn!(
                        peer = %self.target.endpoint_id(),
                        attempt,
                        %err,
                        "iroh connect attempt failed"
                    );
                    last_err = Some(err);
                    if attempt < MAX_ATTEMPTS {
                        let delay = guard.backoff.next_delay();
                        tokio::time::sleep(delay).await;
                    }
                }
            }
        }

        Err(anyhow!(
            "failed connecting to {}: {}",
            self.target.endpoint_id(),
            last_err
                .map(|e| e.to_string())
                .unwrap_or_else(|| "unknown error".to_string())
        ))
    }

    async fn open_tunnel_stream(
        &self,
    ) -> Result<(iroh::endpoint::SendStream, iroh::endpoint::RecvStream)> {
        let conn = self.get_or_connect(false).await?;
        match conn.open_bi().await {
            Ok((mut send, recv)) => {
                send.write_all(&STREAM_PREAMBLE)
                    .await
                    .context("failed writing stream preamble")?;
                Ok((send, recv))
            }
            Err(first_err) => {
                debug!(%first_err, "open_bi failed on cached connection; reconnecting");
                let conn = self.get_or_connect(true).await?;
                let (mut send, recv) = conn
                    .open_bi()
                    .await
                    .context("open_bi failed after reconnect")?;
                send.write_all(&STREAM_PREAMBLE)
                    .await
                    .context("failed writing stream preamble after reconnect")?;
                Ok((send, recv))
            }
        }
    }
}

async fn forward_local_stream<L>(local: L, session: Arc<DialSession>)
where
    L: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (send, recv) = match session.open_tunnel_stream().await {
        Ok(pair) => pair,
        Err(err) => {
            warn!(%err, "failed opening remote iroh tunnel stream for local connection");
            return;
        }
    };
    if let Err(err) = pump_bidirectional(local, send, recv).await {
        debug!(%err, "tunneled local stream closed with error");
    }
}

#[cfg(unix)]
fn bind_unix_listener_0600(path: &Path) -> Result<tokio::net::UnixListener> {
    use std::os::unix::fs::{FileTypeExt, PermissionsExt};

    if let Ok(meta) = std::fs::symlink_metadata(path) {
        if meta.file_type().is_socket() {
            std::fs::remove_file(path).with_context(|| {
                format!("failed removing stale Unix socket {}", path.display())
            })?;
        } else {
            bail!(
                "refusing to overwrite non-socket file at {}",
                path.display()
            );
        }
    }

    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent).with_context(|| {
            format!("failed creating Unix socket directory {}", parent.display())
        })?;
    }

    let listener = tokio::net::UnixListener::bind(path)
        .with_context(|| format!("failed binding Unix socket {}", path.display()))?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).with_context(|| {
        format!(
            "failed setting 0600 permissions on Unix socket {}",
            path.display()
        )
    })?;
    Ok(listener)
}

async fn run_dial(args: DialArgs) -> Result<()> {
    let target = PeerTarget::parse(&args.to)?;
    let listen = ListenAddr::parse_loopback_only(&args.listen)?;
    let alpn = args.alpn.unwrap_or_else(|| listen.default_alpn()).as_bytes();
    let secret_key = load_or_create_secret_key(args.key_file.as_deref())?;
    let relay_mode = parse_relay_mode(args.relay_url.as_deref(), args.no_relay)?;
    let transport = build_transport_config(128, args.idle_timeout_secs, args.keep_alive_secs)?;

    let builder = if args.no_relay {
        Endpoint::builder(presets::Minimal)
    } else {
        Endpoint::builder(presets::N0)
    };
    let endpoint = builder
        .secret_key(secret_key)
        .relay_mode(relay_mode)
        .transport_config(transport)
        .bind()
        .await
        .context("failed binding iroh dial endpoint")?;

    let session = Arc::new(DialSession::new(endpoint.clone(), target.clone(), alpn.to_vec()));
    println!("Local NodeId: {}", endpoint.id());
    println!("Remote Peer:  {}", target.endpoint_id());
    println!("ALPN:         {}", String::from_utf8_lossy(alpn));

    match listen {
        ListenAddr::Tcp(addr) => {
            let listener = TcpListener::bind(addr)
                .await
                .with_context(|| format!("failed binding local TCP listener on {addr}"))?;
            let bound = listener.local_addr()?;
            println!("Listening:    {bound} (loopback-only)");

            tokio::select! {
                _ = async {
                    loop {
                        match listener.accept().await {
                            Ok((stream, _)) => {
                                let _ = stream.set_nodelay(true);
                                let session = session.clone();
                                tokio::spawn(forward_local_stream(stream, session));
                            }
                            Err(err) => {
                                warn!(%err, "local TCP accept failed");
                                tokio::time::sleep(Duration::from_millis(50)).await;
                            }
                        }
                    }
                } => {}
                _ = tokio::signal::ctrl_c() => {
                    info!("received Ctrl-C; shutting down dial endpoint");
                }
            }
        }
        ListenAddr::Unix(path) => {
            #[cfg(unix)]
            {
                let listener = bind_unix_listener_0600(&path)?;
                println!("Listening:    unix:{} (mode 0600)", path.display());

                tokio::select! {
                    _ = async {
                        loop {
                            match listener.accept().await {
                                Ok((stream, _)) => {
                                    let session = session.clone();
                                    tokio::spawn(forward_local_stream(stream, session));
                                }
                                Err(err) => {
                                    warn!(%err, "local Unix accept failed");
                                    tokio::time::sleep(Duration::from_millis(50)).await;
                                }
                            }
                        }
                    } => {}
                    _ = tokio::signal::ctrl_c() => {
                        info!("received Ctrl-C; shutting down dial endpoint");
                    }
                }
                let _ = std::fs::remove_file(&path);
            }
            #[cfg(not(unix))]
            {
                let _ = path;
                bail!("unix domain socket listeners are only supported on Unix platforms");
            }
        }
    }

    endpoint.close().await;
    Ok(())
}

fn run_keygen(args: KeygenArgs) -> Result<()> {
    let key = load_or_create_secret_key(Some(&args.key_file))?;
    println!("NodeId:   {}", key.public());
    println!("KeyFile:  {}", args.key_file.display());
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .with_writer(std::io::stderr)
        .init();

    let cli = Cli::parse();
    match cli.command {
        Command::Serve(args) => run_serve(args).await,
        Command::Dial(args) => run_dial(args).await,
        Command::Keygen(args) => run_keygen(args),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::AsyncReadExt;

    fn sample_id() -> EndpointId {
        SecretKey::generate().public()
    }

    #[test]
    fn target_addr_parses_tcp_and_unix() {
        let tcp = TargetAddr::parse("127.0.0.1:7501").unwrap();
        assert_eq!(
            tcp,
            TargetAddr::Tcp {
                host: "127.0.0.1".into(),
                port: 7501
            }
        );
        assert!(tcp.is_loopback_or_unix());
        assert_eq!(tcp.alpn(), ALPN_TCP);

        let tcp6 = TargetAddr::parse("[::1]:3773").unwrap();
        assert!(tcp6.is_loopback_or_unix());
        assert_eq!(tcp6.display(), "[::1]:3773");

        let localhost = TargetAddr::parse("localhost:8080").unwrap();
        assert!(localhost.is_loopback_or_unix());

        let unix = TargetAddr::parse("unix:/tmp/darwinbox-sck.sock").unwrap();
        assert_eq!(unix, TargetAddr::Unix(PathBuf::from("/tmp/darwinbox-sck.sock")));
        assert!(unix.is_loopback_or_unix());
        assert_eq!(unix.alpn(), ALPN_UNIX);
    }

    #[test]
    fn target_addr_detects_non_loopback_and_rejects_malformed() {
        for addr in [
            "0.0.0.0:7501",
            "[::]:7501",
            "192.168.1.10:3773",
            "169.254.169.254:80",
            "example.com:443",
        ] {
            let parsed = TargetAddr::parse(addr).unwrap();
            assert!(!parsed.is_loopback_or_unix(), "{addr} should not be loopback");
        }

        for bad in ["", "unix:", "unix:   ", "127.0.0.1", ":8080", "127.0.0.1:99999", "::1:8080"] {
            assert!(TargetAddr::parse(bad).is_err(), "{bad} should fail to parse");
        }
    }

    #[test]
    fn listen_addr_enforces_loopback_or_unix_only() {
        assert_eq!(
            ListenAddr::parse_loopback_only("127.0.0.1:7501").unwrap(),
            ListenAddr::Tcp("127.0.0.1:7501".parse().unwrap())
        );
        assert_eq!(
            ListenAddr::parse_loopback_only("[::1]:7501").unwrap(),
            ListenAddr::Tcp("[::1]:7501".parse().unwrap())
        );
        assert_eq!(
            ListenAddr::parse_loopback_only("localhost:3773").unwrap(),
            ListenAddr::Tcp("127.0.0.1:3773".parse().unwrap())
        );
        assert_eq!(
            ListenAddr::parse_loopback_only("unix:/tmp/afo.sock").unwrap(),
            ListenAddr::Unix(PathBuf::from("/tmp/afo.sock"))
        );

        // Must NEVER allow wildcard or LAN/WAN listeners.
        for forbidden in [
            "0.0.0.0:7501",
            "[::]:7501",
            "192.168.1.50:7501",
            "10.0.0.2:3773",
            "example.com:7501",
            "unix:",
        ] {
            assert!(
                ListenAddr::parse_loopback_only(forbidden).is_err(),
                "listen address '{forbidden}' must be rejected"
            );
        }
    }

    #[test]
    fn allowlist_fails_closed_and_enforces_membership() {
        assert!(Allowlist::parse(&[]).is_err());
        assert!(Allowlist::parse(&["not-a-valid-node-id".into()]).is_err());

        let allowed_a = sample_id();
        let allowed_b = sample_id();
        let stranger = sample_id();
        let list = Allowlist::parse(&[allowed_a.to_string(), allowed_b.to_string()]).unwrap();
        assert_eq!(list.len(), 2);
        assert!(list.is_allowed(&allowed_a));
        assert!(list.is_allowed(&allowed_b));
        assert!(!list.is_allowed(&stranger));
    }

    #[test]
    fn peer_target_accepts_node_id_and_ticket() {
        let id = sample_id();
        let from_id = PeerTarget::parse(&id.to_string()).unwrap();
        assert_eq!(from_id.endpoint_id(), id);

        let ticket = EndpointTicket::new(EndpointAddr::from(id));
        let from_ticket = PeerTarget::parse(&ticket.to_string()).unwrap();
        assert_eq!(from_ticket.endpoint_id(), id);

        assert!(PeerTarget::parse("").is_err());
        assert!(PeerTarget::parse("garbage").is_err());
    }

    #[test]
    fn cli_parses_serve_and_dial_and_requires_allow() {
        let id = sample_id().to_string();

        // Missing --allow must fail clap validation.
        assert!(Cli::try_parse_from(["afo-iroh", "serve", "--target", "127.0.0.1:7501"]).is_err());

        let parsed = Cli::try_parse_from([
            "afo-iroh",
            "serve",
            "--target",
            "unix:/tmp/rex.sock",
            "--allow",
            &id,
            "--max-conns",
            "16",
        ])
        .unwrap();
        match parsed.command {
            Command::Serve(args) => {
                assert_eq!(args.target, "unix:/tmp/rex.sock");
                assert_eq!(args.allow, vec![id.clone()]);
                assert_eq!(args.max_conns, 16);
                assert!(!args.allow_non_loopback_target);
            }
            _ => panic!("expected serve subcommand"),
        }

        let dial = Cli::try_parse_from([
            "afo-iroh",
            "dial",
            "--to",
            &id,
            "--listen",
            "127.0.0.1:7501",
            "--alpn",
            "unix",
        ])
        .unwrap();
        match dial.command {
            Command::Dial(args) => {
                assert_eq!(args.to, id);
                assert_eq!(args.listen, "127.0.0.1:7501");
                assert_eq!(args.alpn, Some(AlpnChoice::Unix));
            }
            _ => panic!("expected dial subcommand"),
        }
    }

    #[test]
    fn secret_key_hex_and_0600_keyfile_roundtrip() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "afo-iroh-test-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let key_path = tmp_dir.join("node.key");

        let created = load_or_create_secret_key(Some(&key_path)).unwrap();
        let reloaded = load_or_create_secret_key(Some(&key_path)).unwrap();
        assert_eq!(created.public(), reloaded.public());

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&key_path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600, "key file must be mode 0600");
        }

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn backoff_grows_caps_and_resets() {
        let mut backoff = Backoff::new(Duration::from_millis(100), Duration::from_secs(2));
        let d1 = backoff.next_delay();
        let d2 = backoff.next_delay();
        assert!(d1 >= Duration::from_millis(100) && d1 <= Duration::from_millis(125));
        assert!(d2 >= Duration::from_millis(200) && d2 <= Duration::from_millis(250));
        for _ in 0..10 {
            assert!(backoff.next_delay() <= Duration::from_secs(2));
        }
        backoff.reset();
        let d_reset = backoff.next_delay();
        assert!(d_reset >= Duration::from_millis(100) && d_reset <= Duration::from_millis(125));
    }

    #[tokio::test]
    async fn e2e_iroh_tcp_tunnel_allowlist_and_server_speaks_first() {
        // 1. Start a local TCP backend that immediately sends a banner (server-speaks-first)
        //    and then echoes one line back.
        let backend = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let backend_addr = backend.local_addr().unwrap();
        let backend_task = tokio::spawn(async move {
            let (mut sock, _) = backend.accept().await.unwrap();
            sock.write_all(b"HELLO-AFO\n").await.unwrap();
            let mut buf = [0u8; 4];
            sock.read_exact(&mut buf).await.unwrap();
            sock.write_all(&buf).await.unwrap();
        });

        // 2. Create allowlisted client endpoint + unauthorized stranger endpoint.
        let client_ep = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .bind()
            .await
            .unwrap();
        let stranger_ep = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .bind()
            .await
            .unwrap();

        let allowlist = Arc::new(Allowlist::parse(&[client_ep.id().to_string()]).unwrap());
        let server_ep = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .alpns(vec![ALPN_TCP.to_vec()])
            .hooks(AllowlistHook {
                allowlist: allowlist.clone(),
            })
            .bind()
            .await
            .unwrap();

        let target = Arc::new(TargetAddr::Tcp {
            host: "127.0.0.1".into(),
            port: backend_addr.port(),
        });
        let server_task = tokio::spawn(run_serve_loop(
            server_ep.clone(),
            allowlist,
            target,
            8,
            16,
        ));

        // 3. Verify non-allowlisted stranger is rejected at handshake / stream open.
        let server_addr = server_ep.addr();
        let stranger_res = stranger_ep.connect(server_addr.clone(), ALPN_TCP).await;
        if let Ok(conn) = stranger_res {
            // Even if client-side connect resolves right before receiving CLOSE, opening/reading a stream must fail.
            let closed = tokio::time::timeout(Duration::from_secs(2), conn.closed()).await;
            assert!(
                closed.is_ok(),
                "unauthorized peer connection must be closed by serve"
            );
        }

        // 4. Verify allowlisted peer tunnels traffic end-to-end through local loopback TCP listener.
        let local_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let local_addr = local_listener.local_addr().unwrap();
        let session = Arc::new(DialSession::new(
            client_ep.clone(),
            PeerTarget { addr: server_addr },
            ALPN_TCP.to_vec(),
        ));
        let dial_task = tokio::spawn(async move {
            let (stream, _) = local_listener.accept().await.unwrap();
            forward_local_stream(stream, session).await;
        });

        let mut app_sock = TcpStream::connect(local_addr).await.unwrap();
        let mut banner = [0u8; 10];
        tokio::time::timeout(Duration::from_secs(5), app_sock.read_exact(&mut banner))
            .await
            .expect("server-speaks-first banner must arrive immediately")
            .unwrap();
        assert_eq!(&banner, b"HELLO-AFO\n");

        app_sock.write_all(b"PING").await.unwrap();
        let mut echo = [0u8; 4];
        app_sock.read_exact(&mut echo).await.unwrap();
        assert_eq!(&echo, b"PING");

        drop(app_sock);
        backend_task.await.unwrap();
        dial_task.await.unwrap();
        server_ep.close().await;
        client_ep.close().await;
        stranger_ep.close().await;
        server_task.abort();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn e2e_iroh_unix_tunnel_and_0600_permissions() {
        use std::os::unix::fs::PermissionsExt;

        let tmp_dir = std::env::temp_dir().join(format!(
            "afo-iroh-unix-test-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();
        let backend_sock = tmp_dir.join("backend.sock");
        let dial_sock = tmp_dir.join("dial.sock");

        let backend = tokio::net::UnixListener::bind(&backend_sock).unwrap();
        let backend_task = tokio::spawn(async move {
            let (mut s, _) = backend.accept().await.unwrap();
            let mut buf = [0u8; 9];
            s.read_exact(&mut buf).await.unwrap();
            s.write_all(b"DARWINBOX").await.unwrap();
            assert_eq!(&buf, b"R05-FRAME");
        });

        let client_ep = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .bind()
            .await
            .unwrap();
        let allowlist = Arc::new(Allowlist::parse(&[client_ep.id().to_string()]).unwrap());
        let server_ep = Endpoint::builder(presets::Minimal)
            .relay_mode(RelayMode::Disabled)
            .alpns(vec![ALPN_UNIX.to_vec()])
            .hooks(AllowlistHook {
                allowlist: allowlist.clone(),
            })
            .bind()
            .await
            .unwrap();

        let server_task = tokio::spawn(run_serve_loop(
            server_ep.clone(),
            allowlist,
            Arc::new(TargetAddr::Unix(backend_sock.clone())),
            8,
            16,
        ));

        let local_listener = bind_unix_listener_0600(&dial_sock).unwrap();
        let mode = std::fs::metadata(&dial_sock).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "dial unix socket must be mode 0600");

        let session = Arc::new(DialSession::new(
            client_ep.clone(),
            PeerTarget {
                addr: server_ep.addr(),
            },
            ALPN_UNIX.to_vec(),
        ));
        let dial_task = tokio::spawn(async move {
            let (stream, _) = local_listener.accept().await.unwrap();
            forward_local_stream(stream, session).await;
        });

        let mut app = tokio::net::UnixStream::connect(&dial_sock).await.unwrap();
        app.write_all(b"R05-FRAME").await.unwrap();
        let mut resp = [0u8; 9];
        app.read_exact(&mut resp).await.unwrap();
        assert_eq!(&resp, b"DARWINBOX");

        drop(app);
        backend_task.await.unwrap();
        dial_task.await.unwrap();
        server_ep.close().await;
        client_ep.close().await;
        server_task.abort();
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
