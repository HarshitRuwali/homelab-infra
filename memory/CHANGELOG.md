# Changelog

## [0.3.1](https://github.com/HarshitRuwali/homelab-infra/compare/memory-v0.3.0...memory-v0.3.1) (2026-12-29)


### Bug Fixes

* **memory:** number ingested chunks per file, retry the scope backfill, and report unreadable collections and empty embeddings ([#115](https://github.com/HarshitRuwali/homelab-infra/issues/115)) ([a4fca68](https://github.com/HarshitRuwali/homelab-infra/commit/a4fca68b480c38ff5e56e584a9bbcfd417cf2061))

## [0.3.0](https://github.com/HarshitRuwali/homelab-infra/compare/memory-v0.2.0...memory-v0.3.0) (2026-11-28)


### Features

* **security:** add the security stack with Wazuh, CrowdSec, AdGuard Home and Greenbone ([#3](https://github.com/HarshitRuwali/homelab-infra/issues/3)) ([058beb0](https://github.com/HarshitRuwali/homelab-infra/commit/058beb0371eb178e1899d552b001c48129f66031))


### Performance

* **memory:** cut the API image from 1.06 GB to 420 MB and add batch store ([#41](https://github.com/HarshitRuwali/homelab-infra/issues/41)) ([0f74435](https://github.com/HarshitRuwali/homelab-infra/commit/0f7443573f92107a3ade84bf8bebbca7edbaaffc))

## [0.2.0](https://github.com/HarshitRuwali/homelab-infra/compare/memory-v0.1.0...memory-v0.2.0) (2026-10-20)


### Features

* consolidate documentation deployment workflows and update links for homelab-infra ([a278009](https://github.com/HarshitRuwali/homelab-infra/commit/a27800989a98e558703827322d62aa1ab093b495))
* Update docker dependencies; fix monitoring spam and alerting rules ([0dca0ba](https://github.com/HarshitRuwali/homelab-infra/commit/0dca0ba8e9e659230bcc4c5a33f6322007297f20))


### Bug Fixes

* apply the verified review fixes for [#6](https://github.com/HarshitRuwali/homelab-infra/issues/6), [#7](https://github.com/HarshitRuwali/homelab-infra/issues/7) and [#8](https://github.com/HarshitRuwali/homelab-infra/issues/8) ([5dd353f](https://github.com/HarshitRuwali/homelab-infra/commit/5dd353f3e96e801c089c476bc55bc21a43a50b25))
* **memory:** refresh the mcp-server lock for mcp 2.x ([#16](https://github.com/HarshitRuwali/homelab-infra/issues/16)) ([3dcfef3](https://github.com/HarshitRuwali/homelab-infra/commit/3dcfef3ba187375ddbe6947415ddb8e12e40c7fd))


### Documentation

* give every module a dedicated site and bring the four in sync ([c3f7e6d](https://github.com/HarshitRuwali/homelab-infra/commit/c3f7e6d83ef7cbd3b67b341b9704fd46e639293f))
