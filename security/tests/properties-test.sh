#!/usr/bin/env bash
# Property tests for segflows.py and the wazuh cleanup script (Hypothesis). Uses the host's
# hypothesis when present; otherwise runs properties-test.py in a python:3.12-slim
# container as the calling user, with the module mounted read-only, so nothing is
# installed on the host and nothing is written into the checkout. Needs docker or
# a python3 with hypothesis and pyyaml.
#
#   ./tests/properties-test.sh            # PROP_EXAMPLES=N changes the example count
#   ./tests/properties-test.sh ConfigureWazuh   # arguments go to unittest: a class or class.test
set -uo pipefail
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
if PYTHONDONTWRITEBYTECODE=1 python3 -c 'import hypothesis, yaml' 2>/dev/null; then
  PYTHONDONTWRITEBYTECODE=1 exec python3 "$here/properties-test.py" "$@"
fi
command -v docker >/dev/null || { echo "properties-test.sh: needs docker or a python3 with hypothesis and pyyaml" >&2; exit 1; }
mod="${SECURITY_DIR_UNDER_TEST:-$(dirname "$here")}"
exec docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -e PROP_EXAMPLES="${PROP_EXAMPLES:-120}" -e SECURITY_DIR_UNDER_TEST=/m \
  -v "$mod":/m:ro -v "$here/properties-test.py":/t/properties-test.py:ro -w /tmp python:3.12-slim sh -c \
  'pip install -q --disable-pip-version-check --target /tmp/h hypothesis pyyaml >/dev/null 2>&1 && PYTHONPATH=/tmp/h python3 /t/properties-test.py "$@"' sh "$@"
