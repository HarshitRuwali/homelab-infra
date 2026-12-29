//! Small pieces of HTTP and JSON behaviour copied from aiohttp, which `proxy.py` runs on.

use std::io;

use serde_json::ser::{CharEscape, Formatter, Serializer};
use serde_json::Value;

/// `json.dumps` with its default separators and `ensure_ascii`.
struct PythonFormatter;

impl Formatter for PythonFormatter {
    fn begin_array_value<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        if first {
            Ok(())
        } else {
            w.write_all(b", ")
        }
    }

    fn begin_object_key<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        first: bool,
    ) -> io::Result<()> {
        if first {
            Ok(())
        } else {
            w.write_all(b", ")
        }
    }

    fn begin_object_value<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        w.write_all(b": ")
    }

    fn write_string_fragment<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        s: &str,
    ) -> io::Result<()> {
        for c in s.chars() {
            if c.is_ascii() && c != '\x7f' {
                w.write_all(&[c as u8])?;
            } else {
                for unit in c.encode_utf16(&mut [0; 2]) {
                    write!(w, "\\u{unit:04x}")?;
                }
            }
        }
        Ok(())
    }

    fn write_char_escape<W: ?Sized + io::Write>(
        &mut self,
        w: &mut W,
        e: CharEscape,
    ) -> io::Result<()> {
        serde_json::ser::CompactFormatter.write_char_escape(w, e)
    }
}

pub fn python_dumps(value: &Value) -> Vec<u8> {
    let mut out = Vec::new();
    let mut serializer = Serializer::with_formatter(&mut out, PythonFormatter);
    // Writing a Value into a Vec cannot fail.
    let _ = serde::Serialize::serialize(value, &mut serializer);
    out
}

/// Python's `%g`.
pub fn format_g(x: f64) -> String {
    let scientific = format!("{x:.5e}");
    let Some((mantissa, exponent)) = scientific.split_once('e') else {
        return scientific; // inf, nan
    };
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let trim = |s: &str| {
        if s.contains('.') {
            s.trim_end_matches('0').trim_end_matches('.').to_owned()
        } else {
            s.to_owned()
        }
    };
    if (-4..6).contains(&exponent) {
        trim(&format!("{x:.*}", (5 - exponent) as usize))
    } else {
        let sign = if exponent < 0 { '-' } else { '+' };
        format!("{}e{sign}{:02}", trim(mantissa), exponent.abs())
    }
}

fn hex(byte: u8) -> Option<u8> {
    (byte as char).to_digit(16).map(|d| d as u8)
}

/// Percent-decode `path`; `keep` says which decoded bytes stay as `%XX`.
fn percent_decode(path: &str, keep: impl Fn(u8) -> bool) -> Vec<u8> {
    let bytes = path.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(high), Some(low)) = (hex(bytes[i + 1]), hex(bytes[i + 2])) {
                let byte = high * 16 + low;
                if !keep(byte) {
                    out.push(byte);
                    i += 3;
                    continue;
                }
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    out
}

/// Resolve `.` and `..` segments of an absolute path.
fn remove_dot_segments(path: &str) -> String {
    let mut out: Vec<&str> = Vec::new();
    let mut segments = path.split('/').skip(1).peekable();
    while let Some(segment) = segments.next() {
        match segment {
            "." | ".." => {
                if segment == ".." {
                    out.pop();
                }
                if segments.peek().is_none() {
                    out.push("");
                }
            }
            other => out.push(other),
        }
    }
    format!("/{}", out.join("/"))
}

/// The path as aiohttp forwards it (unreserved characters decoded, dot segments
/// resolved) and as it routes on it (fully decoded).
pub fn normalize_path(raw: &str) -> (String, Vec<u8>) {
    let unreserved = |b: u8| b.is_ascii_alphanumeric() || b"-._~".contains(&b);
    let decoded = percent_decode(raw, |b| !unreserved(b));
    let forward = String::from_utf8(decoded).unwrap_or_else(|_| raw.to_owned());
    let forward = remove_dot_segments(&forward);
    let route = percent_decode(&forward, |_| false);
    (forward, route)
}

/// Compare without leaking the position of the first difference.
pub fn constant_time_eq(supplied: &[u8], expected: &[u8]) -> bool {
    let mut difference = supplied.len() ^ expected.len();
    for (i, byte) in expected.iter().enumerate() {
        difference |= usize::from(byte ^ supplied.get(i).copied().unwrap_or(0));
    }
    std::hint::black_box(difference) == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths() {
        let forward = |p| normalize_path(p).0;
        assert_eq!(forward("/a/../b/./c//d"), "/b/c//d");
        assert_eq!(forward("/v1/a%2Fb/%63%20+"), "/v1/a%2Fb/c%20+");
        assert_eq!(forward("/a/.."), "/");
        assert_eq!(forward("/a/b/."), "/a/b/");
        assert_eq!(forward("/../.."), "/");
        assert_eq!(forward("/%"), "/%");
        assert_eq!(normalize_path("/_proxy/%73tatus").1, b"/_proxy/status");
        assert_eq!(
            normalize_path("/v1/x/%2e%2e/completions").1,
            b"/v1/completions"
        );
    }

    #[test]
    fn python_formats() {
        let value = serde_json::json!({"a": ["é\n\"", 1], "b": null});
        assert_eq!(
            String::from_utf8(python_dumps(&value)).unwrap(),
            r#"{"a": ["\u00e9\n\"", 1], "b": null}"#
        );
        for (number, text) in [
            (32.0, "32"),
            (0.001, "0.001"),
            (1.5, "1.5"),
            (1e6, "1e+06"),
            (1e-5, "1e-05"),
            (0.0, "0"),
        ] {
            assert_eq!(format_g(number), text);
        }
    }

    #[test]
    fn token_comparison() {
        assert!(constant_time_eq(b"Bearer a", b"Bearer a"));
        for wrong in [&b""[..], b"Bearer b", b"Bearer aa", b"Bearer "] {
            assert!(!constant_time_eq(wrong, b"Bearer a"));
        }
    }
}
