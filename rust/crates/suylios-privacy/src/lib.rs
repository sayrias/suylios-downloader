pub mod doh;
pub mod socks5;

use serde::{Deserialize, Serialize};

pub use doh::{CnameBlocker, DnsResolution, DohResolver, DomainBlocker};
pub use socks5::LocalDohProxy;

/// Pure-Rust user-space DPI / GoodbyeDPI-Turkey & ByeDPI (`-s 2` / `-d 2` / `--auto=torst` / `--oob 1`)
/// profiles for Linux, Windows & Android (zero root, zero WinDivert kernel driver).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub enum NetworkDpiMode {
    /// Kapalı — Standart DoH veya Sistem DNS (TCP bölme yok)
    #[default]
    Off,
    /// TR Varsayılan / Hızlı 2-Bayt TLS Bölme (ByeDPI `-s 2` · 0 ms, GoodbyeDPI-Turkey `-5` uyumlu)
    #[serde(alias = "TurkeyDefault")]
    DnsRedir,
    /// Türk Telekom — ByeDPI `--proto=tls --split=1 --disorder=1 --ttl=3 --auto=torst,redirect,ssl_err`
    #[serde(alias = "TT", alias = "TurkTelekomByeDpi")]
    TurkTelekom,
    /// Superonline Alt 1 — Hızlı 3-Bayt + SNI Bölme + Oto-Disorder Kurtarma (ByeDPI `--split=3`)
    #[serde(alias = "TurkeySuperonline")]
    Superonline,
    /// Superonline Alt 2 — Ters Paket / Disorder (`IP_TTL=3`, ByeDPI `--disorder=3+s --ttl=3`, rootsuz)
    #[serde(alias = "Disorder", alias = "ReverseFrag")]
    SuperonlineDisorder,
    /// Superonline Alt 3 — TCP OOB Acil Bayt (`ByeDPI --oob 1`, rootsuz Linux/Android)
    #[serde(alias = "SuperonlineAlt2")]
    SuperonlineOob,
    /// Yalnızca DNSRedir — Alternatif port UDP DNS (`208.67.222.222:5353` / `77.88.8.8:1253`) + DoH, TCP bölünmez
    #[serde(alias = "TurkeyDnsRedir")]
    DnsRedirOnly,
}

impl NetworkDpiMode {
    pub fn as_id(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::DnsRedir => "dns_redir",
            Self::TurkTelekom => "turk_telekom",
            Self::Superonline => "superonline",
            Self::SuperonlineDisorder => "superonline_disorder",
            Self::SuperonlineOob => "superonline_oob",
            Self::DnsRedirOnly => "dns_redir_only",
        }
    }

    pub fn from_str_id(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "dns_redir" | "dnsredir" | "turkeydefault" | "default" => Self::DnsRedir,
            "turk_telekom" | "turktelekom" | "tt" => Self::TurkTelekom,
            "superonline" | "superonline_alt1" | "turkeysuperonline" => Self::Superonline,
            "superonline_disorder" | "superonline_alt2" | "disorder" | "reversefrag" => {
                Self::SuperonlineDisorder
            }
            "superonline_oob" | "superonline_alt3" | "oob" => Self::SuperonlineOob,
            "dns_redir_only" | "dnsredironly" | "turkeydnsredir" => Self::DnsRedirOnly,
            _ => Self::Off,
        }
    }

    /// Labels shown under `TR DPI` (Türkiye İSS — GoodbyeDPI-Turkey / ByeDPI uyumlu profiller).
    pub fn label_tr(self) -> &'static str {
        match self {
            Self::Off => "Kapalı (TCP Bölme Yok)",
            Self::TurkTelekom => "Türk Telekom · ByeDPI (--proto=tls --split=1 --disorder=1 --ttl=3)",
            Self::DnsRedir => "TR Varsayılan · Hızlı Bölme (TT / TurkNet / Genel · ByeDPI -s 3)",
            Self::Superonline => "Superonline Alt 1 · Hızlı SNI Bölme + Oto-Disorder (Önerilen)",
            Self::SuperonlineDisorder => {
                "Superonline Alt 2 · Ters Paket / Disorder (TTL=3 · --disorder=3+s)"
            }
            Self::SuperonlineOob => "Superonline Alt 3 · OOB Acil Bayt (ByeDPI --oob 1)",
            Self::DnsRedirOnly => "Yalnızca DNSRedir (208.67.222.222:5353 / 77.88.8.8:1253)",
        }
    }

    /// Labels shown under `Genel DPI` (Evrensel küresel profiller — İSS adı içermez!).
    pub fn label_general_tr(self) -> &'static str {
        match self {
            Self::Off => "Kapalı (TCP Bölme Yok)",
            Self::TurkTelekom => "TLS Byte-1 Disorder · ByeDPI (--proto=tls --split=1 --disorder=1)",
            Self::DnsRedir => "Standart · Hızlı TLS Bölme (ByeDPI -s 3)",
            Self::Superonline => "Gelişmiş · Hızlı Bölme + Oto-Disorder (--auto=torst)",
            Self::SuperonlineDisorder => "Ters Paket · Disorder (TTL=3 · --disorder=3+s)",
            Self::SuperonlineOob => "Agresif · OOB Acil Bayt (ByeDPI --oob 1)",
            Self::DnsRedirOnly => "Yalnızca Şifreli DoH (Bölmeden)",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub enum DohProvider {
    #[default]
    Cloudflare,
    Google,
    Quad9,
    MullvadAdblock,
    AdGuard,
    /// Evrensel DPI (Şifreli HTTP/2 DoH + TLS SNI/HTTP bölme, yerel UDP yedeği olmadan)
    GeneralDpi,
    /// Gömülü TR DPI (DNSRedir 208.67.222.222:5353 / 77.88.8.8:1253 + 1.1.1.1 DoH yedek + TLS bölme)
    TrDpi,
    NextDns(String),
    Custom(String),
    Disabled,
}

impl DohProvider {
    pub fn from_config(provider_id: &str, custom_value: &str) -> Self {
        let custom = custom_value.trim();
        match provider_id.trim().to_ascii_lowercase().as_str() {
            "tr_dpi" | "trdpi" => Self::TrDpi,
            "general_dpi" | "generaldpi" => Self::GeneralDpi,
            "cloudflare" => Self::Cloudflare,
            "google" => Self::Google,
            "quad9" => Self::Quad9,
            "mullvad" | "mullvad_adblock" | "mullvadadblock" => Self::MullvadAdblock,
            "adguard" | "adguard_dns" => Self::AdGuard,
            "nextdns" => {
                if custom.is_empty() {
                    Self::Cloudflare
                } else {
                    Self::NextDns(custom.to_string())
                }
            }
            "custom" => {
                if custom.starts_with("https://") || custom.starts_with("http://") {
                    Self::Custom(custom.to_string())
                } else {
                    Self::Cloudflare
                }
            }
            "disabled" | "off" | "" => Self::Disabled,
            _ => Self::Disabled,
        }
    }

    pub fn as_id(&self) -> &'static str {
        match self {
            Self::Cloudflare => "cloudflare",
            Self::Google => "google",
            Self::Quad9 => "quad9",
            Self::MullvadAdblock => "mullvad",
            Self::AdGuard => "adguard",
            Self::GeneralDpi => "general_dpi",
            Self::TrDpi => "tr_dpi",
            Self::NextDns(_) => "nextdns",
            Self::Custom(_) => "custom",
            Self::Disabled => "disabled",
        }
    }

    pub fn endpoint_url(&self) -> Option<String> {
        match self {
            // Direct IPv4 Anycast endpoint avoids slow bootstrap DNS & SNI throttling
            Self::Cloudflare | Self::GeneralDpi | Self::TrDpi => {
                Some("https://1.1.1.1/dns-query".into())
            }
            Self::Google => Some("https://8.8.8.8/dns-query".into()),
            Self::Quad9 => Some("https://9.9.9.9/dns-query".into()),
            Self::MullvadAdblock => Some("https://adblock.dns.mullvad.net/dns-query".into()),
            Self::AdGuard => Some("https://dns.adguard-dns.com/dns-query".into()),
            Self::NextDns(id) => Some(format!("https://dns.nextdns.io/{id}")),
            Self::Custom(u) => Some(u.clone()),
            Self::Disabled => None,
        }
    }

    pub fn fallback_endpoint_url(&self) -> Option<&'static str> {
        match self {
            Self::Cloudflare | Self::TrDpi => Some("https://1.0.0.1/dns-query"),
            Self::Google => Some("https://8.8.4.4/dns-query"),
            Self::GeneralDpi => Some("https://9.9.9.9/dns-query"),
            Self::Quad9 => Some("https://149.112.112.112/dns-query"),
            Self::MullvadAdblock => Some("https://1.1.1.1/dns-query"),
            Self::AdGuard => Some("https://94.140.14.14/dns-query"),
            Self::NextDns(_) | Self::Custom(_) => Some("https://1.1.1.1/dns-query"),
            Self::Disabled => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tr_dpi_and_providers_parse_cleanly() {
        assert_eq!(DohProvider::from_config("tr_dpi", ""), DohProvider::TrDpi);
        assert_eq!(DohProvider::from_config("google", ""), DohProvider::Google);
        assert_eq!(DohProvider::from_config("adguard", ""), DohProvider::AdGuard);
        assert_eq!(
            DohProvider::from_config("nextdns", "abc123"),
            DohProvider::NextDns("abc123".into())
        );
        assert_eq!(
            DohProvider::from_config("custom", "https://dns.example/dns-query"),
            DohProvider::Custom("https://dns.example/dns-query".into())
        );
        assert_eq!(DohProvider::from_config("disabled", ""), DohProvider::Disabled);
        assert_eq!(
            DohProvider::Google.endpoint_url().as_deref(),
            Some("https://8.8.8.8/dns-query")
        );
        assert_eq!(
            DohProvider::AdGuard.fallback_endpoint_url(),
            Some("https://94.140.14.14/dns-query")
        );
        assert_eq!(
            NetworkDpiMode::from_str_id("superonline_oob"),
            NetworkDpiMode::SuperonlineOob
        );
        assert_eq!(
            NetworkDpiMode::from_str_id("superonline_disorder"),
            NetworkDpiMode::SuperonlineDisorder
        );
        assert_eq!(
            NetworkDpiMode::from_str_id("turk_telekom"),
            NetworkDpiMode::TurkTelekom
        );
        assert!(NetworkDpiMode::SuperonlineOob.label_tr().contains("Superonline Alt 3"));
        assert!(NetworkDpiMode::TurkTelekom.label_tr().contains("Türk Telekom"));
    }
}
