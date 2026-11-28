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
- `nador-mcp`: an MCP server, `nador-mcp`, so AI agents can check NADOR's monitoring and read its metrics, logs, UEs,
  handover reports and experiment runs, record experiments, run, stop or remove metrics and run iperf3 tests. It reads
  IFRAN's deployment model file and never changes the network; when `ran_kpis` or `csi` need settings in the RAN, it
  gives the exact `ifran_configure` call to make.
- Both servers name their tools after themselves (`ifran_deploy`, `nador_query_metric`), give long answers (log
  lines, actions, runs) in pages with a `next_cursor`, and offer one tool per intent: `ifran_deploy(layer="network")`
  deploys every layer in order, `nador_set_metric` deploys, starts, rescopes or stops a metric (or, with `check_only`,
  says what it would do and which RAN settings are missing), `nador_run_traffic` sets iperf3 up itself and records the
  test as a section of the experiment, and `nador_mark_section` marks the other parts of an experiment.
