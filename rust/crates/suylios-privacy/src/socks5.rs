use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Semaphore;

use crate::doh::DohResolver;
use crate::{DohProvider, NetworkDpiMode};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AdaptiveTlsStrategy {
    Mode(NetworkDpiMode),
    Disorder1,
    Split1Sni,
    TlsRecordSplit,
}

fn adaptive_dpi_cache() -> &'static Mutex<HashMap<String, (AdaptiveTlsStrategy, Instant)>> {
    static CACHE: OnceLock<Mutex<HashMap<String, (AdaptiveTlsStrategy, Instant)>>> =
        OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::with_capacity(64)))
}

fn adaptive_dpi_get(host: &str) -> Option<AdaptiveTlsStrategy> {
    let mut map = adaptive_dpi_cache().lock().ok()?;
    let now = Instant::now();
    if let Some(&(strategy, ts)) = map.get(host) {
        if now.duration_since(ts) < Duration::from_secs(900) {
            return Some(strategy);
        }
        map.remove(host);
    }
    None
}

fn adaptive_dpi_set(host: &str, strategy: AdaptiveTlsStrategy) {
    if host.is_empty() {
        return;
    }
    if let Ok(mut map) = adaptive_dpi_cache().lock() {
        if map.len() >= 256 && !map.contains_key(host) {
            let now = Instant::now();
            map.retain(|_, (_, ts)| now.duration_since(*ts) < Duration::from_secs(900));
            if map.len() >= 256 {
                map.clear();
            }
        }
        map.insert(host.to_string(), (strategy, Instant::now()));
    }
}

/// Validates that the upstream's first reply to a TLS ClientHello is an actual TLS Handshake
/// record (`0x16 0x03 ..` = ServerHello) and NOT a TLS Fatal Alert (`0x15`), ISP-injected HTTP
/// redirect (`HTTP/1.1 302...`), or corrupted non-TLS packet (`Error decoding the received TLS packet`).
fn is_valid_tls_server_response(data: &[u8]) -> bool {
    data.len() >= 5 && data[0] == 0x16 && data[1] == 0x03
}

async fn write_tls_record_split(remote: &mut TcpStream, data: &[u8]) -> Result<(), String> {
    let _ = remote.set_nodelay(true);
    let delay_ms = if cfg!(target_os = "android") { 6u64 } else { 2u64 };
    if let Some(mid) = find_tls_sni_midpoint(data)
        && let Some(records) = build_tls_fragmented_records(data, &[mid])
    {
        for (idx, rec) in records.iter().enumerate() {
            remote.write_all(rec).await.map_err(|e| e.to_string())?;
            remote.flush().await.map_err(|e| e.to_string())?;
            if idx + 1 < records.len() {
                tokio::time::sleep(std::time::Duration::from_millis(delay_ms)).await;
            }
        }
        return Ok(());
    }
    write_first_packet_with_dpi(remote, data, NetworkDpiMode::Superonline).await
}

/// Clears all per-host cached adaptive TLS-DPI strategies immediately (called whenever the user
/// switches DNS provider or DPI mode so previously failed/cached hosts apply the new mode in 0 ms!).
pub fn clear_adaptive_dpi_cache() {
    if let Ok(mut map) = adaptive_dpi_cache().lock() {
        map.clear();
    }
}

fn socks_trace_enabled() -> bool {
    static TRACE: OnceLock<bool> = OnceLock::new();
    *TRACE.get_or_init(|| std::env::var_os("SUYLIOS_DOH_TRACE").is_some())
}

/// Handle to Suylios's embedded local dual-protocol (`socks5h://` + `http://` CONNECT) DoH proxy.
/// Runs on a lightweight Tokio thread in the background (~1–2 MB RAM) so WebKitGTK/WebView2/Android WebView
/// never leaks DNS queries to the OS/ISP resolver and can apply pure-Rust TR DPI TLS fragmentation.
pub struct LocalDohProxy {
    pub port: u16,
    pub resolver: Arc<DohResolver>,
    epoch_tx: Arc<tokio::sync::watch::Sender<u64>>,
    prewarm_tx: Arc<tokio::sync::Notify>,
}

impl LocalDohProxy {
    /// Immediately clears stale adaptive DPI host cache, closes stalled/keep-alive tunnels from
    /// the previous DNS/DPI mode, and triggers background DoH HTTP/2 pre-warming for the new mode!
    pub fn flush_connections(&self) {
        clear_adaptive_dpi_cache();
        let next = self.epoch_tx.borrow().wrapping_add(1);
        let _ = self.epoch_tx.send(next);
        self.prewarm_tx.notify_one();
    }
    /// URI for GLib/WebKitGTK `NetworkProxySettings` (`socks5://` sends ATYP=0x03 hostnames remotely).
    pub fn socks5_uri(&self) -> String {
        format!("socks5://127.0.0.1:{}", self.port)
    }

    pub fn socks5h_uri(&self) -> String {
        format!("socks5h://127.0.0.1:{}", self.port)
    }

    /// HTTP/HTTPS CONNECT proxy URI on the exact same localhost port (used by Android WebView ProxyController).
    pub fn http_proxy_uri(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    /// Fast loopback liveness probe (~1 ms when alive, 150 ms max timeout).
    /// Used on Android (`onResume` / `onReceivedError`) to detect if OS Doze or socket reclaim
    /// closed the loopback listener so Noct can respawn it before WebView hits `ERR_CONNECTION_REFUSED`.
    pub fn is_alive(&self) -> bool {
        if self.port == 0 {
            return false;
        }
        let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, self.port));
        std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(150)).is_ok()
    }

    /// Starts the embedded dual-protocol SOCKS5h + HTTP CONNECT proxy on an ephemeral localhost port (`127.0.0.1:0`).
    pub fn start(provider: DohProvider) -> Result<Self, String> {
        let resolver = Arc::new(DohResolver::new(provider));
        let (tx, rx) = std::sync::mpsc::channel::<Result<u16, String>>();
        let (epoch_raw_tx, _epoch_init_rx) = tokio::sync::watch::channel(0u64);
        let epoch_tx = Arc::new(epoch_raw_tx);
        let prewarm_tx = Arc::new(tokio::sync::Notify::new());
        let res_for_thread = resolver.clone();
        let epoch_for_thread = epoch_tx.clone();
        let prewarm_for_thread = prewarm_tx.clone();

        std::thread::Builder::new()
            .name("suylios-doh-proxy".into())
            .spawn(move || {
                // Single-threaded async epoll/kqueue runtime handles thousands of concurrent
                // local proxy sockets with ~0% CPU while saving 4 idle OS threads & mimalloc arenas.
                let rt = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(r) => r,
                    Err(e) => {
                        let _ = tx.send(Err(format!("tokio runtime: {e}")));
                        return;
                    }
                };

                rt.block_on(async move {
                    let listener = match TcpListener::bind("127.0.0.1:0").await {
                        Ok(l) => l,
                        Err(e) => {
                            let _ = tx.send(Err(format!("bind failed: {e}")));
                            return;
                        }
                    };
                    let port = match listener.local_addr() {
                        Ok(a) => a.port(),
                        Err(e) => {
                            let _ = tx.send(Err(format!("local_addr: {e}")));
                            return;
                        }
                    };
                    let _ = tx.send(Ok(port));

                    // Pre-warm HTTP/2 TLS socket + DNS cache at startup AND immediately whenever
                    // the user switches DNS/DPI provider (`prewarm_for_thread` notification)!
                    let warm_res = res_for_thread.clone();
                    let warm_notify = prewarm_for_thread.clone();
                    tokio::spawn(async move {
                        loop {
                            let _ = warm_res.resolve("www.youtube.com").await;
                            for host in [
                                "www.google.com",
                                "i.ytimg.com",
                                "yt3.ggpht.com",
                                "www.gstatic.com",
                                "fonts.gstatic.com",
                                "fonts.googleapis.com",
                                "github.com",
                                "github.githubassets.com",
                            ] {
                                let r = warm_res.clone();
                                tokio::spawn(async move {
                                    let _ = r.resolve(host).await;
                                });
                            }
                            warm_notify.notified().await;
                        }
                    });

                    let conn_limit = Arc::new(Semaphore::new(512));
                    loop {
                        let stream = match listener.accept().await {
                            Ok((s, _)) => s,
                            Err(_) => {
                                tokio::time::sleep(Duration::from_millis(15)).await;
                                continue;
                            }
                        };
                        let Ok(permit) = conn_limit.clone().try_acquire_owned() else {
                            drop(stream);
                            continue;
                        };
                        let res = res_for_thread.clone();
                        let mut epoch_rx = epoch_for_thread.subscribe();
                        tokio::spawn(async move {
                            let _permit = permit;
                            tokio::select! {
                                _ = handle_proxy_client(stream, res) => {}
                                _ = epoch_rx.changed() => {}
                            }
                        });
                    }
                });
            })
            .map_err(|e| format!("spawn thread: {e}"))?;

        let port = rx
            .recv()
            .map_err(|e| format!("proxy startup channel: {e}"))??;
        Ok(Self {
            port,
            resolver,
            epoch_tx,
            prewarm_tx,
        })
    }
}

#[derive(Debug, PartialEq, Eq)]
enum ResolveError {
    BlockedCname(String),
    Failed(String),
}

/// Returns `true` when the user explicitly requested a local/intranet hostname or a literal IP.
/// Public domain names (anything else) MUST NOT resolve to private/loopback/link-local IPs
/// (DNS rebinding / SSRF protection).
fn is_explicit_local_host(host: &str) -> bool {
    let bare = host
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .trim_end_matches('.')
        .to_ascii_lowercase();
    if bare.is_empty() {
        return false;
    }
    if bare.parse::<IpAddr>().is_ok() {
        return true;
    }
    bare == "localhost"
        || bare.ends_with(".localhost")
        || bare.ends_with(".local")
        || bare.ends_with(".lan")
        || bare.ends_with(".home.arpa")
}

/// Returns `true` only for globally routable unicast IP addresses.
/// Rejects loopback, RFC1918 private, link-local, unspecified, CGNAT (`100.64.0.0/10`),
/// IPv6 ULA (`fc00::/7`), multicast, broadcast, and IPv4-mapped IPv6 wrapping any non-global IPv4.
fn is_globally_routable_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let oct = v4.octets();
            let is_this_network = oct[0] == 0;
            let is_cgnat = oct[0] == 100 && (64..=127).contains(&oct[1]);
            !(v4.is_loopback()
                || v4.is_private()
                || v4.is_link_local()
                || v4.is_unspecified()
                || v4.is_broadcast()
                || v4.is_multicast()
                || is_this_network
                || is_cgnat)
        }
        IpAddr::V6(v6) => {
            if let Some(v4) = v6.to_ipv4_mapped() {
                return is_globally_routable_ip(IpAddr::V4(v4));
            }
            let segs = v6.segments();
            let is_ula = (segs[0] & 0xfe00) == 0xfc00; // fc00::/7
            let is_link_local = (segs[0] & 0xffc0) == 0xfe80; // fe80::/10
            let is_site_local = (segs[0] & 0xffc0) == 0xfec0; // fec0::/10
            !(v6.is_loopback()
                || v6.is_unspecified()
                || v6.is_multicast()
                || is_ula
                || is_link_local
                || is_site_local)
        }
    }
}

fn filter_resolved_ips(host: &str, ips: Vec<IpAddr>) -> Result<Vec<IpAddr>, ResolveError> {
    if ips.is_empty() {
        return Err(ResolveError::Failed(format!("No IP addresses for {host}")));
    }
    if is_explicit_local_host(host) {
        return Ok(ips);
    }
    let global: Vec<IpAddr> = ips
        .into_iter()
        .filter(|ip| is_globally_routable_ip(*ip))
        .collect();
    if global.is_empty() {
        return Err(ResolveError::BlockedCname(format!("dns_rebinding:{host}")));
    }
    Ok(global)
}

async fn handle_proxy_client(
    client: TcpStream,
    resolver: Arc<DohResolver>,
) -> Result<(), String> {
    let _ = client.set_nodelay(true);
    let mut first = [0u8; 1];
    let n = tokio::time::timeout(
        std::time::Duration::from_secs(30),
        client.peek(&mut first),
    )
    .await
    .map_err(|_| "Proxy peek timeout".to_string())?
    .map_err(|e| e.to_string())?;
    if n == 0 {
        return Ok(());
    }
    if first[0] == 0x05 {
        handle_socks5_client(client, resolver).await
    } else if first[0].is_ascii_alphabetic() {
        handle_http_proxy_client(client, resolver).await
    } else {
        Err(format!("Unsupported proxy protocol byte: 0x{:02x}", first[0]))
    }
}

fn sort_targets_ipv4_first(targets: &mut [SocketAddr]) {
    targets.sort_by_key(|a| if a.is_ipv4() { 0u8 } else { 1u8 });
}

async fn resolve_target_host(
    host: &str,
    port: u16,
    resolver: &DohResolver,
    tag: &str,
) -> Result<Vec<SocketAddr>, ResolveError> {
    let trimmed = host.trim().trim_start_matches('[').trim_end_matches(']');
    if let Ok(ip) = trimmed.parse::<IpAddr>() {
        return Ok(vec![SocketAddr::new(ip, port)]);
    }

    let trace = socks_trace_enabled();
    let t0 = std::time::Instant::now();
    if resolver.provider() == DohProvider::Disabled {
        let ips: Vec<IpAddr> = tokio::net::lookup_host((trimmed, port))
            .await
            .map_err(|e| ResolveError::Failed(e.to_string()))?
            .map(|a| a.ip())
            .collect();
        let safe_ips = filter_resolved_ips(trimmed, ips)?;
        let mut addrs: Vec<SocketAddr> = safe_ips
            .into_iter()
            .map(|ip| SocketAddr::new(ip, port))
            .collect();
        sort_targets_ipv4_first(&mut addrs);
        return Ok(addrs);
    }

    match resolver.resolve(trimmed).await {
        Ok(dns) => {
            let safe_ips = filter_resolved_ips(trimmed, dns.ips)?;
            let mut addrs: Vec<SocketAddr> = safe_ips
                .into_iter()
                .map(|ip| SocketAddr::new(ip, port))
                .collect();
            sort_targets_ipv4_first(&mut addrs);
            if trace {
                eprintln!(
                    "[{tag}] OK {trimmed}:{port} -> {:?} ({}ms)",
                    addrs.first(),
                    t0.elapsed().as_millis()
                );
            }
            Ok(addrs)
        }
        Err(err) if err.starts_with("blocked_cname:") => {
            if trace {
                eprintln!("[{tag}] BLOCKED {trimmed}:{port} ({err})");
            }
            Err(ResolveError::BlockedCname(err))
        }
        Err(e) => {
            if trace {
                eprintln!(
                    "[{tag}] DOH_ERR {trimmed}:{port}: {e} ({}ms)",
                    t0.elapsed().as_millis()
                );
            }
            // Non-Disabled DoH providers must NEVER silently fall back to poisoned OS DNS.
            Err(ResolveError::Failed(e))
        }
    }
}

#[cfg(any(target_os = "linux", target_os = "android"))]
fn enable_tcp_keepalive(stream: &TcpStream) {
    use std::os::fd::AsRawFd;
    const SOL_SOCKET: i32 = 1;
    const SO_KEEPALIVE: i32 = 9;
    const IPPROTO_TCP: i32 = 6;
    const TCP_KEEPIDLE: i32 = 4;
    const TCP_KEEPINTVL: i32 = 5;
    const TCP_KEEPCNT: i32 = 6;
    unsafe extern "C" {
        fn setsockopt(
            fd: i32,
            level: i32,
            optname: i32,
            optval: *const std::ffi::c_void,
            optlen: u32,
        ) -> i32;
    }
    let fd = stream.as_raw_fd();
    let one: i32 = 1;
    let idle: i32 = 30;
    let intvl: i32 = 10;
    let cnt: i32 = 3;
    unsafe {
        let _ = setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, (&one as *const i32).cast(), 4);
        let _ = setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, (&idle as *const i32).cast(), 4);
        let _ = setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, (&intvl as *const i32).cast(), 4);
        let _ = setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, (&cnt as *const i32).cast(), 4);
    }
}

#[cfg(not(any(target_os = "linux", target_os = "android")))]
fn enable_tcp_keepalive(_stream: &TcpStream) {}

const IPV4_PHASE_TIMEOUT: Duration = Duration::from_millis(1600);
const IPV6_PHASE_TIMEOUT: Duration = Duration::from_millis(3000);
const HAPPY_EYEBALLS_STAGGER: Duration = Duration::from_millis(250);

async fn connect_family_phase(
    targets: &[SocketAddr],
    phase_timeout: Duration,
    stagger: Duration,
) -> Option<TcpStream> {
    if targets.is_empty() {
        return None;
    }
    if targets.len() == 1 {
        let stream = tokio::time::timeout(phase_timeout, TcpStream::connect(targets[0]))
            .await
            .ok()?
            .ok()?;
        let _ = stream.set_nodelay(true);
        enable_tcp_keepalive(&stream);
        return Some(stream);
    }

    let deadline = tokio::time::Instant::now() + phase_timeout;
    let mut join_set = tokio::task::JoinSet::new();
    for (idx, &addr) in targets.iter().take(4).enumerate() {
        let delay = stagger.saturating_mul(idx as u32);
        join_set.spawn(async move {
            if !delay.is_zero() {
                tokio::time::sleep(delay).await;
            }
            TcpStream::connect(addr).await.ok()
        });
    }

    loop {
        match tokio::time::timeout_at(deadline, join_set.join_next()).await {
            Ok(Some(Ok(Some(stream)))) => {
                let _ = stream.set_nodelay(true);
                enable_tcp_keepalive(&stream);
                join_set.abort_all();
                return Some(stream);
            }
            Ok(Some(_)) => continue,
            Ok(None) | Err(_) => {
                join_set.abort_all();
                return None;
            }
        }
    }
}

async fn connect_happy_eyeballs_with_config(
    targets: Vec<SocketAddr>,
    ipv4_phase_timeout: Duration,
    ipv6_phase_timeout: Duration,
    stagger: Duration,
) -> Option<TcpStream> {
    // Strict IPv4-first family phase: stagger only within IPv4 (bounded <= 1600 ms) so
    // dual-stack subresources (e.g. challenges.cloudflare.com) never race IPv6 against an
    // IPv4-only origin (e.g. simpcity.cr) at 250 ms, while IPv6-only networks fall back fast.
    let mut v4_targets = Vec::new();
    let mut v6_targets = Vec::new();
    for addr in targets {
        if addr.is_ipv4() {
            v4_targets.push(addr);
        } else {
            v6_targets.push(addr);
        }
    }

    if !v4_targets.is_empty()
        && let Some(stream) =
            connect_family_phase(&v4_targets, ipv4_phase_timeout, stagger).await
    {
        return Some(stream);
    }

    if !v6_targets.is_empty() {
        return connect_family_phase(&v6_targets, ipv6_phase_timeout, stagger).await;
    }

    None
}

async fn connect_happy_eyeballs(targets: Vec<SocketAddr>) -> Option<TcpStream> {
    connect_happy_eyeballs_with_config(
        targets,
        IPV4_PHASE_TIMEOUT,
        IPV6_PHASE_TIMEOUT,
        HAPPY_EYEBALLS_STAGGER,
    )
    .await
}

fn pin_retry_targets(peer: Option<SocketAddr>, targets: &[SocketAddr]) -> Vec<SocketAddr> {
    match peer {
        Some(peer_addr) => {
            let same_v4 = peer_addr.is_ipv4();
            let mut pinned = Vec::with_capacity(targets.len().max(1));
            pinned.push(peer_addr);
            for &addr in targets {
                if addr != peer_addr && addr.is_ipv4() == same_v4 {
                    pinned.push(addr);
                }
            }
            pinned
        }
        None => targets.to_vec(),
    }
}

/// Connects via strict IPv4-first family phases; if all IPv4 targets fail (e.g. IPv6-only mobile
/// carrier without CLAT or filtered IPv4 route) and DoH is enabled, resolves AAAA (`qtype=28`)
/// via DoH and retries!
async fn connect_with_ipv6_fallback(
    mut targets: Vec<SocketAddr>,
    host: Option<&str>,
    port: u16,
    resolver: &DohResolver,
) -> Option<(TcpStream, Vec<SocketAddr>)> {
    if let Some(stream) = connect_happy_eyeballs(targets.clone()).await {
        return Some((stream, targets));
    }
    let has_v6 = targets.iter().any(|a| a.is_ipv6());
    if !has_v6
        && resolver.provider() != DohProvider::Disabled
        && let Some(h) = host
        && h.parse::<IpAddr>().is_err()
        && let Ok(v6_res) = resolver.resolve_ipv6(h).await
        && let Ok(safe_v6) = filter_resolved_ips(h, v6_res.ips)
    {
        let v6_targets: Vec<SocketAddr> = safe_v6
            .into_iter()
            .map(|ip| SocketAddr::new(ip, port))
            .collect();
        if !v6_targets.is_empty()
            && let Some(stream) = connect_happy_eyeballs(v6_targets.clone()).await
        {
            targets.extend(v6_targets);
            return Some((stream, targets));
        }
    }
    None
}

/// Splits a single TLS Handshake record (RFC 5246 / 8446) into multiple valid TLS Handshake
/// records at the requested packet-relative byte offsets, preserving any trailing bytes on the
/// final chunk. Because each fragment carries its own 5-byte TLS record header (`16 03 xx len`),
/// SNI strings remain broken even if Wi-Fi/4G/5G drivers or middleboxes coalesce TCP segments.
#[allow(dead_code)]
fn build_tls_fragmented_records(data: &[u8], split_points: &[usize]) -> Option<Vec<Vec<u8>>> {
    if data.len() < 10 || data[0] != 0x16 || data[1] != 0x03 {
        return None;
    }
    let rec_len = u16::from_be_bytes([data[3], data[4]]) as usize;
    if rec_len < 2 || 5 + rec_len > data.len() {
        return None;
    }
    let ver = [data[1], data[2]];
    let payload = &data[5..5 + rec_len];
    let trailing = &data[5 + rec_len..];

    let mut offsets: Vec<usize> = split_points
        .iter()
        .filter_map(|&pt| pt.checked_sub(5))
        .filter(|&off| off >= 1 && off < payload.len())
        .collect();
    offsets.sort_unstable();
    offsets.dedup();
    if offsets.is_empty() {
        return None;
    }

    let mut records = Vec::with_capacity(offsets.len() + 1);
    let mut start = 0usize;
    for off in offsets.into_iter().chain(std::iter::once(payload.len())) {
        let slice = &payload[start..off];
        let len = slice.len();
        let mut rec = Vec::with_capacity(5 + len);
        rec.push(0x16);
        rec.push(ver[0]);
        rec.push(ver[1]);
        rec.push((len >> 8) as u8);
        rec.push((len & 0xFF) as u8);
        rec.extend_from_slice(slice);
        records.push(rec);
        start = off;
    }
    if !trailing.is_empty()
        && let Some(last) = records.last_mut()
    {
        last.extend_from_slice(trailing);
    }
    Some(records)
}

/// Locates the `Host:` header (case-insensitive) in a plain HTTP request and returns the byte
/// offset immediately after `Host: ` (or `Host:` if no space follows).
fn find_http_host_split(data: &[u8]) -> Option<usize> {
    if !(data.starts_with(b"GET ") || data.starts_with(b"POST ") || data.starts_with(b"HEAD ")) {
        return None;
    }
    let header_limit = find_header_end(data).unwrap_or(data.len());
    let headers = &data[..header_limit];
    for i in 0..headers.len().saturating_sub(5) {
        if headers[i] == b'\n' && headers[i + 1..i + 6].eq_ignore_ascii_case(b"host:") {
            let mut split = i + 6;
            if headers.get(split) == Some(&b' ') {
                split += 1;
            }
            if split < data.len() {
                return Some(split);
            }
        }
    }
    None
}

/// Builds an RFC-compliant `307 Temporary Redirect` upgrading a plain HTTP `GET`/`HEAD` request
/// to `https://` when ISP DPI resets port-80 cleartext HTTP (e.g. `http://bunkr.cr/a/...`).
/// Returns `None` for non-GET/HEAD requests, localhost/LAN/raw-IP hosts, or malformed headers.
fn build_https_upgrade_redirect(data: &[u8]) -> Option<Vec<u8>> {
    if !(data.starts_with(b"GET ") || data.starts_with(b"HEAD ")) {
        return None;
    }
    let header_end = find_header_end(data).unwrap_or(data.len());
    let text = std::str::from_utf8(&data[..header_end]).ok()?;
    let mut lines = text.split("\r\n");
    let req_line = lines.next()?;
    let mut parts = req_line.split_whitespace();
    let _method = parts.next()?;
    let raw_target = parts.next()?;
    if raw_target.is_empty() || raw_target.bytes().any(|b| b <= 0x20 || b == 0x7f) {
        return None;
    }

    let mut host_val: Option<&str> = None;
    for line in lines {
        if let Some((k, v)) = line.split_once(':')
            && k.trim().eq_ignore_ascii_case("host")
        {
            host_val = Some(v.trim());
            break;
        }
    }
    let host_raw = host_val?;
    if host_raw.is_empty() || host_raw.bytes().any(|b| b <= 0x20 || b == 0x7f) {
        return None;
    }
    // Strip explicit `:80` default port; refuse custom non-80 ports (e.g. router admin `:8080`)
    let host_only = if let Some((h, p)) = host_raw.rsplit_once(':') {
        if p == "80" {
            h
        } else {
            return None;
        }
    } else {
        host_raw
    };
    let low = host_only.to_ascii_lowercase();
    if low == "localhost"
        || low.ends_with(".local")
        || low.ends_with(".lan")
        || low.ends_with(".home")
        || low.ends_with(".internal")
        || !low.contains('.')
        || host_only.parse::<IpAddr>().is_ok()
    {
        return None;
    }

    let path = if let Some(rest) = raw_target
        .strip_prefix("http://")
        .or_else(|| raw_target.strip_prefix("HTTP://"))
    {
        match rest.find('/') {
            Some(idx) => &rest[idx..],
            None => "/",
        }
    } else if raw_target.starts_with('/') {
        raw_target
    } else {
        return None;
    };

    let resp = format!(
        "HTTP/1.1 307 Temporary Redirect\r\nLocation: https://{host_only}{path}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    );
    Some(resp.into_bytes())
}

/// Computes pure-TCP segmentation byte offsets for a TLS ClientHello while keeping the
/// underlying TLS record 100% intact (single RFC-compliant TLS record).
///
/// Why pure TCP segmentation instead of multi-record TLS rewriting?
/// L4 SNI routers like DDoS-Guard and strict CDN frontends only inspect the FIRST TLS record
/// for SNI routing; splitting into 2 TLS records makes them miss the SNI and return a fallback
/// self-signed certificate (`O=ddos-guard`). Pure TCP segmentation with `TCP_NODELAY` splits
/// the SNI across separate on-the-wire TCP packets to defeat ISP DPI while the remote server's
/// kernel TCP stack reassembles a 100% standard single-record ClientHello!
fn compute_tcp_dpi_split_points(data: &[u8], dpi_mode: NetworkDpiMode) -> Vec<usize> {
    if data.len() < 10 || data[0] != 0x16 || data[1] != 0x03 {
        return Vec::new();
    }
    let rec_len = u16::from_be_bytes([data[3], data[4]]) as usize;
    let fallback_mid = (5 + rec_len / 2).min(data.len() - 1).max(3);

    let sni_early = match find_tls_sni_span(data) {
        Some((start, end)) => (start + 3).min(end - 1),
        None => fallback_mid,
    };

    let mut pts = match dpi_mode {
        // Matches proven Turkish ISP ByeDPI profile (`--split=3 --disorder=3+s --ttl=3`):
        // splits cleanly at byte 3 and right inside SNI (`sni+3`) with 0 ms delay on desktop!
        NetworkDpiMode::DnsRedir | NetworkDpiMode::Superonline => {
            if sni_early > 3 {
                vec![3, sni_early]
            } else {
                vec![3]
            }
        }
        NetworkDpiMode::TurkTelekom => vec![1],
        NetworkDpiMode::SuperonlineDisorder => vec![sni_early.max(3)],
        NetworkDpiMode::SuperonlineOob => vec![1],
        _ => Vec::new(),
    };
    pts.retain(|&p| p >= 1 && p < data.len());
    pts.sort_unstable();
    pts.dedup();
    pts
}

/// Rootless ByeDPI `--disorder 2` (`IP_TTL=1`, GoodbyeDPI-Turkey `--reverse-frag --set-ttl` equivalent).
/// Sends the first `cut` bytes (`[0x16, 0x03]`) with `TTL=1` so the first segment drops at hop 1
/// before reaching the ISP DPI / remote server, restores normal TTL, and immediately sends the
/// remainder `data[cut..]`. The remote server receives `data[cut..]` first and then the clean
/// kernel TCP retransmission of `data[..cut]` — zero root privileges or WinDivert required!
async fn write_tcp_disorder(remote: &mut TcpStream, data: &[u8], cut: usize) -> Result<(), String> {
    let _ = remote.set_nodelay(true);
    let cut = cut.clamp(1, data.len().saturating_sub(1));
    if cut == 0 || cut >= data.len() {
        return remote.write_all(data).await.map_err(|e| e.to_string());
    }

    let is_ipv6 = remote.peer_addr().is_ok_and(|a| a.is_ipv6());
    if is_ipv6 {
        #[cfg(any(target_os = "linux", target_os = "android"))]
        {
            use std::os::fd::AsRawFd;
            const IPPROTO_IPV6: i32 = 41;
            const IPV6_UNICAST_HOPS: i32 = 16;
            unsafe extern "C" {
                fn setsockopt(
                    fd: i32,
                    level: i32,
                    optname: i32,
                    optval: *const std::ffi::c_void,
                    optlen: u32,
                ) -> i32;
            }
            let fd = remote.as_raw_fd();
            let hops: i32 = 3;
            let restore: i32 = 64;
            unsafe {
                let _ = setsockopt(fd, IPPROTO_IPV6, IPV6_UNICAST_HOPS, (&hops as *const i32).cast(), 4);
            }
            let w1 = remote.write_all(&data[..cut]).await;
            let _ = remote.flush().await;
            unsafe {
                let _ = setsockopt(fd, IPPROTO_IPV6, IPV6_UNICAST_HOPS, (&restore as *const i32).cast(), 4);
            }
            w1.map_err(|e| e.to_string())?;
            remote.write_all(&data[cut..]).await.map_err(|e| e.to_string())?;
            remote.flush().await.map_err(|e| e.to_string())?;
            return Ok(());
        }
    }

    let orig_ttl = remote.ttl().unwrap_or(64).max(32);
    // Matches proven ByeDPI `--disorder=3+s --ttl=3` on Turkish ISPs (reaches past home router hop 1
    // cleanly without triggering immediate local ICMP stalls / DDoS-Guard L4 retransmit flags!).
    let _ = remote.set_ttl(3);
    let w1 = remote.write_all(&data[..cut]).await;
    let _ = remote.flush().await;
    let _ = remote.set_ttl(orig_ttl);
    w1.map_err(|e| e.to_string())?;
    remote
        .write_all(&data[cut..])
        .await
        .map_err(|e| e.to_string())?;
    remote.flush().await.map_err(|e| e.to_string())?;
    Ok(())
}

/// Secondary ByeDPI `--split 1 + SNI` fallback (`[1, sni_early]`, 2 ms spacing) used in
/// `--auto=torst` Stage 2 if both `Split2` (0 ms) and `Disorder2` (TTL=1) were reset.
async fn write_split1_sni(remote: &mut TcpStream, data: &[u8]) -> Result<(), String> {
    let _ = remote.set_nodelay(true);
    let delay_ms = if cfg!(target_os = "android") { 6u64 } else { 2u64 };
    let mut pts = vec![1usize];
    if let Some((start, end)) = find_tls_sni_span(data) {
        let early = (start + 2).min(end - 1);
        if early > 1 && early < data.len() {
            pts.push(early);
        }
    }
    pts.retain(|&p| p >= 1 && p < data.len());
    pts.sort_unstable();
    pts.dedup();
    let mut start = 0usize;
    for pt in pts {
        remote
            .write_all(&data[start..pt])
            .await
            .map_err(|e| e.to_string())?;
        remote.flush().await.map_err(|e| e.to_string())?;
        tokio::time::sleep(std::time::Duration::from_millis(delay_ms)).await;
        start = pt;
    }
    if start < data.len() {
        remote
            .write_all(&data[start..])
            .await
            .map_err(|e| e.to_string())?;
        remote.flush().await.map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[cfg(unix)]
fn send_tcp_oob_byte(stream: &TcpStream, byte: u8) {
    use std::os::fd::AsRawFd;
    const MSG_OOB: i32 = 0x1;
    unsafe extern "C" {
        fn send(fd: i32, buf: *const u8, len: usize, flags: i32) -> isize;
    }
    let fd = stream.as_raw_fd();
    let b = [byte];
    unsafe {
        let _ = send(fd, b.as_ptr(), 1, MSG_OOB);
    }
}

#[cfg(not(unix))]
fn send_tcp_oob_byte(_stream: &TcpStream, _byte: u8) {}

async fn write_first_packet_with_dpi(
    remote: &mut TcpStream,
    data: &[u8],
    dpi_mode: NetworkDpiMode,
) -> Result<(), String> {
    if matches!(
        dpi_mode,
        NetworkDpiMode::TurkTelekom
            | NetworkDpiMode::DnsRedir
            | NetworkDpiMode::Superonline
            | NetworkDpiMode::SuperonlineDisorder
            | NetworkDpiMode::SuperonlineOob
    ) {
        let _ = remote.set_nodelay(true);

        // TLS Handshake record (0x16 0x03 ..) — ByeDPI `--proto=tls --split=1` (in-order, TTL=64, 0 ms) / `--split=3` / `--disorder=3+s --ttl=3` / `--oob=1`
        if data.len() >= 10 && data[0] == 0x16 && data[1] == 0x03 {
            if dpi_mode == NetworkDpiMode::SuperonlineDisorder {
                let disorder_cut = find_tls_sni_span(data)
                    .map(|(s, e)| (s + 3).min(e - 1))
                    .unwrap_or(3);
                return write_tcp_disorder(remote, data, disorder_cut).await;
            }
            let split_pts = compute_tcp_dpi_split_points(data, dpi_mode);
            if !split_pts.is_empty() {
                // On desktop, ByeDPI `-s 2` with 0 ms sleep sends 2 crisp TCP segments (`TCP_NODELAY`)
                // with zero Slowloris pause (~114 ms on Superonline!). For `TurkTelekom` (`--split=1`)
                // and `SuperonlineOob`, enforce `>= 2 ms` spacing so Linux TCP/TSO coalescing never
                // merges byte 1 and the remainder back into a single on-the-wire segment.
                // On Android 4G/5G radio links, keep 5 ms spacing so LTE/NR RLC framing never coalesces.
                let delay_ms = if cfg!(target_os = "android") {
                    5u64
                } else if matches!(
                    dpi_mode,
                    NetworkDpiMode::TurkTelekom | NetworkDpiMode::SuperonlineOob
                ) {
                    2u64
                } else {
                    0u64
                };
                let mut start = 0usize;
                for (idx, pt) in split_pts.into_iter().enumerate() {
                    remote
                        .write_all(&data[start..pt])
                        .await
                        .map_err(|e| e.to_string())?;
                    remote.flush().await.map_err(|e| e.to_string())?;
                    if delay_ms > 0 {
                        tokio::time::sleep(std::time::Duration::from_millis(delay_ms)).await;
                    }
                    if idx == 0 && dpi_mode == NetworkDpiMode::SuperonlineOob {
                        send_tcp_oob_byte(remote, b'a');
                        tokio::time::sleep(std::time::Duration::from_millis(delay_ms.max(2))).await;
                    }
                    start = pt;
                }
                if start < data.len() {
                    remote
                        .write_all(&data[start..])
                        .await
                        .map_err(|e| e.to_string())?;
                    remote.flush().await.map_err(|e| e.to_string())?;
                }
                return Ok(());
            }
        }

        // Plain HTTP (`GET `, `POST `, `HEAD `): clean 2-segment TCP split right after `Host: `
        // (Skipped for `TurkTelekom` which strictly obeys `--proto=tls`!)
        if dpi_mode != NetworkDpiMode::TurkTelekom
            && let Some(split) = find_http_host_split(data)
        {
            if dpi_mode == NetworkDpiMode::SuperonlineDisorder {
                return write_tcp_disorder(remote, data, split).await;
            }
            remote
                .write_all(&data[..split])
                .await
                .map_err(|e| e.to_string())?;
            remote.flush().await.map_err(|e| e.to_string())?;
            if cfg!(target_os = "android") {
                tokio::time::sleep(std::time::Duration::from_millis(4)).await;
            }
            remote
                .write_all(&data[split..])
                .await
                .map_err(|e| e.to_string())?;
            remote.flush().await.map_err(|e| e.to_string())?;
            return Ok(());
        }
    }

    remote.write_all(data).await.map_err(|e| e.to_string())?;
    Ok(())
}

/// Dedicated anti-bot / verification endpoints (`check.ddos-guard.net`, `challenges.cloudflare.com`,
/// `hcaptcha.com`, `recaptcha.net`, `simpforselti.com`) are NOT blocked by Turkish ISP SNI-DPI,
/// and sending fragmented TCP segments or `MSG_OOB` urgent bytes to them flags the client
/// as anomalous L4 traffic (causing repeated "Checking your browser" challenges on every F5!).
/// Always send standard unsplit single-packet TLS ClientHello (`NetworkDpiMode::Off`) to these hosts.
fn is_unsplit_verification_host(host: &str) -> bool {
    let h = host.trim().trim_end_matches('.').to_ascii_lowercase();
    if h.is_empty() {
        return false;
    }
    h == "challenges.cloudflare.com"
        || h.ends_with(".ddos-guard.net")
        || h == "ddos-guard.net"
        || h.ends_with(".ddos-guard.ru")
        || h == "ddos-guard.ru"
        || h.ends_with(".hcaptcha.com")
        || h == "hcaptcha.com"
        || h.ends_with(".recaptcha.net")
        || h == "recaptcha.net"
        || h.ends_with(".simpforselti.com")
        || h == "simpforselti.com"
        || h.starts_with("turnstile.")
}

/// Hosts behind DDoS-Guard L4/L7 scrubbers (e.g. `simpcity.*`) require clean pure-TCP SNI
/// splitting (`Superonline` `-s 2` or `SuperonlineDisorder` `-d 2`) on Turkish ISPs, NEVER
/// `MSG_OOB` (`URG` flag + extra byte) OR multi-record `TlsRecordSplit` (which causes DDoS-Guard
/// to miss the SNI and serve a fallback self-signed `O=ddos-guard` cert!).
fn is_oob_incompatible_antibot_host(host: &str) -> bool {
    if is_unsplit_verification_host(host) {
        return true;
    }
    let h = host.trim().trim_end_matches('.').to_ascii_lowercase();
    h.starts_with("simpcity.") || h.contains(".simpcity.")
}

fn is_tls_record_split_incompatible(host: &str) -> bool {
    is_oob_incompatible_antibot_host(host)
}

fn fallback_dpi_mode(primary: NetworkDpiMode) -> NetworkDpiMode {
    // CRITICAL: NEVER auto-escalate clean TCP split/disorder into `SuperonlineOob` (`MSG_OOB`),
    // because non-DPI servers like Google, Cloudflare, and Nginx abort on the extra urgent byte!
    // Instead, pair fast `-s 2` (`DnsRedir` / `Superonline`) with rootless `IP_TTL=1` Disorder
    // (`SuperonlineDisorder`), and heal rejected `SuperonlineOob` back to clean `Superonline` `-s 2`!
    match primary {
        NetworkDpiMode::TurkTelekom => NetworkDpiMode::Superonline,
        NetworkDpiMode::DnsRedir | NetworkDpiMode::Superonline => {
            NetworkDpiMode::TurkTelekom
        }
        NetworkDpiMode::SuperonlineDisorder | NetworkDpiMode::SuperonlineOob => {
            NetworkDpiMode::TurkTelekom
        }
        other => other,
    }
}

async fn relay_with_optional_dpi(
    mut client: TcpStream,
    mut remote: TcpStream,
    dpi_mode: NetworkDpiMode,
    prefetched: &[u8],
    targets: &[SocketAddr],
    tag: &str,
) -> Result<(), String> {
    let trace_conn = socks_trace_enabled();
    let peer = remote.peer_addr().ok();
    if trace_conn {
        eprintln!("[{tag}] CONNECTED {peer:?} (dpi={dpi_mode:?})");
    }

    if matches!(
        dpi_mode,
        NetworkDpiMode::TurkTelekom
            | NetworkDpiMode::DnsRedir
            | NetworkDpiMode::Superonline
            | NetworkDpiMode::SuperonlineDisorder
            | NetworkDpiMode::SuperonlineOob
    ) {
        let mut buf = Vec::with_capacity(8192);
        if !prefetched.is_empty() {
            buf.extend_from_slice(prefetched);
        } else {
            let mut first_buf = vec![0u8; 8192];
            match tokio::time::timeout(
                std::time::Duration::from_secs(30),
                client.read(&mut first_buf),
            )
            .await
            {
                Ok(Ok(n)) if n > 0 => buf.extend_from_slice(&first_buf[..n]),
                _ => return Ok(()),
            }
        }

        // Reassemble full Post-Quantum TLS 1.3 ClientHello (e.g. Chromium 131+ X25519MLKEM768
        // ~1750 bytes spanning multiple TCP segments) before locating SNI & splitting segments.
        if buf.len() >= 5 && buf[0] == 0x16 && buf[1] == 0x03 {
            let expected = 5 + u16::from_be_bytes([buf[3], buf[4]]) as usize;
            if expected <= 16384 && buf.len() < expected {
                let mut more = vec![0u8; 8192];
                while buf.len() < expected {
                    match tokio::time::timeout(
                        std::time::Duration::from_millis(150),
                        client.read(&mut more),
                    )
                    .await
                    {
                        Ok(Ok(n)) if n > 0 => buf.extend_from_slice(&more[..n]),
                        _ => break,
                    }
                }
            }
        }

        if !buf.is_empty() {
            let is_tls_hello = buf.len() >= 10 && buf[0] == 0x16 && buf[1] == 0x03;
            let sni_host = if is_tls_hello {
                find_tls_sni_span(&buf)
                    .and_then(|(s, e)| std::str::from_utf8(&buf[s..e]).ok())
                    .map(|h| h.to_ascii_lowercase())
                    .unwrap_or_default()
            } else {
                String::new()
            };
            // Per-Host Adaptive DPI Cache: if this video CDN / site previously failed TCP split
            // and succeeded with Disorder (`IP_TTL=1`), Split1+SNI, TLS Record Split, or unsplit mode,
            // reuse that winning strategy immediately (eliminates stalls & TLS decode errors!).
            let base_mode = if !sni_host.is_empty() && is_unsplit_verification_host(&sni_host) {
                NetworkDpiMode::Off
            } else if dpi_mode == NetworkDpiMode::SuperonlineOob
                && !sni_host.is_empty()
                && is_oob_incompatible_antibot_host(&sni_host)
            {
                NetworkDpiMode::Superonline
            } else {
                dpi_mode
            };
            // True ByeDPI `--auto=torst,redirect,ssl_err` for `TurkTelekom`:
            // Try a 100% clean unsplit TLS ClientHello FIRST; only if the ISP actually injects
            // TCP RST / redirect / TLS alert / timeout do we engage `--split=1` and cache that host!
            // This avoids triggering DDoS-Guard L4 TCP-segmentation scoring (`HTTP 403` on FETCH/POST)
            // on hosts that are only DNS-blocked or accept clean unsplit TLS!
            let default_strategy = if dpi_mode == NetworkDpiMode::TurkTelekom {
                AdaptiveTlsStrategy::Mode(NetworkDpiMode::Off)
            } else {
                AdaptiveTlsStrategy::Mode(base_mode)
            };
            let effective_strategy = if !sni_host.is_empty() {
                adaptive_dpi_get(&sni_host).unwrap_or(default_strategy)
            } else {
                default_strategy
            };
            let write_ok = match effective_strategy {
                AdaptiveTlsStrategy::Mode(m) => {
                    write_first_packet_with_dpi(&mut remote, &buf, m)
                        .await
                        .is_ok()
                }
                AdaptiveTlsStrategy::Disorder1 => {
                    write_tcp_disorder(&mut remote, &buf, 1).await.is_ok()
                }
                AdaptiveTlsStrategy::Split1Sni => write_split1_sni(&mut remote, &buf).await.is_ok(),
                AdaptiveTlsStrategy::TlsRecordSplit => {
                    write_tls_record_split(&mut remote, &buf).await.is_ok()
                }
            };

            let retry_targets = pin_retry_targets(peer, targets);

            // ByeDPI `--auto=torst` transparent self-healing: if the ISP DPI sends an immediate
            // TCP RST/EOF, a TLS Fatal Alert (`0x15`), OR an ISP-injected non-TLS HTTP/garbage
            // packet (`resp[0] != 0x16`), NEVER forward garbage to the browser — transparently
            // cascade through: non-coalescing Split1 / Superonline -> Disorder1 (TTL=3, skipped for
            // DDoS-Guard/antibot) -> Split1+SNI -> TLS Record Split (skipped for DDoS-Guard) -> Unsplit TLS!
            if is_tls_hello && !retry_targets.is_empty() {
                let mut resp_probe = vec![0u8; 4096];
                let first_resp = if write_ok {
                    tokio::time::timeout(
                        std::time::Duration::from_millis(2200),
                        remote.read(&mut resp_probe),
                    )
                    .await
                } else {
                    Ok(Ok(0))
                };
                match first_resp {
                    Ok(Ok(n)) if is_valid_tls_server_response(&resp_probe[..n]) => {
                        if !sni_host.is_empty() && dpi_mode == NetworkDpiMode::TurkTelekom {
                            adaptive_dpi_set(&sni_host, effective_strategy);
                        }
                        let _ = client.write_all(&resp_probe[..n]).await;
                    }
                    _ => {
                        if effective_strategy != AdaptiveTlsStrategy::Mode(base_mode)
                            && !sni_host.is_empty()
                            && let Ok(mut map) = adaptive_dpi_cache().lock()
                        {
                            map.remove(&sni_host);
                        }
                        let mut recovered = false;

                        // Stage 1: For TurkTelekom, non-coalescing sequential `--split=1` (`TTL=64`, >=2ms);
                        // for other modes, `fallback_dpi_mode` (`Superonline` <-> `TurkTelekom`).
                        let alt_mode = match effective_strategy {
                            AdaptiveTlsStrategy::Mode(m) if m != base_mode => base_mode,
                            AdaptiveTlsStrategy::Mode(m) => fallback_dpi_mode(m),
                            AdaptiveTlsStrategy::Disorder1
                            | AdaptiveTlsStrategy::Split1Sni
                            | AdaptiveTlsStrategy::TlsRecordSplit => base_mode,
                        };
                        let alt_strat = AdaptiveTlsStrategy::Mode(alt_mode);
                        if alt_strat != effective_strategy {
                            if trace_conn {
                                eprintln!(
                                    "[{tag}] AUTO-TORST retry 1 {peer:?} ({sni_host}): {effective_strategy:?} -> {alt_strat:?}"
                                );
                            }
                            if let Some(mut retry_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && write_first_packet_with_dpi(&mut retry_remote, &buf, alt_mode)
                                    .await
                                    .is_ok()
                            {
                                let mut probe2 = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(2000),
                                    retry_remote.read(&mut probe2),
                                )
                                .await
                                    && is_valid_tls_server_response(&probe2[..n])
                                {
                                    adaptive_dpi_set(&sni_host, alt_strat);
                                    let _ = client.write_all(&probe2[..n]).await;
                                    remote = retry_remote;
                                    recovered = true;
                                }
                            }
                        }

                        // Stage 1b (TurkTelekom): Rootless `--disorder=1` (`TTL=3`), explicitly skipped
                        // for DDoS-Guard / OOB-incompatible antibot hosts (e.g. `simpcity.cr`)!
                        if !recovered
                            && dpi_mode == NetworkDpiMode::TurkTelekom
                            && effective_strategy != AdaptiveTlsStrategy::Disorder1
                            && !is_oob_incompatible_antibot_host(&sni_host)
                        {
                            if trace_conn {
                                eprintln!(
                                    "[{tag}] AUTO-TORST retry 1b (Disorder1 TTL=3) {peer:?} ({sni_host})"
                                );
                            }
                            if let Some(mut d1_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && write_tcp_disorder(&mut d1_remote, &buf, 1).await.is_ok()
                            {
                                let mut probe_d1 = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(1800),
                                    d1_remote.read(&mut probe_d1),
                                )
                                .await
                                    && is_valid_tls_server_response(&probe_d1[..n])
                                {
                                    adaptive_dpi_set(&sni_host, AdaptiveTlsStrategy::Disorder1);
                                    let _ = client.write_all(&probe_d1[..n]).await;
                                    remote = d1_remote;
                                    recovered = true;
                                }
                            }
                        }

                        // Stage 2: Classic 1-byte + SNI-midpoint TCP split (`[1, sni_early]`, 2ms)
                        if !recovered && effective_strategy != AdaptiveTlsStrategy::Split1Sni {
                            if trace_conn {
                                eprintln!(
                                    "[{tag}] AUTO-TORST retry 2 (Split1+SNI) {peer:?} ({sni_host})"
                                );
                            }
                            if let Some(mut s1_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && write_split1_sni(&mut s1_remote, &buf).await.is_ok()
                            {
                                let mut probe_s1 = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(1800),
                                    s1_remote.read(&mut probe_s1),
                                )
                                .await
                                    && is_valid_tls_server_response(&probe_s1[..n])
                                {
                                    adaptive_dpi_set(&sni_host, AdaptiveTlsStrategy::Split1Sni);
                                    let _ = client.write_all(&probe_s1[..n]).await;
                                    remote = s1_remote;
                                    recovered = true;
                                }
                            }
                        }

                        // Stage 3: Valid 2-record TLS ClientHello fragmentation across SNI
                        // (defeats stateful DPI boxes on hosts like `tnaflix.com`; EXPLICITLY
                        // skipped for DDoS-Guard SNI routers that return self-signed certs on split records!)
                        if !recovered
                            && effective_strategy != AdaptiveTlsStrategy::TlsRecordSplit
                            && !is_tls_record_split_incompatible(&sni_host)
                        {
                            if trace_conn {
                                eprintln!(
                                    "[{tag}] AUTO-TORST retry 3 (TLS record split) {peer:?} ({sni_host})"
                                );
                            }
                            if let Some(mut rec_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && write_tls_record_split(&mut rec_remote, &buf).await.is_ok()
                            {
                                let mut probe_rec = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(2000),
                                    rec_remote.read(&mut probe_rec),
                                )
                                .await
                                    && is_valid_tls_server_response(&probe_rec[..n])
                                {
                                    adaptive_dpi_set(
                                        &sni_host,
                                        AdaptiveTlsStrategy::TlsRecordSplit,
                                    );
                                    let _ = client.write_all(&probe_rec[..n]).await;
                                    remote = rec_remote;
                                    recovered = true;
                                }
                            }
                        }

                        // Stage 4: Unsplit plain TLS (for video/HLS CDNs that reject all splitting)
                        if !recovered
                            && effective_strategy != AdaptiveTlsStrategy::Mode(NetworkDpiMode::Off)
                        {
                            if trace_conn {
                                eprintln!(
                                    "[{tag}] AUTO-TORST retry 4 (unsplit TLS) {peer:?} ({sni_host})"
                                );
                            }
                            if let Some(mut plain_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && plain_remote.write_all(&buf).await.is_ok()
                            {
                                let mut probe3 = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(2200),
                                    plain_remote.read(&mut probe3),
                                )
                                .await
                                    && is_valid_tls_server_response(&probe3[..n])
                                {
                                    adaptive_dpi_set(
                                        &sni_host,
                                        AdaptiveTlsStrategy::Mode(NetworkDpiMode::Off),
                                    );
                                    let _ = client.write_all(&probe3[..n]).await;
                                    remote = plain_remote;
                                }
                            }
                        }
                    }
                }
            } else if !is_tls_hello && !retry_targets.is_empty() {
                // Plain HTTP (port 80) DPI self-healing: if ISP DPI resets cleartext `Host:`
                // (e.g. `http://bunkr.cr/a/...` -> TCP RST), retry once unsplit; if still reset,
                // seamlessly return a `307 Temporary Redirect` to `https://` so TLS SNI DPI-bypass
                // opens the page on the very first try!
                if let Some(upgrade_resp) = build_https_upgrade_redirect(&buf) {
                    let mut resp_probe = vec![0u8; 4096];
                    let first_resp = if write_ok {
                        tokio::time::timeout(
                            std::time::Duration::from_millis(3500),
                            remote.read(&mut resp_probe),
                        )
                        .await
                    } else {
                        Ok(Ok(0))
                    };
                    match first_resp {
                        Ok(Ok(n)) if n > 0 => {
                            let _ = client.write_all(&resp_probe[..n]).await;
                        }
                        _ => {
                            let mut http_ok = false;
                            if let Some(mut plain_remote) =
                                connect_happy_eyeballs(retry_targets.clone()).await
                                && plain_remote.write_all(&buf).await.is_ok()
                            {
                                let mut probe2 = vec![0u8; 4096];
                                if let Ok(Ok(n)) = tokio::time::timeout(
                                    std::time::Duration::from_millis(2500),
                                    plain_remote.read(&mut probe2),
                                )
                                .await
                                    && n > 0
                                {
                                    let _ = client.write_all(&probe2[..n]).await;
                                    remote = plain_remote;
                                    http_ok = true;
                                }
                            }
                            if !http_ok {
                                if trace_conn {
                                    eprintln!("[{tag}] Plain HTTP reset by DPI -> 307 HTTPS upgrade");
                                }
                                let _ = client.write_all(&upgrade_resp).await;
                                let _ = client.flush().await;
                                return Ok(());
                            }
                        }
                    }
                }
            }
        }
    } else if !prefetched.is_empty() {
        let _ = write_first_packet_with_dpi(&mut remote, prefetched, dpi_mode).await;
    }

    // High-throughput 128 KiB bidirectional tunnel (faster JS bundle & 1080p60 chunk streaming)
    let res =
        tokio::io::copy_bidirectional_with_sizes(&mut client, &mut remote, 131072, 131072).await;
    if trace_conn {
        eprintln!("[{tag}] DONE {peer:?} -> {res:?}");
    }
    Ok(())
}

fn contains_http_ctl_or_space(s: &str) -> bool {
    s.is_empty()
        || s.bytes()
            .any(|b| b <= 0x20 || b == 0x7f)
}

/// Strictly validates HTTP proxy request-line & Host components against CRLF/NUL/control-char
/// injection and HTTP request smuggling.
fn validate_http_proxy_components(
    method: &str,
    origin_path: &str,
    version: &str,
    host: &str,
) -> bool {
    if contains_http_ctl_or_space(method)
        || contains_http_ctl_or_space(origin_path)
        || contains_http_ctl_or_space(version)
        || contains_http_ctl_or_space(host)
    {
        return false;
    }
    if !method
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
    {
        return false;
    }
    if !version.starts_with("HTTP/") {
        return false;
    }
    true
}

async fn handle_http_proxy_client(
    mut client: TcpStream,
    resolver: Arc<DohResolver>,
) -> Result<(), String> {
    // Read HTTP request header block (up to 16 KiB, bounded by 5s timeout)
    let mut buf = Vec::with_capacity(2048);
    let mut chunk = [0u8; 2048];
    let header_end = loop {
        let n = tokio::time::timeout(std::time::Duration::from_secs(5), client.read(&mut chunk))
            .await
            .map_err(|_| "HTTP proxy header timeout".to_string())?
            .map_err(|e| e.to_string())?;
        if n == 0 {
            return Ok(());
        }
        buf.extend_from_slice(&chunk[..n]);
        if let Some(pos) = find_header_end(&buf) {
            break pos;
        }
        if buf.len() > 16384 {
            let _ = client
                .write_all(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
                .await;
            return Err("HTTP proxy header too large".into());
        }
    };

    let header_str = String::from_utf8_lossy(&buf[..header_end]);
    let extra_bytes = &buf[header_end..];
    let mut lines = header_str.split("\r\n");
    let first_line = lines.next().unwrap_or("");
    if first_line.bytes().any(|b| b < 0x20 || b == 0x7f) {
        let _ = client
            .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            .await;
        return Err("Control character in HTTP proxy request line".into());
    }

    let mut parts = first_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let target = parts.next().unwrap_or("");
    let version = parts.next().unwrap_or("HTTP/1.1");

    if method.is_empty() || target.is_empty() || parts.next().is_some() {
        let _ = client
            .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            .await;
        return Err("Malformed HTTP proxy request".into());
    }

    if method.eq_ignore_ascii_case("CONNECT") {
        let Some((host, port)) = parse_connect_host_port(target) else {
            let _ = client
                .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                .await;
            return Err(format!("Invalid CONNECT target: {target}"));
        };
        if !validate_http_proxy_components(method, target, version, &host) {
            let _ = client
                .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                .await;
            return Err("Unsafe HTTP CONNECT components".into());
        }

        let targets = match resolve_target_host(&host, port, &resolver, "HTTP-CONNECT").await {
            Ok(t) => t,
            Err(ResolveError::BlockedCname(err)) => {
                let _ = client
                    .write_all(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    .await;
                return Err(err);
            }
            Err(ResolveError::Failed(err)) => {
                let _ = client
                    .write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    .await;
                return Err(err);
            }
        };

        let Some((remote, targets)) =
            connect_with_ipv6_fallback(targets, Some(&host), port, &resolver).await
        else {
            let _ = client
                .write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                .await;
            return Err("HTTP CONNECT upstream failed".into());
        };

        client
            .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            .await
            .map_err(|e| e.to_string())?;

        return relay_with_optional_dpi(
            client,
            remote,
            resolver.dpi_mode(),
            extra_bytes,
            &targets,
            "HTTP-CONNECT",
        )
        .await;
    }

    // Plain HTTP proxy request (GET/POST/HEAD/etc. http://host[:port]/path)
    let (host, port, origin_path) = if let Ok(u) = url::Url::parse(target) {
        let Some(h) = u.host_str() else {
            let _ = client
                .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                .await;
            return Err("HTTP proxy URL missing host".into());
        };
        let p = u.port_or_known_default().unwrap_or(80);
        let mut path = u.path().to_string();
        if path.is_empty() {
            path.push('/');
        }
        if let Some(q) = u.query() {
            path.push('?');
            path.push_str(q);
        }
        (h.to_string(), p, path)
    } else {
        // Fallback: relative path + Host header
        let host_hdr = lines
            .clone()
            .find_map(|l| {
                let (k, v) = l.split_once(':')?;
                if k.trim().eq_ignore_ascii_case("host") {
                    Some(v.trim())
                } else {
                    None
                }
            })
            .unwrap_or("");
        let Some((h, p)) = parse_host_port_with_default(host_hdr, 80) else {
            let _ = client
                .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                .await;
            return Err("HTTP proxy missing Host header".into());
        };
        (h, p, target.to_string())
    };

    if !validate_http_proxy_components(method, &origin_path, version, &host) {
        let _ = client
            .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            .await;
        return Err("Unsafe HTTP proxy request components".into());
    }

    // Reject bare CR/LF/NUL inside forwarded headers before connecting upstream
    if lines
        .clone()
        .any(|l| l.bytes().any(|b| b == b'\r' || b == b'\n' || b == 0))
    {
        let _ = client
            .write_all(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            .await;
        return Err("Unsafe control byte in HTTP proxy header".into());
    }

    let targets = match resolve_target_host(&host, port, &resolver, "HTTP-PROXY").await {
        Ok(t) => t,
        Err(ResolveError::BlockedCname(err)) => {
            let _ = client
                .write_all(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                .await;
            return Err(err);
        }
        Err(ResolveError::Failed(err)) => {
            let _ = client
                .write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                .await;
            return Err(err);
        }
    };

    let Some((remote, targets)) =
        connect_with_ipv6_fallback(targets, Some(&host), port, &resolver).await
    else {
        let _ = client
            .write_all(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            .await;
        return Err("HTTP proxy upstream failed".into());
    };

    // Rewrite request line to origin-form and drop hop-by-hop Proxy-* headers
    let mut rebuilt = String::with_capacity(header_end + 32);
    rebuilt.push_str(&format!("{method} {origin_path} {version}\r\n"));
    let mut has_host = false;
    for line in lines {
        if line.is_empty() {
            continue;
        }
        if let Some((k, _)) = line.split_once(':') {
            let kl = k.trim();
            if kl.eq_ignore_ascii_case("proxy-connection")
                || kl.eq_ignore_ascii_case("proxy-authorization")
                || kl.eq_ignore_ascii_case("connection")
            {
                continue;
            }
            if kl.eq_ignore_ascii_case("host") {
                has_host = true;
            }
        }
        rebuilt.push_str(line);
        rebuilt.push_str("\r\n");
    }
    if !has_host {
        if port == 80 {
            rebuilt.push_str(&format!("Host: {host}\r\n"));
        } else {
            rebuilt.push_str(&format!("Host: {host}:{port}\r\n"));
        }
    }
    rebuilt.push_str("Connection: close\r\n\r\n");

    let mut initial_payload = rebuilt.into_bytes();
    if !extra_bytes.is_empty() {
        initial_payload.extend_from_slice(extra_bytes);
    }
    relay_with_optional_dpi(
        client,
        remote,
        resolver.dpi_mode(),
        &initial_payload,
        &targets,
        "HTTP-PROXY",
    )
    .await
}

fn find_header_end(buf: &[u8]) -> Option<usize> {
    buf.windows(4)
        .position(|w| w == b"\r\n\r\n")
        .map(|pos| pos + 4)
}

fn parse_connect_host_port(target: &str) -> Option<(String, u16)> {
    parse_host_port_with_default(target, 443)
}

fn parse_host_port_with_default(raw: &str, default_port: u16) -> Option<(String, u16)> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if let Some(rest) = s.strip_prefix('[') {
        let end = rest.find(']')?;
        let host = &rest[..end];
        let after = &rest[end + 1..];
        let port = if let Some(p_str) = after.strip_prefix(':') {
            p_str.parse::<u16>().ok()?
        } else {
            default_port
        };
        return Some((host.to_string(), port));
    }
    if let Some((host, p_str)) = s.rsplit_once(':')
        && !host.is_empty()
        && let Ok(port) = p_str.parse::<u16>()
    {
        return Some((host.to_string(), port));
    }
    Some((s.to_string(), default_port))
}

async fn handle_socks5_client(
    mut client: TcpStream,
    resolver: Arc<DohResolver>,
) -> Result<(), String> {
    let _ = client.set_nodelay(true);

    // 1. Greeting: VER(1) NMETHODS(1) METHODS(N) — bounded by 5s timeout to prevent stalled task leaks
    let mut head = [0u8; 2];
    tokio::time::timeout(
        std::time::Duration::from_secs(5),
        client.read_exact(&mut head),
    )
    .await
    .map_err(|_| "SOCKS5 greeting timeout".to_string())?
    .map_err(|e| e.to_string())?;
    if head[0] != 0x05 {
        return Err("Not SOCKS5".into());
    }
    let mut methods_buf = [0u8; 256];
    let nmethods = head[1] as usize;
    client
        .read_exact(&mut methods_buf[..nmethods])
        .await
        .map_err(|e| e.to_string())?;
    // Respond: VER=5, METHOD=0x00 (No Authentication Required)
    client
        .write_all(&[0x05, 0x00])
        .await
        .map_err(|e| e.to_string())?;

    // 2. Request: VER(1) CMD(1) RSV(1) ATYP(1) DST.ADDR DST.PORT(2)
    let mut req = [0u8; 4];
    client
        .read_exact(&mut req)
        .await
        .map_err(|e| e.to_string())?;
    if req[0] != 0x05 || req[1] != 0x01 {
        let _ = client
            .write_all(&[0x05, 0x07, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
            .await;
        return Err("Unsupported SOCKS5 command".into());
    }

    let mut resolved_host: Option<(String, u16)> = None;
    let targets: Vec<SocketAddr> = match req[3] {
        0x01 => {
            let mut ip = [0u8; 4];
            client.read_exact(&mut ip).await.map_err(|e| e.to_string())?;
            let port = read_port(&mut client).await?;
            vec![SocketAddr::new(IpAddr::V4(Ipv4Addr::from(ip)), port)]
        }
        0x04 => {
            let mut ip = [0u8; 16];
            client.read_exact(&mut ip).await.map_err(|e| e.to_string())?;
            let port = read_port(&mut client).await?;
            vec![SocketAddr::new(IpAddr::V6(Ipv6Addr::from(ip)), port)]
        }
        0x03 => {
            let mut len_buf = [0u8; 1];
            client
                .read_exact(&mut len_buf)
                .await
                .map_err(|e| e.to_string())?;
            let mut domain_buf = [0u8; 256];
            let dlen = len_buf[0] as usize;
            client
                .read_exact(&mut domain_buf[..dlen])
                .await
                .map_err(|e| e.to_string())?;
            let port = read_port(&mut client).await?;
            let host = String::from_utf8_lossy(&domain_buf[..dlen]).to_string();
            resolved_host = Some((host.clone(), port));
            match resolve_target_host(&host, port, &resolver, "SOCKS5").await {
                Ok(addrs) => addrs,
                Err(ResolveError::BlockedCname(err)) => {
                    let _ = client
                        .write_all(&[0x05, 0x02, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                        .await;
                    return Err(err);
                }
                Err(ResolveError::Failed(err)) => {
                    let _ = client
                        .write_all(&[0x05, 0x04, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                        .await;
                    return Err(err);
                }
            }
        }
        _ => {
            let _ = client
                .write_all(&[0x05, 0x08, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                .await;
            return Err("Invalid ATYP".into());
        }
    };

    // 3. IPv4-first Happy Eyeballs parallel connect (+ IPv6 AAAA fallback for cellular NAT64)
    let fallback_host = resolved_host.as_ref().map(|(h, _)| h.as_str());
    let fallback_port = resolved_host
        .as_ref()
        .map(|(_, p)| *p)
        .or_else(|| targets.first().map(|a| a.port()))
        .unwrap_or(443);
    let Some((remote, targets)) =
        connect_with_ipv6_fallback(targets, fallback_host, fallback_port, &resolver).await
    else {
        let _ = client
            .write_all(&[0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
            .await;
        return Err("Upstream connect failed".into());
    };

    // 4. Reply success
    client
        .write_all(&[0x05, 0x00, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
        .await
        .map_err(|e| e.to_string())?;

    // 5. Pure-Rust user-space TLS split / OOB + ByeDPI `--auto=torst` retry + 128 KiB tunnel
    relay_with_optional_dpi(client, remote, resolver.dpi_mode(), &[], &targets, "SOCKS5").await
}

/// Finds the exact `(start, end)` byte span of the SNI hostname inside a TLS ClientHello
/// extension (type 0x0000), supporting large Post-Quantum TLS 1.3 ClientHellos cleanly.
fn find_tls_sni_span(pkt: &[u8]) -> Option<(usize, usize)> {
    if pkt.len() < 44 || pkt[0] != 0x16 || pkt[5] != 0x01 {
        return None;
    }
    let mut pos = 43usize; // 5 (record) + 4 (handshake) + 2 (ver) + 32 (random)
    let sid_len = *pkt.get(pos)? as usize;
    pos += 1 + sid_len;
    let cs_len = u16::from_be_bytes([*pkt.get(pos)?, *pkt.get(pos + 1)?]) as usize;
    pos += 2 + cs_len;
    let comp_len = *pkt.get(pos)? as usize;
    pos += 1 + comp_len;
    let ext_total = u16::from_be_bytes([*pkt.get(pos)?, *pkt.get(pos + 1)?]) as usize;
    pos += 2;
    let ext_end = (pos + ext_total).min(pkt.len());
    while pos + 4 <= ext_end {
        let etype = u16::from_be_bytes([pkt[pos], pkt[pos + 1]]);
        let elen = u16::from_be_bytes([pkt[pos + 2], pkt[pos + 3]]) as usize;
        pos += 4;
        if etype == 0x0000 && pos + 5 < ext_end {
            let name_start = pos + 5;
            let name_len = u16::from_be_bytes([pkt[pos + 3], pkt[pos + 4]]) as usize;
            if name_len >= 4 && name_start + name_len <= ext_end {
                return Some((name_start, name_start + name_len));
            }
        }
        pos += elen;
    }
    None
}

/// Finds the byte midpoint inside the TLS ClientHello SNI hostname extension (type 0x0000).
#[allow(dead_code)]
fn find_tls_sni_midpoint(pkt: &[u8]) -> Option<usize> {
    let (start, end) = find_tls_sni_span(pkt)?;
    Some(start + (end - start) / 2)
}

async fn read_port(stream: &mut TcpStream) -> Result<u16, String> {
    let mut p = [0u8; 2];
    stream.read_exact(&mut p).await.map_err(|e| e.to_string())?;
    Ok(u16::from_be_bytes(p))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    #[test]
    fn parses_connect_host_port_variants() {
        assert_eq!(
            parse_connect_host_port("www.youtube.com:443"),
            Some(("www.youtube.com".into(), 443))
        );
        assert_eq!(
            parse_connect_host_port("example.com"),
            Some(("example.com".into(), 443))
        );
        assert_eq!(
            parse_connect_host_port("[2606:4700:4700::1111]:443"),
            Some(("2606:4700:4700::1111".into(), 443))
        );
    }

    #[test]
    fn dual_protocol_proxy_supports_http_connect_and_plain_http() {
        // Local upstream echo/HTTP server on 127.0.0.1:0
        let upstream = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let up_port = upstream.local_addr().unwrap().port();
        std::thread::spawn(move || {
            // 1. Handle CONNECT echo
            if let Ok((mut s, _)) = upstream.accept() {
                let mut b = [0u8; 64];
                if let Ok(n) = s.read(&mut b) {
                    let _ = s.write_all(&b[..n]);
                }
            }
            // 2. Handle plain HTTP GET
            if let Ok((mut s, _)) = upstream.accept() {
                let mut b = [0u8; 512];
                let _ = s.read(&mut b);
                let _ = s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nNOCT");
            }
        });

        let proxy = LocalDohProxy::start(DohProvider::Disabled).unwrap();
        assert!(proxy.http_proxy_uri().starts_with("http://127.0.0.1:"));

        // Test 1: HTTP CONNECT tunnel on the exact same port as SOCKS5
        let mut c1 = std::net::TcpStream::connect(("127.0.0.1", proxy.port)).unwrap();
        c1.set_read_timeout(Some(std::time::Duration::from_secs(3)))
            .unwrap();
        write!(
            c1,
            "CONNECT 127.0.0.1:{up_port} HTTP/1.1\r\nHost: 127.0.0.1:{up_port}\r\n\r\n"
        )
        .unwrap();
        let mut hdr = [0u8; 128];
        let n = c1.read(&mut hdr).unwrap();
        let resp = String::from_utf8_lossy(&hdr[..n]);
        assert!(resp.starts_with("HTTP/1.1 200 Connection Established"), "{resp}");
        c1.write_all(b"HELLO-DPI").unwrap();
        let mut echo = [0u8; 9];
        c1.read_exact(&mut echo).unwrap();
        assert_eq!(&echo, b"HELLO-DPI");
        drop(c1);

        // Test 2: Plain HTTP proxy GET on the same port
        let mut c2 = std::net::TcpStream::connect(("127.0.0.1", proxy.port)).unwrap();
        c2.set_read_timeout(Some(std::time::Duration::from_secs(3)))
            .unwrap();
        write!(
            c2,
            "GET http://127.0.0.1:{up_port}/hello HTTP/1.1\r\nHost: 127.0.0.1:{up_port}\r\nProxy-Connection: keep-alive\r\n\r\n"
        )
        .unwrap();
        let mut out = String::new();
        let _ = c2.read_to_string(&mut out);
        assert!(out.ends_with("NOCT"), "unexpected http proxy response: {out}");
    }

    fn build_synthetic_tls_client_hello(sni: &str, leading_pq_padding: usize) -> Vec<u8> {
        let mut body = Vec::new();
        // ClientVersion TLS 1.2 (0x0303) + 32-byte Random
        body.extend_from_slice(&[0x03, 0x03]);
        body.extend_from_slice(&[0xAB; 32]);
        // Session ID (32 bytes)
        body.push(32);
        body.extend_from_slice(&[0xCD; 32]);
        // Cipher Suites (2 suites = 4 bytes)
        body.extend_from_slice(&4u16.to_be_bytes());
        body.extend_from_slice(&[0x13, 0x01, 0x13, 0x02]);
        // Compression methods (1 byte: null)
        body.extend_from_slice(&[0x01, 0x00]);

        // Extensions
        let mut exts = Vec::new();
        if leading_pq_padding > 0 {
            // Simulate large PQ X25519MLKEM768 key_share (0x0033) appearing before SNI
            exts.extend_from_slice(&0x0033u16.to_be_bytes());
            exts.extend_from_slice(&(leading_pq_padding as u16).to_be_bytes());
            exts.extend(std::iter::repeat_n(0x42u8, leading_pq_padding));
        }

        // SNI extension (0x0000)
        let host = sni.as_bytes();
        let sni_list_len = (1 + 2 + host.len()) as u16;
        let sni_ext_len = 2 + sni_list_len;
        exts.extend_from_slice(&0x0000u16.to_be_bytes());
        exts.extend_from_slice(&sni_ext_len.to_be_bytes());
        exts.extend_from_slice(&sni_list_len.to_be_bytes());
        exts.push(0x00); // host_name
        exts.extend_from_slice(&(host.len() as u16).to_be_bytes());
        exts.extend_from_slice(host);

        body.extend_from_slice(&(exts.len() as u16).to_be_bytes());
        body.extend_from_slice(&exts);

        // Handshake header: ClientHello (0x01) + 24-bit length
        let mut hs = Vec::with_capacity(4 + body.len());
        hs.push(0x01);
        let blen = body.len();
        hs.push(((blen >> 16) & 0xFF) as u8);
        hs.push(((blen >> 8) & 0xFF) as u8);
        hs.push((blen & 0xFF) as u8);
        hs.extend_from_slice(&body);

        // TLS record header: Handshake (0x16), TLS 1.0 record version (0x03 0x01), length
        let mut pkt = Vec::with_capacity(5 + hs.len());
        pkt.extend_from_slice(&[0x16, 0x03, 0x01]);
        pkt.extend_from_slice(&(hs.len() as u16).to_be_bytes());
        pkt.extend_from_slice(&hs);
        pkt
    }

    #[test]
    fn fragments_tls_client_hello_into_valid_records_across_sni() {
        let sni = "discord.com";
        let pkt = build_synthetic_tls_client_hello(sni, 1216);
        assert!(pkt.len() > 1300);

        let sni_pos = pkt
            .windows(sni.len())
            .position(|w| w == sni.as_bytes())
            .expect("SNI should exist in original ClientHello");
        let mid = find_tls_sni_midpoint(&pkt).expect("should locate SNI midpoint");
        assert!(
            mid > sni_pos && mid < sni_pos + sni.len(),
            "midpoint {mid} must land strictly inside SNI range {}..{}",
            sni_pos,
            sni_pos + sni.len()
        );

        // Test both DnsRedir (2 records) and Superonline (3 records)
        for (splits, expected_count) in [(&[mid][..], 2usize), (&[7, mid][..], 3usize)] {
            let records = build_tls_fragmented_records(&pkt, splits)
                .expect("should fragment valid TLS ClientHello");
            assert_eq!(records.len(), expected_count);

            let mut reassembled_payload = Vec::new();
            let mut wire_bytes = Vec::new();
            for rec in &records {
                assert!(rec.len() > 5);
                assert_eq!(&rec[..3], &[0x16, 0x03, 0x01]);
                let declared_len = u16::from_be_bytes([rec[3], rec[4]]) as usize;
                assert_eq!(declared_len, rec.len() - 5);
                reassembled_payload.extend_from_slice(&rec[5..]);
                wire_bytes.extend_from_slice(rec);
            }

            assert_eq!(
                reassembled_payload,
                &pkt[5..],
                "concatenated TLS record payloads must match original ClientHello byte-for-byte"
            );
            assert!(
                !wire_bytes
                    .windows(sni.len())
                    .any(|w| w == sni.as_bytes()),
                "SNI must NOT appear contiguously in serialized wire bytes"
            );
        }
    }

    #[test]
    fn computes_pure_tcp_dpi_splits_strictly_inside_sni() {
        let sni = "example.org";
        let pkt = build_synthetic_tls_client_hello(sni, 1216);
        let sni_pos = pkt
            .windows(sni.len())
            .position(|w| w == sni.as_bytes())
            .expect("SNI should exist in original ClientHello");

        let small_pkt = build_synthetic_tls_client_hello(sni, 64);
        let small_sni_pos = small_pkt
            .windows(sni.len())
            .position(|w| w == sni.as_bytes())
            .expect("SNI should exist in small ClientHello");
        assert_eq!(
            compute_tcp_dpi_split_points(&small_pkt, NetworkDpiMode::DnsRedir),
            vec![3, small_sni_pos + 3]
        );
        assert_eq!(
            compute_tcp_dpi_split_points(&small_pkt, NetworkDpiMode::Superonline),
            vec![3, small_sni_pos + 3]
        );
        assert_eq!(
            compute_tcp_dpi_split_points(&small_pkt, NetworkDpiMode::SuperonlineDisorder),
            vec![small_sni_pos + 3]
        );

        // Large Post-Quantum TLS 1.3 ClientHello (>900 bytes, e.g. Android Chromium X25519MLKEM768)
        // splits BOTH at byte 3 and right inside the SNI hostname (`sni+3`, matching `byedpictl`)!
        let dns_redir = compute_tcp_dpi_split_points(&pkt, NetworkDpiMode::DnsRedir);
        assert_eq!(dns_redir.len(), 2);
        assert_eq!(dns_redir[0], 3);
        assert!(dns_redir[1] > sni_pos && dns_redir[1] < sni_pos + sni.len());

        let superonline = compute_tcp_dpi_split_points(&pkt, NetworkDpiMode::Superonline);
        assert_eq!(superonline.len(), 2);
        assert_eq!(superonline[0], 3);
        assert!(superonline[1] > sni_pos && superonline[1] < sni_pos + sni.len());

        // Reassembling TCP segments must produce the EXACT original single-record ClientHello!
        let mut reassembled = Vec::new();
        let mut start = 0;
        for pt in superonline {
            let seg = &pkt[start..pt];
            assert!(!seg.windows(sni.len()).any(|w| w == sni.as_bytes()));
            reassembled.extend_from_slice(seg);
            start = pt;
        }
        let tail = &pkt[start..];
        assert!(!tail.windows(sni.len()).any(|w| w == sni.as_bytes()));
        reassembled.extend_from_slice(tail);
        assert_eq!(reassembled, pkt);
    }

    #[test]
    fn splits_plain_http_requests_after_host_header() {
        let req = b"GET / HTTP/1.1\r\nhOsT: discord.com\r\nConnection: close\r\n\r\n";
        let split = find_http_host_split(req).expect("should find Host header");
        assert_eq!(&req[..split], b"GET / HTTP/1.1\r\nhOsT: ");
        assert!(req[split..].starts_with(b"discord.com"));
    }

    #[test]
    fn blocks_dns_rebinding_private_and_loopback_ips() {
        // Explicit local hosts and literal IPs are recognized
        for local in [
            "localhost",
            "dev.localhost",
            "printer.local",
            "router.lan",
            "nas.home.arpa",
            "127.0.0.1",
            "::1",
            "[::1]",
        ] {
            assert!(is_explicit_local_host(local), "expected local host: {local}");
        }
        assert!(!is_explicit_local_host("attacker.example"));
        assert!(!is_explicit_local_host("rebind.evil.test"));

        // Non-global IPv4 and IPv6 addresses must be rejected
        for non_global in [
            "127.0.0.1",
            "127.255.255.254",
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.254",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "100.127.255.254",
            "224.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fe80::1",
            "fc00::1",
            "fd12:3456:789a::1",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.5",
            "::ffff:192.168.0.1",
            "::ffff:169.254.169.254",
            "::ffff:100.64.1.1",
        ] {
            let ip: IpAddr = non_global.parse().unwrap();
            assert!(
                !is_globally_routable_ip(ip),
                "expected non-global IP to be rejected: {non_global}"
            );
        }

        // Public global IPs must be allowed
        for global in [
            "1.1.1.1",
            "93.184.216.34",
            "2606:4700:4700::1111",
            "::ffff:93.184.216.34",
        ] {
            let ip: IpAddr = global.parse().unwrap();
            assert!(
                is_globally_routable_ip(ip),
                "expected global IP to be allowed: {global}"
            );
        }

        // Public hostname resolving solely to private/loopback IPs -> DNS rebinding blocked
        let rebind = filter_resolved_ips(
            "rebind.evil.test",
            vec![
                IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1)),
                IpAddr::V4(Ipv4Addr::new(192, 168, 1, 1)),
                "::ffff:169.254.169.254".parse().unwrap(),
            ],
        );
        assert_eq!(
            rebind,
            Err(ResolveError::BlockedCname(
                "dns_rebinding:rebind.evil.test".into()
            ))
        );

        // Mixed public + private IPs -> private stripped, public kept
        let mixed = filter_resolved_ips(
            "dual.example.com",
            vec![
                IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1)),
                IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34)),
            ],
        )
        .unwrap();
        assert_eq!(mixed, vec![IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34))]);

        // Explicit local host resolving to loopback is permitted
        let local_ok = filter_resolved_ips(
            "localhost",
            vec![IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1))],
        )
        .unwrap();
        assert_eq!(local_ok, vec![IpAddr::V4(Ipv4Addr::new(127, 0, 0, 1))]);
    }

    #[test]
    fn rejects_crlf_in_http_proxy_components() {
        assert!(validate_http_proxy_components(
            "GET",
            "/index.html?a=1",
            "HTTP/1.1",
            "example.com"
        ));
        // CRLF / LF / CR / NUL / control chars rejected in every component
        assert!(!validate_http_proxy_components(
            "GET\r\nX-Injected: 1",
            "/",
            "HTTP/1.1",
            "example.com"
        ));
        assert!(!validate_http_proxy_components(
            "GET",
            "/ok\r\nHost: evil.com",
            "HTTP/1.1",
            "example.com"
        ));
        assert!(!validate_http_proxy_components(
            "GET",
            "/ok\x00null",
            "HTTP/1.1",
            "example.com"
        ));
        assert!(!validate_http_proxy_components(
            "GET",
            "/",
            "HTTP/1.1\r\nX-Smuggle: 1",
            "example.com"
        ));
        assert!(!validate_http_proxy_components(
            "GET",
            "/",
            "HTTP/1.1",
            "example.com\r\nX-Header: bad"
        ));
        assert!(!validate_http_proxy_components(
            "GET",
            "/",
            "HTTP/1.1",
            "example.com\x07"
        ));

        // Live HTTP proxy rejects smuggled bare-LF / control-char request with 400 Bad Request
        let proxy = LocalDohProxy::start(DohProvider::Disabled).unwrap();
        let mut client = std::net::TcpStream::connect(("127.0.0.1", proxy.port)).unwrap();
        client
            .set_read_timeout(Some(std::time::Duration::from_secs(3)))
            .unwrap();
        client
            .write_all(b"GET http://127.0.0.1:80/ok HTTP/1.1\nX-Smuggled: 1\r\nHost: 127.0.0.1\r\n\r\n")
            .unwrap();
        let mut resp = [0u8; 128];
        let n = client.read(&mut resp).unwrap();
        let text = String::from_utf8_lossy(&resp[..n]);
        assert!(
            text.starts_with("HTTP/1.1 400 Bad Request"),
            "expected 400 Bad Request, got: {text}"
        );
    }

    #[test]
    fn fallback_dpi_never_escalates_clean_modes_into_corrupting_oob() {
        assert_eq!(
            fallback_dpi_mode(NetworkDpiMode::TurkTelekom),
            NetworkDpiMode::Superonline
        );
        assert_eq!(
            fallback_dpi_mode(NetworkDpiMode::Superonline),
            NetworkDpiMode::TurkTelekom
        );
        assert_eq!(
            fallback_dpi_mode(NetworkDpiMode::DnsRedir),
            NetworkDpiMode::TurkTelekom
        );
        assert_eq!(
            fallback_dpi_mode(NetworkDpiMode::SuperonlineDisorder),
            NetworkDpiMode::TurkTelekom
        );
        assert_eq!(
            fallback_dpi_mode(NetworkDpiMode::SuperonlineOob),
            NetworkDpiMode::TurkTelekom
        );
    }

    #[test]
    fn builds_https_307_upgrade_for_public_http_and_skips_local_hosts() {
        let req = b"GET /a/0NTWmsG5 HTTP/1.1\r\nHost: bunkr.cr\r\nUser-Agent: test\r\n\r\n";
        let resp = String::from_utf8(build_https_upgrade_redirect(req).unwrap()).unwrap();
        assert!(resp.starts_with("HTTP/1.1 307 Temporary Redirect\r\n"));
        assert!(resp.contains("Location: https://bunkr.cr/a/0NTWmsG5\r\n"));

        let lan = b"GET / HTTP/1.1\r\nHost: 192.168.1.1\r\n\r\n";
        assert!(build_https_upgrade_redirect(lan).is_none());
        let local = b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n";
        assert!(build_https_upgrade_redirect(local).is_none());
        let custom_port = b"GET / HTTP/1.1\r\nHost: example.com:8080\r\n\r\n";
        assert!(build_https_upgrade_redirect(custom_port).is_none());
    }

    #[test]
    fn validates_tls_server_hello_and_rejects_dpi_garbage() {
        assert!(is_valid_tls_server_response(&[0x16, 0x03, 0x03, 0x00, 0x45, 0x02]));
        assert!(!is_valid_tls_server_response(&[0x15, 0x03, 0x03, 0x00, 0x02, 0x02, 0x46]));
        assert!(!is_valid_tls_server_response(b"HTTP/1.1 302 Found\r\nLocation: http://blocked\r\n"));
        assert!(!is_valid_tls_server_response(&[0x16, 0x03, 0x03]));
        assert!(!is_valid_tls_server_response(b""));
    }

    #[test]
    fn downgrades_oob_to_clean_tcp_for_ddos_guard_and_antibot_hosts() {
        assert!(is_oob_incompatible_antibot_host("simpcity.cr"));
        assert!(is_oob_incompatible_antibot_host("www.simpcity.cr"));
        assert!(is_tls_record_split_incompatible("simpcity.cr"));
        assert!(!is_unsplit_verification_host("simpcity.cr"));
        assert!(is_unsplit_verification_host("check.ddos-guard.net"));
        assert!(is_unsplit_verification_host("challenges.cloudflare.com"));
        assert!(is_unsplit_verification_host("newassets.hcaptcha.com"));
        assert!(!is_oob_incompatible_antibot_host("tnaflix.com"));
        assert!(!is_tls_record_split_incompatible("tnaflix.com"));
        assert!(!is_oob_incompatible_antibot_host("youtube.com"));
    }

    #[test]
    fn rootless_tcp_disorder_preserves_payload_and_restores_ttl() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let payload = build_synthetic_tls_client_hello("simpcity.cr", 64);
            let expected = payload.clone();
            let srv = tokio::spawn(async move {
                let (mut s, _) = listener.accept().await.unwrap();
                let mut got = Vec::new();
                s.read_to_end(&mut got).await.unwrap();
                assert_eq!(got, expected);
            });
            let mut client = TcpStream::connect(addr).await.unwrap();
            let orig_ttl = client.ttl().unwrap_or(64);
            write_tcp_disorder(&mut client, &payload, 2).await.unwrap();
            assert_eq!(client.ttl().unwrap_or(64), orig_ttl.max(32));
            client.shutdown().await.unwrap();
            srv.await.unwrap();
        });
    }

    #[test]
    fn sort_targets_ipv4_first_and_pin_retry_targets_preserve_family() {
        let v6_a: SocketAddr = "[2606:4700:4700::1111]:443".parse().unwrap();
        let v6_b: SocketAddr = "[2606:4700:4700::1001]:443".parse().unwrap();
        let v4_a: SocketAddr = "104.21.10.1:443".parse().unwrap();
        let v4_b: SocketAddr = "172.67.10.2:443".parse().unwrap();

        let mut addrs = vec![v6_a, v4_a, v6_b, v4_b];
        sort_targets_ipv4_first(&mut addrs);
        assert_eq!(addrs, vec![v4_a, v4_b, v6_a, v6_b]);

        // Pinning to an IPv4 working target keeps v4_b first, then other IPv4s, and strips IPv6
        assert_eq!(pin_retry_targets(Some(v4_b), &addrs), vec![v4_b, v4_a]);
        // Pinning to an IPv6 working target strips IPv4
        assert_eq!(pin_retry_targets(Some(v6_b), &addrs), vec![v6_b, v6_a]);
        assert_eq!(pin_retry_targets(None, &addrs), addrs);
    }

    #[tokio::test]
    async fn ipv4_first_family_phase_prevents_cross_family_race_and_falls_back_cleanly() {
        // Bounded IPv4 phase timeout stays within 1500..=1800 ms
        assert!(
            IPV4_PHASE_TIMEOUT >= Duration::from_millis(1500)
                && IPV4_PHASE_TIMEOUT <= Duration::from_millis(1800)
        );

        let v4_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let v4_addr = v4_listener.local_addr().unwrap();

        let Ok(v6_listener) = TcpListener::bind("[::1]:0").await else {
            // Skip IPv6 loopback assertion only if kernel disables ::1 in this container
            let stream = connect_happy_eyeballs(vec![v4_addr]).await.unwrap();
            assert_eq!(stream.peer_addr().unwrap(), v4_addr);
            return;
        };
        let v6_addr = v6_listener.local_addr().unwrap();

        // Even when IPv6 appears first in targets, strict IPv4-first phase connects to IPv4
        let s1 = connect_happy_eyeballs(vec![v6_addr, v4_addr])
            .await
            .expect("should connect via IPv4 first");
        assert!(s1.peer_addr().unwrap().is_ipv4());
        drop(s1);

        // Find a closed IPv4 port so IPv4 fails quickly, then verify clean fallback to IPv6
        let closed_v4 = {
            let tmp = TcpListener::bind("127.0.0.1:0").await.unwrap();
            tmp.local_addr().unwrap()
        };
        let s2 = connect_happy_eyeballs(vec![closed_v4, v6_addr])
            .await
            .expect("should fall back to IPv6 when all IPv4 targets fail");
        assert!(s2.peer_addr().unwrap().is_ipv6());
        drop(s2);

        // IPv6-only target list connects with zero IPv4 stall
        let s3 = connect_happy_eyeballs(vec![v6_addr])
            .await
            .expect("should connect directly to IPv6 when no IPv4 targets exist");
        assert!(s3.peer_addr().unwrap().is_ipv6());
    }

    #[tokio::test]
    async fn dns_fallback_policy_uses_os_for_disabled_and_never_falls_back_for_doh() {
        // 1. DohProvider::Disabled uses OS lookup_host with IPv4-first ordering (even if dpi_mode != Off)
        let disabled = DohResolver::new(DohProvider::Disabled);
        disabled.set_dpi_mode(NetworkDpiMode::TurkTelekom);
        let os_addrs = resolve_target_host("localhost", 8443, &disabled, "TEST")
            .await
            .expect("Disabled provider must use OS DNS");
        assert!(!os_addrs.is_empty());
        assert!(os_addrs[0].is_ipv4(), "expected IPv4 first: {os_addrs:?}");

        // 2. Non-Disabled DoH provider must NEVER silently fall back to OS DNS when DoH fails,
        //    even for a trivially OS-resolvable hostname like "localhost".
        let dead_port = {
            let tmp = TcpListener::bind("127.0.0.1:0").await.unwrap();
            tmp.local_addr().unwrap().port()
        };
        let doh_active = DohResolver::new(DohProvider::Custom(format!(
            "http://127.0.0.1:{dead_port}/dns-query"
        )));
        let err = resolve_target_host("localhost", 8443, &doh_active, "TEST")
            .await
            .expect_err("active DoH provider must never fall back to OS DNS");
        assert!(matches!(err, ResolveError::Failed(_)), "got {err:?}");
    }

    #[tokio::test]
    async fn turk_telekom_stage1_uses_non_coalescing_split1_with_normal_ttl() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let payload = build_synthetic_tls_client_hello("simpcity.cr", 64);
        let expected = payload.clone();

        let srv = tokio::spawn(async move {
            let (mut s, _) = listener.accept().await.unwrap();
            let mut got = Vec::new();
            s.read_to_end(&mut got).await.unwrap();
            assert_eq!(got, expected);
        });

        let mut client = TcpStream::connect(addr).await.unwrap();
        let orig_ttl = client.ttl().unwrap_or(64);
        let t0 = Instant::now();
        write_first_packet_with_dpi(&mut client, &payload, NetworkDpiMode::TurkTelekom)
            .await
            .unwrap();
        let elapsed = t0.elapsed();
        assert!(
            elapsed >= Duration::from_millis(2),
            "TurkTelekom --split=1 must enforce >=2ms non-coalescing delay, elapsed={elapsed:?}"
        );
        assert_eq!(
            client.ttl().unwrap_or(64),
            orig_ttl,
            "TurkTelekom Stage 1 --split=1 must keep normal TTL (not TTL=3)"
        );
        client.shutdown().await.unwrap();
        srv.await.unwrap();
    }

    #[tokio::test]
    async fn turk_telekom_auto_torst_stages_and_ddos_guard_skip_behave_cleanly() {
        clear_adaptive_dpi_cache();

        // Case A: DDoS-Guard host (`simpcity.cr`) — Stage 0 fails (DPI HTTP 302),
        // Stage 1 succeeds with non-coalescing `--split=1` (TTL=64) and caches Mode(TurkTelekom).
        {
            let upstream = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let up_addr = upstream.local_addr().unwrap();
            let hello = build_synthetic_tls_client_hello("simpcity.cr", 64);
            let expected = hello.clone();
            let srv = tokio::spawn(async move {
                // Attempt 0 (Stage 0 unsplit TLS): simulate ISP DPI HTTP redirect
                let (mut s0, _) = upstream.accept().await.unwrap();
                let mut b0 = [0u8; 1024];
                let _ = s0.read(&mut b0).await;
                let _ = s0.write_all(b"HTTP/1.1 302 Found\r\nLocation: http://blocked\r\n\r\n").await;
                drop(s0);

                // Attempt 1 (Stage 1 non-coalescing --split=1): wait for full ClientHello & return valid ServerHello
                let (mut s1, _) = upstream.accept().await.unwrap();
                let mut got = vec![0u8; expected.len()];
                s1.read_exact(&mut got).await.unwrap();
                assert_eq!(got, expected);
                let _ = s1.write_all(&[0x16, 0x03, 0x03, 0x00, 0x04, 0x02, 0x00, 0x00, 0x00]).await;
                let _ = s1.shutdown().await;
            });

            let client_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let client_addr = client_listener.local_addr().unwrap();
            let client_task = tokio::spawn(async move {
                let mut c = TcpStream::connect(client_addr).await.unwrap();
                c.write_all(&hello).await.unwrap();
                let mut resp = [0u8; 64];
                let n = c.read(&mut resp).await.unwrap();
                assert!(is_valid_tls_server_response(&resp[..n]));
            });

            let (client_sock, _) = client_listener.accept().await.unwrap();
            let remote_sock = TcpStream::connect(up_addr).await.unwrap();
            relay_with_optional_dpi(
                client_sock,
                remote_sock,
                NetworkDpiMode::TurkTelekom,
                &[],
                &[up_addr],
                "TEST-TT-A",
            )
            .await
            .unwrap();

            client_task.await.unwrap();
            srv.await.unwrap();
            assert_eq!(
                adaptive_dpi_get("simpcity.cr"),
                Some(AdaptiveTlsStrategy::Mode(NetworkDpiMode::TurkTelekom))
            );
        }

        // Case B: `simpcity.cr` when Stage 0 AND Stage 1 both fail -> MUST skip Disorder1 (TTL=3)
        // and TlsRecordSplit, landing on Split1Sni (total 3 connections: Stage 0, Stage 1, Split1Sni).
        clear_adaptive_dpi_cache();
        {
            let upstream = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let up_addr = upstream.local_addr().unwrap();
            let hello = build_synthetic_tls_client_hello("simpcity.cr", 64);
            let expected = hello.clone();
            let srv = tokio::spawn(async move {
                for _attempt in 0..2 {
                    let (mut s, _) = upstream.accept().await.unwrap();
                    let mut b = [0u8; 1024];
                    let _ = s.read(&mut b).await;
                    let _ = s.write_all(&[0x15, 0x03, 0x03, 0x00, 0x02, 0x02, 0x28]).await;
                }
                // Attempt 2 must be Split1Sni (Disorder1 was skipped!)
                let (mut s2, _) = upstream.accept().await.unwrap();
                let mut got = vec![0u8; expected.len()];
                s2.read_exact(&mut got).await.unwrap();
                assert_eq!(got, expected);
                let _ = s2
                    .write_all(&[0x16, 0x03, 0x03, 0x00, 0x04, 0x02, 0x00, 0x00, 0x00])
                    .await;
                let _ = s2.shutdown().await;
            });

            let client_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let client_addr = client_listener.local_addr().unwrap();
            let client_task = tokio::spawn(async move {
                let mut c = TcpStream::connect(client_addr).await.unwrap();
                c.write_all(&hello).await.unwrap();
                let mut resp = [0u8; 64];
                let n = c.read(&mut resp).await.unwrap();
                assert!(is_valid_tls_server_response(&resp[..n]));
            });

            let (client_sock, _) = client_listener.accept().await.unwrap();
            let remote_sock = TcpStream::connect(up_addr).await.unwrap();
            relay_with_optional_dpi(
                client_sock,
                remote_sock,
                NetworkDpiMode::TurkTelekom,
                &[],
                &[up_addr],
                "TEST-TT-B",
            )
            .await
            .unwrap();

            client_task.await.unwrap();
            srv.await.unwrap();
            assert_eq!(
                adaptive_dpi_get("simpcity.cr"),
                Some(AdaptiveTlsStrategy::Split1Sni)
            );
        }

        // Case C: Normal non-antibot host (`blocked.example.org`) when Stage 0 & Stage 1 fail ->
        // falls back to Disorder1 (`write_tcp_disorder(..., 1)` with TTL=3) and caches Disorder1!
        clear_adaptive_dpi_cache();
        {
            let upstream = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let up_addr = upstream.local_addr().unwrap();
            let hello = build_synthetic_tls_client_hello("blocked.example.org", 64);
            let expected = hello.clone();
            let srv = tokio::spawn(async move {
                for _attempt in 0..2 {
                    let (mut s, _) = upstream.accept().await.unwrap();
                    let mut b = [0u8; 1024];
                    let _ = s.read(&mut b).await;
                    let _ = s.write_all(&[0x15, 0x03, 0x03, 0x00, 0x02, 0x02, 0x28]).await;
                }
                let (mut s2, _) = upstream.accept().await.unwrap();
                let mut got = vec![0u8; expected.len()];
                s2.read_exact(&mut got).await.unwrap();
                assert_eq!(got, expected);
                let _ = s2
                    .write_all(&[0x16, 0x03, 0x03, 0x00, 0x04, 0x02, 0x00, 0x00, 0x00])
                    .await;
                let _ = s2.shutdown().await;
            });

            let client_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let client_addr = client_listener.local_addr().unwrap();
            let client_task = tokio::spawn(async move {
                let mut c = TcpStream::connect(client_addr).await.unwrap();
                c.write_all(&hello).await.unwrap();
                let mut resp = [0u8; 64];
                let n = c.read(&mut resp).await.unwrap();
                assert!(is_valid_tls_server_response(&resp[..n]));
            });

            let (client_sock, _) = client_listener.accept().await.unwrap();
            let remote_sock = TcpStream::connect(up_addr).await.unwrap();
            relay_with_optional_dpi(
                client_sock,
                remote_sock,
                NetworkDpiMode::TurkTelekom,
                &[],
                &[up_addr],
                "TEST-TT-C",
            )
            .await
            .unwrap();

            client_task.await.unwrap();
            srv.await.unwrap();
            assert_eq!(
                adaptive_dpi_get("blocked.example.org"),
                Some(AdaptiveTlsStrategy::Disorder1)
            );
        }

        clear_adaptive_dpi_cache();
    }
}
