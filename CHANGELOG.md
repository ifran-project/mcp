# Changelog

All notable changes to the two packages are documented in this file, each line naming its package.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and both packages adhere to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `ifran-mcp`: an MCP server, `ifran-mcp`, so AI agents can read an IFRAN deployment's state, provision its machines,
  and configure, deploy, remove and connect its components; it is also served over HTTP from a notebook. Its parts
  (tool declarations, rate limit, actions with handles, serving) are shared with the servers built on IFRAN
  ([ifran#31](https://github.com/ifran-project/ifran/issues/31)).
- `nador-mcp`: an MCP server, `nador-mcp`, so AI agents can read NADOR's monitoring (metrics, logs, UEs, probes,
  handover reports, experiment runs) and record experiments, and start, stop, deploy or remove metrics and run iperf3
  tests. It reads IFRAN's deployment model file and never changes the network; `get_ran_settings` gives the RAN
  settings `ran_kpis` and `csi` need, for IFRAN's `configure`.
