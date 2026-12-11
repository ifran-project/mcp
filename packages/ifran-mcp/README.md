# ifran-mcp

`ifran-mcp` serves an [IFRAN](https://github.com/ifran-project/ifran) deployment to AI agents (Claude, Copilot...)
over the [Model Context Protocol](https://modelcontextprotocol.io), so an agent can read its state and run IFRAN's
actions on it:

```sh
pip install ifran-mcp
ifran-mcp
```

For example, with Claude Code: `claude mcp add ifran -- ifran-mcp`.

The network is two files, `metamodel.yaml` and `deployment_model.yaml`, in `~/.ifran-mcp` (or the folder
`IFRAN_MCP_FILES` names), shared with `nador-mcp`; `--metamodel` and `--deployment-model` name other files. When
neither file exists yet, the server starts with no network, and the agent writes one (see "A new network" below).

| Tool | What it does |
| --- | --- |
| `ifran_get_status` | the nodes (with their address), Kubernetes, and the state of each core, RIC and RAN component, UE and RU |
| `ifran_get_logs` | the last log lines of one component, in pages of at most 1000 lines per container; `contains` keeps the lines with a text |
| `ifran_get_actions` | the state of an action started by the tools below, or the actions, newest first; with `wait_seconds`, it answers when the action ends |
| `ifran_check_network` | check a metamodel and a deployment model (YAML) as IFRAN would, without creating anything: the problems, warnings, and a summary of the network |
| `ifran_new_network` | make a checked network the server's, while nothing of the current one is up |
| `ifran_update_network` | change the network's metamodel, keeping its machines and what is installed: new components are accepted, changes to installed ones name the layers to remove first |
| `ifran_provision`, `ifran_unprovision` | reserve or provision machines (nodes, RUs, COTS UEs), or release them |
| `ifran_configure` | set deployment-model fields of components before they are deployed, checked against IFRAN's models |
| `ifran_deploy`, `ifran_remove` | deploy or remove the whole `network`, in order (deploying it provisions its machines first), or one layer: `kubernetes`, `core`, `ric`, `ran` or `ues` (containerized UEs) |
| `ifran_manage_ues` | configure, connect or disconnect COTS UEs |
| `ifran_manage_subscribers` | register or unregister UEs in the core |
| `ifran_run_command` | run a command on nodes or RUs over SSH, on UEs (COTS ones over SSH, containerized ones in their pod) or in the pods of core, RIC and RAN components; only with `--allow-commands` |

Each tool's name starts with `ifran_`, so an agent connected to other servers (such as `nador-mcp`) tells them apart.

The `ifran://deployment` resource gives the merged metamodel and deployment model, with credentials (passwords,
tokens, the Kubernetes join command, SIM keys) hidden. The `ifran://guide/networks` resource tells an agent how to
write a network.

- Actions take minutes, so the tools that act on the network start one in the background and return an `action`
  handle; `ifran_get_actions(action=..., wait_seconds=100)` answers when it is done or failed, and why, or after
  100 s (at most 110 s, so the call stays under the clients' 120 s limit): call it again while it runs. One action
  runs at a time. `ifran_deploy(layer="network")` provisions the machines that are not yet, then deploys, in one
  action, every layer not deployed yet, and stops at the first that fails.
- The server reads its two files again when they change on disk (a notebook, a hand edit), except while an action
  runs.
- Long answers (log lines, actions) come in pages: an answer's `next_cursor`, passed back as `cursor`, gives the next.
- After each action, the updated deployment model is written back to its file, and the action is recorded in
  `ifran_actions.jsonl` next to it (when, which tool, which arguments, the outcome).
- `--read-only` leaves out the tools that act on the network. `ifran_run_command` can change anything on the
  machines, so it is only served with `--allow-commands`. `ifran_unprovision`, `ifran_remove` and `ifran_run_command`
  are marked destructive, so clients ask before each call. Tool calls are limited to 60 a minute.
- The server has no authentication: `ifran-mcp` talks over stdio to the client that started it or, with
  `--http PORT`, over HTTP on 127.0.0.1 only. It logs on stderr (`--log-level`, `INFO` by default).

## A new network

An agent can write the network itself, from a request such as "OCUDU ZMQ, 2 CUs, 3 DUs and 3 UEs on 6 xlarge VMs".
The `new_network` prompt guides it:

1. It reads `ifran://guide/networks`, then writes the two models: the guide gives IFRAN's defaults, the references
   between components, node roles and provisioners, and the rules of each implementation.
2. `ifran_check_network` checks them as IFRAN would, without creating anything:
   - **IFRAN's parsing:** unknown fields and wrong values, with their path.
   - **IFRAN's references:** every reference between components (a DU's CU-CP, a UE's DU, a gNB's AMF...), resolved
     as IFRAN resolves them when it deploys each layer. To get there, each layer's manager is built in turn on copies
     of the models, with the layers before it marked as installed.
   - **What IFRAN only meets while deploying:** each machine's provisioner, and node roles that let Kubernetes place
     each component.
   - **What IFRAN does not check:** identities that must differ (gNB IDs, DU IDs and cells of one CU, SUPIs), and one
     UE per DU with OCUDU over ZMQ.
3. The agent shows the user the summary: machines with their flavor and what each may run, and the components with
   what they connect to.
4. `ifran_new_network` saves both files (the previous ones are kept with the time as a suffix), then
   `ifran_deploy(layer="network")` creates the machines and deploys every layer.

A server like NADOR's, which reads these files when it starts, has to be started again on a new network.

## From a notebook

`serve` runs the server in the background over HTTP, on this machine only:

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

- `ifran_mcp.serving`: tool, resource and prompt declarations (`Tool`, `Resource`, `Prompt`, the annotations
  `READS`, `CHANGES`, `REMOVES`, `RUNS`), `make_server`, which names each tool after its server, the rate limit, pages
  (`Cursor`), waiting for an action (`WaitSeconds`), and `serve` over HTTP;
- `ifran_mcp.actions`: `ActionRunner`, actions with handles, one at a time, recorded in a JSON-lines file.

IFRAN owns the deployment model: only `ifran-mcp` writes it, and the other server reads that file. When the other
server needs settings in the network, it says which ones, and the agent applies them with `ifran_configure` before
deploying the layer.
