//! The same environment variables, defaults and validation as `proxy.py`.

use std::time::Duration;

use hyper::Uri;

use crate::{log, rewrite};

pub struct Config {
    pub upstream: String,
    pub hosts: Vec<String>,
    pub port: u16,
    pub acquire_timeout: Option<Duration>,
    pub read_timeout: Option<Duration>,
    pub max_body_mb: f64,
    /// `None` means no limit.
    pub max_body: Option<usize>,
    pub token: Vec<u8>,
    pub log_level: u8,
    pub aliases: rewrite::Object,
}

/// Python's `float()` and `int()` allow surrounding space and `1_000`.
fn number_text(text: &str) -> String {
    let chars: Vec<char> = text.trim().chars().collect();
    let between_digits = |i: usize| {
        i > 0 && chars[i - 1].is_ascii_digit() && chars.get(i + 1).is_some_and(char::is_ascii_digit)
    };
    (0..chars.len())
        .filter(|&i| chars[i] != '_' || !between_digits(i))
        .map(|i| chars[i])
        .collect()
}

fn float(name: &str, text: &str) -> Result<f64, String> {
    number_text(text)
        .parse()
        .map_err(|_| format!("{name} is not a number: {text:?}"))
}

/// Seconds to wait; `None` when too large to ever pass.
fn wait(seconds: f64) -> Option<Duration> {
    Duration::try_from_secs_f64(seconds.max(0.0)).ok()
}

impl Config {
    pub fn load(env: impl Fn(&str) -> Option<String>) -> Result<Self, String> {
        let get = |name: &str, default: &str| env(name).unwrap_or_else(|| default.to_owned());

        let upstream = get("MODEL_PROXY_UPSTREAM", "http://10.10.50.122:8090");
        check_upstream(&upstream)?;
        let hosts: Vec<String> = get("MODEL_PROXY_HOST", "127.0.0.1")
            .split(',')
            .map(str::trim)
            .filter(|h| !h.is_empty())
            .map(str::to_owned)
            .collect();
        if hosts.is_empty() {
            return Err("MODEL_PROXY_HOST names no address".into());
        }
        let port_text = get("MODEL_PROXY_PORT", "8099");
        let port = number_text(&port_text)
            .parse()
            .map_err(|_| format!("MODEL_PROXY_PORT is not a port: {port_text:?}"))?;
        let acquire = float(
            "MODEL_PROXY_ACQUIRE_TIMEOUT",
            &get("MODEL_PROXY_ACQUIRE_TIMEOUT", "900"),
        )?;
        let read = float(
            "MODEL_PROXY_READ_TIMEOUT",
            &get("MODEL_PROXY_READ_TIMEOUT", "1800"),
        )?;
        let max_body_mb = float(
            "MODEL_PROXY_MAX_BODY_MB",
            &get("MODEL_PROXY_MAX_BODY_MB", "32"),
        )?;
        if !max_body_mb.is_finite() {
            return Err("MODEL_PROXY_MAX_BODY_MB must be finite".into());
        }
        // Zero bytes means unlimited, as in aiohttp. A negative number refuses every body;
        // aiohttp then also refuses requests that have none, which this engine relays.
        let bytes = (max_body_mb * 1024.0 * 1024.0) as i64;
        let max_body = (bytes != 0).then(|| usize::try_from(bytes).unwrap_or(0));
        let level_name = get("MODEL_PROXY_LOG", "INFO");
        let log_level = log::parse_level(&level_name)
            .ok_or_else(|| format!("MODEL_PROXY_LOG: unknown level {level_name:?}"))?;

        Ok(Self {
            upstream,
            hosts,
            port,
            acquire_timeout: wait(acquire),
            // 0 switches the read timeout off, as in aiohttp
            read_timeout: if read == 0.0 { None } else { wait(read) },
            max_body_mb,
            max_body,
            token: get("MODEL_PROXY_TOKEN", "").into_bytes(),
            log_level,
            aliases: rewrite::load_aliases(&get("MODEL_PROXY_ALIASES", ""))?,
        })
    }
}

fn check_upstream(upstream: &str) -> Result<(), String> {
    if upstream.to_ascii_lowercase().starts_with("https:") {
        return Err(format!(
            "MODEL_PROXY_UPSTREAM {upstream:?}: the Rust engine has no TLS support, \
             only http:// upstreams. Use the Python engine for https."
        ));
    }
    let uri: Option<Uri> = upstream.parse().ok();
    let usable = uri.is_some_and(|u| {
        u.scheme_str() == Some("http")
            && u.host().is_some_and(|h| !h.is_empty())
            && u.authority().is_some_and(|a| !a.as_str().contains('@'))
            && u.query().is_none()
    });
    if usable {
        Ok(())
    } else {
        Err(format!(
            "MODEL_PROXY_UPSTREAM {upstream:?} is not an http://host[:port] URL"
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load(vars: &[(&str, &str)]) -> Result<Config, String> {
        Config::load(|name| {
            vars.iter()
                .find(|(n, _)| *n == name)
                .map(|(_, v)| (*v).to_owned())
        })
    }

    #[test]
    fn defaults() {
        let c = load(&[]).unwrap();
        assert_eq!(c.upstream, "http://10.10.50.122:8090");
        assert_eq!(c.hosts, ["127.0.0.1"]);
        assert_eq!(c.port, 8099);
        assert_eq!(c.acquire_timeout, Some(Duration::from_secs(900)));
        assert_eq!(c.read_timeout, Some(Duration::from_secs(1800)));
        assert_eq!(c.max_body, Some(32 * 1024 * 1024));
        assert!(c.token.is_empty() && c.aliases.is_empty());
    }

    #[test]
    fn validation() {
        let c = load(&[
            ("MODEL_PROXY_HOST", " a , ,b"),
            ("MODEL_PROXY_PORT", " 8_1 "),
        ])
        .unwrap();
        assert_eq!((c.hosts, c.port), (vec!["a".into(), "b".into()], 81));
        for (name, value) in [
            ("MODEL_PROXY_PORT", "x"),
            ("MODEL_PROXY_HOST", " , "),
            ("MODEL_PROXY_READ_TIMEOUT", ""),
            ("MODEL_PROXY_MAX_BODY_MB", "inf"),
            ("MODEL_PROXY_LOG", "info"),
            ("MODEL_PROXY_ALIASES", "[1]"),
            ("MODEL_PROXY_UPSTREAM", "ftp://x"),
        ] {
            assert!(load(&[(name, value)]).is_err(), "{name}={value}");
        }
        let https = load(&[("MODEL_PROXY_UPSTREAM", "HTTPS://x")])
            .err()
            .unwrap();
        assert!(https.contains("no TLS"));
        assert_eq!(
            load(&[("MODEL_PROXY_MAX_BODY_MB", "0")]).unwrap().max_body,
            None
        );
        assert_eq!(
            load(&[("MODEL_PROXY_READ_TIMEOUT", "0")])
                .unwrap()
                .read_timeout,
            None
        );
    }
}
