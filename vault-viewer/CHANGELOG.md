# Changelog

## [0.3.0](https://github.com/HarshitRuwali/homelab-infra/compare/vault-viewer-v0.2.0...vault-viewer-v0.3.0) (2026-12-29)


### Features

* **vault-viewer:** let wide tables and code break out of the reading column, and add a Wide toggle ([#73](https://github.com/HarshitRuwali/homelab-infra/issues/73)) ([6115bba](https://github.com/HarshitRuwali/homelab-infra/commit/6115bbaea95da0726ed0044bb8f8eac6dcc442a2))


### Bug Fixes

* **vault-viewer:** keep backlinks and note views when one note cannot be read ([#106](https://github.com/HarshitRuwali/homelab-infra/issues/106)) ([74d40d5](https://github.com/HarshitRuwali/homelab-infra/commit/74d40d56537bab8c88582e6f160fb2157acb369d))
* **vault-viewer:** refuse symlinks to hidden files, NUL bytes in ids and non-string canvas edge ends ([#67](https://github.com/HarshitRuwali/homelab-infra/issues/67)) ([885f758](https://github.com/HarshitRuwali/homelab-infra/commit/885f758333579c508515e4ea18c94cd079afdaaf))


### Performance

* **vault-viewer:** build the backlink index once per vault change instead of on every note view ([#75](https://github.com/HarshitRuwali/homelab-infra/issues/75)) ([d47433d](https://github.com/HarshitRuwali/homelab-infra/commit/d47433dba613f9e70459caeb4290550fe8283c05))

## [0.2.0](https://github.com/HarshitRuwali/homelab-infra/compare/vault-viewer-v0.1.0...vault-viewer-v0.2.0) (2026-11-28)


### ⚠ BREAKING CHANGES

* **vault-viewer:** render PDFs without docker, cache the vault scan and poll less ([#50](https://github.com/HarshitRuwali/homelab-infra/issues/50))
* **vault-viewer:** build the PDF image on Debian slim with only the headless shell ([#32](https://github.com/HarshitRuwali/homelab-infra/issues/32))

### Features

* **vault-viewer:** deploy.sh for other hosts and a copy button on code blocks ([#33](https://github.com/HarshitRuwali/homelab-infra/issues/33)) ([fd6be17](https://github.com/HarshitRuwali/homelab-infra/commit/fd6be17e12ce9618220e36591f4296bfcd930e98))
* **vault-viewer:** serve zip archives as downloads ([#25](https://github.com/HarshitRuwali/homelab-infra/issues/25)) ([77d839f](https://github.com/HarshitRuwali/homelab-infra/commit/77d839f784c0da104c4680a29303d83ea808d921))


### Bug Fixes

* **vault-viewer:** embed PDF fonts as TrueType so exported text copies cleanly ([#27](https://github.com/HarshitRuwali/homelab-infra/issues/27)) ([f2328af](https://github.com/HarshitRuwali/homelab-infra/commit/f2328af1ac87b740ecd41694c609dd58e06802b8))
* **vault-viewer:** keep a note's scroll position when going back from an image ([#56](https://github.com/HarshitRuwali/homelab-infra/issues/56)) ([7fe1d81](https://github.com/HarshitRuwali/homelab-infra/commit/7fe1d81e1aca1acf3223785facd87c07b79afd7b))


### Performance

* **vault-viewer:** build the PDF image on Debian slim with only the headless shell ([#32](https://github.com/HarshitRuwali/homelab-infra/issues/32)) ([43d9862](https://github.com/HarshitRuwali/homelab-infra/commit/43d98626ad526686f0ebe654ffa44251f66d3bba))
* **vault-viewer:** render PDFs without docker, cache the vault scan and poll less ([#50](https://github.com/HarshitRuwali/homelab-infra/issues/50)) ([259b917](https://github.com/HarshitRuwali/homelab-infra/commit/259b917031243b2df496572253746ce8a5ff8e16))

## 0.1.0 (2026-10-20)


### Features

* **vault-viewer:** add a read-only Obsidian vault viewer with PDF export ([#13](https://github.com/HarshitRuwali/homelab-infra/issues/13)) ([8f1a326](https://github.com/HarshitRuwali/homelab-infra/commit/8f1a32609d311950425289127589dce04e7ab703))
