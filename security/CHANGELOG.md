# Changelog

## [0.4.0](https://github.com/HarshitRuwali/homelab-infra/compare/security-v0.3.0...security-v0.4.0) (2026-12-29)


### Features

* **ansible:** receive the ER605 log in Loki over UDP syslog ([#61](https://github.com/HarshitRuwali/homelab-infra/issues/61)) ([9875167](https://github.com/HarshitRuwali/homelab-infra/commit/9875167a774e5ddc714b509a41c003b6a13ca1c3))
* **monitoring:** OPNsense dashboard with internet usage per homelab VM ([#66](https://github.com/HarshitRuwali/homelab-infra/issues/66)) ([58b02c2](https://github.com/HarshitRuwali/homelab-infra/commit/58b02c24aa495b2e7e42222d4c560f5851295acf))
* **monitoring:** record what leased VMs send and receive, per destination and inside their tailnet tunnel ([#111](https://github.com/HarshitRuwali/homelab-infra/issues/111)) ([7ebb544](https://github.com/HarshitRuwali/homelab-infra/commit/7ebb544e23856af685b2218762dc829f59d7258a))
* **monitoring:** watch the second lease segment for shared VMs ([#113](https://github.com/HarshitRuwali/homelab-infra/issues/113)) ([fe7eb39](https://github.com/HarshitRuwali/homelab-infra/commit/fe7eb391065046c3c069e7296ce77e51c15a553d))


### Bug Fixes

* **security:** do not count the firewall's own address as a leased VM ([#112](https://github.com/HarshitRuwali/homelab-infra/issues/112)) ([3cfa814](https://github.com/HarshitRuwali/homelab-infra/commit/3cfa814abec69975af9470ec4ca0a7f458e0212f))
* **security:** download the cloud image over https only and verify it against the published SHA512SUMS ([#79](https://github.com/HarshitRuwali/homelab-infra/issues/79)) ([693b65a](https://github.com/HarshitRuwali/homelab-infra/commit/693b65a915da7b6eba5e0f6e1e596cfa1a7cea16))
* **security:** refuse --only names that select no guest and accept empty CrowdSec sections ([#105](https://github.com/HarshitRuwali/homelab-infra/issues/105)) ([14a7d9a](https://github.com/HarshitRuwali/homelab-infra/commit/14a7d9a2c0ff9a91e67d9ce9ac37cd42b5b30e37))


### Documentation

* **security:** GDS exposure verdict for t7920 ([#83](https://github.com/HarshitRuwali/homelab-infra/issues/83)) ([91735a1](https://github.com/HarshitRuwali/homelab-infra/commit/91735a1d84b5e79eed0e039eb08f2179d5f4ac20))

## [0.3.0](https://github.com/HarshitRuwali/homelab-infra/compare/security-v0.2.0...security-v0.3.0) (2026-11-28)


### ⚠ BREAKING CHANGES

* proxmox: `pve-guest.sh tenant` without `--uncapped` now needs an address in 10.10.90.0/24, the `lease` group and `lease_gw` alias in cluster.fw (`pve-guest.sh firewall` writes them on a new host and prints a diff for an existing one), a vmbr5 bridge and an OPNsense LEASE interface. Existing VMs are unchanged. Use `--uncapped` for the previous behaviour. The other modules in this change have no breaking change.

### Features

* **monitoring:** routers, internet uptime, inter-LAN traffic and permanent network history ([#55](https://github.com/HarshitRuwali/homelab-infra/issues/55)) ([f466677](https://github.com/HarshitRuwali/homelab-infra/commit/f466677c3181ae5e27d21bca4c11078cd38a32cf))
* put leased VMs on their own segment and log, limit and alert on tenant traffic ([#36](https://github.com/HarshitRuwali/homelab-infra/issues/36)) ([cf72b3b](https://github.com/HarshitRuwali/homelab-infra/commit/cf72b3b719a7c400a7e7f184b90759dfe69697d8))
* **security:** add the security stack with Wazuh, CrowdSec, AdGuard Home and Greenbone ([#3](https://github.com/HarshitRuwali/homelab-infra/issues/3)) ([058beb0](https://github.com/HarshitRuwali/homelab-infra/commit/058beb0371eb178e1899d552b001c48129f66031))


### Bug Fixes

* **security:** size sec-wazuh at 40 GB, prune old alert archives, no rootcheck on LXC agents ([#46](https://github.com/HarshitRuwali/homelab-infra/issues/46)) ([cb99095](https://github.com/HarshitRuwali/homelab-infra/commit/cb9909571f9f6860241df200288f276b7a2c831e))

## [0.2.0](https://github.com/HarshitRuwali/homelab-infra/compare/security-v0.1.0...security-v0.2.0) (2026-10-20)


### Features

* Add security stack provisioning and installation scripts ([e2c94be](https://github.com/HarshitRuwali/homelab-infra/commit/e2c94bec6b3963839f62b2e23c685da0d8a4865d))
* Add upgrade script for Wazuh all-in-one installation ([307148d](https://github.com/HarshitRuwali/homelab-infra/commit/307148d878cc8db3033d94aeedb0fc80c98616ae))


### Bug Fixes

* apply the verified review fixes for [#6](https://github.com/HarshitRuwali/homelab-infra/issues/6), [#7](https://github.com/HarshitRuwali/homelab-infra/issues/7) and [#8](https://github.com/HarshitRuwali/homelab-infra/issues/8) ([5dd353f](https://github.com/HarshitRuwali/homelab-infra/commit/5dd353f3e96e801c089c476bc55bc21a43a50b25))
