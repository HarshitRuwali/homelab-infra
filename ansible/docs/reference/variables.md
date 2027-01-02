# Variables

The knobs that matter, where they live, and what they cost.

For how variable precedence works at all, see
[Ansible concepts](../getting-started/ansible-basics.md#variables-and-where-they-live).

!!! warning "Precedence"
    `group_vars/<group>/main.yml` beats vars set in the inventory file itself.
    Put site-specific values in `hosts.local.yml` and keep them **out** of
    `group_vars`, or a placeholder will silently win.

## Collector

`roles/alloy_collector/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `alloy_package_state` | `present` | never `latest`; bump deliberately with `-e alloy_package_state=latest` |
| `alloy_scrape_interval` | `15s` | |
| `alloy_journal_max_age` | `12h` | lower to `1h` on hosts with huge journals |
| `alloy_enable_docker` | `auto` | `auto` stats `/var/run/docker.sock` |
| `alloy_enable_process` | `false` | per-process metrics; **opt-in on cardinality grounds** |
| `alloy_process_keep_regex` | see file | the per-process metric names kept where `alloy_enable_process` is on; empty keeps all. The default keeps what the Host processes dashboard reads |
| `alloy_process_drop_memtypes` | `virtual\|swapped\|proportionalResident\|proportionalSwapped` | `memtype` values of `namedprocess_namegroup_memory_bytes` dropped; empty keeps all |
| `alloy_syslog_listener_port` | `""` | empty means no listener; `5514` in `group_vars/central` for the firewall's syslog (Suricata, filter log, resolver log, `pfstats`, `leaseflow`; any other program name is stored as `job="firewall-other"`) |
| `alloy_router_syslog_port` | `""` | empty means no router listener; `514` in `group_vars/central` for the ER605's UDP syslog (`job="er605-syslog"`); a port below 1024 adds the `CAP_NET_BIND_SERVICE` drop-in `alloy.service.d/30-bind-low-port.conf`. Needs the next row |
| `alloy_router_syslog_address` | `""` | the one IPv4 address the router listener binds; `10.10.0.129` (home-LAN leg) in `group_vars/central`. Required when the port is set; the role refuses empty, `0.0.0.0` and anything that is not an IPv4 address, so the port does not answer on the sandbox leg |
| `alloy_router_syslog_format` | `rfc3164` | `rfc3164`, `rfc5424` or `raw` (experimental in Alloy: the role then adds `--stability.level=experimental`). A datagram that does not parse is dropped and counted in `loki_source_syslog_parsing_errors_total`; switch to `raw` if the router's lines do not parse |
| `alloy_extra_scrape_targets` | `[]` | devices that cannot run Alloy, scraped by this host: `job`, `address`, `host`, `role`, optional `instance`, `interval`, `timeout`. `group_vars/central` lists the firewall's two exporters |
| `alloy_syslog_drop_filterlog_rules` | `[]` | filterlog rule labels dropped on arrival at the listener, on one interface only (the next row); empty keeps everything; `group_vars/central` lists OPNsense's default deny |
| `alloy_syslog_drop_filterlog_iface` | `vtnet0` | the interface the drop list applies to, as written in field 5 of a `filterlog` line: the firewall's WAN; must not be empty |
| `alloy_syslog_ratelimit_filterlog_rules` | `[]` | filterlog rule labels whose lines are kept at a few a second (rate 5, burst 20) and dropped beyond that; empty keeps everything; `group_vars/central` lists OPNsense's `<virusprot>` ban rule |
| `alloy_pve_firewall_log` | `false` | ships `/var/log/pve-firewall.log` to Loki as `job="pve-firewall"`; `host_vars/t7920.yml` turns it on |
| `alloy_rapl_group_read` | `false` | lets the alloy group read the Intel RAPL energy counters (`/sys/class/powercap/intel-rapl:*/energy_uj`, root-only since CVE-2020-8694) through the udev rule `/etc/udev/rules.d/70-alloy-rapl.rules`, so the rapl collector exports `node_rapl_*_joules_total`; off removes the rule and restores `root:root 0400`. `host_vars/t7920.yml` turns it on for the t7920 Power dashboard |
| `alloy_fs_mount_points_exclude` | see file | |
| `alloy_fs_types_exclude` | see file | |
| `alloy_systemd_unit_exclude` | see file | |
| `journald_system_max_use` | `""` | empty leaves journald's own default |
| `collector_basic_auth_required` | `true` | `false` on the central node |
| `alloy_gomemlimit_mib` | `auto` | Go memory limit in MiB: `auto` derives it from the host's memory, `0` turns it off (and removes the drop-in), a number fixes it |
| `alloy_gomemlimit_percent` | `12` | share of host memory used by `auto` |
| `alloy_gomemlimit_min_mib` | `96` | floor for `auto`, above the largest small-host heap measured |
| `alloy_gomemlimit_max_mib` | `256` | ceiling for `auto` |
| `alloy_memory_high_percent` | `150` | systemd `MemoryHigh` as a percentage of the limit; soft, never `MemoryMax` |
| `alloy_lxc_disabled_collectors` | see file | unix-exporter collectors an LXC guest does not run, because the hypervisor already exports them |
| `alloy_unix_disable_collectors` | the list above for hosts in the `lxc` group, else `[]` | the collectors actually disabled on this host; override per host |
| `alloy_unix_drop_metrics_regex` | thermal-throttle counters for `lxc` hosts, else `""` | metric names dropped from the host-unix job |
| `alloy_self_metrics_keep_regex` | see file | the Alloy self-metric families kept (`job="alloy"`); empty keeps all. Histogram buckets are always dropped when this is set |
| `alloy_cadvisor_disabled_metrics` | see file | cAdvisor metric groups switched off; replaces Alloy's own default list, so it repeats it |
| `alloy_cadvisor_drop_metrics_regex` | see file | cAdvisor families dropped after collection; empty disables |
| `alloy_loki_max_entry_age` | `160h` | Docker log lines older than this are dropped before sending, just inside Loki's 168h limit; empty disables |

!!! info "The memory limit and what it costs"
    Without a limit Alloy's Go runtime kept 126 to 460 MiB resident per host
    against 55 to 100 MiB of live heap (184 MiB on `cloud-services`). On the
    same binary and config, `GOMEMLIMIT=60MiB` took resident anonymous memory
    from 96 MiB to 52 MiB for about 1% of one core more CPU. The limit is soft:
    over it, the runtime collects more often rather than failing. The drop-in
    `/etc/systemd/system/alloy.service.d/20-memory.conf` adds `MemoryHigh`,
    which throttles and reclaims but never kills. The value is read from
    `/proc/meminfo` on the host, so no fact gathering is needed; inside an LXC
    that is the container's own limit.

!!! info "What an LXC guest does not export"
    A guest shares the hypervisor's kernel, so ZFS, softnet, schedstat,
    cpufreq, hwmon, disk and similar collectors report the **hypervisor's**
    values, identical on every guest and already exported by the hypervisor.
    Hosts in the `lxc` inventory group turn those collectors off. Dashboards
    read `node_hwmon_*` only for hypervisor and Raspberry Pi hosts and
    `node_disk_*` only on the hypervisor dashboard. To get a collector back on
    one guest, set `alloy_unix_disable_collectors` in its `host_vars` without it.

!!! note "Series that are never sent"
    The host-unix job drops `node_systemd_unit_state` for the `activating` and
    `deactivating` states (`active`, `inactive` and `failed` are queried), and
    the systemd collector no longer emits `node_systemd_unit_start_time_seconds`
    or `node_systemd_unit_tasks_*`. `node_systemd_service_restart_total` stays.

!!! warning "`alloy_enable_process` is off by default for a measured reason"
    It emits about **1000 series per host** (measured on `ubuntu-dev`: 47
    process groups, 1072 series) against a fleet head of ~52k. Enabling it
    everywhere is roughly a 20% jump in series, and at 7-day retention that is
    real disk on the central LXC, which has already hit 100% once.

    Turn it on where you would actually open a process view, and set it in
    `host_vars`, not with `-e`: a command-line override lasts one run, and the
    next `collectors.yml` pass would re-render the config without it and
    silently drop the metrics.

    ```yaml
    # inventory/host_vars/<host>.yml
    alloy_enable_process: true
    ```

!!! danger "Backslashes in these regexes"
    They land inside double quotes in the generated `.alloy` file, and Alloy
    uses **Go string escaping** there. A lone `\.` is an unknown escape
    sequence and `alloy fmt` rejects the whole config.

    Write `\\.` so the file contains `\\.`, which Alloy unescapes to the `\.`
    the regex engine wants. Keep these single-quoted in YAML.

### Firewall logs in Loki

Two log inputs, both off until a host asks for them. They add log streams, not
metrics. The firewall's rule counters are metrics and come from the hypervisor,
under [Proxmox guest NIC names](#proxmox-guest-nic-names).

**OPNsense, over syslog.** The firewall cannot run Alloy, so it sends syslog to
the listener `alloy_syslog_listener_port` opens (central node only). Each
stream's `job` is the sender's syslog program name when that is one of
`suricata` (as before), `filterlog`, `unbound`, `pfstats` and `leaseflow`; a sender with any
other program name gets `job="firewall-other"`. All carry `source="opnsense"`,
`host="opnsense"` and `role="firewall"`. A `filterlog` line also gets `iface`
and `action`, read from the fifth and seventh fields of its CSV, so one
segment's passes or blocks can be selected without scanning the rest. Each is
only taken when it is a value the firewall can write: `iface` one of `vtnet0` to
`vtnet99`, `lo0`, `enc0`, `pflog0`, `igb0` to `igb99` or `em0` to `em99`, and
`action` one of `pass`, `block`, `match`, `rdr`, `nat`, `binat`, `scrub`,
`rdr-anchor` or `nat-anchor`. A line whose field is anything else is still
stored, with no such label.

!!! warning "The listener cannot authenticate its senders"
    It is plain TCP syslog: anyone who can reach the port can connect and write
    any program name. Only the four names above become a `job`, so a stranger
    cannot mint streams by inventing names, but that bounds the `job` values;
    it does not prove who sent a line, and a sender that calls itself
    `filterlog` is stored as `filterlog`. The `iface` and `action` labels are
    read from the line itself, so they are no more trustworthy than the sender;
    only the fixed sets above can become a label, so they do not multiply
    streams. A forged line can still carry a valid interface and so escape the
    WAN-only drop, or be dropped by it. Keep the port reachable from the
    firewall only.

`alloy_syslog_drop_filterlog_rules` is a list of rule labels, the fourth field
of a `filterlog` line. A line carrying one is dropped before it is stored, but
only when it is on the interface `alloy_syslog_drop_filterlog_iface` names
(`vtnet0`, the WAN). A rule label does not name an interface, and the one
listed is OPNsense's default deny, which every interface can fire; dropping it
everywhere would hide what it catches on the lease and tenant segments.
`iface` is read from the line before this stage, so the value must be the
interface name exactly as `filterlog` writes it, and not empty. The labels are
joined with `|` into one regular expression, so write each as it is printed.
The list only has an effect where the listener is on, and an empty list keeps
every line.

```yaml
# inventory/group_vars/central/main.yml
alloy_syslog_drop_filterlog_rules:
  - 02f4bab031b57d1e30553ce08e0ec131   # the default deny, `block drop in log inet all`: dropped on the WAN side only
```

`02f4bab0...` is `block drop in log inet all`, an OPNsense automatic rule, so it
is the same on every install of the same release; check a label with `pfctl -sr
-v | grep <label>` on the firewall before reusing it. It shows no `on
<interface>` there, which is how to tell an interface-agnostic rule. On the WAN
it is home LAN broadcast and discovery, so it is dropped; on the lease and
tenant interfaces it shows out-of-state TCP and other default-denied traffic,
so it is kept. OPNsense's own filter log still keeps every line for 31 days.

!!! danger "Do not add `6125cb207f65033775d1069fdf6d0ccf` to the drop list"
    Its rule is labelled "let out anything from the firewall host itself" and
    is `pass out log route-to (vtnet0 10.10.0.1) inet from (vtnet0) to !
    (vtnet0:network)`. That reads like the firewall's own traffic, Unbound
    lookups and NTP, but pf translates NAT before it filters an outgoing
    packet, so the outbound leg of **every tenant and lease flow** (source the
    firewall's WAN address, with the translated source port) is logged under
    this label too. That line is what matches an abuse report (public IP,
    translated port, destination, time) to a VM, so it has to reach Loki. It
    adds about 1.5 lines a second. A test fails if it is listed.

`alloy_syslog_ratelimit_filterlog_rules` takes the same kind of list, but keeps
a rule's lines instead of dropping them: a line carrying one of these labels
passes only while the stream stays within a limit of 5 a second, after an
initial burst of 20, and the excess is dropped. Use it for a rule that fires on
every packet of a misbehaving source, where some lines are worth having and
hundreds a second are not. It applies after the drop list, uses the same
`|`-joined match on the fourth field, and, unlike the drop list, is not limited
to one interface. It likewise only has an effect where the listener is on. An
empty list keeps every line.

```yaml
# inventory/group_vars/central/main.yml
alloy_syslog_ratelimit_filterlog_rules:
  - add09fc915886757c300419fc2ecc1e6
```

That label is OPNsense's automatic `block <virusprot> hosts` rule. A source that
exceeds a per-source connection limit is banned for up to an hour, and this rule
logs every packet it sends meanwhile; the limit keeps a ban from flooding Loki.
As with the drop list, OPNsense's own filter log still has every line.

**Proxmox firewall, from a file.** With `alloy_pve_firewall_log: true`, Alloy
tails `/var/log/pve-firewall.log` and ships it as `job="pve-firewall"`. The
datacenter firewall's rules carry a log level, and what they drop lands in that
file, one line per event. `chain` (which rule fired) and `vmid` (which guest,
from the `PHYSIN=` or `PHYSOUT=` tap device) become labels; the rest of the
line is read at query time. The timestamp is taken from the line, so a backlog
after an Alloy restart lands at the right time. The Alloy user must be able to
read the file, which is `root:adm 640`; the role already adds it to `adm`.

```yaml
# inventory/host_vars/t7920.yml
alloy_pve_firewall_log: true
```

Only a Proxmox host has the file, so set it in that host's `host_vars`, not
in a group.

## SMART disk health

`roles/smart_metrics/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `smart_metrics_enabled` | `false` | **the only switch**; set `true` in `group_vars/metal` |
| `smart_metrics_oncalendar` | `*:0/15` | every 15 minutes, like `update_metrics` |
| `smart_metrics_randomized_delay` | `300` | staggers the fleet |
| `smart_metrics_nocheck` | `standby` | skips a spun-down drive rather than waking it |

!!! note "Inventory-gated, not autodetected, unlike `gpu_exporter`"
    Detecting SMART capability requires smartmontools to already be installed,
    so an autodetecting role would install it on every host to discover that
    almost none can use it, then report `changed` forever removing it again.
    It is also not guessable from the platform. One line in `group_vars/metal`
    is the honest way to express "this host has real disks", matching how
    `autoupdate` gates patching.

!!! danger "Never let `{` and `%` become adjacent in the exporter template"
    `templates/fleet-smart-metrics.j2` is rendered as Jinja before install, so
    a Prometheus format string like the obvious one for `name{labels} value`
    is read as a Jinja statement tag and the play dies with
    `Encountered unknown tag 's'`. The script builds that line by
    concatenation instead. This applies to comments too.

## Dell chassis fans

`roles/dell_fan_metrics/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `dell_fan_metrics_enabled` | `false` | **the only switch**; set `true` in `host_vars/t7920.yml` |
| `dell_fan_metrics_interval` | `30s` | each read is an SMI that briefly stalls every core; slower than the scrape on purpose |

Per host rather than per group: it is true of one Dell workstation, not of
bare metal in general. The role fails loudly if the host has no `/proc/i8k`.

## Dell fan boost

`roles/dell_fan_boost/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `dell_fan_boost_enabled` | `false` | **the only switch**; set `true` in `host_vars/t7920.yml` |
| `dell_fan_boost_channel` | `2` | the `dell_smm_hwmon` fan channel; 2 is CPU1 on a Precision 7920 |
| `dell_fan_boost_package` | `1` | the coretemp package that drives it |
| `dell_fan_boost_on_celsius` | `72` | boost at or above |
| `dell_fan_boost_off_celsius` | `60` | release at or below, once the hold is over |
| `dell_fan_boost_min_hold_seconds` | `120` | shortest boost |
| `dell_fan_boost_guard_celsius` | `80` | any other package this hot hands every fan back to the firmware |
| `dell_fan_boost_poll_seconds` | `5` | temperature reads are MSR-backed, no SMI |
| `dell_fan_boost_reassert_seconds` | `30` | fan writes are SMIs, so only this often while boosting |

The role refuses to install unless off < on < guard, and fails loudly if the
host has no `/proc/i8k` or no manual control on the chosen channel.

## TP-Link router poller

`roles/tplink_router_poll/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `tplink_router_poll_enabled` | `false` | **the switch**; set it in the host's inventory entry, not in git |
| `tplink_router_poll_name` | `""` | the `router` label, for example `blr`; required |
| `tplink_router_poll_url` | `http://192.168.0.1` | the router's web address on the LAN |
| `tplink_router_poll_username` | `admin` | the web login name |
| `tplink_router_poll_expected_mac` | `""` | the router's LAN MAC; required, and the password is only sent to it |
| `tplink_router_poll_interval` | `60` | seconds; each poll is a full login of about 1.2 s |
| `tplink_router_poll_syslog_port` | `0` | UDP port for the router's own log; `0` is off. The router's remote log setting must point here |
| `tplink_router_poll_keep_days` | `365` | days of raw JSONL kept on the host; the usage ledger is never pruned |
| `tplink_router_poll_library` | `tplinkrouterc6u==5.41.0` | pinned; the API is undocumented and encrypted |
| `tplink_router_poll_home` | `/opt/tplink-router-poll` | script and virtualenv |
| `tplink_router_poll_secret_dir` | `/etc/tplink-router-poll` | holds `password`, root:root 0600, placed by hand |
| `tplink_router_poll_data_dir` | `/var/lib/tplink-router-poll` | the JSONL days, the ledger `usage.db` and its daily `usage-snapshot.db` |
| `tplink_router_poll_textfile` | `{{ alloy_textfile_dir }}/tplink-router-{{ tplink_router_poll_name }}.prom` | the metrics file Alloy reads |
| `tplink_router_poll_mirror_from` | `""` | set on a **receiving** host to the poller host's inventory name; it then pulls the data dir nightly |
| `tplink_router_poll_mirror_dir` | `~/.local/share/tplink-router-<name>` | where the receiving host keeps the copy |

The router's MAC and address are site details, so they live in the local
inventory, not in `host_vars` in git.

## Internet outage probe

`roles/internet_probe/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `internet_probe_enabled` | `false` | **the switch**; set it in the host's inventory entry, not in git |
| `internet_probe_site` | `""` | the `site` label, for example `home`; required, lowercase letters, digits and dashes |
| `internet_probe_interval` | `5` | seconds between rounds |
| `internet_probe_timeout` | `2` | seconds each probe may take |
| `internet_probe_confirm_rounds` | `2` | consecutive failed rounds that confirm an outage; fewer are a blip |
| `internet_probe_gap_threshold` | `60` | seconds of silence since the last heartbeat that make a gap at start-up (power cut, reboot or stopped probe); a changed kernel boot id always does. Must be more than 45 (the heartbeat spacing plus 15 s); the role refuses less |
| `internet_probe_targets` | `[]` | `KIND:HOST:PORT` targets (`tcp`, `dns`, `http`); setting any replaces the built-in set, empty keeps it |
| `internet_probe_lan_targets` | `[]` | `NAME=[KIND:]HOST:PORT` LAN targets (inter-LAN connectivity), `KIND` `tcp` (default) or `dns`, set per host in the inventory; tcp is up when a connect succeeds or is refused, dns when the server answers an A query for `internet_probe_dns_name` with NOERROR and an answer (for example `adguard-resolve=dns:10.10.0.124:53`); never decides internet up/down |
| `internet_probe_paths` | `[]` | named internet paths, `NAME=KIND:HOST:PORT[,KIND:HOST:PORT...]` with `KIND` `tcp` or `dns`, set per host in the inventory; the role refuses malformed entries and repeated names; a path is up when any of its targets answers, and it never decides internet up/down |
| `internet_probe_gateway` | `""` | `HOST:PORT` of the gateway to probe; empty follows the default route, port 80 |
| `internet_probe_dns_name` | `one.one.one.one` | the name the `dns` probes ask for |
| `internet_probe_textfile_every` | `15` | seconds between metrics writes, the Alloy scrape interval |
| `internet_probe_home` | `/opt/internet-probe` | the script |
| `internet_probe_data_dir` | `/var/lib/internet-probe` | the ledger `outages.db`, never pruned or removed by the role |
| `internet_probe_textfile` | `{{ alloy_textfile_dir }}/internet-probe.prom` | the metrics file Alloy reads |

## Home device usage (port mirror)

`roles/mirror_usage/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `mirror_usage_enabled` | `false` | **the switch**; set it in the host's inventory entry, not in git |
| `mirror_usage_interface` | `nic0` | the NIC the router's mirror port is cabled to; letters, digits, underscores and dashes, at most 15; the unit brings it up and turns ARP and IPv6 off |
| `mirror_usage_router_macs` | `[]` | the router's LAN MAC address(es), lowercase with colons; required when enabled |
| `mirror_usage_local_cidrs` | `10.10.0.0/24`, `192.168.0.0/16`, `10.10.1.0/24`, `10.10.2.0/24` | IPv4 ranges that are LAN, never counted as internet |
| `mirror_usage_names` | `{}` | device names by MAC (`"aa:bb:cc:dd:ee:ff": tv`); letters, digits, dots, underscores and dashes; otherwise the DHCP hostname is used |
| `mirror_usage_site` | `home` | the `site` label |
| `mirror_usage_textfile_every` | `15` | seconds between metrics writes, the Alloy scrape interval |
| `mirror_usage_flush_every` | `60` | seconds between ledger flushes |
| `mirror_usage_stale_days` | `7` | a device unseen this long leaves the metrics; it stays in the ledger |
| `mirror_usage_rcvbuf` | `33554432` | receive buffer of the capture socket in bytes; the unit sets `net.core.rmem_max` to it and passes `--rcvbuf`; at least 212992 |
| `mirror_usage_home` | `/opt/mirror-usage` | the script |
| `mirror_usage_data_dir` | `/var/lib/mirror-usage` | the ledger `usage.db`, never pruned or removed by the role |
| `mirror_usage_textfile` | `{{ alloy_textfile_dir }}/mirror-usage.prom` | the metrics file Alloy reads |

## Lease history (PostgreSQL)

`roles/lease_history/defaults/main.yml`. Run by `playbooks/lease-history.yml`; see
[playbooks and roles](playbooks.md#lease_history).

| Variable | Default | Notes |
|---|---|---|
| `lease_history_enabled` | `false` | **the switch**; set it for the central host |
| `lease_history_portal_selector` | `{unit="gpu-lease-portal.service"}` | Loki stream of the portal's journal |
| `lease_history_host_selector` | `{host="t7920", job="systemd-journal"}` | Loki stream of the Proxmox host's journal, for the SSH logins |
| `lease_history_loki_url` | `http://127.0.0.1:3100` | Loki |
| `lease_history_first_days` | `29` | how far back the first run reads |
| `lease_history_db_host` | `memory` | inventory name of the PostgreSQL host; the setup runs there (delegated) |
| `lease_history_db_address` | the `ansible_host` of `lease_history_db_host` | where the collector and Grafana connect to |
| `lease_history_db_port` | `5432` | PostgreSQL port |
| `lease_history_db_name` | `lease_history` | the database the role creates; it never touches any other |
| `lease_history_db_writer` | `lease_history_writer` | owns schema `lease`; used by the collector |
| `lease_history_db_reader` | `lease_history_reader` | SELECT only; used by Grafana |
| `lease_history_db_container` | `postgres` | the docker container running PostgreSQL |
| `lease_history_db_superuser` | `jarvis` | the superuser the setup SQL runs as, over the container's local socket |
| `lease_history_db_admin_database` | `postgres` | the database that superuser connects to first |
| `lease_history_secret_dir` | `/etc/lease-history` | `writer.password` and `reader.password`, generated once, root 0700; never in git |
| `lease_history_home` | `/opt/lease-history` | the collector and its virtualenv |
| `lease_history_pg8000` | `pg8000==1.31.6` | the pure-python PostgreSQL driver |
| `lease_history_interval` | `5min` | how often it runs |
| `lease_history_textfile` | `{{ alloy_textfile_dir }}/lease-history.prom` | the metrics file Alloy reads |
| `lease_history_matrix_enabled` | `false` | post what happens on the portal, and a weekly summary, to the alert room; see [playbooks and roles](playbooks.md#lease_history) |
| `lease_history_matrix_url` | `http://127.0.0.1:{{ matrix_webhook_listen_port \| default(4785) }}/` | the `matrix_webhook` relay |
| `lease_history_matrix_env_file` | `{{ grafana_env_file \| default('/etc/default/grafana-monitoring') }}` | where the relay's key and the alert room are read from, as written by `grafana_alerting` |
| `lease_history_matrix_room` | `""` | internal id (`!...`) of another room to post to, with the relay's account in it; empty means the alert room |
| `lease_history_grafana_provisioning_dir` | `/etc/grafana/provisioning/datasources` | where `lease-history.yml` goes |
| `lease_history_grafana_group` | `grafana` | group of the datasource file, which holds the reader password |

## Network history (90-day tier, PostgreSQL, nethist)

`roles/network_history/defaults/main.yml`. Run by `playbooks/network-history.yml`; see
[playbooks and roles](playbooks.md#network_history).

| Variable | Default | Notes |
|---|---|---|
| `network_history_prometheus_bin` | `/usr/bin/prometheus` | the system Prometheus binary the 90-day tier reuses |
| `network_history_prometheus_listen` | `127.0.0.1:9091` | where the 90-day Prometheus listens (loopback only) |
| `network_history_central_prometheus` | `127.0.0.1:9090` | the central Prometheus it federates from |
| `network_history_prometheus_user` | `prometheus` | the user the 90-day Prometheus runs as |
| `network_history_prometheus_group` | `prometheus` | its group, also the group of the config directory |
| `network_history_prometheus_config_dir` | `/etc/prometheus-network` | holds `prometheus.yml` |
| `network_history_prometheus_data_dir` | `/var/lib/prometheus-network` | the 90-day TSDB |
| `network_history_retention_time` | `90d` | `--storage.tsdb.retention.time` |
| `network_history_retention_size` | `4GB` | `--storage.tsdb.retention.size`, a cap in case the series count grows |
| `network_history_scrape_interval` | `30s` | the federation interval, so the finest resolution of the 90-day tier |
| `network_history_memory_max` | `256M` | `MemoryMax` of the 90-day Prometheus |
| `network_history_federation_selectors` | `a list of `match[]` selectors` | exactly the metrics the network dashboards and the aggregator read; keep it narrow (the `node_network_*` selectors name the devices); `tests/network-history-test.py` checks the dashboards against it |
| `network_history_grafana_provisioning_dir` | `/etc/grafana/provisioning/datasources` | where `network-history.yml` goes |
| `network_history_grafana_group` | `grafana` | group of the datasource file (root:grafana 0640, it holds the reader password) |
| `network_history_db_host` | `memory` | inventory name of the PostgreSQL host; the database setup runs there (delegated) |
| `network_history_db_address` | the `ansible_host` of `network_history_db_host` (its inventory name if it has none) | the address Grafana, the aggregator and `nethist` connect to; set it only when clients reach the database on a different address than Ansible does |
| `network_history_db_port` | `5432` | PostgreSQL port |
| `network_history_db_name` | `net_history` | the database the role creates; it never touches any other |
| `network_history_db_writer` | `net_history_writer` | owns schema `net`; used by the aggregator |
| `network_history_db_reader` | `net_history_reader` | SELECT only, read-only sessions; used by Grafana and agents |
| `network_history_db_container` | `postgres` | the docker container running PostgreSQL on the database host |
| `network_history_db_superuser` | `jarvis` | the superuser the setup SQL runs as, over the container's local socket |
| `network_history_db_admin_database` | `postgres` | the database that superuser connects to first; psql would otherwise pick one named after the user, which need not exist |
| `network_history_secret_dir` | `/etc/net-history` | `writer.password` and `reader.password`, generated once, root 0700; never in git |
| `network_history_central_host` | `monitor-lxc` | inventory name of the host that holds the passwords; the client fetches the reader password from it |
| `network_history_home` | `/opt/net-history` | the aggregator script and its virtualenv |
| `network_history_pg8000` | `pg8000==1.31.6` | the pure-python PostgreSQL driver installed into the virtualenv |
| `network_history_loki_url` | `http://127.0.0.1:3100` | Loki, for the outage events |
| `network_history_timer_minute` | `"07"` | the minute of every hour the aggregator runs |
| `network_history_boot_delay` | `2min` | how long after boot the aggregator first runs |
| `network_history_textfile` | `{{ alloy_textfile_dir }}/net-history.prom` | the metrics file Alloy reads |
| `network_history_er605_selector` | `{host="ubuntu-dev", container="er605-poll"}` | Loki stream selector of the ER605 poller's journal lines (`wan_up` events) |
| `network_history_seed_from_central` | `true` | once after install, fill the daily rows from the central Prometheus |
| `network_history_seed_days` | `7` | how many days that seed covers (the central retention) |
| `network_history_client_enabled` | `false` | **the switch for the client**; set it in the host's inventory entry to install `nethist` and the skill |
| `network_history_client_user` | `{{ ansible_user }}` | the login user whose home gets `nethist` and the skills |
| `network_history_client_home` | `/home/{{ network_history_client_user }}` | that user's home |
| `network_history_client_fetch_password` | `true` | copy the reader password from the central host; false means you place `~/.config/net-history/reader.password` yourself (0600) |
| `network_history_client_image` | `postgres:16-alpine` | the pinned image `nethist` runs `psql` from |
| `network_history_skill_dirs` | `[.claude/skills, .agents/skills]` | skill directories under the home that get `network-history/SKILL.md` |
| `network_history_hermes_skill_dir` | `.hermes/skills` | added to the list when it exists on the client |
| `network_history_backup_enabled` | `false` | **the switch for the off-site backup of the history database**; set it in the client host's local inventory entry (needs `network_history_client_enabled`) |
| `network_history_backup_dir` | `/var/backups/net-history` | local dumps, root 0700 |
| `network_history_backup_keep` | `30` | newest dumps kept locally |
| `network_history_backup_remote_keep` | `14` | newest dumps kept on cloud-services |
| `network_history_backup_image` | `{{ network_history_client_image }}` | the pinned image `pg_dump` and `pg_restore --list` run from |
| `network_history_backup_password_file` | `{{ network_history_client_home }}/.config/net-history/reader.password` | the reader password `nethist` already uses |
| `network_history_backup_statement_timeout` | `"0"` | the `statement_timeout` the dump session sets (the reader role's default is 30 s) |
| `network_history_backup_container_user` | `"65534:65534"` | the user the dump container runs as; the pgpass file is chowned to it |
| `network_history_backup_script` | `/usr/local/sbin/net-history-backup` | the installed script |
| `network_history_backup_config_dir` | `/etc/net-history-backup` | holds the pinned `known_hosts` |
| `network_history_backup_textfile` | `{{ alloy_textfile_dir }}/net-history-backup.prom` | the metrics file Alloy reads |
| `network_history_backup_oncalendar` | `"*-*-* 00:30:00 UTC"` | when the dump runs; must be well before `s3-backup.timer` on cloud-services (01:30 UTC plus up to 30 min) |
| `network_history_backup_random_delay` | `15min` | `RandomizedDelaySec` of the timer |
| `network_history_backup_ssh_dest` | `""` | **required when enabled**: `user@host` of cloud-services (the user needs no sudo) |
| `network_history_backup_ssh_host_fingerprint` | `""` | **required when enabled**: `SHA256:...` of its ed25519 host key; the deploy fails when `ssh-keyscan` returns another key, and only a matching key is pinned |
| `network_history_backup_ssh_port` | `22` | its SSH port |
| `network_history_backup_ssh_key` | `/etc/net-history-backup/id_ed25519` | the private key the root-run service uses (`IdentitiesOnly`). The role generates it (ed25519, no passphrase, root 0600, `.pub` 0644) when the file is missing and never replaces an existing one; point it at your own key to use that instead (its `.pub` must sit next to it). It is authorised on cloud-services for the receiver only, see [playbooks](playbooks.md#network_history) |
| `network_history_backup_ssh_from` | `[]` | **required when enabled**: list of IPv4 addresses or IPv4 CIDRs cloud-services sees the backup connect from; written into `from="..."` on the authorised key. The deploy fails on an empty list, on anything that is not IPv4 or IPv4 CIDR, and on `0.0.0.0` or any `/0` |
| `network_history_backup_receiver` | `/usr/local/libexec/net-history-receive` | where the receiver is installed on cloud-services (root:root 0755); the key's forced `command=` |
| `network_history_backup_remote_host` | `cloud-services` | inventory name of that host, where the destination directory is created |
| `network_history_backup_remote_incoming_dir` | `/var/lib/s3-backup/extra/.incoming-net-history` | where a copy is written before it is moved into place; it must be outside the destination directory (so s3-backup never sees a half-written file); part files older than a day are removed |
| `network_history_backup_remote_dir` | `/var/lib/s3-backup/extra/net-history` | the destination directory, owned by the SSH user; `EXTRA_BACKUP_PATHS` on cloud-services must include it |

## OPNsense API exporter

`roles/opnsense_exporter/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `opnsense_exporter_enabled` | `false` | **the switch**; set it in the host's inventory entry |
| `opnsense_exporter_image` | `ghcr.io/athennamind/opnsense-exporter:0.0.19` | pinned; flags change between releases |
| `opnsense_exporter_address` | `10.10.50.1` | the firewall's LAN address, where its API listens on port 80 |
| `opnsense_exporter_protocol` | `http` | |
| `opnsense_exporter_instance` | `opnsense` | the `opnsense_instance` label |
| `opnsense_exporter_listen` | `""` | `address:port` on this host; required, and scraped by the central Alloy |
| `opnsense_exporter_disable` | `[wireguard, openvpn, ipsec, carp, kea-dhcpv6]` | collectors for features the firewall does not run |
| `opnsense_exporter_home` | `/opt/opnsense-exporter` | the compose file |
| `opnsense_exporter_secret_dir` | `/etc/opnsense-exporter` | `api_key` and `api_secret`, owner 65534, mode 0400, placed by hand |

## ER605 SNMP monitoring

`roles/er605_snmp/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `er605_snmp_enabled` | `false` | **the switch**; set it in the host's inventory entry |
| `er605_snmp_router` | `10.10.0.1` | the ER605's LAN address, where SNMP is read |
| `er605_snmp_auth_name` | `er605` | the auth module in `auth.yml` |
| `er605_snmp_wans` | `[{name: wan1, interface: eth1, pppoe: pe-wan1_poe, isp: ""}]` | the router's WANs, one entry per ISP: `interface` is the ER605 ifName without `default/`, `pppoe` the session interface (empty when the WAN is not PPPoE), `isp` a label. Names are lowercase letters, digits and dashes; names and interfaces must be unique. Ledger history from before this variable is `wan1` |
| `er605_snmp_exporter_image` | `prom/snmp-exporter:v0.29.0` | pinned by tag; flags and module names change between releases |
| `er605_snmp_poll_image` | `python:3.13-slim` | runs the stdlib poller |
| `er605_snmp_listen` | `127.0.0.1:9116` | where the exporter listens; loopback, only the poller reads it |
| `er605_snmp_interval` | `30` | seconds between polls; at least 10 |
| `er605_snmp_keep_days` | `400` | days of raw CSV kept (gzipped after 2); the ledger `usage.db` is never pruned |
| `er605_snmp_replace_manual` | `false` | `true` lets the role `docker rm -f` containers named `er605-snmp` or `er605-poll` that are not part of its compose project; otherwise it stops and prints the command |
| `er605_snmp_home` | `/opt/er605-snmp` | the poller script and the compose file |
| `er605_snmp_secret_dir` | `/etc/er605-snmp` | holds `auth.yml`, `root:root` 0600, placed by hand |
| `er605_snmp_data_dir` | `/var/lib/er605-snmp` | the raw CSV days and the ledger `usage.db` |
| `er605_snmp_textfile` | `{{ alloy_textfile_dir }}/er605.prom` | the metrics file Alloy reads |

## Proxmox guest NIC names

`roles/pve_guest_metrics/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `pve_guest_metrics_enabled` | `false` | **the only switch**; set `true` in `group_vars/metal` |
| `pve_guest_metrics_oncalendar` | `*:0/5` | every 5 minutes, so a new guest is named quickly |
| `pve_guest_metrics_randomized_delay` | `60` | seconds of jitter |

node_exporter on a Proxmox VE node already reports every guest NIC, because
each one has a host-side device: `tap<vmid>i<n>` for a VM, `veth<vmid>i<n>` for
a container. This role writes `fleet_pve_guest_nic_info`, the join key that
names those counters, for the Guest Traffic dashboard. The same script also
reports on the tenant VMs. The guest list is one `pvesh` call; each guest's
config is read from its file under `/etc/pve/nodes/<node>/`, because starting
`pvesh` once per guest cost about 20 seconds of CPU per run. The metric
reference is in the monitoring docs, under
[Proxmox guest NICs](https://harshitruwali.github.io/homelab-infra/monitoring/reference/metrics/#proxmox-guest-nics).

### What it writes

One file, `fleet-pve-guests.prom`, written atomically by
`/usr/local/bin/fleet-pve-guests` every 5 minutes and at boot.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fleet_pve_guest_nic_info` | gauge, always `1` | `device`, `guest`, `vmid`, `type`, `nic`, `bridge` | one series per guest NIC; the join key for `node_network_*` |
| `fleet_pve_tenant_conntrack_entries` | gauge | `vmid`, `guest`, `ip`, `segment` | conntrack entries whose **original source** is the tenant VM's address |
| `fleet_pve_tenant_policed_packets_total` | counter | `vmid`, `guest`, `segment` | packets the packet-rate limit on the tenant VM's tap has dropped |
| `fleet_pve_tenant_packet_limit_active` | gauge | `vmid`, `guest`, `segment` | `1` when the packet-rate limit is on the tap of a running lease VM, `0` when it has been lost; lease VMs only |
| `fleet_pve_tenant_firewall_active` | gauge | `vmid`, `guest`, `segment` | `1` only when the hypervisor firewall is fully in force for a running tenant VM, `0` when any part is missing |
| `fleet_pve_firewall_dropped_packets_total` | counter | `chain`, `family`, `rule` | packets the `tenant` and `lease` firewall groups dropped, per address family (`ipv4` or `ipv6`) |
| `fleet_pve_guest_nics_total` | gauge | none | guest NICs named on this node; written even when it is `0` |
| `fleet_pve_guests_collection_timestamp_seconds` | gauge | none | when the last complete collection finished |

**Tenant VMs.** A VM whose Proxmox config has the tag `tenant` is a tenant VM,
whether it is the owner's own work VM or one let to someone else, and gets one
`fleet_pve_tenant_conntrack_entries` series. Containers are never tenants, so a
tag on one is ignored. `segment` is `lease` when the VM also has the tag
`lease`, otherwise `work`. The address is the first one in
`[IPSET ipfilter-net0]` in `/etc/pve/firewall/<vmid>.fw`; a VM with no firewall
file or no entry there gets no series. A VM with no tracked connections reads
`0`. A connection counts for the host that opened it: an SSH session from
OPNsense into a tenant counts for OPNsense's address, not the tenant's.

The table comes from `/usr/sbin/conntrack -L` (the `conntrack` package,
conntrack-tools), because the hypervisor's Proxmox kernel (7.0.14-pve) has no
`/proc/net/nf_conntrack`. The role does not install it; it fails the play
instead when `/usr/sbin/conntrack` is missing on a host where
`pve_guest_metrics_enabled` is true, because without it every run would fail
and every metric in the file would go stale. Install the `conntrack` package on
the hypervisor first. The output is streamed a line at a time and never held,
so a table of a million entries in a flood costs no more memory than a small
one, and it is run once for all tenants, however many there are, and only when
at least one has an address. A successful exit with no entries is an empty
table and every tenant reads `0`. A missing binary, a nonzero exit or a run
longer than 60 seconds is a failed read.

**Packet-rate limit.** The hookscript for leased VMs puts a `matchall` police
filter at preference 5 on the ingress of the VM's tap, `tap<vmid>i0`, which is
the guest-to-host direction. `fleet_pve_tenant_policed_packets_total` is the
number of packets that filter has dropped, so a value that keeps rising means a
tenant is hitting the ceiling. It needs no address, and every VM with the
`tenant` tag is a candidate, `segment` as above. A VM gets no series while it
is stopped, or if its tap has no preference-5 police filter (it was started
before the limit existed, say); neither is an error.

`fleet_pve_tenant_packet_limit_active` is the other side of that: it says
whether the filter is there at all. It is written for every **running** VM with
**both** tags `tenant` and `lease`, and for no other: a work VM is not capped,
so its absence of a limit is normal, and a stopped VM has no tap, so it gets no
series. It is `1` when the preference-5 police filter is on the tap and `0`
when it is not. The `0` matters because Proxmox's hot NIC update deletes the
whole ingress qdisc, so a running lease can lose its ceiling while everything
else looks normal, and a tap without the filter produces no
`fleet_pve_tenant_policed_packets_total` series to notice. A tap with no
ingress qdisc lists nothing to `tc`, which reads the same as a tap whose
qdisc has no preference-5 filter: `0`. It comes from the same `tc` listing as
the counter, so it adds no call. Proxmox's own bandwidth
limit is a different police filter at preference 50 on the same qdisc, and is
ignored. The filter lives on the tap, so the counter restarts from zero when
the VM does. The value is the `dropped` figure in the filter's action
statistics, read from the text of
`tc -s filter show dev tap<vmid>i0 parent ffff:` and not from `tc -j`, because
the JSON shape of a police action's statistics has not been checked against
this host's iproute2.

**Firewall in force.** `fleet_pve_tenant_firewall_active` is written for every
**running** VM with the tag `tenant`, in either segment, and is `1` only when
all of these hold, otherwise `0`:

1. the datacenter firewall is on: `enable` in `pvesh get
   /cluster/firewall/options`, read once per run, and only when a tenant VM is
   running (a cluster that never set it counts as off);
2. net0 of the VM has `firewall=1`;
3. its `/etc/pve/firewall/<vmid>.fw` has `enable: 1` under `[OPTIONS]` and an
   active `GROUP` rule for the segment's group: `tenant` for segment `work`,
   `lease` for segment `lease`. A rule switched off with a leading `|`, a
   different group, or a group name that only begins the same does not count;
4. the chain `tap<vmid>i0-OUT` exists in iptables, which is only asked about
   once the rest holds.

It matters because every way of turning the firewall off removes the `GROUP-*`
chains, the ipfilter and the macfilter together: `pve-firewall stop`, the
datacenter option, a `qm set --net0` without `firewall=1`, a VM file with
`enable: 0` or none at all. The drop counters below then read as quiet, since a
chain that is not there is silence, and nothing else says a tenant VM is
running unfiltered. A missing firewall file or chain is `0`, not an error. A
stopped VM, which has no tap, gets no series.

**Firewall drops.** The counters come from `iptables -w 5 -nvxL` and
`ip6tables -w 5 -nvxL` on `GROUP-tenant-IN`, `GROUP-tenant-OUT`,
`GROUP-lease-IN` and `GROUP-lease-OUT`, and the `family` label says which
(`ipv4` or `ipv6`). `-x` keeps the packet counts exact, since without it a
large one prints as `1234K`. A group's chains exist only while some VM uses the
group, so a chain that is not there, in either family, yields no series for
that family and is not an error. Two rules with one `rule` label in one chain
and family add up, and a drop that matches none of the labels below is not
reported.

| `rule` | What it counts |
|---|---|
| `private` | a DROP whose match is the datacenter `private` set, in an `-OUT` chain |
| `private_in` | the same match, in an `-IN` chain |
| `smtp` | a DROP with destination port 25, in either chain |

The private set has one name per family: `PVEFW-0-private-v4` in `iptables`
and `PVEFW-0-private-v6` in `ip6tables`. Each family counts only its own, so
the IPv6 drops that the `fe80::/10` and `fc00::/7` entries cause are included,
and an `ipv4` series never includes an IPv6 match.

**When a read fails.** If `pvesh`, a guest's config, a tenant VM's firewall
file (other than a missing one), `conntrack -L`, the datacenter firewall
option, a running tenant VM's `tc` listing or an `iptables` or `ip6tables`
listing cannot be read, the script prints why to stderr, exits 1 and leaves the previous file in place. `fleet_pve_guests_collection_timestamp_seconds` then
goes stale, which is the signal, rather than a `0` that looks like a quiet
tenant. Check with `journalctl -u fleet-pve-guests.service -n 50`.

!!! note "It checks the switch rather than trusting it"
    Enabled on a host without `/usr/bin/pvesh`, the role fails the play with a
    message saying so, instead of installing a timer that fails every five
    minutes on a host that cannot answer. It does the same for
    `/usr/sbin/conntrack`, the one prerequisite it will not install itself:
    install the `conntrack` package on the hypervisor, then run the play again.

!!! danger "Same Jinja trap as the SMART exporter"
    `templates/fleet-pve-guests.j2` is a Python script rendered as Jinja, so it
    too builds each exposition line by concatenation. Never let `{` and `%`
    become adjacent in it, comments included.

## GPU exporter

`roles/gpu_exporter/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `gpu_exporter_version` | `1.14.0` | pinned; no apt repo exists for this exporter, so this is what stands in for `alloy_package_state: present` |
| `gpu_exporter_listen_addr` | `127.0.0.1:9835` | loopback only; Alloy scrapes it locally |
| `gpu_exporter_collect_processes` | `true` | per-process VRAM, the nvtop process table |
| `gpu_exporter_checksums` | see file | sha256 per arch, from the release's signed `checksums.txt`; bump alongside the version |

!!! tip "`gpu_exporter_collect_processes` is what makes the GPU process table work"
    It passes `--collect.compute-apps`, which the exporter leaves off by
    default. Without it you can see that the GPU is full but not *what* is
    filling it, which is the one question the panel exists to answer.

    Cardinality is bounded by the number of processes holding a CUDA context,
    a handful even on a busy box, so this is nothing like the per-process CPU
    exporter. An empty table means nothing holds a context right now, not that
    collection is broken.

Installed only where `nvidia-smi` is found on the host (autodetected, same
`auto` idiom as `alloy_enable_docker`), and purged again if it disappears.
`gpu_exporter_available` is the fact the role sets, read by
`config.alloy.j2` to decide whether to emit the scrape block.

## Patching

`roles/unattended_upgrades/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `uu_apply_security_only` | `false` | `false` means `o=*`, every origin |
| `uu_automatic_reboot` | `false` | **hard requirement**, asserted every run |
| `uu_package_blacklist` | `[]` | only the `pi_debian` group overrides this |
| `uu_remove_unused_kernels` | `true` | `false` on `proxmox` and `central` |
| `uu_clean_interval_days` | `7` | `1` on small-rootfs hosts |
| `uu_upgrade_oncalendar` | `*-*-* 03:00` | |
| `uu_upgrade_randomized_delay` | `3600` | staggers the fleet |

## Desk appliance

`roles/desk_appliance/defaults/main.yml`

Every variable is prefixed `desk_appliance_`. The full table, with defaults
and what is deliberately left unset, is in `roles/desk_appliance/README.md`;
it is not repeated here.

## Tailscale node

`roles/tailscale_node/defaults/main.yml`

Every variable is prefixed `tailscale_node_`. The full table, with defaults and
what each is for, is in `roles/tailscale_node/README.md`; it is not repeated
here.

## Image registry

`roles/image_registry/defaults/main.yml`

Every variable is prefixed `image_registry_`. The full table, with defaults and
what each is for, is in `roles/image_registry/README.md`; it is not repeated
here.

## Bastion

`roles/bastion/defaults/main.yml`

Every variable is prefixed `bastion_`. The full table, with defaults and what
each is for, is in `roles/bastion/README.md`; it is not repeated here. The
Tailscale tag and the auth key lookup (`BASTION_TS_AUTHKEY`) are in
`inventory/group_vars/bastions/main.yml`.

## Lease connection records

`roles/lease_netlog/defaults/main.yml`

Set `lease_netlog_targets` and `lease_netlog_ignore_ssh_from` in `hosts.local.yml`,
group `bastions`. What it collects is in
[the security module's wiring page](https://harshitruwali.github.io/homelab-infra/security/wiring/#inside-a-leased-vm).

| Variable | Default | Notes |
|---|---|---|
| `lease_netlog_targets` | `[]` | one entry per leased VM: `guest` (its Proxmox name), `ssh_host` (a `Host` in the user's ssh config) and `addresses` (its own, LAN and tailnet); empty removes the collector |
| `lease_netlog_user` | `bastion_admin_user`, else `admin` | who logs into the VMs; never root |
| `lease_netlog_ignore_ssh_from` | `[]` | this host's addresses as the VMs see them; SSH logins from them are left out of the records |
| `lease_netlog_interval` | `60` | seconds between two rounds, at least 30 |
| `lease_netlog_home` | `/opt/lease-netlog` | program and settings |
| `lease_netlog_textfile` | `{{ alloy_textfile_dir }}/lease-netlog.prom` | the last successful fetch per VM |

## Matrix seal

`roles/matrix_seal/defaults/main.yml`, and the relay that uses it,
`roles/matrix_webhook/defaults/main.yml`

What they do and the steps by hand are in
[Encrypted Matrix](../fleet/matrix-encryption.md).

| Variable | Default | Notes |
|---|---|---|
| `matrix_seal_instances` | `[]` | one entry per Matrix account on the host: `name`, `user_id`, `rooms` (internal ids), `socket_group` (who may use the socket besides root) |
| `matrix_seal_homeserver` | empty, required | `https://` URL of the homeserver |
| `matrix_seal_trust` | `{}` | user id to master cross-signing key; nobody else gets message keys, and nothing starts while it is empty |
| `matrix_seal_must_reach` | empty, required with `matrix_seal_trust` | the user of `matrix_seal_trust` who must be able to read every message |
| `matrix_seal_home` | `/opt/matrix-seal` | the program and its venv |
| `matrix_seal_config_dir` | `/etc/matrix-seal` | `<name>.json`, no secrets |
| `matrix_seal_state_dir` | `/var/lib/matrix-seal` | `<name>/`, 0700: login and keys |
| `matrix_seal_memory_max` | `256M` | per instance |
| `matrix_webhook_user` | `matrix-webhook` | the relay's system user |
| `matrix_webhook_home` | `/opt/matrix-webhook` | |
| `matrix_webhook_venv` | `/opt/matrix-webhook/venv` | |
| `matrix_webhook_env_dir` | `/etc/matrix-webhook` | |
| `matrix_webhook_listen_host` | `127.0.0.1` | loopback only, never through nginx |
| `matrix_webhook_listen_port` | `4785` | |
| `matrix_webhook_url` | `vault_matrix_homeserver_url` | |
| `matrix_webhook_id` | `vault_matrix_bot_mxid` | |
| `matrix_webhook_pw` | `vault_matrix_bot_password` | |
| `matrix_webhook_api_key` | `vault_matrix_webhook_api_key` | |
| `matrix_webhook_seal_socket` | empty | socket of the host's matrix-seal instance: `matrix-relay` takes the place of matrix-webhook and sends encrypted |
| `matrix_webhook_seal_python` | `/opt/matrix-seal/venv/bin/python` | |
| `matrix_webhook_grafana_url` | empty | named in the line without details, when encryption fails |

## Argus guard

`roles/argus_guard/defaults/main.yml`

Argus's action limits: the `argus` user and `/usr/local/sbin/argus-act`. What
they do is in [Argus's action limits](../fleet/argus-guard.md). Set the three
Matrix values in `hosts.local.yml`, group `bastions`; the rest have working
defaults. The host classes, the guest list and the protected ids are derived
from the inventory (`roles/argus_guard/vars/main.yml`).

| Variable | Default | Notes |
|---|---|---|
| `argus_guard_user` | `argus` | the agent's system user; no supplementary group |
| `argus_guard_home` | `/home/<user>` | mode 0750 |
| `argus_guard_shell` | `/bin/bash` | |
| `argus_guard_callers` | `[<user>]` | SUDO_USER values argus-act accepts (root always) |
| `argus_guard_program` | `/usr/local/sbin/argus-act` | the one command the sudoers entry allows |
| `argus_guard_config_dir` | `/etc/argus-act` | root 0700; holds `config.json` (root 0600) |
| `argus_guard_state_dir` | `/var/lib/argus-act` | root 0700: rate-limit history, approval requests |
| `argus_guard_token_file` | `<config dir>/matrix.env` | `MATRIX_ACCESS_TOKEN=` for @argus, placed by hand; the role only keeps it root 0600 |
| `argus_guard_tailscale_token_file` | `<config dir>/tailscale.env` | `TAILSCALE_API_TOKEN=` for the `tailnet-*` actions, placed by hand; the role only keeps it root 0600 |
| `argus_guard_fleet_user` | `bastion_admin_user`, else `admin` | owns the fleet keys and the ssh config; argus-act runs ssh, central, deploy-live and ansible-playbook as this user |
| `argus_guard_fleet_home` | `/home/<fleet user>` | |
| `argus_guard_ssh_config` | `<fleet home>/.ssh/config` | the bastion role's ssh config; its `Host` names are the hosts argus-act can reach |
| `argus_guard_deploy_repo` | `<fleet home>/Developer/infra/homelab-infra` | the deploy checkout |
| `argus_guard_deploy_branch` | `deploy/live` | `playbook` refuses any other branch |
| `argus_guard_deploy_upstream` | `origin/master` | `playbook` refuses when the branch is not equal to it |
| `argus_guard_deploy_live` | `<fleet home>/Developer/infra/bin/deploy-live` | for `deploy-check` |
| `argus_guard_central` | `<fleet home>/Developer/infra/bin/central` | for `central` |
| `argus_guard_ansible_playbook` | `<bastion_ansible_bin>/ansible-playbook` | |
| `argus_guard_extra_vars` | `extra-vars/from-bastion.yml` | passed with `-e @` to every playbook run |
| `argus_guard_owner` | empty, required | the owner's Matrix user id; the only sender that can approve |
| `argus_guard_urgent_room` | empty, required | the Homelab Urgent room id (`!...`) |
| `argus_guard_homeserver` | empty, required | `https://` URL of the homeserver |
| `argus_guard_seal_socket` | empty | socket of a [matrix-seal](../fleet/matrix-encryption.md) instance that only argus-act uses: requests are encrypted, and only the owner's verified devices approve. Empty: neither |
| `argus_guard_approval_ttl_minutes` | `60` | how long a request can be approved |
| `argus_guard_watch` | `true` | run a request as soon as the owner approves it (`argus-act-watch.service`); `false` waits for `argus-act approved <id>` |
| `argus_guard_forbidden_extra` | `[]` | more hosts refused outright, besides `opnsense`, `work_vms` and the bastion role's extra ssh hosts |
| `argus_guard_read_only_extra` | `[]` | more read-only hosts, besides the hypervisor and the bastion |
| `argus_guard_hypervisor` | the `admin_keys_hypervisor` host | runs `qm`/`pct reboot` and the silences |
| `argus_guard_monitor_ct` | the `central` host's `pve_vmid` | the container silences are created in |
| `argus_guard_opnsense_vmid` | `0` (placeholder) | OPNsense's VM id; `0` keeps it out of `guest-restart` entirely, a real id makes it a protected guest |
| `argus_guard_protected_guests` | `[]` | more guest ids whose restart needs approval (the bastion's own is always protected) |
| `argus_guard_unit_denylist` | ssh, sshd, tailscaled, networking and firewall units, `pve*`, `wazuh-manager`, ... | units whose restart, reload, reset-failed or start needs approval (shell patterns) |
| `argus_guard_playbooks` | `collectors.yml`, `internet-probe.yml`, `update-metrics.yml`, `wazuh-agents.yml` | rerun by `playbook` without approval |
| `argus_guard_check_playbooks` | the above plus `unattended-upgrades.yml`, `docker-updates.yml` | allowed for `playbook-check` (`--check`, no `--diff`) |
| `argus_guard_same_action_per_hour` | `2` | then the same action on the same host needs approval |
| `argus_guard_mutations_per_hour` | `10` | then any mutating action needs approval |
| `argus_guard_requests_per_hour` | `6` | approval requests (each pings the owner) |
| `argus_guard_journal_vacuum_size` | `500M` | the size `journal-vacuum` keeps |
| `argus_guard_silence_max_hours` | `4` | longer needs approval; argus-act caps every silence at 4 |
| `argus_guard_silence_host_label` | `host` | the alert label silences match the host on |
| `argus_guard_gateway_unit` | `false` | `true` installs `hermes-gateway-argus.service`, not started (cutover) |
| `argus_guard_gateway_hermes_home` | `<home>/.hermes` | the unit's `HERMES_HOME` and working directory |
| `argus_guard_gateway_exec` | `<hermes home>/hermes-agent/.hermes/bin/hermes` | |
| `argus_guard_gateway_path` | the Hermes `node_modules/.bin`, `~/.local/bin` and the system dirs | set it to the old user unit's `PATH`, rewritten for `argus` |

## Admin keys

`roles/admin_keys/defaults/main.yml`

Every variable is prefixed `admin_keys_`. The full table is in
`roles/admin_keys/README.md`. The groups it works on come from the inventory
(`inventory/group_vars/all/fleet-access.yml`), and the bastion's tailnet address
is the inventory variable `admin_keys_bastion_tailnet_address`.

## SSH hardening

`roles/sshd_hardening/defaults/main.yml`

Every variable is prefixed `sshd_hardening_`. The full table is in
`roles/sshd_hardening/README.md`.

## Container updates

`roles/docker_updates/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `docker_update_oncalendar` | `*-*-* 04:00` | must not overlap the apt window |
| `docker_update_randomized_delay` | `1800` | registry rate limits are per source IP |
| `docker_update_skip_projects` | `[]` | by Compose project name |
| `docker_update_prune` | `true` | dangling images only |
| `docker_update_build_cache_max_age` | `"168h"` | unused build cache older than this is pruned after a successful update; `""` turns it off |
| `docker_update_health_wait_seconds` | `60` | settle time before the host-wide unhealthy/restarting check; skipped when no image changed |
| `docker_update_pull_retry_delay_seconds` | `120` | one retry of a failed pull or build |
| `docker_update_minor_step_images` | `[qdrant/qdrant:latest]` | may advance one minor release per run |
| `docker_update_run_now` | unset | `-e docker_update_run_now=true` for a supervised run |

## Update metrics

`roles/update_metrics/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `update_metrics_oncalendar` | `*:0/15` | every 15 minutes |
| `update_metrics_randomized_delay` | `300` | `600` on the Pis |
| `update_metrics_use_needrestart` | `true` | installed in non-interactive mode |

## Dashboards

`roles/grafana_dashboards/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `grafana_dashboard_root` | `/var/lib/grafana/dashboards` | parent of the two provider dirs |
| `grafana_dashboard_dirs` | `[fleet, servers]` | **must stay disjoint**; Grafana scans provider paths recursively |
| `grafana_dashboard_prune` | `true` | remove dashboards no longer committed |

!!! warning "Turning off `grafana_dashboard_prune` makes the deploy add-only"
    The provider runs with `disableDeletion: false`, so Grafana removes a
    dashboard from its database when the file disappears. Leave a stale file
    behind and it keeps resurrecting a dashboard you deleted from git.

## Alerting

`roles/grafana_alerting/defaults/main.yml`

| Variable | Default | Notes |
|---|---|---|
| `grafana_admin_user` | `""` | empty reads `GF_SECURITY_ADMIN_USER` from `grafana_env_file` on the box, which `lxc-install.sh` wrote; set it only to override |
| `grafana_api_url` | `http://127.0.0.1:3000` | |
| `central_host_label` | from `host_vars` | must match `MONITOR_HOSTNAME` |
| `grafana_alerting_static_files` | every committed rules file, plus contact points, templates, policies and mute timings | `rules-availability.yaml` is templated, not listed |
| `grafana_alerting_lends_gpu` | unset | per host, in the inventory: `true` for the VM that is shut down while its GPU is leased to another VM. Host Down and Collector Data Lagging then follow `gpu_lease_live` of the lease portal |

## Site-wide

`group_vars/all/main.yml` and `hosts.local.yml`

| Variable | Notes |
|---|---|
| `monitoring_domain` | builds both ingest URLs |
| `monitoring_ingest_base_url` | builds both ingest URLs instead, e.g. `https://10.0.0.10`; for a LAN path to the central nginx |
| `monitoring_central_url` | derived: `monitoring_ingest_base_url`, else `https://` plus `monitoring_domain`. The collectors push to it, and the arrival checks in `onboard.yml` and `rotate-collector-password.yml` query it (trusting `monitoring_central_ca_file`) |
| `monitoring_central_ca_file` | derived: `monitoring_ingest_ca_file` when `monitoring_ingest_base_url` is https, else empty (system trust store); unlike `collector_ingest_ca_file` it is also set for `central` |
| `monitoring_ingest_ca_file` | controller path to the CA that signed the private ingest certificate; collectors trust only it on ingest |
| `lan_jump_host` | ProxyJump target for `lan_guests` |
| `lan_use_jump_host` | set `false` when running from the LAN |
| `alloy_textfile_dir` | `/var/lib/node_exporter/textfile_collector` |
| `monitor_role` | per host: `server`, `pi`, `router`, `service`, `central` |
| `monitor_hostname` | per host; **never rename**, it forks Prometheus history |

## Vault

`group_vars/all/vault.yml`, ansible-vault encrypted and committed.

| Key | Used by |
|---|---|
| `vault_collector_basic_auth_password` | every collector, nginx htpasswd |
| `vault_grafana_admin_password` | `grafana_alerting` readback |
| `vault_matrix_homeserver_url` | relay |
| `vault_matrix_bot_mxid` | relay |
| `vault_matrix_bot_password` | relay |
| `vault_matrix_webhook_api_key` | Grafana contact point, `$__env{}` |
| `vault_matrix_alert_room_id` | internal room ID, **not** the alias |
| `vault_tailscale_authkey` | `tailscale_node` join: a tagged auth key, only read while a node is not yet on the tailnet |
| `vault_image_registry_push_password` | `image_registry`: the htpasswd password for the registry's one user |

```bash
cd ansible                                              # from the repository root
ansible-vault edit inventory/group_vars/all/vault.yml
```

## Per-group overrides in this fleet

=== "`pi`"

    ```yaml
    uu_package_blacklist:            # the only blacklist anywhere
      - "raspberrypi-kernel"
      - "raspberrypi-bootloader"
      - "linux-image-rpi-.*"
    update_metrics_randomized_delay: 600   # SD-card IO
    ```

=== "`metal`"

    ```yaml
    smart_metrics_enabled: true      # the only host with real disks
    pve_guest_metrics_enabled: true  # the only host with guests to name
    alloy_systemd_unit_exclude: '...(lxc|qemu|pve-container)@.+'   # cardinality
    alloy_fs_mount_points_exclude: '...|etc/pve|rpool...'          # always-full FUSE
    alloy_journal_max_age: 1h        # a hypervisor journal is enormous
    alloy_enable_docker: false       # PVE uses its own tooling, not Docker
    uu_remove_unused_kernels: false
    ```

    Platform-level: true because it is a real machine running PVE, not because
    of anything installed on it. Note this group is **not** in `autoupdate`.

=== "`tailscale-router` (host_vars)"

    ```yaml
    alloy_systemd_unit_exclude: '...(lxc|qemu|pve-container)@.+'   # cardinality
    alloy_fs_mount_points_exclude: '...|etc/pve|rpool...'          # always-full FUSE
    alloy_journal_max_age: 1h
    alloy_enable_docker: false
    uu_remove_unused_kernels: false
    uu_clean_interval_days: 1        # 2.0 GB root
    journald_system_max_use: 64M
    ```

    These are [host-specific overrides](../fleet/index.md#inventory-layout).
    The block looks identical to `metal` above and is deliberately **not** factored
    out: this host is an LXC that merely reports a `-pve` kernel and has no
    `/etc/pve`, so changing one must not silently change the other.

=== "`central`"

    ```yaml
    prometheus_remote_write_url: http://127.0.0.1:9090/api/v1/write
    loki_write_url: http://127.0.0.1:3100/loki/api/v1/push
    collector_basic_auth_required: false     # nginx owns auth
    uu_remove_unused_kernels: false
    ```

    Loopback, so the central node's own telemetry never depends on the WAN
    being up, which is exactly when you most need it.

## Wazuh enrollment and log inputs

| Variable | Default | Purpose |
|---|---|---|
| `wazuh_manager_address` | empty | Address agents use for the manager |
| `wazuh_manager_inventory_host` | first `wazuh_manager` member | Ansible delegate for group verification |
| `wazuh_manager_ca_src` | empty | Trusted CA PEM on the controller |
| `wazuh_manager_ca_path` | `/var/ossec/etc/manager-ca.pem` | Installed agent CA path |
| `vault_wazuh_enrollment_password` | required secret | Manager enrollment password, in Ansible Vault |
| `wazuh_enrollment_password_path` | `/var/ossec/etc/enrollment.pass` | Protected agent password file |
| `wazuh_agent_group` | `homelab` | Must exist on the manager before rollout |
| `wazuh_agent_version` | empty (newest) | Exact agent package version for a new install, such as `4.14.9-1`. Set it to the manager's version when the manager lags the repository. A host already at a different version fails the install task instead of moving |
| `wazuh_log_sources` | journald | List of `location` / `log_format` mappings |
| `wazuh_fim_directories` | `/etc`, `/bin`, `/sbin`, `/usr/bin`, `/usr/sbin`, `/root/.ssh` | Paths file integrity monitoring watches in real time |
| `wazuh_fim_ignore` | Wazuh's stock ignores plus the Proxmox volatile files | List of `type` (`path` or `sregex`) / `value` entries FIM skips. `sregex` is OSSEC's simple regex: only `^`, `$` and `\|`, and `.` is a literal dot |
| `wazuh_rootcheck_enabled` | `true`, `false` on LXC guests | Wazuh rootcheck. Off on LXC because it raises about 400 false level 7 alerts a day from LXC's own `/dev` and `/proc`; override per host or group |

See [Wazuh rollout prerequisites](playbooks.md#wazuh-agents).
