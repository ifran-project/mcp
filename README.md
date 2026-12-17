<!-- docs-start -->
# IFRAN MCP servers

[![Documentation](https://img.shields.io/badge/docs-GitHub%20Pages-blue?logo=github)](https://ifran-project.github.io/mcp/)

[Model Context Protocol](https://modelcontextprotocol.io) servers, so AI agents (Claude, Copilot...) can work with a
5G network deployed by [IFRAN](https://github.com/ifran-project/ifran) and monitored by
[NADOR](https://github.com/ifran-project/nador). Two packages, one per tool, each a server of its own:

| Package | What its server does | Depends on |
| --- | --- | --- |
| [`ifran-mcp`](https://github.com/ifran-project/mcp/tree/main/packages/ifran-mcp) | deploys and acts on the network: machines, Kubernetes, core, RIC, RAN, UEs | `ifran` |
| [`nador-mcp`](https://github.com/ifran-project/mcp/tree/main/packages/nador-mcp) | monitors it: metrics, logs, UEs, handovers, iperf3 tests, experiment runs | `ifran-mcp`, `nador` |

IFRAN runs alone, and NADOR builds on IFRAN; the servers follow the same direction. `pip install ifran-mcp` installs
IFRAN's server only; `pip install nador-mcp` installs NADOR's, and IFRAN's parts it is built with. An agent only sees
the tools of the servers registered with its client. Most clients (Claude Code, Claude Desktop, Cursor...) read
this configuration:

```json
{
  "mcpServers": {
    "ifran": {"command": "ifran-mcp"},
    "nador": {"command": "nador-mcp"}
  }
}
```

With Claude Code, start `claude --mcp-config` with that file, or register each server once with `claude mcp add ifran
-- ifran-mcp`. VS Code reads the same entries under `"servers"` in `.vscode/mcp.json`. A client started from the
desktop may not have the commands on its `PATH`: give their full path, from `which ifran-mcp`.

Both servers keep the network's files in one folder, `~/.ifran-mcp`, made on first start: IFRAN's metamodel and
deployment model, NADOR's monitoring model and experiment runs. The environment variable `IFRAN_MCP_FILES` moves the
folder (one per testbed, say), and each server's options name single files instead. The deployment model holds the
cluster's join token: keep the folder private.

## How the two servers work together

The servers never call each other: the agent connected to both does. They share conventions and one file.

- **The same conventions.** Both are built with `ifran_mcp.serving` (tool and resource declarations, annotations, rate
  limit, pages, stdio and HTTP) and `ifran_mcp.actions` (actions with handles). Each tool's name starts with its
  server's (`ifran_deploy`, `nador_set_metric`) and does one thing an agent wants, not one step of the library; it
  declares its inputs, with their limits, and its outputs; errors the agent can fix are tool errors that say what to do
  next; long work returns an `action` handle for `ifran_get_actions` or `nador_get_actions`, which wait for it to end
  with `wait_seconds`; long answers come in pages (`next_cursor`); every change is recorded in a JSON-lines file
  (`ifran_actions.jsonl`, `nador_actions.jsonl`). State kept between calls (an experiment being recorded, a handover
  being watched) has an explicit handle that a tool returns and the next calls take, never hidden per-connection state.
  Every answer is bounded (time window, series, lines, points) and says what it was computed from (query, time
  range), so an agent cannot overload Prometheus or Loki or flood its own context, and its conclusions can be checked.
- **One owner per piece of state.** IFRAN's server owns the network: it writes the deployment model file after each
  action. NADOR's server only reads that file (`--ifran-model`), again each time it changes, and writes only its own
  monitoring state.
- **Asking the other server.** When NADOR needs settings in the network, it says which, and IFRAN applies them.
  `nador_get_ran_settings` gives the settings `ran_kpis` and `csi` need as the arguments of `ifran_configure` (for each
  RAN component, the deployment-model fields to set); `ifran_configure` checks and keeps them before `ifran_deploy`
  deploys the RAN; `nador_set_metric` refuses those metrics, with the same call, until IFRAN's file has them.

<!-- docs-end -->

Documentation: <https://ifran-project.github.io/mcp/> (each server, its tools, the agent guides).

## Developing

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e packages/ifran-mcp -e packages/nador-mcp -r requirements-dev.txt
ruff check . && ruff format --check . && pyright
pytest -m ""
```

The documentation is built with Sphinx, as NADOR's; `-W` fails on a broken link:

```sh
pip install -r requirements-docs.txt
sphinx-build -W -b html docs docs/_build/html
```

`tests/` holds the tests of both servers together; each package's own tests are in `packages/*/tests`. See
[CONTRIBUTING.md](CONTRIBUTING.md).
