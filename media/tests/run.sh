#!/usr/bin/env bash
# Run every test for the media module. Needs docker with the Compose plugin and
# python3 with PyYAML. walkman-test.sh runs a throwaway python container; no
# service of the stack is started and /opt/media is not touched.
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1

rc=0
for t in compose-test.sh docs-consistency-test.sh install-test.sh walkman-test.sh properties-test.py; do
  printf '\n##### %s\n' "$t"
  if [[ "$t" == *.py ]]; then PYTHONDONTWRITEBYTECODE=1 python3 -I ./"$t" || rc=1; else ./"$t" || rc=1; fi
done
exit "$rc"
