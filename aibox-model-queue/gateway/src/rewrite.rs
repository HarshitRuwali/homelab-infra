//! The request body changes: aliases, tool-schema cleaning, the reasoning off-switch.
//! Each function mirrors the one of the same name in `proxy.py`.

use std::fmt;

use serde::de::{Deserialize, Deserializer, MapAccess, Visitor};
use serde_json::value::RawValue;
use serde_json::{Map, Value};

pub type Object = Map<String, Value>;

/// Validation-only schema keywords the llama.cpp grammar compiler can choke on.
const GRAMMAR_HOSTILE: [&str; 5] = ["pattern", "minLength", "maxLength", "minItems", "maxItems"];
/// Keywords whose value is one sub-schema, a list of them, or a name -> schema map.
const SUB_ONE: [&str; 5] = [
    "items",
    "additionalProperties",
    "not",
    "contains",
    "propertyNames",
];
const SUB_LIST: [&str; 4] = ["anyOf", "oneOf", "allOf", "prefixItems"];
const SUB_MAP: [&str; 4] = ["properties", "$defs", "definitions", "patternProperties"];

/// Deepest nesting that is parsed into a tree. CPython 3.11 gives up at about this depth.
const MAX_DEPTH: usize = 1000;
/// Private-use character that brackets the stand-ins for what `serde_json` cannot hold.
/// The client's own occurrences get a stand-in too, so every one left in a parsed
/// document is ours and they pair up.
const MARK: &str = "\u{f8ff}";
/// `serde_json` gives object keys that start like this a meaning of their own
/// (its `Number` and `RawValue` tokens) instead of keeping them as keys.
const PRIVATE_KEY: &[u8] = b"$serde_json::private::";

/// The top-level fields that are read or changed. Everything else, the messages above
/// all, stays as the text the client sent and is never built into a tree.
const INSPECTED: [&str; 4] = ["model", "tools", "reasoning", "reasoning_effort"];

/// A parsed request body whose top level is an object.
pub struct Document<'a> {
    /// The inspected fields, plus whatever an alias adds. Changes go here.
    pub data: Object,
    /// Every field of the body in order, as sent. Empty after a lenient parse, where
    /// `data` holds the whole object.
    fields: Vec<(String, &'a RawValue)>,
    /// Parsed with stand-ins, which `serialize` has to put back.
    lenient: bool,
}

/// The fields of a JSON object, their values only checked, not built.
struct Fields<'a>(Vec<(String, &'a RawValue)>);

impl<'de> Deserialize<'de> for Fields<'de> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Collect;
        impl<'de> Visitor<'de> for Collect {
            type Value = Fields<'de>;

            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("an object")
            }

            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut fields = Vec::new();
                while let Some(field) = map.next_entry()? {
                    fields.push(field);
                }
                Ok(Fields(fields))
            }
        }
        deserializer.deserialize_map(Collect)
    }
}

fn parse_strict(body: &[u8]) -> Option<Document<'_>> {
    let Fields(fields) = serde_json::from_slice(body).ok()?;
    let mut data = Object::new();
    for (key, raw) in &fields {
        if INSPECTED.contains(&key.as_str()) {
            // the lenient parse hides such a key from serde_json
            if has_private_key(raw.get().as_bytes()) {
                return None;
            }
            data.insert(key.clone(), serde_json::from_str(raw.get()).ok()?);
        }
    }
    Some(Document {
        data,
        fields,
        lenient: false,
    })
}

/// Parse like Python's `json.loads`: also a BOM, `NaN`, `Infinity`, unpaired surrogate
/// escapes and deep nesting. `None` when the body is not a JSON object.
pub fn parse(body: &[u8]) -> Option<Document<'_>> {
    let body = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(body);
    if let Some(document) = parse_strict(body) {
        return Some(document);
    }
    let patched = stand_ins(body)?;
    let mut de = serde_json::Deserializer::from_slice(&patched);
    de.disable_recursion_limit(); // stand_ins() bounded the depth
    let value = Value::deserialize(&mut de).ok()?;
    de.end().ok()?;
    let Value::Object(data) = value else {
        return None;
    };
    Some(Document {
        data,
        fields: Vec::new(),
        lenient: true,
    })
}

/// The code unit of the `\uXXXX` escape at `at`, if there is one.
fn escape_at(body: &[u8], at: usize) -> Option<u16> {
    let escape = body.get(at..at + 6)?;
    if !escape.starts_with(b"\\u") || !escape[2..].iter().all(u8::is_ascii_hexdigit) {
        return None;
    }
    u16::from_str_radix(std::str::from_utf8(&escape[2..]).ok()?, 16).ok()
}

/// Length of the first character of the string that starts at `at` (just past its
/// quote) when that string begins with `PRIVATE_KEY`, however it is escaped.
fn private_key_at(body: &[u8], at: usize) -> Option<usize> {
    let mut i = at;
    let mut first = None;
    for &wanted in PRIVATE_KEY {
        if body.get(i) == Some(&wanted) {
            i += 1;
        } else if escape_at(body, i) == Some(u16::from(wanted)) {
            i += 6;
        } else {
            return None;
        }
        first.get_or_insert(i - at);
    }
    first
}

fn has_private_key(json: &[u8]) -> bool {
    (0..json.len()).any(|i| json[i] == b'"' && private_key_at(json, i + 1).is_some())
}

/// Replace what `serde_json` rejects or reinterprets with marked strings. `None` when
/// too deep.
fn stand_ins(body: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(body.len() + 64);
    let (mut i, mut depth, mut in_string) = (0, 0usize, false);
    let surrogate = |at| escape_at(body, at).filter(|c| (0xd800..=0xdfff).contains(c));
    while i < body.len() {
        let byte = body[i];
        if in_string {
            let raw_mark = body[i..].starts_with(MARK.as_bytes());
            if raw_mark || escape_at(body, i) == Some(0xf8ff) {
                out.extend_from_slice(format!("{MARK}m{MARK}").as_bytes());
                i += if raw_mark { MARK.len() } else { 6 };
                continue;
            }
            if byte == b'\\' {
                if let Some(code) = surrogate(i) {
                    let paired = code < 0xdc00 && surrogate(i + 6).is_some_and(|c| c >= 0xdc00);
                    if paired {
                        out.extend_from_slice(&body[i..i + 12]);
                        i += 12;
                    } else {
                        out.extend_from_slice(format!("{MARK}s{code:04x}{MARK}").as_bytes());
                        i += 6;
                    }
                    continue;
                }
                out.extend_from_slice(&body[i..body.len().min(i + 2)]);
                i += 2;
                continue;
            }
            in_string = byte != b'"';
        } else {
            match byte {
                b'"' => {
                    in_string = true;
                    if let Some(length) = private_key_at(body, i + 1) {
                        out.extend_from_slice(format!("\"{MARK}d{MARK}").as_bytes());
                        i += 1 + length; // the quote and the "$"
                        continue;
                    }
                }
                b'[' | b'{' => {
                    depth += 1;
                    if depth > MAX_DEPTH {
                        return None;
                    }
                }
                b']' | b'}' => depth = depth.saturating_sub(1),
                b'N' | b'I' | b'-' => {
                    let token = ["NaN", "Infinity", "-Infinity"]
                        .into_iter()
                        .find(|t| body[i..].starts_with(t.as_bytes()));
                    if let Some(token) = token {
                        out.extend_from_slice(format!("\"{MARK}n{token}{MARK}\"").as_bytes());
                        i += token.len();
                        continue;
                    }
                }
                _ => {}
            }
        }
        out.push(byte);
        i += 1;
    }
    Some(out)
}

pub fn serialize(document: &Document<'_>) -> Vec<u8> {
    if document.lenient {
        return restore(&Value::Object(document.data.clone()).to_string()).into_bytes();
    }
    let size = document.fields.iter().map(|(k, v)| k.len() + v.get().len());
    let mut out = Vec::with_capacity(size.sum::<usize>() + 256);
    out.push(b'{');
    let mut field = |key: &str, value: Result<&Value, &str>| {
        if out.len() > 1 {
            out.push(b',');
        }
        // Writing a string or a Value into a Vec cannot fail.
        let _ = serde_json::to_writer(&mut out, key);
        out.push(b':');
        match value {
            Ok(value) => {
                let _ = serde_json::to_writer(&mut out, value);
            }
            Err(text) => out.extend_from_slice(text.as_bytes()),
        }
    };
    for (key, raw) in &document.fields {
        match document.data.get(key) {
            Some(value) => field(key, Ok(value)),
            // inspected and no longer there: it was removed
            None if INSPECTED.contains(&key.as_str()) => {}
            None => field(key, Err(raw.get())),
        }
    }
    for (key, value) in &document.data {
        if !document.fields.iter().any(|(k, _)| k == key) {
            field(key, Ok(value));
        }
    }
    out.push(b'}');
    out
}

/// Put back what `stand_ins` replaced.
fn restore(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut unquote = false;
    // Markers pair up, so every second piece is the inside of a stand-in.
    for (index, mut piece) in text.split(MARK).enumerate() {
        if index % 2 == 0 {
            if std::mem::take(&mut unquote) {
                piece = piece.strip_prefix('"').unwrap_or(piece);
            }
            out.push_str(piece);
        } else if piece == "m" {
            out.push_str(MARK);
        } else if piece == "d" {
            out.push('$');
        } else if let Some(code) = piece.strip_prefix('s') {
            out.push_str("\\u");
            out.push_str(code);
        } else if let Some(token) = piece.strip_prefix('n') {
            out.pop(); // the opening quote
            out.push_str(token);
            unquote = true;
        }
    }
    out
}

/// Python truthiness: the gate is only taken for a truthy `model`.
pub fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Parse `MODEL_PROXY_ALIASES`: alias name -> body fields forced onto the request.
pub fn load_aliases(text: &str) -> Result<Object, String> {
    const INVALID: &str = "MODEL_PROXY_ALIASES must map each alias to an object with a \"model\"";
    if text.trim().is_empty() {
        return Ok(Object::new());
    }
    let value: Value = serde_json::from_str(text)
        .map_err(|e| format!("MODEL_PROXY_ALIASES is not valid JSON: {e}"))?;
    let Value::Object(aliases) = value else {
        return Err(INVALID.into());
    };
    let has_model = |v: &Value| {
        v.get("model")
            .and_then(Value::as_str)
            .is_some_and(|m| !m.is_empty())
    };
    if !aliases.values().all(has_model) {
        return Err(INVALID.into());
    }
    Ok(aliases)
}

/// Rewrite `data` when its model is an alias. True if changed.
pub fn apply_alias(data: &mut Object, aliases: &Object) -> bool {
    let Some(forced) = data
        .get("model")
        .and_then(Value::as_str)
        .and_then(|m| aliases.get(m))
        .and_then(Value::as_object)
    else {
        return false;
    };
    if forced.contains_key("reasoning_effort") {
        data.shift_remove("reasoning"); // the client's switch must not fight the forced effort
    }
    for (key, value) in forced {
        data.insert(key.clone(), value.clone());
    }
    true
}

/// Drop `GRAMMAR_HOSTILE` keywords from a JSON schema. Returns how many.
fn clean_schema(node: &mut Value) -> u64 {
    match node {
        // legacy tuple-form "items"
        Value::Array(items) => items.iter_mut().map(clean_schema).sum(),
        Value::Object(map) => {
            let mut dropped = 0;
            for key in GRAMMAR_HOSTILE {
                // shift_remove keeps the order of the other keys, and with it the prompt
                dropped += u64::from(map.shift_remove(key).is_some());
            }
            for key in SUB_ONE {
                if let Some(sub) = map.get_mut(key) {
                    dropped += clean_schema(sub);
                }
            }
            for key in SUB_LIST {
                if let Some(Value::Array(items)) = map.get_mut(key) {
                    dropped += items.iter_mut().map(clean_schema).sum::<u64>();
                }
            }
            for key in SUB_MAP {
                if let Some(Value::Object(subs)) = map.get_mut(key) {
                    dropped += subs.values_mut().map(clean_schema).sum::<u64>();
                }
            }
            dropped
        }
        _ => 0,
    }
}

fn empty_object_schema() -> Value {
    let mut schema = Object::new();
    schema.insert("type".into(), "object".into());
    schema.insert("properties".into(), Value::Object(Object::new()));
    Value::Object(schema)
}

/// Clean every `tools[].function.parameters` schema. Returns the count of fixes.
pub fn clean_tool_schemas(data: &mut Object) -> u64 {
    let Some(Value::Array(tools)) = data.get_mut("tools") else {
        return 0;
    };
    let mut fixed = 0;
    for tool in tools {
        let Some(Value::Object(function)) = tool.get_mut("function") else {
            continue;
        };
        match function.get_mut("parameters") {
            Some(Value::Object(params)) => {
                let is_object = params
                    .get("type")
                    .is_none_or(|t| t.as_str() == Some("object"));
                if is_object && !params.contains_key("properties") {
                    params.insert("properties".into(), Value::Object(Object::new()));
                    fixed += 1;
                }
            }
            _ => {
                function.insert("parameters".into(), empty_object_schema());
                fixed += 1;
            }
        }
        if let Some(params) = function.get_mut("parameters") {
            fixed += clean_schema(params);
        }
    }
    fixed
}

/// Add `reasoning_effort: "none"` when `data` asks for thinking off. True if changed.
pub fn translate_reasoning(data: &mut Object) -> bool {
    if data.contains_key("reasoning_effort") {
        return false;
    }
    let Some(Value::Object(reasoning)) = data.get("reasoning") else {
        return false;
    };
    let effort_is_none = match reasoning.get("effort") {
        // proxy.py compares str(effort).lower(), so an explicit null also reads "none"
        Some(Value::Null) => true,
        Some(Value::String(s)) => s.trim().to_lowercase() == "none",
        _ => false,
    };
    if reasoning.get("enabled") == Some(&Value::Bool(false)) || effort_is_none {
        data.insert("reasoning_effort".into(), "none".into());
        return true;
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn object(value: Value) -> Object {
        value.as_object().cloned().unwrap()
    }

    #[test]
    fn cleans_schemas_but_keeps_parameter_names() {
        let mut data = object(json!({"tools": [{"function": {"parameters": {
            "type": "object",
            "properties": {"pattern": {"type": "string", "pattern": "x", "maxLength": 4}},
            "anyOf": [{"minItems": 1}]}}},
            {"function": {"name": "a"}}, {"function": {"parameters": {"type": "object"}}},
            "junk", null]}));
        assert_eq!(clean_tool_schemas(&mut data), 5);
        let params = &data["tools"][0]["function"]["parameters"];
        assert_eq!(params["properties"]["pattern"], json!({"type": "string"}));
        assert_eq!(params["anyOf"], json!([{}]));
        let empty = json!({"type": "object", "properties": {}});
        assert_eq!(data["tools"][1]["function"]["parameters"], empty);
        assert_eq!(data["tools"][2]["function"]["parameters"], empty);
    }

    #[test]
    fn wrong_types_are_skipped() {
        for tools in [
            json!(5),
            json!(true),
            json!("x"),
            json!({"a": 1}),
            json!(null),
        ] {
            let mut data = object(json!({ "tools": tools }));
            assert_eq!(clean_tool_schemas(&mut data), 0);
        }
        let mut data = object(json!({"tools": [{"function": {"parameters":
            {"type": "string", "anyOf": 5, "oneOf": "ab", "properties": [1], "items": 3}}}]}));
        assert_eq!(clean_tool_schemas(&mut data), 0);
    }

    #[test]
    fn keys_keep_their_order() {
        let mut data = object(json!({"tools": [{"function": {"parameters":
            {"type": "string", "pattern": "x", "a": 1, "b": 2}}}]}));
        clean_tool_schemas(&mut data);
        let params = data["tools"][0]["function"]["parameters"].to_string();
        assert_eq!(params, r#"{"type":"string","a":1,"b":2}"#);
    }

    #[test]
    fn reasoning_switch() {
        let translated = |v: Value| translate_reasoning(&mut object(v));
        assert!(translated(json!({"reasoning": {"enabled": false}})));
        assert!(translated(json!({"reasoning": {"effort": " None "}})));
        assert!(translated(json!({"reasoning": {"effort": null}})));
        assert!(!translated(
            json!({"reasoning": {"enabled": 0, "effort": "low"}})
        ));
        assert!(!translated(json!({"reasoning": false})));
        assert!(!translated(json!(
            {"reasoning": {"enabled": false}, "reasoning_effort": null})));
    }

    #[test]
    fn aliases() {
        for bad in [
            "[]",
            r#"{"a": 1}"#,
            r#"{"a": {}}"#,
            r#"{"a": {"model": ""}}"#,
            "{",
        ] {
            assert!(load_aliases(bad).is_err(), "{bad}");
        }
        assert!(load_aliases("  ").unwrap().is_empty());
        let map = load_aliases(r#"{"f": {"model": "m", "reasoning_effort": "none"}}"#).unwrap();
        let mut data = object(json!({"model": "f", "reasoning": {}, "x": 1}));
        assert!(apply_alias(&mut data, &map));
        assert_eq!(
            Value::Object(data).to_string(),
            r#"{"model":"m","x":1,"reasoning_effort":"none"}"#
        );
        assert!(!apply_alias(&mut object(json!({"model": ["f"]})), &map));
    }

    #[test]
    fn parses_what_python_parses() {
        let body = br#"{"a":"\ud83d x \ud83d\ude00 \\ud800","b":[NaN,-Infinity,Infinity,-1]}"#;
        let document = parse(body).expect("lenient parse");
        let text = String::from_utf8(serialize(&document)).unwrap();
        assert_eq!(
            text,
            "{\"a\":\"\\ud83d x \u{1f600} \\\\ud800\",\"b\":[NaN,-Infinity,Infinity,-1]}"
        );
        assert!(parse(b"\xef\xbb\xbf{}").is_some());
        assert!(parse(b"{").is_none());
        assert!(parse(b"{} x").is_none());
        let deep = |n: usize| {
            let nested = [vec![b'['; n], vec![b']'; n]].concat();
            [&b"{\"tools\":"[..], &nested, b"}"].concat()
        };
        assert!(parse(&deep(400)).is_some());
        assert!(parse(&deep(MAX_DEPTH + 1)).is_none());
    }

    #[test]
    fn untouched_fields_keep_their_text() {
        let body = br#"{"messages": [1.50, "\u00e9", 12345678901234567890123, 1e400], "model": "f",
            "reasoning": {}, "n":0.1000000000000000055511}"#;
        let mut document = parse(body).unwrap();
        assert_eq!(document.data.len(), 2); // the messages were not built
        let aliases = load_aliases(r#"{"f": {"model": "m", "n": 2, "reasoning_effort": "low"}}"#);
        assert!(apply_alias(&mut document.data, &aliases.unwrap()));
        assert_eq!(
            String::from_utf8(serialize(&document)).unwrap(),
            r#"{"messages":[1.50, "\u00e9", 12345678901234567890123, 1e400],"model":"m","n":2,"reasoning_effort":"low"}"#
        );
        for not_an_object in [&b"[1]"[..], b"3", b"{\"a\": 01}", b"{\"a\": \"\x01\"}"] {
            assert!(parse(not_an_object).is_none());
        }
    }

    fn round_trip(body: &str) -> String {
        String::from_utf8(serialize(&parse(body.as_bytes()).expect("parses"))).unwrap()
    }

    #[test]
    fn client_marker_characters_survive() {
        // NaN forces the lenient path
        for text in [
            "a\u{f8ff}s2024\u{f8ff}b",
            "\u{f8ff}size!\u{f8ff}",
            "ab\u{f8ff}nNaN\u{f8ff}cd",
            "\u{f8ff}",
            "\u{f8ff}m\u{f8ff}",
        ] {
            let body = format!(r#"{{"x":NaN,"a":"{text}","{text}":1}}"#);
            assert_eq!(round_trip(&body), body);
        }
        assert_eq!(
            round_trip(r#"{"x":NaN,"a":"\uF8FFs2024\uf8ff"}"#),
            "{\"x\":NaN,\"a\":\"\u{f8ff}s2024\u{f8ff}\"}"
        );
    }

    #[test]
    fn private_serde_keys_stay_keys() {
        for key in [
            "$serde_json::private::RawValue",
            "$serde_json::private::Number",
        ] {
            let body = format!(r#"{{"tools":{{"{key}":"[1,2]"}},"$defs":"$x"}}"#);
            assert_eq!(round_trip(&body), body);
            let escaped = body.replacen('$', "\\u0024", 1);
            assert_eq!(round_trip(&escaped), body);
        }
    }

    #[test]
    fn deep_messages_are_not_limited() {
        let body = [
            &b"{\"messages\":"[..],
            &vec![b'['; 100_000],
            &vec![b']'; 100_000],
            b"}",
        ]
        .concat();
        assert!(parse(&body).is_some());
    }

    #[test]
    fn truthiness() {
        for falsy in [
            json!(null),
            json!(false),
            json!(0),
            json!(0.0),
            json!(""),
            json!([]),
            json!({}),
        ] {
            assert!(!truthy(&falsy), "{falsy}");
        }
        assert!(truthy(&json!("m")) && truthy(&json!(5)));
    }
}
