# ifran-mcp

`ifran-mcp` serves an [IFRAN](https://github.com/ifran-project/ifran) deployment to AI agents (Claude, Copilot...)
over the [Model Context Protocol](https://modelcontextprotocol.io), so an agent can read its state and run IFRAN's
actions on it:

```sh
pip install ifran-mcp
ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
```

For example, with Claude Code: `claude mcp add ifran -- ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml`.

| Tool | What it does |
| --- | --- |
| `get_status` | the nodes, Kubernetes, and the state of each core, RIC and RAN component, UE and RU |
| `get_logs` | the last log lines of one component (at most 1000 per container) |
| `get_action`, `list_actions` | the state of the actions started by the tools below |
| `provision`, `unprovision` | reserve or provision machines (nodes, RUs, COTS UEs) through their provisioner, or release them |
| `configure` | set deployment-model fields of components before they are deployed, checked against IFRAN's models |
| `deploy`, `remove` | deploy or remove one layer: `kubernetes`, `core`, `ric`, `ran` or `ues` (containerized UEs) |
| `manage_ues` | configure, connect or disconnect COTS UEs |
| `manage_subscribers` | register or unregister UEs in the core |
| `run_command` | run a command on nodes, COTS UEs or RUs; only with `--allow-commands` |

The `ifran://deployment` resource gives the merged metamodel and deployment model, with credentials (passwords,
tokens, the Kubernetes join command, SIM keys) hidden.

- Actions take minutes, so the tools that act on the network start one in the background and return an `action`
  handle; `get_action` tells when it is done or failed, and why. One action runs at a time.
- After each action, the updated deployment model is written back to its file, and the action is recorded in
  `ifran_actions.jsonl` next to it (when, which tool, which arguments, the outcome).
- `--read-only` leaves out the tools that act on the network. `run_command` can change anything on the machines, so
  it is only served with `--allow-commands`. `unprovision`, `remove` and `run_command` are marked destructive, so
  clients ask before each call. Tool calls are limited to 60 a minute.
- The server has no authentication: `ifran-mcp` only talks over stdio to the client that started it.

From a notebook, `serve` runs the server in the background over HTTP, on this machine only:

```python
from ifran_mcp import IfranTools, build_server, serve

tools = IfranTools(ran.metamodel, ran.deployment_model, "deployment_model.yaml")
mcp = await serve(build_server(tools))
print(mcp.client_command())  # claude mcp add --transport http ifran http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent did so far
await mcp.stop()
```

## For servers built on IFRAN

A server for a library built on IFRAN, such as `nador-mcp`, is built with the same parts, so an agent uses both the
same way:

- `ifran_mcp.serving`: tool and resource declarations (`Tool`, `Resource`, the annotations `READS`, `CHANGES`,
  `REMOVES`, `RUNS`), `make_server`, the rate limit, and `serve` over HTTP;
- `ifran_mcp.actions`: `ActionRunner`, actions with handles, one at a time, recorded in a JSON-lines file.

IFRAN owns the deployment model: only `ifran-mcp` writes it, and the other server reads that file. When the other
server needs settings in the network, it says which ones, and the agent applies them with `configure` before
deploying the layer.
