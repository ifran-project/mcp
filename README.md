<!-- docs-start -->
# IFRAN MCP servers

[![Documentation](https://img.shields.io/badge/docs-GitHub%20Pages-blue?logo=github)](https://ifran-project.github.io/mcp/)

These two [Model Context Protocol](https://modelcontextprotocol.io) servers let an AI agent, such as Claude or
Copilot, work with a 5G network deployed by [IFRAN](https://github.com/ifran-project/ifran) and monitored by
[NADOR](https://github.com/ifran-project/nador). Each tool has its own package and its own server:

| Package | What its server does | Depends on |
| --- | --- | --- |
| [`ifran-mcp`](https://github.com/ifran-project/mcp/tree/main/packages/ifran-mcp) | deploys and acts on the network: machines, Kubernetes, core, RIC, RAN, UEs | `ifran` |
| [`nador-mcp`](https://github.com/ifran-project/mcp/tree/main/packages/nador-mcp) | monitors it: metrics, logs, UEs, handovers, iperf3 tests, experiment runs | `ifran-mcp`, `nador` |

The servers follow the same direction as the libraries: IFRAN works alone, and NADOR builds on it. So
`pip install ifran-mcp` installs IFRAN's server only, while `pip install nador-mcp` installs NADOR's server together
with the parts of IFRAN's that it is built with. An agent sees only the tools of the servers registered with its
client, and most clients (Claude Code, Claude Desktop, Cursor and others) read this configuration:

```json
{
  "mcpServers": {
    "ifran": {"command": "ifran-mcp"},
    "nador": {"command": "nador-mcp"}
  }
}
```

With Claude Code, pass that file to `claude --mcp-config`, or register each server once with
`claude mcp add ifran -- ifran-mcp`. VS Code reads the same entries under `"servers"` in `.vscode/mcp.json`. A client
started from the desktop may not find the commands on its `PATH`; in that case, give their full path, which
`which ifran-mcp` prints.

Both servers keep the network's files in one folder, `~/.ifran-mcp`, which they create on first start. It holds IFRAN's
metamodel and deployment model, NADOR's monitoring model, the experiment runs, and, in `ansible-runner`, the logs of
every Ansible run that either server starts. The environment variable `IFRAN_MCP_FILES` moves the folder elsewhere,
for example to keep one folder per testbed, and each server's options can name single files instead. Keep the folder
private, because the deployment model holds the cluster's join token.

## How the two servers work together

The servers never call each other; the agent connected to both does. They follow the same conventions: tool names
start with their server's name (`ifran_` or `nador_`), inputs have declared limits, long work runs in the background
behind a handle, and every change is recorded. Each piece of state has one owner. IFRAN's server writes the network's
deployment model, and NADOR's server only reads it. When NADOR needs settings in the RAN, `nador_get_ran_settings`
gives the `ifran_configure` call that applies them, and the agent makes that call.

[How the two servers work together](https://ifran-project.github.io/mcp/how-it-works.html) gives the details.

## Rerunning a session

Both servers record every tool call they answer in `~/.ifran-mcp/sessions`, and `ifran-mcp-export` turns the record
of a session into a Python script that makes the same calls again without the agent: publish that script, and anyone
can rerun the experiment. Start the agent with its MCP tools only, so that the record holds everything it did; with
Claude Code, `claude --tools "" --strict-mcp-config --mcp-config mcp.json`.
[Rerunning an agent session](https://ifran-project.github.io/mcp/sessions.html) gives the details.

<!-- docs-end -->

The documentation, with each server, its tools and the agent guides, is at <https://ifran-project.github.io/mcp/>.

## Developing

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e packages/ifran-mcp -e packages/nador-mcp -r requirements-dev.txt
ruff check . && ruff format --check . && pyright
pytest -m ""
```

The documentation is built with Sphinx, like NADOR's, and `-W` makes a broken link fail the build:

```sh
pip install -r requirements-docs.txt
sphinx-build -W -b html docs docs/_build/html
```

The tests that use both servers together are in `tests/`, and each package's own tests are in `packages/*/tests`.
[CONTRIBUTING.md](CONTRIBUTING.md) says how to propose a change.
