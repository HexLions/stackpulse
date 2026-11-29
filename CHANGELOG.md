# Changelog

All notable changes to StackPulse are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [0.2.1] - 2026-11-29

### Fixed
- Discovery ignored hosts cloned from the same VM template: they share the Docker engine ID, so the overview
  took them for itself. Each instance now has its own id for this check (`instance` in `/api/ping` and
  `/api/node`), and discovered hosts are told apart by engine ID and name.

## [0.2.0] - 2026-11-29

### Added
- Host discovery: set `DISCOVER` (for example `192.168.1.0/24`) on the overview host and it finds every other
  StackPulse on the network by itself, with no configuration on the other hosts. It is a plain TCP scan of
  `DISCOVER_PORT` (default `8095`), so it works on a normal bridge network. It runs every `DISCOVER_INTERVAL`
  seconds (default 300) and can be combined with `PEERS`.
- `GET /api/ping`: name, version and Docker engine ID of a host, used by discovery.
- `/api/node` now includes the host's `id` (its Docker engine ID).

### Notes
- Discovery finds only instances running 0.2.0 or later: update every host.

## [0.1.0] - 2026-11-29

First release: CPU, memory, network, disk I/O and disk space per Docker Compose stack, one hour of history
in memory, several hosts in one page with `PEERS`, cleanup candidates, read-only access through a socket proxy.

[0.2.1]: https://github.com/HexLions/stackpulse/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/HexLions/stackpulse/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/HexLions/stackpulse/releases/tag/v0.1.0
