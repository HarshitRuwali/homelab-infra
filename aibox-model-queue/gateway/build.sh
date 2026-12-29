#!/usr/bin/env bash
# Build the static x86_64 musl binary of the Rust engine in a pinned Rust container.
# Needs only docker. Output: dist/model-queue (gitignored).
#
#   ./build.sh                 build dist/model-queue
#   ./build.sh cargo <args>    run a cargo command in the same container (fmt, clippy, test)
#
# Environment:
#   MODEL_QUEUE_BUILD_CPUS   passed to docker --cpus when set
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# rust:1.100.1-alpine: the container's own target is x86_64-unknown-linux-musl.
IMAGE="rust:alpine@sha256:1906bb6dd3d6de828a5b0707f06fb35c1f1de4e79c3bceb0193df54e7caa6d32"
TARGET="x86_64-unknown-linux-musl"

mkdir -p "$HERE/dist" "$HERE/target"
run() {
  docker run --rm --platform linux/amd64 ${MODEL_QUEUE_BUILD_CPUS:+--cpus "$MODEL_QUEUE_BUILD_CPUS"} \
    -v "$HERE":/src -w /src \
    -v model-queue-cargo-registry:/usr/local/cargo/registry \
    -e HOST_IDS="$(id -u):$(id -g)" \
    -e SOURCE_DATE_EPOCH=0 \
    "$IMAGE" sh -ec "$1"
}
# Hand the build output back to the caller: the container runs as root.
CHOWN='trap "chown -R $HOST_IDS /src/target /src/dist /src/Cargo.lock 2>/dev/null || true" EXIT'

case "${1:-}" in
  "")
    run "$CHOWN
      cargo build --release --locked --target $TARGET
      install -m 755 target/$TARGET/release/model-queue dist/model-queue"
    echo "built: $HERE/dist/model-queue"
    ;;
  cargo)
    shift
    run "$CHOWN
      rustup component add rustfmt clippy >/dev/null 2>&1
      cargo $(printf '%q ' "$@")"
    ;;
  *)
    echo "usage: $0 [cargo <args>...]" >&2
    exit 2
    ;;
esac
