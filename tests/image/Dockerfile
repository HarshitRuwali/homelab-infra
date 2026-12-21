# The one image every module test suite runs in (tests/run.sh, CI). Build and
# run locally:
#
#   docker build -t homelab-test tests/image
#   docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/repo:ro -w /repo \
#     homelab-test ./tests/run.sh --tier fast
#
# CI builds it from this directory and tags it with a hash of tests/image/, so it
# is rebuilt only when this file or requirements.txt changes (see
# .github/workflows/test-image.yml). Tool versions come from the pinned images
# below, the same ones the modules ship (Prometheus from monitoring/, restic
# from s3-backup/docker/, Caddy from ingress/).

FROM caddy:2.11 AS caddy
FROM prom/prometheus:v2.55.1 AS prometheus
FROM restic/restic:0.17.3 AS restic
FROM docker:29-cli AS docker

FROM python:3.13-slim-trixie

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOMELAB_TEST_IMAGE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash bc ca-certificates coreutils curl dnsmasq-base file git gzip jq make \
      openssl perl procps rsync shellcheck sqlite3 tar util-linux xz-utils \
 && rm -rf /var/lib/apt/lists/*

COPY --from=caddy /usr/bin/caddy /usr/local/bin/caddy
COPY --from=prometheus /bin/promtool /usr/local/bin/promtool
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose

# install.sh and the unit templates name /usr/bin/python3, as Debian lays it out.
RUN ln -s /usr/local/bin/python3 /usr/bin/python3

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

# ansible-core ships no collections; ansible/tests/bastion-test.py syntax-checks
# playbooks that use this one. Keep it inside the range in ansible/requirements.yml.
RUN ansible-galaxy collection install ansible.posix:==2.2.2 -p /usr/share/ansible/collections

WORKDIR /repo
