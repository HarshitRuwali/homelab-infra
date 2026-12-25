# Building the docs

These pages are a MkDocs site. Building it needs Python, and publishing it is
one workflow, shared by every stack in this repository.

## Locally

```bash
cd monitoring                       # from the repository root
python3 -m venv .venv
.venv/bin/pip install -r docs/requirements.txt

.venv/bin/mkdocs serve            # preview on http://127.0.0.1:8000
.venv/bin/mkdocs build            # render into site/
.venv/bin/mkdocs build --strict   # what the pipeline runs
```

!!! tip "`cd` into the stack first, or pass `-f`"
    There are four `mkdocs.yml` files in this repository, and `mkdocs` looks
    for one in the working directory. From the repository root, build this
    site with `mkdocs build -f monitoring/mkdocs.yml` instead.

!!! tip "Use `--strict` before pushing"
    It promotes broken internal links and pages missing from the nav into
    build failures instead of warnings you scroll past. The workflow uses it,
    so a non-strict build passing locally is not a guarantee.

### Dependencies

Pinned in `docs/requirements.txt` so a laptop and the CI runner render
identically:

```text
mkdocs==1.6.1
mkdocs-material==9.7.7
pymdown-extensions==11.0.1
markdown==3.10.3
```

!!! warning "All four requirements files must stay identical"
    The workflow installs every stack's file into **one** environment, so a
    version that differs between them is a resolver conflict in CI rather than
    a local inconvenience. Change one, change all four.

!!! warning "MkDocs is pinned to 1.x deliberately"
    MkDocs 2.0 removes the plugin system and rewrites theming with no
    migration path, which breaks mkdocs-material outright. Do not loosen
    `mkdocs==1.6.1` without rebuilding and checking the nav.

!!! bug "`uvx --with mkdocs-material` resolves unpinned"
    It is a fine way to take a quick look, but it can pull a pairing this
    repository has already been burned by. On pymdown-extensions 10.14 the
    superfences parser silently failed on any fence without an attribute list,
    so a ` ```yaml ` block became an inline code span and rendered as an
    unformatted paragraph. Only fences carrying `title="..."` survived, which
    is why the breakage looked random. Use the pinned venv for anything you
    intend to publish.

`site/` and `.venv/` are both gitignored.

## The other sites in this repository

One GitHub Pages site, five paths. **Every module has its own dedicated site**;
none is folded into another:

| Path | Built from | Covers |
|---|---|---|
| `/homelab-infra/` | `docs-landing/index.html`, a plain static file | the index |
| `/homelab-infra/monitoring/` | `monitoring/mkdocs.yml` | the central Grafana, Prometheus, Loki and Alloy stack |
| `/homelab-infra/ansible/` | `ansible/mkdocs.yml` | the fleet control plane: playbooks, roles, inventory |
| `/homelab-infra/memory/` | `memory/mkdocs.yml` | the semantic memory service and MCP server |
| `/homelab-infra/s3-backup/` | `s3-backup/mkdocs.yml` | off-site backup and restore |

!!! info "The four configs are deliberately near-identical"
    They differ only in `site_name`, `site_description`, `site_url`, `edit_uri`
    and `nav`. The theme, palette, feature flags and markdown extensions match
    exactly, and `docs/stylesheets/extra.css` and `docs/requirements.txt` are
    byte-identical copies. These are separate builds served under one domain,
    so a reader crossing between them should not notice a seam. **If you change
    theme, palette, extensions or pins in one, change all four.**

!!! warning "Links between sites must be absolute"
    Each site is its own MkDocs build and knows nothing of the others, so a
    relative path into a sibling site is a broken link that `--strict` will
    reject. Link across with the full published URL, for example
    `https://harshitruwali.github.io/homelab-infra/ansible/fleet/setup/`.

## Publishing

The repository-root `.github/workflows/deploy-docs.yml` publishes to GitHub
Pages. It is the only workflow that publishes docs.

```mermaid
flowchart LR
    PR["pull request"] --> B["build<br/>4 x mkdocs build --strict"]
    P["push to master"] --> B
    B --> L["+ landing page"]
    L -->|"push only"| D["deploy<br/>GitHub Pages"]
```

Pull requests run the **same** build but stop before publishing, so a broken
link is caught before it reaches `master` rather than after it is already live.
All four sites build on every run: a change to this stack's docs still rebuilds
the other three, which is what keeps a shared stylesheet honest.

### Triggers

Only `docs/**` or `mkdocs.yml` under one of the four stacks, `docs-landing/`,
or the workflow itself. Editing a playbook, a dashboard or application code
does not republish. `workflow_dispatch` republishes by hand from the Actions
tab without an empty commit.

Concurrency is `cancel-in-progress: false` on purpose: a half-finished Pages
deploy leaves the published site broken, so an in-flight deploy completes.

### What it cannot do

```yaml
permissions:
  contents: read     # checkout
  pages: write       # upload the artifact
  id-token: write    # claim the deployment
```

No `contents: write`, no repository secrets, no `ansible-playbook`, no SSH.
The workflow cannot push to the repository, cannot reach any host in the fleet,
and cannot touch a datastore. It turns Markdown into HTML and uploads it.

### Enabling Pages: a required manual step

**Settings** → **Pages** → **Source: GitHub Actions**

Do this once, before the first push. The site then appears at
`https://harshitruwali.github.io/homelab-infra/monitoring/`.

!!! bug "There is no way to automate it, and the errors do not say so"
    The first run failed here. `GET /repos/<owner>/<repo>/pages` returned
    **404**: Pages had simply never been enabled, and no message mentioned it.

    The obvious fix, `actions/configure-pages` with `enablement: true`, does
    not work either:

    ```text
    Warning: Get Pages site failed. Error: Not Found
    Error: Create Pages site failed.
           Error: Resource not accessible by integration
    ```

    Creating a Pages site is an **admin-level** API call, and `GITHUB_TOKEN`
    does not have admin rights regardless of the `pages: write` permission. So
    `configure-pages@v5` is used **without** `enablement`: it reads the
    configuration, and the configuration has to already exist. Only a personal
    access token would do it, and this workflow deliberately uses no secret.

Until Pages is enabled, the **build** job fails, at the `Configure GitHub Pages`
step, after every `mkdocs build --strict` has already passed. That step is
skipped on pull requests precisely so a docs-only PR does not go red for a
repository setting it cannot change.

!!! warning "`site_url` must match where it is served"
    `mkdocs.yml` sets `site_url` to the Pages project path. GitHub serves a
    project repo under `/<repo>/`, and this site lives in a subdirectory of
    that, so the trailing path matters: without it every canonical URL and
    every `sitemap.xml` entry points at the domain root. Change it if you move
    the site behind your own domain.

## Before you push

The workflow builds with `--strict`, but that does not check everything. Two
things are worth a glance by hand, because this repository is **public** and
the published site is public with it.

**Heading anchors.** `--strict` validates page-to-page links but not the
`#anchor` part, so a link to a renamed heading builds clean and 404s in the
browser.

**Site-specific data.** The docs are the easiest place for a real address to
end up, because examples get pasted from a working terminal. Everything here
should use `example.com`, RFC 5737 addresses (`192.0.2.0/24`), or the
documented Tailscale placeholders `100.64.0.11` and `.12`.

```bash
grep -rnE '10\.10\.[0-9]+\.[0-9]+|100\.(6[4-9]|[7-9][0-9]|1[0-2][0-9])\.' docs/
```

## Serving it yourself instead

`mkdocs build` renders a self-contained static site into `site/`. Serve it from
an nginx location, or `python3 -m http.server` for a quick look.

Nothing about these docs depends on GitHub. If any of this should not be
public, serve `site/` behind your existing auth and delete the workflow.

## Checking the tenant rules and dashboard

`ansible/tests/tenant-monitoring-test.py` guards the tenant monitoring files
against drift. It needs PyYAML, contacts no host and needs no network:

```bash
python3 -I ansible/tests/tenant-monitoring-test.py   # from the repository root
```

It parses `rules-tenant.yaml` and `tenant-activity.json`, checks that rule uids
and titles are unique across every rules file, that each tenant rule has a
severity and a runbook, that each dashboard panel has a datasource and that
every rule points at a real panel. It then confirms the files are picked up by
`grafana_alerting_static_files`, the dashboard role, the LXC installer and the
Compose mounts, and that [Alerting](../monitoring/alerting.md#tenant-and-lease-alerts),
[Dashboards](../monitoring/dashboards.md#tenant-activity), [Retention](../operations/retention.md#loki-retention-for-the-tenant-logs)
and the security module's wiring page still say what the files do. It does not
run a LogQL or PromQL query: that needs a live Loki or Prometheus, so test an
edited expression in Grafana Explore first.

`.github/workflows/checks.yml` runs only the release checks and
`deploy-docs.yml` only builds the docs, so neither runs this test: run it by
hand before pushing a change to these files.

## Checking every alert rule, dashboard and Compose file

Three scripts under `monitoring/tests/` run from the repository root. None
contacts a host.

```bash
python3 -I monitoring/tests/alert-rules-test.py
bash monitoring/tests/config-consistency-test.sh
bash monitoring/tests/grafana-env-test.sh
```

`grafana-env-test.sh` checks that a re-run of the LXC installer keeps the Matrix
values in Grafana's environment file. `alert-rules-test.py` checks each rule, dashboard and Compose service as a
finite set, so a pass covers every one of them. It covers:

- rule structure: unique uids and titles, valid `refId` references, provisioned
  datasources, group intervals the evaluator accepts
- Go templates in annotations (only `$labels`, `$values`, `$value` and
  Grafana's template functions expand; an unclosed or stray `}}` fails) and in
  labels (`.Labels.x`, never `$`), and no backticks in annotations. The
  availability rules the `grafana_alerting` role renders from the inventory are
  rendered for two made-up hosts and checked like the committed files
- the fixes that shaped the rules: every selector of every hardware query
  scoped to the hypervisor, the sensors-missing expression compared with its
  canonical form (operators included, freshness at most 300s), the one fan
  exclusion regex shared by rules and dashboards (a selector without it must be
  listed in `FAN_UNFILTERED_OK`), the LXC exclusions of the load rule,
  Compose-only container alerts, the drop rule's operator and the workstation
  exclusion, and the sid 2003068 split (the operator is checked, not the digits)
- routing: every policy receiver, mute interval and `{{ define }}` block a
  contact point names exists, the mute window never crosses midnight, the
  security route is first and matches `route=security`, only the info route is
  muted, and every `.yaml` or `.yml` rule file is listed in
  `grafana_alerting_static_files`
- that every metric a rule reads, other than the node, cAdvisor and nvidia
  families, is written by something in the repository, and that every
  `container_*` metric a rule or dashboard reads is delivered by Alloy (not
  matched by `alloy_cadvisor_drop_metrics_regex`, not in a cAdvisor group that
  `alloy_cadvisor_disabled_metrics` switches off)
- the age cap of Alloy's Docker log stage: below `reject_old_samples_max_age` of
  both Loki configs (Compose and the one `scripts/lxc-install.sh` writes) for
  the role default and for every override in the committed inventory, written as
  a Go duration. This is the only copy of the check; `ansible/tests` does not
  repeat it
- dashboards: valid JSON, unique uids, refresh no faster than 30s, one host
  per host dashboard, and a host name that exists elsewhere in the repository
  (nested dashboard folders included). The companion views listed in
  `COMPANION_DASHBOARDS` (`t7920-power.json`, which reads the GPU power from the
  `ubuntu-ai` guest) must show exactly their listed hosts
- Compose: loopback port binds that do not collide, images pinned to a version
  tag (not `latest` or `main`), loopback `*_BIND` defaults in `.env.example`,
  every variable documented there, one Prometheus retention default in
  `docker-compose.yml`, `.env.example` and `scripts/lxc-install.sh`, and a
  memory limit and a healthcheck on every service, none privileged or in the
  host PID namespace

Violations the test found in the shipped files and did not fix are listed in
`KNOWN_VIOLATIONS` in the script (file, what, why). The test prints them under
the check, and fails with "no longer a violation: remove it" once the file is
fixed, and fails on any other value of the same setting. Today they are the
`{{json .State.Health}}` runbook, the Compose Prometheus retention default
(`30d` against `7d`), the Compose services that have no memory limit or
healthcheck, and the collector that runs privileged in the host PID namespace.

It needs PyYAML and Jinja2 and runs itself in a `python:3.12-slim` container
when either is missing. `MONITORING_ROOT` and `REPO_ROOT` point it at another copy of the
tree. It does not run a PromQL or LogQL query. `config-consistency-test.sh`
runs `promtool` from the Prometheus image named in `docker-compose.yml` when
that image is present locally.
