#!/usr/bin/env bash
# Property tests for segflows.py and the wazuh cleanup script (Hypothesis). Uses the host's
# hypothesis when present; otherwise runs properties-test.py in a python:3.12-slim
# container as the calling user, with the module mounted read-only, so nothing is
# installed on the host and nothing is written into the checkout. Needs docker or
# a python3 with hypothesis and pyyaml.
#
#   ./tests/properties-test.sh            # PROP_EXAMPLES=N changes the example count (default 100)
#   PROP_SEED=7 ./tests/properties-test.sh  # another set of draws; without it the draws are fixed
#   ./tests/properties-test.sh ConfigureWazuh   # arguments go to unittest: a class or class.test
set -uo pipefail
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
if PYTHONDONTWRITEBYTECODE=1 python3 -c 'import hypothesis, yaml' 2>/dev/null; then
  PYTHONDONTWRITEBYTECODE=1 exec python3 "$here/properties-test.py" "$@"
fi
command -v docker >/dev/null || { echo "properties-test.sh: needs docker or a python3 with hypothesis and pyyaml" >&2; exit 1; }
mod="${SECURITY_DIR_UNDER_TEST:-$(dirname "$here")}"
# Pinned: the Hypothesis version changes which inputs a seeded run draws, and a floating image changes the Python under test.
image='python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016'
exec docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  ${PROP_EXAMPLES:+-e PROP_EXAMPLES="$PROP_EXAMPLES"} ${PROP_SEED:+-e PROP_SEED="$PROP_SEED"} -e SECURITY_DIR_UNDER_TEST=/m \
  -v "$mod":/m:ro -v "$here/properties-test.py":/t/properties-test.py:ro -w /tmp "$image" sh -c \
  'pip install -q --disable-pip-version-check --target /tmp/h hypothesis==6.170.32 pyyaml==6.0.4 >/tmp/pip.log 2>&1 \
     || { echo "properties-test.sh: pip install failed (offline?)" >&2; tail -5 /tmp/pip.log >&2; exit 1; }
   PYTHONPATH=/tmp/h python3 /t/properties-test.py "$@"' sh "$@"
