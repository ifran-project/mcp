# IFRAN MCP servers

[Model Context Protocol](https://modelcontextprotocol.io) servers, so AI agents (Claude, Copilot...) can work with a
5G network deployed by [IFRAN](https://github.com/ifran-project/ifran) and monitored by
[NADOR](https://github.com/ifran-project/nador). Two packages, one per tool, each a server of its own:

| Package | What its server does | Depends on |
| --- | --- | --- |
| [`ifran-mcp`](packages/ifran-mcp) | deploys and acts on the network: machines, Kubernetes, core, RIC, RAN, UEs | `ifran` |
| [`nador-mcp`](packages/nador-mcp) | monitors it: metrics, logs, UEs, probes, handovers, iperf3 tests, experiment runs | `ifran-mcp`, `nador` |

IFRAN runs alone, and NADOR builds on IFRAN; the servers follow the same direction. `pip install ifran-mcp` installs
IFRAN's server only; `pip install nador-mcp` installs NADOR's, and IFRAN's parts it is built with. An agent only sees
the tools of the servers registered with its client:

```sh
claude mcp add ifran -- ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
claude mcp add nador -- nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml \
    --ifran-model deployment_model.yaml
```

## How the two servers work together

The servers never call each other: the agent connected to both does. They share conventions and one file.

- **The same conventions.** Both are built with `ifran_mcp.serving` (tool and resource declarations, annotations,
  rate limit, stdio and HTTP) and `ifran_mcp.actions` (actions with handles). Every tool declares its inputs, with
  their limits, and its outputs; errors the agent can fix are tool errors; long work returns an `action` handle for
  `get_action`; every change is recorded in a JSON-lines file (`ifran_actions.jsonl`, `nador_actions.jsonl`).
- **One owner per piece of state.** IFRAN's server owns the network: it writes the deployment model file after each
  action. NADOR's server only reads that file (`--ifran-model`), again each time it changes, and writes only its own
  monitoring state.
- **Asking the other server.** When NADOR needs settings in the network, it says which, and IFRAN applies them. For
  `ran_kpis` and `csi`, NADOR's `get_ran_settings` gives, for each RAN component, the deployment-model fields to set;
  IFRAN's `configure` checks and keeps them before IFRAN's `deploy` deploys the RAN; NADOR's `deploy_metric` refuses
  those metrics until IFRAN's file has them.

## Developing

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e packages/ifran-mcp -e packages/nador-mcp -r requirements-dev.txt
ruff check . && ruff format --check . && pyright
pytest -m ""
```

`tests/` holds the tests of both servers together; each package's own tests are in `packages/*/tests`. See
[CONTRIBUTING.md](CONTRIBUTING.md).
