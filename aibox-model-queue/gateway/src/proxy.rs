//! One request through the proxy: authentication, rewrite, gate, upstream, relay.

use std::convert::Infallible;
use std::error::Error as StdError;
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, SystemTime};

use http_body_util::{BodyExt, Full};
use hyper::body::{Body, Bytes, Frame, Incoming, SizeHint};
use hyper::header::{self, HeaderMap, HeaderValue};
use hyper::{Method, Request, Response, StatusCode, Uri, Version};
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::client::legacy::Client;
use hyper_util::rt::{TokioExecutor, TokioTimer};
use serde_json::{json, Value};
use tokio::time::Sleep;

use crate::config::Config;
use crate::gate::{display, Gate, Permit};
use crate::{http, log, rewrite};

/// Paths that pin a model and therefore go through the gate.
const GATED_PATHS: [&str; 5] = [
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/embeddings",
    "/api/v0/chat/completions",
    "/api/v0/completions",
];
/// Bytes of an upstream error body written to the log when the upstream answers >= 400.
const ERROR_LOG_BYTES: usize = 300;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(30);
/// How long the rest of a refused body is still read, so the client can see the answer.
const LINGER: Duration = Duration::from_secs(30);

#[derive(Default)]
struct Stats {
    reasoning_off_translated: AtomicU64,
    reasoning_off_forwarded: AtomicU64,
    tool_schema_keywords_dropped: AtomicU64,
    alias_rewrites: AtomicU64,
}

pub struct App {
    pub config: Config,
    gate: Arc<Gate>,
    stats: Stats,
    client: Client<HttpConnector, Full<Bytes>>,
}

/// One line of the access log, written when the response is over.
struct Access {
    started: SystemTime,
    peer: String,
    line: String,
    referer: String,
    agent: String,
}

impl Access {
    fn new(request: &Request<Incoming>, peer: String) -> Option<Self> {
        if !log::enabled(log::INFO) {
            return None;
        }
        let header = |name| {
            request
                .headers()
                .get(name)
                .map_or("-".into(), |v: &HeaderValue| {
                    String::from_utf8_lossy(v.as_bytes()).into_owned()
                })
        };
        let version = if request.version() == Version::HTTP_10 {
            "1.0"
        } else {
            "1.1"
        };
        Some(Self {
            started: SystemTime::now(),
            peer,
            line: format!("{} {} HTTP/{version}", request.method(), request.uri()),
            referer: header(header::REFERER),
            agent: header(header::USER_AGENT),
        })
    }

    fn write(self, status: StatusCode, bytes: u64) {
        info!(
            "{} [{}] \"{}\" {} {bytes} \"{}\" \"{}\"",
            self.peer,
            log::local_time(self.started, c"%d/%b/%Y:%H:%M:%S %z"),
            self.line,
            status.as_u16(),
            self.referer,
            self.agent,
        );
    }
}

/// The upstream response being relayed. Owns the gate slot until the body ends or the
/// client goes away (hyper then drops the body, which also closes the upstream).
pub struct Relay {
    upstream: Incoming,
    permit: Option<Permit>,
    /// Longest silence tolerated between chunks, counted only while waiting on upstream.
    read_timeout: Option<Duration>,
    deadline: Option<Pin<Box<Sleep>>>,
    waiting: bool,
    /// Set while an error answer still has to be logged.
    error_context: Option<String>,
    status: StatusCode,
    sent: u64,
    access: Option<Access>,
}

impl Drop for Relay {
    fn drop(&mut self) {
        if let Some(access) = self.access.take() {
            access.write(self.status, self.sent);
        }
    }
}

pub enum ResponseBody {
    Local(Full<Bytes>),
    Relay(Box<Relay>),
}

impl Body for ResponseBody {
    type Data = Bytes;
    type Error = Box<dyn StdError + Send + Sync>;

    // Our own answers have a known length. A relayed one is re-framed, as in proxy.py.
    fn size_hint(&self) -> SizeHint {
        match self {
            ResponseBody::Local(full) => full.size_hint(),
            ResponseBody::Relay(_) => SizeHint::default(),
        }
    }

    fn is_end_stream(&self) -> bool {
        matches!(self, ResponseBody::Local(full) if full.is_end_stream())
    }

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let relay = match self.get_mut() {
            ResponseBody::Local(full) => {
                return Pin::new(full)
                    .poll_frame(cx)
                    .map_err(|never| match never {})
            }
            ResponseBody::Relay(relay) => relay,
        };
        loop {
            match Pin::new(&mut relay.upstream).poll_frame(cx) {
                Poll::Ready(Some(Ok(frame))) => {
                    relay.waiting = false;
                    // trailers are not relayed
                    let Ok(data) = frame.into_data() else {
                        continue;
                    };
                    if let Some(context) = relay.error_context.take() {
                        let excerpt = &data[..data.len().min(ERROR_LOG_BYTES)];
                        warning!("{context}: {}", String::from_utf8_lossy(excerpt));
                    }
                    relay.sent += data.len() as u64;
                    return Poll::Ready(Some(Ok(Frame::data(data))));
                }
                Poll::Ready(Some(Err(error))) => {
                    error!("upstream failed mid-response: {}", chain(&error));
                    relay.permit = None;
                    return Poll::Ready(Some(Err(error.into())));
                }
                Poll::Ready(None) => {
                    relay.permit = None;
                    return Poll::Ready(None);
                }
                Poll::Pending => break,
            }
        }
        let Some(limit) = relay.read_timeout else {
            return Poll::Pending;
        };
        let Some(until) = tokio::time::Instant::now().checked_add(limit) else {
            return Poll::Pending;
        };
        let deadline = relay
            .deadline
            .get_or_insert_with(|| Box::pin(tokio::time::sleep_until(until)));
        if !relay.waiting {
            relay.waiting = true;
            deadline.as_mut().reset(until);
        }
        match deadline.as_mut().poll(cx) {
            Poll::Ready(()) => {
                error!("upstream timed out mid-response");
                relay.permit = None;
                Poll::Ready(Some(Err("upstream read timeout".into())))
            }
            Poll::Pending => Poll::Pending,
        }
    }
}

fn chain(error: &dyn StdError) -> String {
    let mut text = error.to_string();
    let mut source = error.source();
    while let Some(cause) = source {
        text.push_str(": ");
        text.push_str(&cause.to_string());
        source = cause.source();
    }
    text
}

fn timed_out(error: &(dyn StdError + 'static)) -> bool {
    let mut next = Some(error);
    while let Some(cause) = next {
        if cause
            .downcast_ref::<std::io::Error>()
            .is_some_and(|e| e.kind() == std::io::ErrorKind::TimedOut)
        {
            return true;
        }
        next = cause.source();
    }
    false
}

fn local(status: StatusCode, content_type: &'static str, body: Vec<u8>) -> Response<ResponseBody> {
    let mut response = Response::new(ResponseBody::Local(Full::new(body.into())));
    *response.status_mut() = status;
    response
        .headers_mut()
        .insert(header::CONTENT_TYPE, HeaderValue::from_static(content_type));
    response
}

fn json_response(status: StatusCode, value: &Value) -> Response<ResponseBody> {
    local(
        status,
        "application/json; charset=utf-8",
        http::python_dumps(value),
    )
}

fn error_response(status: StatusCode, message: &str, kind: &str) -> Response<ResponseBody> {
    json_response(
        status,
        &json!({"error": {"message": message, "type": kind}}),
    )
}

/// Read and discard what is left of a request body in the background.
fn drain(mut body: Incoming) {
    if !body.is_end_stream() {
        tokio::spawn(async move {
            let _ = tokio::time::timeout(LINGER, async {
                while let Some(Ok(_)) = body.frame().await {}
            })
            .await;
        });
    }
}

enum ReadError {
    TooLarge(Incoming),
    Client,
}

async fn read_body(mut body: Incoming, limit: Option<usize>) -> Result<Bytes, ReadError> {
    let announced = usize::try_from(body.size_hint().lower()).unwrap_or(usize::MAX);
    let mut first: Option<Bytes> = None;
    let mut joined: Vec<u8> = Vec::new();
    let mut length = 0usize;
    while let Some(frame) = body.frame().await {
        let Ok(data) = frame.map_err(|_| ReadError::Client)?.into_data() else {
            continue;
        };
        length += data.len();
        if limit.is_some_and(|max| length > max) {
            return Err(ReadError::TooLarge(body));
        }
        // A body that arrives in one piece is not copied.
        if joined.is_empty() && first.is_none() {
            first = Some(data);
            continue;
        }
        if let Some(head) = first.take() {
            let expected = announced.min(limit.unwrap_or(32 << 20));
            joined.reserve(expected.max(head.len() + data.len()));
            joined.extend_from_slice(&head);
        }
        joined.extend_from_slice(&data);
    }
    Ok(first.unwrap_or_else(|| joined.into()))
}

impl App {
    pub fn new(config: Config) -> Self {
        let mut connector = HttpConnector::new();
        connector.set_nodelay(true);
        connector.set_connect_timeout(Some(CONNECT_TIMEOUT));
        let client = Client::builder(TokioExecutor::new())
            .pool_idle_timeout(Duration::from_secs(15))
            .pool_timer(TokioTimer::new())
            .build(connector);
        Self {
            config,
            gate: Arc::default(),
            stats: Stats::default(),
            client,
        }
    }

    pub async fn handle(
        self: Arc<Self>,
        request: Request<Incoming>,
        peer: String,
    ) -> Result<Response<ResponseBody>, Infallible> {
        let access = Access::new(&request, peer);
        let mut response = self.respond(request).await;
        let status = response.status();
        match response.body_mut() {
            ResponseBody::Relay(relay) => relay.access = access,
            ResponseBody::Local(body) => {
                if let Some(access) = access {
                    access.write(status, body.size_hint().exact().unwrap_or(0));
                }
            }
        }
        Ok(response)
    }

    fn authorized(&self, headers: &HeaderMap) -> bool {
        if self.config.token.is_empty() {
            return true;
        }
        let supplied = headers
            .get(header::AUTHORIZATION)
            .map_or(&b""[..], HeaderValue::as_bytes);
        let expected = [b"Bearer ", self.config.token.as_slice()].concat();
        http::constant_time_eq(supplied, &expected)
    }

    fn status(&self) -> Response<ResponseBody> {
        let (current, active, queued) = self.gate.snapshot();
        let count = |c: &AtomicU64| c.load(Ordering::Relaxed);
        json_response(
            StatusCode::OK,
            &json!({
                "upstream": self.config.upstream,
                "auth": !self.config.token.is_empty(),
                "current_model": current,
                "active": active,
                "queued": queued,
                "reasoning_off_translated": count(&self.stats.reasoning_off_translated),
                "reasoning_off_forwarded": count(&self.stats.reasoning_off_forwarded),
                "tool_schema_keywords_dropped": count(&self.stats.tool_schema_keywords_dropped),
                "alias_rewrites": count(&self.stats.alias_rewrites),
            }),
        )
    }

    /// The model to gate on and, when something had to change, the new body.
    fn rewrite(&self, path: &[u8], body: &[u8]) -> (Option<Value>, Option<Vec<u8>>) {
        let Some(mut document) = rewrite::parse(body) else {
            return (None, None);
        };
        let data = &mut document.data;
        let add = |counter: &AtomicU64, n: u64| counter.fetch_add(n, Ordering::Relaxed);
        let mut changed = rewrite::apply_alias(data, &self.config.aliases);
        if changed {
            add(&self.stats.alias_rewrites, 1);
        }
        let model = data.get("model").filter(|m| rewrite::truthy(m)).cloned();
        // every gated path except embeddings carries the reasoning switch and tools
        if path != b"/v1/embeddings" {
            let shown = || model.as_ref().map_or("None".into(), display);
            let dropped = rewrite::clean_tool_schemas(data);
            if dropped > 0 {
                add(&self.stats.tool_schema_keywords_dropped, dropped);
                debug!(
                    "dropped {dropped} grammar-hostile schema keywords (model={})",
                    shown()
                );
            }
            let translated = rewrite::translate_reasoning(data);
            if translated {
                add(&self.stats.reasoning_off_translated, 1);
                debug!("reasoning off -> reasoning_effort=none (model={})", shown());
            }
            changed |= translated || dropped > 0;
            if data.get("reasoning_effort").and_then(Value::as_str) == Some("none") {
                add(&self.stats.reasoning_off_forwarded, 1);
            }
        }
        (model, changed.then(|| rewrite::serialize(&document)))
    }

    async fn respond(&self, request: Request<Incoming>) -> Response<ResponseBody> {
        let (parts, incoming) = request.into_parts();
        let raw_path = parts.uri.path();
        let (forward_path, route) = if raw_path.starts_with('/') {
            http::normalize_path(raw_path)
        } else {
            ("/".to_owned(), b"/".to_vec()) // "*" and authority-form targets
        };
        let shown_path = String::from_utf8_lossy(&route).into_owned();
        let method = parts.method;

        if !self.authorized(&parts.headers) {
            drain(incoming);
            let mut response = error_response(
                StatusCode::UNAUTHORIZED,
                "missing or invalid bearer token",
                "unauthorized",
            );
            response
                .headers_mut()
                .insert(header::WWW_AUTHENTICATE, HeaderValue::from_static("Bearer"));
            return response;
        }
        if route == b"/_proxy/status" && (method == Method::GET || method == Method::HEAD) {
            drain(incoming);
            return self.status();
        }

        let mut body = match read_body(incoming, self.config.max_body).await {
            Ok(body) => body,
            Err(ReadError::TooLarge(rest)) => {
                drain(rest);
                warning!(
                    "rejected {method} {shown_path}: body exceeds {:?} MiB",
                    self.config.max_body_mb
                );
                return error_response(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    &format!(
                        "request body exceeds the {} MiB limit (MODEL_PROXY_MAX_BODY_MB)",
                        http::format_g(self.config.max_body_mb)
                    ),
                    "request_entity_too_large",
                );
            }
            // nobody is left to read this
            Err(ReadError::Client) => {
                return local(StatusCode::BAD_REQUEST, "text/plain", Vec::new())
            }
        };

        let mut model = None;
        if !body.is_empty() && GATED_PATHS.iter().any(|p| p.as_bytes() == route) {
            let (wanted, rewritten) = self.rewrite(&route, &body);
            model = wanted;
            if let Some(rewritten) = rewritten {
                body = rewritten.into();
            }
        }
        let shown_model = model.as_ref().map_or("None".into(), display);

        let permit = match model {
            Some(model) => match self.gate.acquire(model, self.config.acquire_timeout).await {
                Some(permit) => Some(permit),
                None => {
                    error!("timed out waiting for the box: {method} {shown_path} (model={shown_model})");
                    let mut response = local(StatusCode::GATEWAY_TIMEOUT, "text/plain", Vec::new());
                    response
                        .headers_mut()
                        .insert(header::CONNECTION, HeaderValue::from_static("close"));
                    return response;
                }
            },
            None => None,
        };

        let mut target = format!("{}{forward_path}", self.config.upstream);
        if let Some(query) = parts.uri.query().filter(|q| !q.is_empty()) {
            target.push('?');
            target.push_str(query);
        }
        let unreachable = |why: String| {
            warning!("upstream unreachable: {method} {shown_path}: {why}");
            error_response(
                StatusCode::BAD_GATEWAY,
                "upstream unreachable",
                "bad_gateway",
            )
        };
        let upstream_timeout = || {
            warning!("upstream timed out before responding: {method} {shown_path}");
            error_response(
                StatusCode::GATEWAY_TIMEOUT,
                "upstream timed out",
                "gateway_timeout",
            )
        };
        let uri: Uri = match target.parse() {
            Ok(uri) => uri,
            Err(error) => return unreachable(error.to_string()),
        };
        let headers = self.upstream_headers(parts.headers, &method, body.is_empty());
        let mut outgoing = Request::new(Full::new(body));
        *outgoing.method_mut() = method.clone();
        *outgoing.uri_mut() = uri;
        *outgoing.headers_mut() = headers;

        let sent = self.client.request(outgoing);
        let outcome = match self.config.read_timeout {
            Some(limit) => match tokio::time::timeout(limit, sent).await {
                Ok(outcome) => outcome,
                Err(_) => return upstream_timeout(),
            },
            None => sent.await,
        };
        let upstream = match outcome {
            Ok(upstream) => upstream,
            Err(error) if timed_out(&error) => return upstream_timeout(),
            Err(error) => return unreachable(chain(&error)),
        };

        let (head, upstream) = upstream.into_parts();
        let status = head.status;
        let mut response_headers = head.headers;
        for name in [
            "content-length",
            "transfer-encoding",
            "connection",
            "keep-alive",
        ] {
            response_headers.remove(name);
        }
        let has_body = method != Method::HEAD
            && status != StatusCode::NO_CONTENT
            && status != StatusCode::NOT_MODIFIED;
        if has_body && !response_headers.contains_key(header::CONTENT_TYPE) {
            response_headers.insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/octet-stream"),
            );
        }
        let error_context = (status.as_u16() >= 400).then(|| {
            format!(
                "upstream {} for {method} {shown_path} (model={shown_model})",
                status.as_u16()
            )
        });
        let mut response = Response::new(ResponseBody::Relay(Box::new(Relay {
            upstream,
            permit,
            read_timeout: self.config.read_timeout,
            deadline: None,
            waiting: false,
            error_context,
            status,
            sent: 0,
            access: None,
        })));
        *response.status_mut() = status;
        *response.headers_mut() = response_headers;
        response
    }

    fn upstream_headers(&self, mut headers: HeaderMap, method: &Method, empty: bool) -> HeaderMap {
        for name in [
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
            "keep-alive",
            "expect",
        ] {
            headers.remove(name);
        }
        // The proxy token is for this proxy only; never forward it to the upstream.
        if !self.config.token.is_empty() {
            headers.remove(header::AUTHORIZATION);
        }
        // Nothing is decompressed here, so ask for an uncompressed answer.
        headers.insert(
            header::ACCEPT_ENCODING,
            HeaderValue::from_static("identity"),
        );
        let mut default = |name, value| {
            headers
                .entry(name)
                .or_insert(HeaderValue::from_static(value));
        };
        default(header::ACCEPT, "*/*");
        default(header::USER_AGENT, "model-queue");
        let carries_body = [Method::POST, Method::PUT, Method::PATCH].contains(method);
        if !empty || carries_body {
            default(header::CONTENT_TYPE, "application/octet-stream");
        }
        if empty && carries_body {
            default(header::CONTENT_LENGTH, "0");
        }
        headers
    }
}
