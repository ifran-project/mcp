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

The servers never call each other: the agent connected to both does.

- **Same conventions:** tool names start with their server's (`ifran_`, `nador_`), inputs have declared limits, long
  work runs in the background with a handle, and every change is recorded.
- **One owner:** IFRAN's server writes the network's deployment model; NADOR's only reads it.
- **Asking the other:** when NADOR needs RAN settings, `nador_get_ran_settings` gives the `ifran_configure` call that
  applies them.

The details: [How the two servers work together](https://ifran-project.github.io/mcp/how-it-works.html).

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
