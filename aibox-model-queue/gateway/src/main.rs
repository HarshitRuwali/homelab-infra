//! `model-queue`: the Rust engine of the model queue proxy. `proxy.py` in the parent
//! directory is the specification; the differences are listed in `docs/index.md`.

#[global_allocator]
static ALLOCATOR: mimalloc::MiMalloc = mimalloc::MiMalloc;

#[macro_use]
mod log;
mod config;
mod gate;
mod http;
mod proxy;
mod rewrite;

use std::net::SocketAddr;
use std::os::fd::{AsFd, OwnedFd};
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::rt::{TokioIo, TokioTimer};
use socket2::{Domain, Protocol, Socket, Type};
use tokio::io::unix::AsyncFd;
use tokio::io::Interest;
use tokio::net::TcpListener;
use tokio::signal::unix::{signal, SignalKind};
use tokio::sync::watch;

use crate::config::Config;
use crate::proxy::App;

/// Idle client connections are closed after this long (aiohttp's keep-alive timeout).
const KEEPALIVE: Duration = Duration::from_secs(75);
/// How long in-flight responses may take to finish after SIGTERM (aiohttp's default).
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(60);

fn listen(address: SocketAddr) -> std::io::Result<TcpListener> {
    let socket = Socket::new(
        Domain::for_address(address),
        Type::STREAM,
        Some(Protocol::TCP),
    )?;
    socket.set_reuse_address(true)?;
    if address.is_ipv6() {
        socket.set_only_v6(true)?;
    }
    socket.bind(&address.into())?;
    socket.listen(128)?;
    socket.set_nonblocking(true)?;
    TcpListener::from_std(socket.into())
}

async fn bind(hosts: &[String], port: u16) -> Result<Vec<TcpListener>, String> {
    let mut addresses: Vec<SocketAddr> = Vec::new();
    for host in hosts {
        let found = tokio::net::lookup_host((host.as_str(), port))
            .await
            .map_err(|e| format!("cannot resolve {host}: {e}"))?;
        for address in found {
            if !addresses.contains(&address) {
                addresses.push(address);
            }
        }
    }
    addresses
        .into_iter()
        .map(|a| listen(a).map_err(|e| format!("cannot listen on {a}: {e}")))
        .collect()
}

/// Returns when the client has closed its sending side or the connection is broken.
///
/// hyper only notices that while its read buffer is empty, so a client that sent more
/// than its request (a stray CRLF, a pipelined request) would keep its gate slot and
/// its upstream request. This watches its own descriptor of the same socket: clearing
/// readiness here does not touch hyper's, and unread bytes wake it only when new ones
/// arrive, so it does not spin.
async fn hung_up(socket: std::io::Result<OwnedFd>) {
    let watched = socket.ok().and_then(|fd| {
        // SAFETY: the AsyncFd owns the OwnedFd, so the descriptor stays open, and the
        // same one, for as long as it is registered.
        unsafe { AsyncFd::register_with_interest(fd, Interest::READABLE) }.ok()
    });
    // Without a second descriptor (out of them) hyper's own detection still applies.
    let Some(watched) = watched else {
        return std::future::pending().await;
    };
    loop {
        let Ok(mut ready) = watched.readable().await else {
            return std::future::pending().await;
        };
        if ready.ready().is_read_closed() {
            return;
        }
        ready.clear_ready();
    }
}

async fn accept(listener: TcpListener, app: Arc<App>, stop: watch::Receiver<bool>) {
    let mut stopping = stop.clone();
    loop {
        let accepted = tokio::select! {
            accepted = listener.accept() => accepted,
            _ = stopping.changed() => return,
        };
        let (stream, peer) = match accepted {
            Ok(accepted) => accepted,
            Err(error) => {
                // e.g. out of file descriptors: do not spin
                error!("accept failed: {error}");
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            }
        };
        let _ = stream.set_nodelay(true);
        let app = app.clone();
        let mut stop = stop.clone();
        tokio::spawn(async move {
            let gone = hung_up(stream.as_fd().try_clone_to_owned());
            let service =
                service_fn(move |request| app.clone().handle(request, peer.ip().to_string()));
            let connection = http1::Builder::new()
                .timer(TokioTimer::new())
                .header_read_timeout(KEEPALIVE)
                .serve_connection(TokioIo::new(stream), service);
            tokio::pin!(connection, gone);
            // An error here is the client going away or the upstream failing mid-body.
            // Returning drops the connection, and with it the request in progress.
            tokio::select! {
                _ = connection.as_mut() => {}
                _ = gone.as_mut() => {}
                _ = stop.changed() => {
                    connection.as_mut().graceful_shutdown();
                    tokio::select! {
                        _ = connection => {}
                        _ = gone => {}
                    }
                }
            }
        });
    }
}

async fn serve(config: Config) -> Result<(), String> {
    let mut terminate = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut interrupt = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;
    let listeners = bind(&config.hosts, config.port).await?;
    info!(
        "model-queue proxy {}:{} -> {} (rust engine)",
        config.hosts.join(","),
        config.port,
        config.upstream
    );
    let app = Arc::new(App::new(config));
    let (stop, stopping) = watch::channel(false);
    for listener in listeners {
        tokio::spawn(accept(listener, app.clone(), stopping.clone()));
    }
    drop(stopping);
    tokio::select! {
        _ = terminate.recv() => {}
        _ = interrupt.recv() => {}
    }
    let _ = stop.send(true);
    // Every accept loop and connection holds a receiver until it is done.
    if tokio::time::timeout(SHUTDOWN_TIMEOUT, stop.closed())
        .await
        .is_err()
    {
        warning!("shutting down with responses still in flight");
    }
    Ok(())
}

fn run() -> Result<(), String> {
    let config =
        Config::load(|name| std::env::var_os(name).map(|v| v.to_string_lossy().into_owned()))?;
    log::set_level(config.log_level);
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?
        .block_on(serve(config))
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            error!("{message}");
            ExitCode::FAILURE
        }
    }
}
