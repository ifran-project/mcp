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
| `ifran_get_status` | the nodes, Kubernetes, and the state of each core, RIC and RAN component, UE and RU |
| `ifran_get_logs` | the last log lines of one component, in pages of at most 1000 lines per container |
| `ifran_get_actions` | the state of an action started by the tools below, or the actions, newest first |
| `ifran_provision`, `ifran_unprovision` | reserve or provision machines (nodes, RUs, COTS UEs), or release them |
| `ifran_configure` | set deployment-model fields of components before they are deployed, checked against IFRAN's models |
| `ifran_deploy`, `ifran_remove` | deploy or remove the whole `network`, in order, or one layer: `kubernetes`, `core`, `ric`, `ran` or `ues` (containerized UEs) |
| `ifran_manage_ues` | configure, connect or disconnect COTS UEs |
| `ifran_manage_subscribers` | register or unregister UEs in the core |
| `ifran_run_command` | run a command on nodes, COTS UEs or RUs; only with `--allow-commands` |

Each tool's name starts with `ifran_`, so an agent connected to other servers (such as `nador-mcp`) tells them apart.

The `ifran://deployment` resource gives the merged metamodel and deployment model, with credentials (passwords,
tokens, the Kubernetes join command, SIM keys) hidden.

- Actions take minutes, so the tools that act on the network start one in the background and return an `action`
  handle; `ifran_get_actions` tells when it is done or failed, and why. One action runs at a time.
  `ifran_deploy(layer="network")` deploys, in one action, every layer not deployed yet, and stops at the first that
  fails.
- Long answers (log lines, actions) come in pages: an answer's `next_cursor`, passed back as `cursor`, gives the next.
- After each action, the updated deployment model is written back to its file, and the action is recorded in
  `ifran_actions.jsonl` next to it (when, which tool, which arguments, the outcome).
- `--read-only` leaves out the tools that act on the network. `ifran_run_command` can change anything on the
  machines, so it is only served with `--allow-commands`. `ifran_unprovision`, `ifran_remove` and `ifran_run_command`
  are marked destructive, so clients ask before each call. Tool calls are limited to 60 a minute.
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
  `REMOVES`, `RUNS`), `make_server`, which names each tool after its server, the rate limit, pages (`Cursor`), and
  `serve` over HTTP;
- `ifran_mcp.actions`: `ActionRunner`, actions with handles, one at a time, recorded in a JSON-lines file.

IFRAN owns the deployment model: only `ifran-mcp` writes it, and the other server reads that file. When the other
server needs settings in the network, it says which ones, and the agent applies them with `ifran_configure` before
deploying the layer.
