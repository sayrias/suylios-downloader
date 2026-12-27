use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::sync::atomic::{AtomicU16, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use reqwest::Client;
use tokio::sync::watch;

use crate::{DohProvider, NetworkDpiMode};

/// Result of a DNS-over-HTTPS (RFC 8484) lookup, including full CNAME chain for CNAME uncloaking.
#[derive(Debug, Clone)]
pub struct DnsResolution {
    pub ips: Vec<IpAddr>,
    pub cnames: Vec<String>,
    pub ttl_secs: u32,
}

#[derive(Clone)]
struct CachedEntry {
    resolution: DnsResolution,
    expires_at: Instant,
}

/// Optional callback invoked before DoH resolution to block ad/tracker domains at DNS layer (0 ms).
pub type DomainBlocker = Arc<dyn Fn(&str) -> bool + Send + Sync>;

/// Optional callback invoked whenever a CNAME chain is discovered during DoH lookup
/// (used by Faz 5 adblock engine to block CNAME-cloaked trackers before TCP connects).
pub type CnameBlocker = Arc<dyn Fn(&str, &[String]) -> bool + Send + Sync>;

type SingleflightResult = Result<DnsResolution, String>;
type InFlightMap = HashMap<String, (u64, watch::Sender<Option<SingleflightResult>>)>;

struct InFlightGuard<'a> {
    in_flight: &'a Mutex<InFlightMap>,
    key: String,
    id: u64,
    tx: Option<watch::Sender<Option<SingleflightResult>>>,
}

impl<'a> InFlightGuard<'a> {
    fn complete(mut self, res: &SingleflightResult) {
        {
            let mut map = self.in_flight.lock().unwrap_or_else(|e| e.into_inner());
            if map.get(&self.key).is_some_and(|(id, _)| *id == self.id) {
                map.remove(&self.key);
            }
        }
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(Some(res.clone()));
        }
    }
}

impl Drop for InFlightGuard<'_> {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let mut map = self.in_flight.lock().unwrap_or_else(|e| e.into_inner());
            if map.get(&self.key).is_some_and(|(id, _)| *id == self.id) {
                map.remove(&self.key);
            }
            drop(map);
            drop(tx);
        }
    }
}

/// Pure-Rust RFC 8484 DNS-over-HTTPS resolver with HTTP/2 pooling, in-flight query coalescing
/// (singleflight), TTL cache, automatic secondary DoH failover, and CNAME chain inspection.
pub struct DohResolver {
    client: Client,
    provider: RwLock<DohProvider>,
    dpi_mode: RwLock<NetworkDpiMode>,
    /// Index of the sticky fastest healthy DoH endpoint for the current provider (avoids
    /// per-query Anycast PoP flapping while instantly failing over on stalls).
    preferred_ep_idx: AtomicUsize,
    cache: RwLock<HashMap<String, CachedEntry>>,
    in_flight: Mutex<InFlightMap>,
    in_flight_seq: AtomicU64,
    domain_blocker: RwLock<Option<DomainBlocker>>,
    cname_blocker: RwLock<Option<CnameBlocker>>,
}

impl DohResolver {
    pub fn new(provider: DohProvider) -> Self {
        let client = Client::builder()
            .no_proxy()
            .timeout(Duration::from_millis(2800))
            .connect_timeout(Duration::from_millis(1800))
            .tcp_nodelay(true)
            .http2_keep_alive_interval(Duration::from_secs(25))
            .http2_keep_alive_while_idle(true)
            .pool_max_idle_per_host(16)
            .pool_idle_timeout(Duration::from_secs(120))
            .build()
            .expect("reqwest rustls client");
        Self {
            client,
            provider: RwLock::new(provider),
            dpi_mode: RwLock::new(NetworkDpiMode::Off),
            preferred_ep_idx: AtomicUsize::new(0),
            cache: RwLock::new(HashMap::new()),
            in_flight: Mutex::new(HashMap::new()),
            in_flight_seq: AtomicU64::new(1),
            domain_blocker: RwLock::new(None),
            cname_blocker: RwLock::new(None),
        }
    }

    pub fn set_dpi_mode(&self, mode: NetworkDpiMode) {
        if let Ok(mut m) = self.dpi_mode.write() {
            *m = mode;
        }
    }

    pub fn dpi_mode(&self) -> NetworkDpiMode {
        self.dpi_mode
            .read()
            .map(|m| *m)
            .unwrap_or(NetworkDpiMode::Off)
    }

    pub fn set_domain_blocker(&self, blocker: Option<DomainBlocker>) {
        if let Ok(mut b) = self.domain_blocker.write() {
            *b = blocker;
        }
    }

    pub fn set_provider(&self, provider: DohProvider) {
        if let Ok(mut p) = self.provider.write() {
            *p = provider;
        }
        self.preferred_ep_idx.store(0, Ordering::Relaxed);
        if let Ok(mut c) = self.cache.write() {
            c.clear();
        }
    }

    pub fn provider(&self) -> DohProvider {
        self.provider
            .read()
            .map(|p| p.clone())
            .unwrap_or(DohProvider::Cloudflare)
    }

    pub fn set_cname_blocker(&self, blocker: Option<CnameBlocker>) {
        if let Ok(mut b) = self.cname_blocker.write() {
            *b = blocker;
        }
    }

    fn is_domain_blocked(&self, key: &str) -> bool {
        self.domain_blocker
            .read()
            .ok()
            .and_then(|g| g.clone())
            .is_some_and(|f| f(key))
    }

    fn is_cname_blocked(&self, key: &str, cnames: &[String]) -> bool {
        !cnames.is_empty()
            && self
                .cname_blocker
                .read()
                .ok()
                .and_then(|g| g.clone())
                .is_some_and(|f| f(key, cnames))
    }

    /// Resolves a hostname via RFC 8484 DoH (`application/dns-message`).
    /// Returns `Err("blocked_cname")` if the domain or CNAME blocker rejects a cloaked tracker.
    pub async fn resolve(&self, host: &str) -> Result<DnsResolution, String> {
        let key = host.trim().trim_end_matches('.').to_ascii_lowercase();
        if let Ok(ip) = key.parse::<IpAddr>() {
            return Ok(DnsResolution {
                ips: vec![ip],
                cnames: Vec::new(),
                ttl_secs: 3600,
            });
        }

        // Fast 0 ms adblock domain filter before DNS lookup
        if self.is_domain_blocked(&key) {
            return Err(format!("blocked_cname:{key}"));
        }

        self.resolve_with_singleflight(&key, &key, || self.resolve_uncached(&key))
            .await
    }

    async fn resolve_with_singleflight<F, Fut>(
        &self,
        sf_key: &str,
        cache_key: &str,
        mut lookup: F,
    ) -> Result<DnsResolution, String>
    where
        F: FnMut() -> Fut,
        Fut: std::future::Future<Output = Result<DnsResolution, String>>,
    {
        loop {
            // Check TTL cache first (~0 ms hit)
            if let Some(hit) = self.lookup_cache(cache_key) {
                return Ok(hit);
            }

            // Cancel-safe, missed-wakeup-free singleflight using `watch::channel` + RAII Drop guard.
            // Waiters subscribe while holding `in_flight` mutex; if the leader is cancelled/aborted,
            // `InFlightGuard::drop` removes the entry and closes `tx` so exactly one waiter
            // promotes to leader without leaking `in_flight` entries or stampeding `lookup()`.
            enum Role<'a> {
                Leader(InFlightGuard<'a>),
                Waiter(watch::Receiver<Option<SingleflightResult>>),
            }

            let role = {
                let mut map = self.in_flight.lock().unwrap_or_else(|e| e.into_inner());
                if let Some((_, tx)) = map.get(sf_key) {
                    Role::Waiter(tx.subscribe())
                } else {
                    let id = self.in_flight_seq.fetch_add(1, Ordering::Relaxed);
                    let (tx, _) = watch::channel(None);
                    map.insert(sf_key.to_string(), (id, tx.clone()));
                    Role::Leader(InFlightGuard {
                        in_flight: &self.in_flight,
                        key: sf_key.to_string(),
                        id,
                        tx: Some(tx),
                    })
                }
            };

            match role {
                Role::Leader(guard) => {
                    let result = lookup().await;
                    guard.complete(&result);
                    return result;
                }
                Role::Waiter(mut rx) => {
                    let mut leader_dropped = false;
                    let wait_res = loop {
                        if let Some(res) = rx.borrow_and_update().clone() {
                            break Some(res);
                        }
                        match tokio::time::timeout(Duration::from_millis(3800), rx.changed()).await
                        {
                            Ok(Ok(())) => continue,
                            Ok(Err(_)) => {
                                leader_dropped = true;
                                break None;
                            }
                            Err(_) => {
                                break Some(Err(format!("DoH singleflight timeout for {sf_key}")));
                            }
                        }
                    };
                    if let Some(res) = wait_res {
                        return res;
                    }
                    if leader_dropped {
                        continue;
                    }
                }
            }
        }
    }

    fn lookup_cache(&self, key: &str) -> Option<DnsResolution> {
        let cache = self.cache.read().ok()?;
        let entry = cache.get(key)?;
        if Instant::now() < entry.expires_at {
            Some(entry.resolution.clone())
        } else {
            None
        }
    }

    fn store_cache(&self, cache_key: &str, domain_key: &str, res: &DnsResolution) {
        // Store in bounded TTL cache (max 1024 entries -> <128 KB RAM).
        // Keep a minimum 300s TTL for anti-DDoS / session-pinned domains (`ddos-guard`, `simpcity`,
        // `challenges.cloudflare.com`, `hcaptcha`) so Anycast PoP edge IPs never flip mid-session!
        let min_ttl = if domain_key.contains("ddos-guard.")
            || domain_key.contains("simpcity.")
            || domain_key == "challenges.cloudflare.com"
            || domain_key.ends_with(".hcaptcha.com")
            || domain_key.ends_with(".recaptcha.net")
        {
            300
        } else {
            60
        };
        let ttl = res.ttl_secs.clamp(min_ttl, 1800) as u64;
        if let Ok(mut cache) = self.cache.write() {
            if cache.len() > 1024 {
                let now = Instant::now();
                cache.retain(|_, v| now < v.expires_at);
                if cache.len() > 1024 {
                    cache.clear();
                }
            }
            cache.insert(
                cache_key.to_string(),
                CachedEntry {
                    resolution: res.clone(),
                    expires_at: Instant::now() + Duration::from_secs(ttl),
                },
            );
        }
    }

    async fn resolve_uncached(&self, key: &str) -> Result<DnsResolution, String> {
        let prov = self.provider();
        if prov == DohProvider::Disabled {
            return Err("DoH disabled".into());
        }
        let dpi_mode = self.dpi_mode();
        let endpoints = doh_failover_endpoints(&prov);
        let allow_udp_redir = matches!(prov, DohProvider::TrDpi | DohProvider::GeneralDpi)
            || dpi_mode != NetworkDpiMode::Off;

        // 1. Sticky primary HTTP/2 RFC 8484 DoH with 320 ms hedged secondary race:
        //    Normal pooled lookups finish in ~20-40 ms with ZERO extra traffic; if the primary
        //    endpoint stalls > 320 ms or errors, the secondary races immediately and promotes!
        let mut last_err = None;
        let mut ok_res: Option<(DnsResolution, Option<String>)> = None;

        if !endpoints.is_empty() {
            let pref = self
                .preferred_ep_idx
                .load(Ordering::Relaxed)
                .min(endpoints.len() - 1);
            let mut order: Vec<usize> = Vec::with_capacity(endpoints.len());
            order.push(pref);
            for i in 0..endpoints.len() {
                if i != pref {
                    order.push(i);
                }
            }

            if order.len() >= 2 {
                let idx0 = order[0];
                let idx1 = order[1];
                let ep0 = endpoints[idx0].as_str();
                let ep1 = endpoints[idx1].as_str();
                let fut0 = self.query_wire(ep0, key, 1);
                tokio::pin!(fut0);

                match tokio::time::timeout(Duration::from_millis(320), &mut fut0).await {
                    Ok(Ok(r)) if !r.ips.is_empty() => {
                        ok_res = Some((r, Some(ep0.to_string())));
                    }
                    Ok(Ok(r)) => {
                        ok_res = Some((r, Some(ep0.to_string())));
                    }
                    Ok(Err(e)) => {
                        last_err = Some(e);
                        // Primary failed fast -> immediately query secondary
                        match self.query_wire(ep1, key, 1).await {
                            Ok(r) if !r.ips.is_empty() => {
                                self.preferred_ep_idx.store(idx1, Ordering::Relaxed);
                                ok_res = Some((r, Some(ep1.to_string())));
                            }
                            Ok(r) => {
                                ok_res = Some((r, Some(ep1.to_string())));
                            }
                            Err(e2) => last_err = Some(e2),
                        }
                    }
                    Err(_) => {
                        // Primary exceeded 320 ms -> fire hedged secondary in parallel!
                        let fut1 = self.query_wire(ep1, key, 1);
                        tokio::pin!(fut1);
                        tokio::select! {
                            r0 = &mut fut0 => {
                                match r0 {
                                    Ok(r) if !r.ips.is_empty() => {
                                        ok_res = Some((r, Some(ep0.to_string())));
                                    }
                                    Ok(r) => ok_res = Some((r, Some(ep0.to_string()))),
                                    Err(e0) => {
                                        last_err = Some(e0);
                                        if let Ok(r1) = fut1.await
                                            && !r1.ips.is_empty()
                                        {
                                            self.preferred_ep_idx.store(idx1, Ordering::Relaxed);
                                            ok_res = Some((r1, Some(ep1.to_string())));
                                        }
                                    }
                                }
                            }
                            r1 = &mut fut1 => {
                                match r1 {
                                    Ok(r) if !r.ips.is_empty() => {
                                        self.preferred_ep_idx.store(idx1, Ordering::Relaxed);
                                        ok_res = Some((r, Some(ep1.to_string())));
                                    }
                                    Ok(r) => ok_res = Some((r, Some(ep1.to_string()))),
                                    Err(e1) => {
                                        last_err = Some(e1);
                                        if let Ok(r0) = fut0.await
                                            && !r0.ips.is_empty()
                                        {
                                            ok_res = Some((r0, Some(ep0.to_string())));
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                // Try remaining backup DoH endpoints if the top 2 both failed
                if ok_res.as_ref().map(|(r, _)| r.ips.is_empty()).unwrap_or(true) {
                    for &idx in order.iter().skip(2) {
                        let ep = &endpoints[idx];
                        match self.query_wire(ep, key, 1).await {
                            Ok(r) if !r.ips.is_empty() => {
                                self.preferred_ep_idx.store(idx, Ordering::Relaxed);
                                ok_res = Some((r, Some(ep.clone())));
                                break;
                            }
                            Ok(r) => {
                                if ok_res.is_none() {
                                    ok_res = Some((r, Some(ep.clone())));
                                }
                            }
                            Err(e) => last_err = Some(e),
                        }
                    }
                }
            } else {
                let ep = &endpoints[0];
                match self.query_wire(ep, key, 1).await {
                    Ok(r) => ok_res = Some((r, Some(ep.clone()))),
                    Err(e) => last_err = Some(e),
                }
            }
        }

        // 2. Alternate-port UDP DNSRedir (`208.67.222.222:5353` ~48ms + `77.88.8.8:1253` ~113ms)
        //    bypasses ISP port-53 DNS hijacking cleanly when HTTPS DoH is blocked or stalled!
        if ok_res.as_ref().map(|(r, _)| r.ips.is_empty()).unwrap_or(true) && allow_udp_redir {
            for udp_srv in ["208.67.222.222:5353", "77.88.8.8:1253"] {
                if let Ok(r) = self.query_udp_dns(udp_srv, key, 1).await
                    && !r.ips.is_empty()
                {
                    ok_res = Some((r, None));
                    break;
                }
            }
        }

        let (mut res, working_endpoint) = match ok_res {
            Some(pair) => pair,
            None => {
                return Err(last_err.unwrap_or_else(|| "All DoH endpoints failed".into()));
            }
        };

        if res.ips.is_empty() {
            let v6_endpoints: Vec<&str> = if let Some(ref ep) = working_endpoint {
                std::iter::once(ep.as_str())
                    .chain(
                        endpoints
                            .iter()
                            .map(String::as_str)
                            .filter(|e| *e != ep.as_str()),
                    )
                    .collect()
            } else {
                endpoints.iter().map(String::as_str).collect()
            };
            for ep in v6_endpoints {
                if let Ok(v6) = self.query_wire(ep, key, 28).await {
                    res.ips.extend(v6.ips);
                    for c in v6.cnames {
                        if !res.cnames.contains(&c) {
                            res.cnames.push(c);
                        }
                    }
                    break;
                }
            }
        }

        if self.is_cname_blocked(key, &res.cnames) {
            return Err(format!("blocked_cname:{key}"));
        }

        if res.ips.is_empty() {
            return Err(format!("No DNS records for {key}"));
        }

        self.store_cache(key, key, &res);

        Ok(res)
    }

    /// Explicit IPv6 (`AAAA`, qtype=28) lookup used as a zero-stall fallback on IPv6-only
    /// cellular networks (NAT64 / 464XLAT on mobile carriers) whenever IPv4 TCP connect fails.
    pub async fn resolve_ipv6(&self, host: &str) -> Result<DnsResolution, String> {
        let key = host.trim().trim_end_matches('.').to_ascii_lowercase();
        if let Ok(ip) = key.parse::<IpAddr>() {
            return Ok(DnsResolution {
                ips: vec![ip],
                cnames: Vec::new(),
                ttl_secs: 3600,
            });
        }
        if self.is_domain_blocked(&key) {
            return Err(format!("blocked_cname:{key}"));
        }
        let cache_key = format!("aaaa:{key}");
        self.resolve_with_singleflight(&cache_key, &cache_key, || {
            self.resolve_ipv6_uncached(&key, &cache_key)
        })
        .await
    }

    async fn resolve_ipv6_uncached(
        &self,
        key: &str,
        cache_key: &str,
    ) -> Result<DnsResolution, String> {
        let prov = self.provider();
        if prov == DohProvider::Disabled {
            return Err("DoH disabled".into());
        }
        let dpi_mode = self.dpi_mode();
        let endpoints = doh_failover_endpoints(&prov);
        for ep in &endpoints {
            if let Ok(r) = self.query_wire(ep, key, 28).await {
                if self.is_cname_blocked(key, &r.cnames) {
                    return Err(format!("blocked_cname:{key}"));
                }
                if !r.ips.is_empty() {
                    self.store_cache(cache_key, key, &r);
                    return Ok(r);
                }
            }
        }
        if matches!(prov, DohProvider::TrDpi | DohProvider::GeneralDpi)
            || dpi_mode != NetworkDpiMode::Off
        {
            for udp_srv in ["208.67.222.222:5353", "77.88.8.8:1253"] {
                if let Ok(r) = self.query_udp_dns(udp_srv, key, 28).await {
                    if self.is_cname_blocked(key, &r.cnames) {
                        return Err(format!("blocked_cname:{key}"));
                    }
                    if !r.ips.is_empty() {
                        self.store_cache(cache_key, key, &r);
                        return Ok(r);
                    }
                }
            }
        }
        Err(format!("No AAAA DNS records for {key}"))
    }

    async fn query_wire(&self, endpoint: &str, host: &str, qtype: u16) -> Result<DnsResolution, String> {
        let packet = build_dns_query(host, qtype);
        let resp = self
            .client
            .post(endpoint)
            .header("Content-Type", "application/dns-message")
            .header("Accept", "application/dns-message")
            .body(packet)
            .send()
            .await
            .map_err(|e| format!("DoH HTTP error: {e}"))?;

        if !resp.status().is_success() {
            return Err(format!("DoH status {}", resp.status()));
        }
        let bytes = resp
            .bytes()
            .await
            .map_err(|e| format!("DoH body error: {e}"))?;
        parse_dns_response(&bytes)
    }

    /// Pure-Tokio alternate-port UDP DNS resolver (e.g. `77.88.8.8:1253` for Linux `turkey_dnsredir`)
    /// so ISP port-53 DNS interception is bypassed cleanly without root or iptables.
    async fn query_udp_dns(
        &self,
        server: &str,
        host: &str,
        qtype: u16,
    ) -> Result<DnsResolution, String> {
        let mut packet = build_dns_query(host, qtype);
        let txid = next_udp_dns_txid(host, qtype);
        packet[0] = (txid >> 8) as u8;
        packet[1] = (txid & 0xFF) as u8;

        let sock = tokio::net::UdpSocket::bind("0.0.0.0:0")
            .await
            .map_err(|e| format!("UDP DNS bind: {e}"))?;
        sock.connect(server)
            .await
            .map_err(|e| format!("UDP DNS connect: {e}"))?;
        sock.send(&packet)
            .await
            .map_err(|e| format!("UDP DNS send: {e}"))?;

        let mut buf = [0u8; 1500];
        let n = tokio::time::timeout(Duration::from_millis(700), sock.recv(&mut buf))
            .await
            .map_err(|_| "UDP DNS timeout".to_string())?
            .map_err(|e| format!("UDP DNS recv: {e}"))?;
        if n < 12 || buf[0] != packet[0] || buf[1] != packet[1] {
            return Err("UDP DNS TXID mismatch".into());
        }
        parse_dns_response(&buf[..n])
    }
}

fn next_udp_dns_txid(host: &str, qtype: u16) -> u16 {
    static UDP_TXID_SEQ: AtomicU16 = AtomicU16::new(1);
    let seq = loop {
        let s = UDP_TXID_SEQ.fetch_add(1, Ordering::Relaxed);
        if s != 0 {
            break s;
        }
    };
    let host_mix = host
        .bytes()
        .fold(0x5A3Cu16, |acc, b| acc.rotate_left(5) ^ (b as u16));
    let salt = host_mix ^ qtype.wrapping_mul(0x9E37);
    let mixed = seq ^ salt;
    if mixed == 0 {
        if salt != 0 { salt } else { 0xA55A }
    } else {
        mixed
    }
}

fn doh_failover_endpoints(prov: &DohProvider) -> Vec<String> {
    let mut endpoints = Vec::with_capacity(4);
    let mut push_unique = |url: String| {
        if !endpoints.iter().any(|existing| existing == &url) {
            endpoints.push(url);
        }
    };

    if matches!(prov, DohProvider::TrDpi | DohProvider::GeneralDpi) {
        // Prefer IP-literal RFC 8484 DoH endpoints first so poisoned ISP/carrier DNS can NEVER
        // hijack or block bootstrap hostname resolution on Turkish mobile networks (Turkcell/TT/Vodafone)!
        push_unique("https://1.1.1.1/dns-query".into());
        push_unique("https://8.8.8.8/dns-query".into());
        push_unique("https://1.0.0.1/dns-query".into());
        push_unique("https://9.9.9.9/dns-query".into());
        push_unique("https://8.8.4.4/dns-query".into());
        push_unique("https://dns.google/dns-query".into());
    } else {
        let primary = prov
            .endpoint_url()
            .unwrap_or_else(|| "https://1.1.1.1/dns-query".to_string());
        push_unique(primary);
        if let Some(fb) = prov.fallback_endpoint_url() {
            push_unique(fb.to_string());
        }
        push_unique("https://8.8.8.8/dns-query".into());
        push_unique("https://1.0.0.1/dns-query".into());
        push_unique("https://dns.google/dns-query".into());
    }

    endpoints
}

/// Builds a minimal RFC 1035 DNS wire query packet for `host` and `qtype` (1=A, 28=AAAA).
pub fn build_dns_query(host: &str, qtype: u16) -> Vec<u8> {
    let mut buf = Vec::with_capacity(64);
    // Header: ID=0x0000 (RFC 8484 recommends 0 for caching), Flags=0x0100 (RD=1), QDCOUNT=1
    buf.extend_from_slice(&[0x00, 0x00, 0x01, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]);
    for label in host.trim_end_matches('.').split('.') {
        if label.is_empty() || label.len() > 63 {
            continue;
        }
        buf.push(label.len() as u8);
        buf.extend_from_slice(label.as_bytes());
    }
    buf.push(0); // Root label
    buf.extend_from_slice(&qtype.to_be_bytes());
    buf.extend_from_slice(&1u16.to_be_bytes()); // Class IN
    buf
}

/// Parses an RFC 1035 DNS wire response, extracting A, AAAA, and full CNAME targets + min TTL.
pub fn parse_dns_response(pkt: &[u8]) -> Result<DnsResolution, String> {
    if pkt.len() < 12 {
        return Err("DNS packet too short".into());
    }
    let rcode = pkt[3] & 0x0F;
    if rcode != 0 {
        return Err(format!("DNS RCODE {rcode}"));
    }
    let qdcount = u16::from_be_bytes([pkt[4], pkt[5]]) as usize;
    let ancount = u16::from_be_bytes([pkt[6], pkt[7]]) as usize;

    let mut pos = 12usize;
    for _ in 0..qdcount {
        pos = skip_name(pkt, pos)?;
        if pos + 4 > pkt.len() {
            return Err("Truncated DNS question".into());
        }
        pos += 4; // QTYPE + QCLASS
    }

    let mut ips = Vec::new();
    let mut cnames = Vec::new();
    let mut min_ttl = u32::MAX;

    for _ in 0..ancount {
        pos = skip_name(pkt, pos)?;
        if pos + 10 > pkt.len() {
            break;
        }
        let rtype = u16::from_be_bytes([pkt[pos], pkt[pos + 1]]);
        let ttl = u32::from_be_bytes([pkt[pos + 4], pkt[pos + 5], pkt[pos + 6], pkt[pos + 7]]);
        let rdlength = u16::from_be_bytes([pkt[pos + 8], pkt[pos + 9]]) as usize;
        pos += 10;
        if pos + rdlength > pkt.len() {
            break;
        }
        min_ttl = min_ttl.min(ttl);

        match rtype {
            1 if rdlength == 4 => {
                ips.push(IpAddr::V4(Ipv4Addr::new(
                    pkt[pos],
                    pkt[pos + 1],
                    pkt[pos + 2],
                    pkt[pos + 3],
                )));
            }
            28 if rdlength == 16 => {
                let mut octets = [0u8; 16];
                octets.copy_from_slice(&pkt[pos..pos + 16]);
                ips.push(IpAddr::V6(Ipv6Addr::from(octets)));
            }
            5 => {
                if let Ok((cname, _)) = read_name(pkt, pos, 0)
                    && !cname.is_empty()
                {
                    cnames.push(cname);
                }
            }
            _ => {}
        }
        pos += rdlength;
    }

    Ok(DnsResolution {
        ips,
        cnames,
        ttl_secs: if min_ttl == u32::MAX { 60 } else { min_ttl },
    })
}

fn skip_name(pkt: &[u8], mut pos: usize) -> Result<usize, String> {
    let mut hops = 0;
    while pos < pkt.len() {
        let len = pkt[pos];
        if len == 0 {
            return Ok(pos + 1);
        }
        if (len & 0xC0) == 0xC0 {
            if pos + 2 > pkt.len() {
                return Err("Truncated pointer".into());
            }
            return Ok(pos + 2);
        }
        pos += 1 + len as usize;
        hops += 1;
        if hops > 128 {
            return Err("DNS name loop".into());
        }
    }
    Err("Unterminated DNS name".into())
}

fn read_name(pkt: &[u8], mut pos: usize, depth: u8) -> Result<(String, usize), String> {
    if depth > 12 {
        return Err("DNS compression loop".into());
    }
    let mut labels = Vec::new();
    while pos < pkt.len() {
        let len = pkt[pos];
        if len == 0 {
            return Ok((labels.join("."), pos + 1));
        }
        if (len & 0xC0) == 0xC0 {
            if pos + 2 > pkt.len() {
                return Err("Truncated pointer".into());
            }
            let ptr = (((len & 0x3F) as usize) << 8) | (pkt[pos + 1] as usize);
            let (suffix, _) = read_name(pkt, ptr, depth + 1)?;
            if !suffix.is_empty() {
                labels.push(suffix);
            }
            return Ok((labels.join("."), pos + 2));
        }
        let start = pos + 1;
        let end = start + len as usize;
        if end > pkt.len() {
            return Err("Truncated label".into());
        }
        labels.push(String::from_utf8_lossy(&pkt[start..end]).to_ascii_lowercase());
        pos = end;
    }
    Err("Unterminated name".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_valid_dns_wire_query_and_parses_cname_plus_a() {
        let q = build_dns_query("example.com", 1);
        assert!(q.len() > 16);
        assert_eq!(q[5], 1); // QDCOUNT=1

        // Synthetic response: 1 question (example.com), 2 answers: CNAME -> target.cdn.net, A -> 93.184.216.34
        let mut resp = q.clone();
        resp[2] = 0x81; // QR=1, RD=1
        resp[3] = 0x80; // RA=1, RCODE=0
        resp[7] = 2; // ANCOUNT=2
        // Answer 1: pointer to offset 12 (example.com), CNAME (5), IN (1), TTL=300, rdata="cdn.example"
        resp.extend_from_slice(&[0xC0, 0x0C, 0x00, 0x05, 0x00, 0x01, 0x00, 0x00, 0x01, 0x2C]);
        let rdata = [3, b'c', b'd', b'n', 7, b'e', b'x', b'a', b'm', b'p', b'l', b'e', 0];
        resp.extend_from_slice(&(rdata.len() as u16).to_be_bytes());
        resp.extend_from_slice(&rdata);
        // Answer 2: pointer to offset 12, A (1), IN (1), TTL=120, IP=93.184.216.34
        resp.extend_from_slice(&[
            0xC0, 0x0C, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x78, 0x00, 0x04, 93, 184, 216,
            34,
        ]);

        let parsed = parse_dns_response(&resp).expect("valid dns");
        assert_eq!(parsed.cnames, vec!["cdn.example"]);
        assert_eq!(parsed.ips, vec![IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34))]);
        assert_eq!(parsed.ttl_secs, 120);
    }

    #[test]
    fn builds_deduplicated_doh_failover_chains() {
        let expected_dpi = vec![
            "https://1.1.1.1/dns-query",
            "https://8.8.8.8/dns-query",
            "https://1.0.0.1/dns-query",
            "https://9.9.9.9/dns-query",
            "https://8.8.4.4/dns-query",
            "https://dns.google/dns-query",
        ];
        assert_eq!(doh_failover_endpoints(&DohProvider::GeneralDpi), expected_dpi);
        assert_eq!(doh_failover_endpoints(&DohProvider::TrDpi), expected_dpi);
        assert_eq!(
            doh_failover_endpoints(&DohProvider::Cloudflare),
            vec![
                "https://1.1.1.1/dns-query",
                "https://1.0.0.1/dns-query",
                "https://8.8.8.8/dns-query",
                "https://dns.google/dns-query",
            ]
        );
        assert_eq!(
            doh_failover_endpoints(&DohProvider::Quad9),
            vec![
                "https://9.9.9.9/dns-query",
                "https://149.112.112.112/dns-query",
                "https://8.8.8.8/dns-query",
                "https://1.0.0.1/dns-query",
                "https://dns.google/dns-query",
            ]
        );
        assert_eq!(
            doh_failover_endpoints(&DohProvider::Custom("https://dns.google/dns-query".into())),
            vec![
                "https://dns.google/dns-query",
                "https://1.1.1.1/dns-query",
                "https://8.8.8.8/dns-query",
                "https://1.0.0.1/dns-query",
            ]
        );
    }

    #[test]
    fn next_udp_dns_txid_generates_nonzero_unique_txids() {
        use std::collections::HashSet;

        let mut seen = HashSet::with_capacity(65535);
        for _ in 0..65535 {
            let id = next_udp_dns_txid("simpcity.cr", 1);
            assert_ne!(id, 0, "UDP DNS TXID must never be zero");
            assert!(seen.insert(id), "duplicate TXID {id} within full u16 cycle");
        }
        assert_eq!(seen.len(), 65535);

        let mut seen_v6 = HashSet::with_capacity(128);
        for _ in 0..128 {
            let id = next_udp_dns_txid("challenges.cloudflare.com", 28);
            assert_ne!(id, 0);
            assert!(seen_v6.insert(id));
        }
    }

    #[tokio::test]
    async fn singleflight_cancel_safety_promotes_waiter_without_leaking_inflight() {
        use tokio::sync::Notify;

        let resolver = Arc::new(DohResolver::new(DohProvider::Cloudflare));
        let leader_entered = Arc::new(Notify::new());
        let allow_promoted = Arc::new(Notify::new());
        let attempts = Arc::new(AtomicUsize::new(0));

        let r1 = resolver.clone();
        let entered1 = leader_entered.clone();
        let allow1 = allow_promoted.clone();
        let att1 = attempts.clone();
        let leader_handle = tokio::spawn(async move {
            r1.resolve_with_singleflight("sf.cancel.test", "sf.cancel.test", || {
                let entered = entered1.clone();
                let allow = allow1.clone();
                let att = att1.clone();
                async move {
                    let n = att.fetch_add(1, Ordering::SeqCst);
                    if n == 0 {
                        entered.notify_one();
                        std::future::pending::<()>().await;
                    }
                    allow.notified().await;
                    Ok(DnsResolution {
                        ips: vec![IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34))],
                        cnames: Vec::new(),
                        ttl_secs: 60,
                    })
                }
            })
            .await
        });

        leader_entered.notified().await;
        assert_eq!(resolver.in_flight.lock().unwrap().len(), 1);

        let mut waiters = Vec::new();
        for _ in 0..3 {
            let r = resolver.clone();
            let allow = allow_promoted.clone();
            let att = attempts.clone();
            waiters.push(tokio::spawn(async move {
                r.resolve_with_singleflight("sf.cancel.test", "sf.cancel.test", || {
                    let allow = allow.clone();
                    let att = att.clone();
                    async move {
                        att.fetch_add(1, Ordering::SeqCst);
                        allow.notified().await;
                        Ok(DnsResolution {
                            ips: vec![IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34))],
                            cnames: Vec::new(),
                            ttl_secs: 60,
                        })
                    }
                })
                .await
            }));
        }

        // Yield so all 3 waiters subscribe on the watch channel before aborting leader
        tokio::task::yield_now().await;
        tokio::task::yield_now().await;

        leader_handle.abort();
        let _ = leader_handle.await;

        // Give promoted waiter a moment to enter lookup()
        tokio::time::sleep(Duration::from_millis(20)).await;
        allow_promoted.notify_waiters();

        for w in waiters {
            let res = w.await.expect("waiter task").expect("promoted resolution");
            assert_eq!(res.ips, vec![IpAddr::V4(Ipv4Addr::new(93, 184, 216, 34))]);
        }

        assert_eq!(
            attempts.load(Ordering::SeqCst),
            2,
            "exactly 1 aborted leader + 1 promoted waiter should execute lookup"
        );
        assert!(
            resolver.in_flight.lock().unwrap().is_empty(),
            "in_flight map must not leak entries after leader cancellation"
        );
    }

    #[tokio::test]
    async fn singleflight_zero_missed_wakeup_on_immediate_completion() {
        let resolver = Arc::new(DohResolver::new(DohProvider::Cloudflare));
        let attempts = Arc::new(AtomicUsize::new(0));

        let mut tasks = Vec::new();
        for _ in 0..8 {
            let r = resolver.clone();
            let att = attempts.clone();
            tasks.push(tokio::spawn(async move {
                r.resolve_with_singleflight("sf.fast.test", "sf.fast.test", || {
                    let att = att.clone();
                    async move {
                        att.fetch_add(1, Ordering::SeqCst);
                        tokio::task::yield_now().await;
                        Ok(DnsResolution {
                            ips: vec![IpAddr::V4(Ipv4Addr::new(1, 1, 1, 1))],
                            cnames: Vec::new(),
                            ttl_secs: 60,
                        })
                    }
                })
                .await
            }));
        }

        for t in tasks {
            let res = t.await.unwrap().unwrap();
            assert_eq!(res.ips, vec![IpAddr::V4(Ipv4Addr::new(1, 1, 1, 1))]);
        }
        assert_eq!(attempts.load(Ordering::SeqCst), 1);
        assert!(resolver.in_flight.lock().unwrap().is_empty());
    }

    async fn spawn_mock_doh_aaaa_server(cname: &str, aaaa: Ipv6Addr) -> u16 {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let cname = cname.to_string();

        tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let cname = cname.clone();
                tokio::spawn(async move {
                    let mut buf = vec![0u8; 4096];
                    let n = match sock.read(&mut buf).await {
                        Ok(n) if n > 0 => n,
                        _ => return,
                    };
                    let Some(hdr_end) = buf[..n].windows(4).position(|w| w == b"\r\n\r\n") else {
                        return;
                    };
                    let body = &buf[hdr_end + 4..n];
                    let mut resp_dns = body.to_vec();
                    if resp_dns.len() < 12 {
                        return;
                    }
                    resp_dns[2] = 0x81;
                    resp_dns[3] = 0x80;
                    resp_dns[7] = 2; // ANCOUNT = 2 (CNAME + AAAA)

                    // Answer 1: CNAME
                    resp_dns.extend_from_slice(&[
                        0xC0, 0x0C, 0x00, 0x05, 0x00, 0x01, 0x00, 0x00, 0x01, 0x2C,
                    ]);
                    let mut rdata = Vec::new();
                    for label in cname.split('.') {
                        rdata.push(label.len() as u8);
                        rdata.extend_from_slice(label.as_bytes());
                    }
                    rdata.push(0);
                    resp_dns.extend_from_slice(&(rdata.len() as u16).to_be_bytes());
                    resp_dns.extend_from_slice(&rdata);

                    // Answer 2: AAAA (28)
                    resp_dns.extend_from_slice(&[
                        0xC0, 0x0C, 0x00, 0x1C, 0x00, 0x01, 0x00, 0x00, 0x00, 0x78, 0x00, 0x10,
                    ]);
                    resp_dns.extend_from_slice(&aaaa.octets());

                    let hdr = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/dns-message\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        resp_dns.len()
                    );
                    let _ = sock.write_all(hdr.as_bytes()).await;
                    let _ = sock.write_all(&resp_dns).await;
                });
            }
        });
        port
    }

    #[tokio::test]
    async fn resolve_ipv6_enforces_domain_and_cname_blockers() {
        let target_v6: Ipv6Addr = "2606:4700:4700::1111".parse().unwrap();
        let port = spawn_mock_doh_aaaa_server("cloaked.tracker.net", target_v6).await;

        let resolver = DohResolver::new(DohProvider::Custom(format!(
            "http://127.0.0.1:{port}/dns-query"
        )));
        resolver.set_domain_blocker(Some(Arc::new(|host| host == "blocked.ads.example")));
        resolver.set_cname_blocker(Some(Arc::new(|_host, cnames| {
            cnames.iter().any(|c| c == "cloaked.tracker.net")
        })));

        // 1. Domain blocker rejects at 0 ms before any network call
        let dom_err = resolver.resolve_ipv6("blocked.ads.example").await.unwrap_err();
        assert_eq!(dom_err, "blocked_cname:blocked.ads.example");

        // 2. CNAME blocker rejects cloaked CNAME returned in AAAA response
        let cname_err = resolver.resolve_ipv6("metrics.site.example").await.unwrap_err();
        assert_eq!(cname_err, "blocked_cname:metrics.site.example");

        // 3. Clearing cname blocker allows the AAAA resolution and populates cache
        resolver.set_cname_blocker(None);
        let ok = resolver.resolve_ipv6("metrics.site.example").await.unwrap();
        assert_eq!(ok.ips, vec![IpAddr::V6(target_v6)]);
        assert_eq!(ok.cnames, vec!["cloaked.tracker.net"]);
    }
}
