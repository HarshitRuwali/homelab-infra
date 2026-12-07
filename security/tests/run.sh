#!/usr/bin/env bash
# Run every test for the security module. config-test.py needs only python3,
# bash and curl; properties-test.sh needs docker (or a python3 with hypothesis and
# pyyaml). Nothing here touches a host, a firewall or the network beyond the
# package download inside the container, and nothing is written into the
# checkout.
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" || exit 1

rc=0
printf '\n##### config-test.py\n'
PYTHONDONTWRITEBYTECODE=1 python3 -I ./config-test.py || rc=1
printf '\n##### properties-test.sh\n'
./properties-test.sh || rc=1
exit "$rc"
