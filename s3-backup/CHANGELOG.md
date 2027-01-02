# Changelog

## [0.2.1](https://github.com/HarshitRuwali/homelab-infra/compare/s3-backup-v0.2.0...s3-backup-v0.2.1) (2027-01-02)


### Bug Fixes

* **s3-backup:** compare every Immich original in the restore drill ([#128](https://github.com/HarshitRuwali/homelab-infra/issues/128)) ([e2237f9](https://github.com/HarshitRuwali/homelab-infra/commit/e2237f95c69b8d8ff57bc4daa4e9abdab982ba5d))

## [0.2.0](https://github.com/HarshitRuwali/homelab-infra/compare/s3-backup-v0.1.2...s3-backup-v0.2.0) (2026-12-29)


### Features

* **ansible:** back up the network history nightly, off-site and into S3 ([#63](https://github.com/HarshitRuwali/homelab-infra/issues/63)) ([b9d04be](https://github.com/HarshitRuwali/homelab-infra/commit/b9d04bea945090d256d301cb375937e30269d293))


### Bug Fixes

* **s3-backup:** accept a dump only when it ends with the tool's own completion marker ([#76](https://github.com/HarshitRuwali/homelab-infra/issues/76)) ([8c50952](https://github.com/HarshitRuwali/homelab-infra/commit/8c50952bae0a4df434b556be8c49b08103f9508a))
* **s3-backup:** keep docker/build.sh from failing on a broken pipe ([#100](https://github.com/HarshitRuwali/homelab-infra/issues/100)) ([4c7cb79](https://github.com/HarshitRuwali/homelab-infra/commit/4c7cb79c7d2a8c85a433e995a408f0a82ab7a5f5))
* **s3-backup:** keep the S3 key on a setup re-run, isolate password files, and make dry runs and failed runs honest ([#101](https://github.com/HarshitRuwali/homelab-infra/issues/101)) ([a509bd2](https://github.com/HarshitRuwali/homelab-infra/commit/a509bd20feda7cff6f24f31456316c52c043da8e))

## [0.1.2](https://github.com/HarshitRuwali/homelab-infra/compare/s3-backup-v0.1.1...s3-backup-v0.1.2) (2026-11-28)


### Bug Fixes

* **s3-backup:** make restic retention delete old snapshots and stop re-checking every Immich object ([#38](https://github.com/HarshitRuwali/homelab-infra/issues/38)) ([139c491](https://github.com/HarshitRuwali/homelab-infra/commit/139c491409d317d90ee207b7e38ff02960dd80c9))
* **s3-backup:** remove scratch database volumes after a restore drill ([#21](https://github.com/HarshitRuwali/homelab-infra/issues/21)) ([850a9c5](https://github.com/HarshitRuwali/homelab-infra/commit/850a9c5bbf25dba7674f7ad22d9f4def4327730b))

## [0.1.1](https://github.com/HarshitRuwali/homelab-infra/compare/s3-backup-v0.1.0...s3-backup-v0.1.1) (2026-10-20)


### Documentation

* give every module a dedicated site and bring the four in sync ([c3f7e6d](https://github.com/HarshitRuwali/homelab-infra/commit/c3f7e6d83ef7cbd3b67b341b9704fd46e639293f))
