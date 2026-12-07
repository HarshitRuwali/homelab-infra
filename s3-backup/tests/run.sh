#!/usr/bin/env bash
# Run the smoke test as root inside a throwaway container, so nothing on the
# host is touched and no packages are installed, then the property checks
# (tests/properties-test.py). Exits non-zero when either fails.
#
# The property checks only need the Python standard library. They run on the
# host's python3 when there is one (the retention check then drives a real
# restic through docker); otherwise inside python:3.12-slim, where the restic
# check is reported as skipped.
set -euo pipefail
REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
rc=0
docker run --rm \
  -v "$REPO:/opt/s3-backup:ro" \
  -e REPO=/opt/s3-backup \
  ubuntu:24.04 \
  bash /opt/s3-backup/tests/smoke-test.sh || rc=1

if command -v python3 >/dev/null 2>&1; then
  PYTHONDONTWRITEBYTECODE=1 python3 -I "$REPO/tests/properties-test.py" || rc=1
else
  docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e NO_DOCKER=1 \
    -v "$REPO:/w:ro" -w /w python:3.12-slim python3 -I tests/properties-test.py || rc=1
fi
exit "$rc"
