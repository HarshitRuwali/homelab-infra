# Changelog

## [0.5.0](https://github.com/HarshitRuwali/homelab-infra/compare/ansible-v0.4.0...ansible-v0.5.0) (2027-01-02)


### Features

* **ansible:** accept approvals in any thread and let Argus wait for them ([#127](https://github.com/HarshitRuwali/homelab-infra/issues/127)) ([b36ee71](https://github.com/HarshitRuwali/homelab-infra/commit/b36ee71d3da054e9dbc5b29b11c6754077b4fdee))
* **ansible:** encrypt approvals and alerts in Matrix, and accept approvals from verified devices only ([#129](https://github.com/HarshitRuwali/homelab-infra/issues/129)) ([13f0afd](https://github.com/HarshitRuwali/homelab-infra/commit/13f0afd1aa36b31840e16d33140c0e3820047479))
* **ansible:** run a request when the owner approves it ([#125](https://github.com/HarshitRuwali/homelab-infra/issues/125)) ([6946a43](https://github.com/HarshitRuwali/homelab-infra/commit/6946a437a08d515d48344717e703d782e5bfd445))


### Bug Fixes

* **ansible:** install matrix-seal on Python 3.14, and start the test's homeserver ([#130](https://github.com/HarshitRuwali/homelab-infra/issues/130)) ([bc4c154](https://github.com/HarshitRuwali/homelab-infra/commit/bc4c154fc103c63563b6717eca88d1645192f4a1))

## [0.4.0](https://github.com/HarshitRuwali/homelab-infra/compare/ansible-v0.3.0...ansible-v0.4.0) (2026-12-29)


### Features

* **ansible:** admin jump host roles (sshd_hardening, bastion, admin_keys) ([#84](https://github.com/HarshitRuwali/homelab-infra/issues/84)) ([78d8a30](https://github.com/HarshitRuwali/homelab-infra/commit/78d8a3080c1829c87b1aef85613a5ee25ed32e75))
* **ansible:** argus_guard, a root-owned action broker for the infra agent ([#87](https://github.com/HarshitRuwali/homelab-infra/issues/87)) ([1a13d25](https://github.com/HarshitRuwali/homelab-infra/commit/1a13d255c81cf7c2bb74d5ff109073002be0f376))
* **ansible:** back up the network history nightly, off-site and into S3 ([#63](https://github.com/HarshitRuwali/homelab-infra/issues/63)) ([b9d04be](https://github.com/HarshitRuwali/homelab-infra/commit/b9d04bea945090d256d301cb375937e30269d293))
* **ansible:** keep the records of the GPU lease portal in PostgreSQL ([#118](https://github.com/HarshitRuwali/homelab-infra/issues/118)) ([468dbde](https://github.com/HarshitRuwali/homelab-infra/commit/468dbde0c3832488baef1d65f898a059b224650d))
* **ansible:** let argus-act change the tailnet policy and join guests, with approval ([#110](https://github.com/HarshitRuwali/homelab-infra/issues/110)) ([fd7f18a](https://github.com/HarshitRuwali/homelab-infra/commit/fd7f18a26b8ceed2548663bf09de3cec6fa0845a))
* **ansible:** let the GPU lease messages go to a room of their own ([#123](https://github.com/HarshitRuwali/homelab-infra/issues/123)) ([36155a6](https://github.com/HarshitRuwali/homelab-infra/commit/36155a61995464a475db4c077d9af785172b87b6))
* **ansible:** let wazuh_agent install a pinned agent version ([#81](https://github.com/HarshitRuwali/homelab-infra/issues/81)) ([33a7338](https://github.com/HarshitRuwali/homelab-infra/commit/33a7338bd22fd7a1e88c1c0992194eae1c254fff))
* **ansible:** receive the ER605 log in Loki over UDP syslog ([#61](https://github.com/HarshitRuwali/homelab-infra/issues/61)) ([9875167](https://github.com/HarshitRuwali/homelab-infra/commit/9875167a774e5ddc714b509a41c003b6a13ca1c3))
* **ansible:** share one ssh connection per fleet host on the bastion ([#98](https://github.com/HarshitRuwali/homelab-infra/issues/98)) ([1d09c07](https://github.com/HarshitRuwali/homelab-infra/commit/1d09c07d73f7276615903bacea3e86a0c69985b3))
* **monitoring:** alert on the GPU lease portal ([#114](https://github.com/HarshitRuwali/homelab-infra/issues/114)) ([70643a2](https://github.com/HarshitRuwali/homelab-infra/commit/70643a29062e06e8655db54c3a97adad709e3c23))
* **monitoring:** OPNsense dashboard with internet usage per homelab VM ([#66](https://github.com/HarshitRuwali/homelab-infra/issues/66)) ([58b02c2](https://github.com/HarshitRuwali/homelab-infra/commit/58b02c24aa495b2e7e42222d4c560f5851295acf))
* **monitoring:** post what happens on the GPU lease portal to Matrix ([#121](https://github.com/HarshitRuwali/homelab-infra/issues/121)) ([889ba77](https://github.com/HarshitRuwali/homelab-infra/commit/889ba77250a0d1c2aa9b27ea6680cdd76962f66b))
* **monitoring:** record what leased VMs send and receive, per destination and inside their tailnet tunnel ([#111](https://github.com/HarshitRuwali/homelab-infra/issues/111)) ([7ebb544](https://github.com/HarshitRuwali/homelab-infra/commit/7ebb544e23856af685b2218762dc829f59d7258a))
* **monitoring:** show who leases the GPU and how much of it they use ([#120](https://github.com/HarshitRuwali/homelab-infra/issues/120)) ([4ee9e70](https://github.com/HarshitRuwali/homelab-infra/commit/4ee9e70785677d8851b0f1740e6cd5aa76d07e5e))
* **monitoring:** t7920 power dashboard from RAPL and GPU counters ([#93](https://github.com/HarshitRuwali/homelab-infra/issues/93)) ([3298f3c](https://github.com/HarshitRuwali/homelab-infra/commit/3298f3ccef6aea17b47918104235131197749532))
* **monitoring:** tell power cuts from ISP outages and keep monthly history ([#62](https://github.com/HarshitRuwali/homelab-infra/issues/62)) ([244a251](https://github.com/HarshitRuwali/homelab-infra/commit/244a2511c05f71ef34b712a5c7e6110e7476a144))
* **monitoring:** watch the second lease segment for shared VMs ([#113](https://github.com/HarshitRuwali/homelab-infra/issues/113)) ([fe7eb39](https://github.com/HarshitRuwali/homelab-infra/commit/fe7eb391065046c3c069e7296ce77e51c15a553d))


### Bug Fixes

* **ansible:** let a dry run finish on a host that has no Alloy yet ([#117](https://github.com/HarshitRuwali/homelab-infra/issues/117)) ([02341b8](https://github.com/HarshitRuwali/homelab-infra/commit/02341b8dafd248aa46173cafc3d97d36019f4799))
* **ansible:** report failed update checks, hold back skipped minor releases, and pass --check on new hosts ([#102](https://github.com/HarshitRuwali/homelab-infra/issues/102)) ([5088071](https://github.com/HarshitRuwali/homelab-infra/commit/5088071ff825df61333da8be1f455b8e4177c2e9))
* **ansible:** run the arrival checks through the central ingest URL ([#85](https://github.com/HarshitRuwali/homelab-infra/issues/85)) ([fc8064c](https://github.com/HarshitRuwali/homelab-infra/commit/fc8064c9f77b50f6cb4f8fec675ad3ddff9302d6))
* **ansible:** stage the ingest CA under --check in onboard.yml ([#80](https://github.com/HarshitRuwali/homelab-infra/issues/80)) ([71f56f4](https://github.com/HarshitRuwali/homelab-infra/commit/71f56f4a58fe23421181d96b3322cc64123ba0a3))
* **monitoring:** do not report a host as down while its GPU is leased out ([#119](https://github.com/HarshitRuwali/homelab-infra/issues/119)) ([74d9578](https://github.com/HarshitRuwali/homelab-infra/commit/74d9578704e7257cae0619d9b4579abf083d9ac4))
* **security:** do not count the firewall's own address as a leased VM ([#112](https://github.com/HarshitRuwali/homelab-infra/issues/112)) ([3cfa814](https://github.com/HarshitRuwali/homelab-infra/commit/3cfa814abec69975af9470ec4ca0a7f458e0212f))

## [0.3.0](https://github.com/HarshitRuwali/homelab-infra/compare/ansible-v0.2.0...ansible-v0.3.0) (2026-11-28)


### ⚠ BREAKING CHANGES

* proxmox: `pve-guest.sh tenant` without `--uncapped` now needs an address in 10.10.90.0/24, the `lease` group and `lease_gw` alias in cluster.fw (`pve-guest.sh firewall` writes them on a new host and prints a diff for an existing one), a vmbr5 bridge and an OPNsense LEASE interface. Existing VMs are unchanged. Use `--uncapped` for the previous behaviour. The other modules in this change have no breaking change.

### Features

* **ansible:** boost the Dell CPU fan while its package is hot ([#31](https://github.com/HarshitRuwali/homelab-infra/issues/31)) ([ffd415a](https://github.com/HarshitRuwali/homelab-infra/commit/ffd415afe7acab4ee85e9320dfd380ffc27dc973))
* **ansible:** count home internet usage per device from the ER605 port mirror ([#57](https://github.com/HarshitRuwali/homelab-infra/issues/57)) ([d5a674b](https://github.com/HarshitRuwali/homelab-infra/commit/d5a674b9cced3d9611aa8207592139a575746c8b))
* **ansible:** desk_appliance role, X11 autologin appliance baseline for the Iris box ([#9](https://github.com/HarshitRuwali/homelab-infra/issues/9)) ([d29b619](https://github.com/HarshitRuwali/homelab-infra/commit/d29b619270a6c0c82aff82573f43de1d728914bd))
* **ansible:** tailscale_node and image_registry roles (tailnet-only Matrix and the Iris image registry), drafts ([#10](https://github.com/HarshitRuwali/homelab-infra/issues/10)) ([0fdd827](https://github.com/HarshitRuwali/homelab-infra/commit/0fdd82735ea26f28ab6de9f06c735d47cbb25121))
* **media:** add Plex and qBittorrent behind ProtonVPN as a module ([#20](https://github.com/HarshitRuwali/homelab-infra/issues/20)) ([bfdc530](https://github.com/HarshitRuwali/homelab-infra/commit/bfdc530dd547600d9c2706561be9705f0640e35c))
* **media:** follow :latest images and update them nightly ([#30](https://github.com/HarshitRuwali/homelab-infra/issues/30)) ([c4b1136](https://github.com/HarshitRuwali/homelab-infra/commit/c4b1136d2de36115cfcf5b0336f067dd4e32ad21))
* **monitoring:** add the skullsaints dashboard and fix the host's spelling ([#24](https://github.com/HarshitRuwali/homelab-infra/issues/24)) ([425e324](https://github.com/HarshitRuwali/homelab-infra/commit/425e3242a3b1f4df88225b07f5a0af7b310eac2f))
* **monitoring:** onboard ingress and fix the private-ingest check in onboard.yml ([#26](https://github.com/HarshitRuwali/homelab-infra/issues/26)) ([aa5e508](https://github.com/HarshitRuwali/homelab-infra/commit/aa5e5083e3755664d468d57d9d93b9cec3e12cc1))
* **monitoring:** routers, internet uptime, inter-LAN traffic and permanent network history ([#55](https://github.com/HarshitRuwali/homelab-infra/issues/55)) ([f466677](https://github.com/HarshitRuwali/homelab-infra/commit/f466677c3181ae5e27d21bca4c11078cd38a32cf))
* put leased VMs on their own segment and log, limit and alert on tenant traffic ([#36](https://github.com/HarshitRuwali/homelab-infra/issues/36)) ([cf72b3b](https://github.com/HarshitRuwali/homelab-infra/commit/cf72b3b719a7c400a7e7f184b90759dfe69697d8))
* **security:** add the security stack with Wazuh, CrowdSec, AdGuard Home and Greenbone ([#3](https://github.com/HarshitRuwali/homelab-infra/issues/3)) ([058beb0](https://github.com/HarshitRuwali/homelab-infra/commit/058beb0371eb178e1899d552b001c48129f66031))


### Bug Fixes

* **monitoring:** bring committed alert rules in line with the deployed ones ([#23](https://github.com/HarshitRuwali/homelab-infra/issues/23)) ([96b638e](https://github.com/HarshitRuwali/homelab-infra/commit/96b638e743ab7d9448fe83cb08cd7a47a22b0cbd))
* **security:** size sec-wazuh at 40 GB, prune old alert archives, no rootcheck on LXC agents ([#46](https://github.com/HarshitRuwali/homelab-infra/issues/46)) ([cb99095](https://github.com/HarshitRuwali/homelab-infra/commit/cb9909571f9f6860241df200288f276b7a2c831e))


### Performance

* **ansible:** prune week-old unused Docker build cache in the nightly update ([#48](https://github.com/HarshitRuwali/homelab-infra/issues/48)) ([f42dc57](https://github.com/HarshitRuwali/homelab-infra/commit/f42dc57d3446d8d3b0586a80a72a21b103a451dc))

## [0.2.0](https://github.com/HarshitRuwali/homelab-infra/compare/ansible-v0.1.0...ansible-v0.2.0) (2026-10-20)


### Features

* Add alerting rules for GPU, network, resources, services, and updates ([88cbb53](https://github.com/HarshitRuwali/homelab-infra/commit/88cbb53aa5285ed88dca40710a734283441a05be))
* Add ansible palybook for stack and enhance Grafana alerting configuration ([58af6aa](https://github.com/HarshitRuwali/homelab-infra/commit/58af6aa3cc3672583ab4e970af06672e09d10009))
* Add Grafana alerting rules for hardware monitoring on Dell Precision 7920 Tower ([f7d0a65](https://github.com/HarshitRuwali/homelab-infra/commit/f7d0a65b2deb0278310f028f206d411f1677f9b4))
* Add security stack provisioning and installation scripts ([e2c94be](https://github.com/HarshitRuwali/homelab-infra/commit/e2c94bec6b3963839f62b2e23c685da0d8a4865d))
* Enhance unattended upgrades and monitoring configurations ([ecdf477](https://github.com/HarshitRuwali/homelab-infra/commit/ecdf4777ca00fb042d234c90495790403e93e554))
* **grafana:** add new dashboard for ubuntu-dev monitoring ([68bad55](https://github.com/HarshitRuwali/homelab-infra/commit/68bad55eb2ee92de0460cc70a6f2035e25b398eb))
* **grafana:** add storage health monitoring rules ([68bad55](https://github.com/HarshitRuwali/homelab-infra/commit/68bad55eb2ee92de0460cc70a6f2035e25b398eb))
* Update alerting documentation and rules to exclude workstation noise ([ebabf87](https://github.com/HarshitRuwali/homelab-infra/commit/ebabf876a9e390a09e1a52ed102ca06c8e4d1e57))
* Update docker dependencies; fix monitoring spam and alerting rules ([0dca0ba](https://github.com/HarshitRuwali/homelab-infra/commit/0dca0ba8e9e659230bcc4c5a33f6322007297f20))
* Update the docs and add docs build pipeline ([bd5d2db](https://github.com/HarshitRuwali/homelab-infra/commit/bd5d2dbf89d144b681d9846ef7703b4c89f1c18c))


### Bug Fixes

* apply the verified review fixes for [#6](https://github.com/HarshitRuwali/homelab-infra/issues/6), [#7](https://github.com/HarshitRuwali/homelab-infra/issues/7) and [#8](https://github.com/HarshitRuwali/homelab-infra/issues/8) ([5dd353f](https://github.com/HarshitRuwali/homelab-infra/commit/5dd353f3e96e801c089c476bc55bc21a43a50b25))
* **grafana:** update alerting rules to exclude specific hosts ([68bad55](https://github.com/HarshitRuwali/homelab-infra/commit/68bad55eb2ee92de0460cc70a6f2035e25b398eb))
* unblock all update origins, correct SSH/alerting bugs ([c15178d](https://github.com/HarshitRuwali/homelab-infra/commit/c15178d9a3632b357c1633feeb69d7a9ff64deba))
* Update alerting documentation and rules to exclude workstation … ([98e4ce9](https://github.com/HarshitRuwali/homelab-infra/commit/98e4ce948808f587c5592f14c0523422bb73f85d))


### Refactoring

* inventory structure and onboarding process ([9410830](https://github.com/HarshitRuwali/homelab-infra/commit/94108301f5d359af196e210ede5cd577fbc5a848))
* promote ansible from monitoring to the repository root ([0c9a5f1](https://github.com/HarshitRuwali/homelab-infra/commit/0c9a5f1caf857f3389210f95b824ec4ac872af10))
* update host processes dashboard for improved metrics and descriptions ([319cf39](https://github.com/HarshitRuwali/homelab-infra/commit/319cf3969c56e90a806a2429374b1cad55475e8f))


### Documentation

* add deployment log to documentation ([68bad55](https://github.com/HarshitRuwali/homelab-infra/commit/68bad55eb2ee92de0460cc70a6f2035e25b398eb))
* give every module a dedicated site and bring the four in sync ([c3f7e6d](https://github.com/HarshitRuwali/homelab-infra/commit/c3f7e6d83ef7cbd3b67b341b9704fd46e639293f))
