# Changelog

All notable changes to Business Analytics Agent are documented in this file.

## [1.8.7](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.6...v1.8.7) (2027-01-02)

### Bug Fixes

* **security:** isolate chart rendering and restrict local workspace access ([cb30731](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/cb30731a3f79dab1f2e31c2964f402f47ff4da9b))

## [1.8.6](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.5...v1.8.6) (2026-12-30)

### Bug Fixes

* **deps:** upgrade pyarrow and minimatch for Dependabot alerts and remove unused bigdata manifest ([63c6fb7](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/63c6fb734608e2042d5cac379e593fa21d41c424))

## [1.8.5](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.4...v1.8.5) (2026-12-30)

### Bug Fixes

* **security:** block arbitrary ODBC driver dlopen and harden upload/lifecycle guards ([61c9757](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/61c975737b09d78b30c6abc8bf3a2c65f31a58af))

## [1.8.4](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.3...v1.8.4) (2026-12-30)

### Bug Fixes

* **security:** enforce local execution guards and block self-app SSRF ([f077831](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/f0778316a566ef4ae34e9cf6b265158ebe322a24))

## [1.8.3](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.2...v1.8.3) (2026-12-29)

### Bug Fixes

* **data:** preserve DECIMAL types and support bare cross-source queries ([c7dd9d9](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/c7dd9d9ef57d205b7b45faeb7530033d5b4b1517)), closes [#89](https://github.com/Zafer-Liu/Data-Analysis-Agent/issues/89) [#88](https://github.com/Zafer-Liu/Data-Analysis-Agent/issues/88)
* **security:** close cross-tenant gaps in hosted workspace tools, charts, dashboards and session ownership ([6db1249](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/6db1249cc60f120a466fb1067ad5ecce30e88b63))

## [1.8.2](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.1...v1.8.2) (2026-12-29)

### Bug Fixes

* **security:** isolate personal skills per hosted account and protect builtin names ([650f184](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/650f1842c8a42c1220c5201b799cd254999fd058))

## [1.8.1](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.8.0...v1.8.1) (2026-12-28)

### Bug Fixes

* **security:** block cross-tenant export downloads and preview-table SQL injection ([9d003fc](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/9d003fc5c1196d6a7839e499b64cb348066f3ef1))

## [1.8.0](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.7.2...v1.8.0) (2026-12-26)

### Features

* **agent:** add web/MCP table acquisition, query delivery export, and evaluation adapters ([25b2b2a](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/25b2b2a16a471e160b09c805a0765646fa8f12c2))
* **ui:** redesign workspace with line-art eye branding, motion system, and structured tool cards ([00d4445](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/00d4445ff61d4054b9961212dee98f9cb8c59ebe))

### Bug Fixes

* **agent:** remove 16k tool-result truncation, isolate delegated timeouts, and sync model routing ([c78b7c1](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/c78b7c105626ff7e323453733a5794096436d36f))

## [1.7.2](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.7.1...v1.7.2) (2026-12-26)

### Bug Fixes

* **security:** restrict remote access and harden MCP/proxy endpoints ([01c4089](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/01c40892f009bee56120319eed860a95c2863777))

## [1.7.1](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.7.0...v1.7.1) (2026-12-23)

### Bug Fixes

* **auth:** enforce email code attempt limits, send quotas, IP rate limits, and local-mode gating ([ea2ea42](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/ea2ea426d5225e571ade357fcb602eb0fd9aadd4))

## [1.7.0](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.6.1...v1.7.0) (2026-12-17)

### Features

* **agent:** add opt-in SQL result reviews and query completion guidance ([c18db2f](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/c18db2f9ca5075e6e8c51a6bc5ee8388c3dcde9b))
* **eval:** bind SQLite submissions to verified reads and expose review options ([b74dc7d](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/b74dc7dccf48fae3e868749d46a8ac59ac2c0254))

## [1.6.1](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.6.0...v1.6.1) (2026-12-15)

### Bug Fixes

* restore desktop rendering, saved chats, model names and file imports ([bdb34b1](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/bdb34b177cd47c19f0135b8b653f01346f11c8c8))

## [1.6.0](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.5.3...v1.6.0) (2026-12-15)

### Features

* **agent:** select relevant schemas and review executed SQL against query requirements ([89997b7](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/89997b7c08d97d47d6911a9c8f3c82a4126679d2))
* **evaluation:** add agent-based SQLite evaluation for BIRD and LiveSQLBench ([843a41c](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/843a41c6e57fce42dfffb801e0ef895106872468))

## [1.5.3](https://github.com/Zafer-Liu/Data-Analysis-Agent/compare/v1.5.2...v1.5.3) (2026-12-07)

### Bug Fixes

* **dashboard:** prevent embedded chart clipping ([12c5066](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/12c5066f98ed1fbaa18489bfd488e0614f0b51cb))
* **deps:** address Dependabot alerts ([746d4c9](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/746d4c9ae6c038a3ad6f5fe7293370395113f783))
* **deps:** patch cross-spawn and minimatch ([d68b3ca](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/d68b3caace2fd374df51c1764177a0d26f2f2aa2))
* **release:** enable automated semantic-release workflow and changelog generation ([cb5b8e5](https://github.com/Zafer-Liu/Data-Analysis-Agent/commit/cb5b8e552cfe05f2c5b2d4f96d4d1b3c4f7dc304))
