# ifran-mcp

`ifran-mcp` serves an [IFRAN](https://github.com/ifran-project/ifran) deployment to AI agents, such as Claude or
Copilot, over the [Model Context Protocol](https://modelcontextprotocol.io). An agent connected to it can read the
state of the network and run IFRAN's actions on it.

```sh
pip install ifran-mcp
ifran-mcp
```

With Claude Code, for example, register it once with `claude mcp add ifran -- ifran-mcp`. The documentation, with the
reference of every tool, is at <https://ifran-project.github.io/mcp/>.

The network is described by two files, `metamodel.yaml` and `deployment_model.yaml`. They live in `~/.ifran-mcp`, or in
the folder that `IFRAN_MCP_FILES` names, and `nador-mcp` reads them from there too. The options `--metamodel` and
`--deployment-model` point to other files. When neither file exists yet, the server starts with no network, and the
agent writes one, as described in "A new network" below.

IFRAN runs Ansible for most of its actions and keeps the data and logs of each run in the folder that the deployment
model's `params.ansible.runner_path` names. When the model does not name one, the server uses an `ansible-runner`
folder next to the deployment model file, so the logs stay with the network's other files rather than in IFRAN's
default, `~/ifran/ansible-runner`.

## Tools

| Tool | What it does |
| --- | --- |
| `ifran_get_status` | the nodes (with their address), Kubernetes, and the state of each core, RIC and RAN component, UE and RU |
| `ifran_get_logs` | the last log lines of one component, in pages of at most 1000 lines per container; `contains` keeps the lines with a text |
| `ifran_get_actions` | the state of an action started by the tools below, or the actions, newest first; with `wait_seconds`, it answers when the action ends |
| `ifran_check_network` | check a metamodel and a deployment model (YAML) as IFRAN would, without creating anything: the problems, warnings, and a summary of the network |
| `ifran_new_network` | make a checked network the server's, while nothing of the current one is up |
| `ifran_update_network` | change the network's metamodel, keeping its machines and what is installed: new components are accepted, changes to installed ones name the layers to remove first |
| `ifran_provision`, `ifran_unprovision` | reserve or provision machines (nodes, RUs, COTS UEs), or release them |
| `ifran_prepare_fronthaul` | prepare a Benetel O-RAN 7.2 RU and the machine of its gNB or DU, between the core and the RAN |
| `ifran_configure` | set deployment-model fields of components before they are deployed, checked against IFRAN's models |
| `ifran_deploy`, `ifran_remove` | deploy or remove the whole `network`, in order (deploying it provisions its machines first), or one layer: `kubernetes`, `core`, `ric`, `ran` or `ues` (containerized UEs) |
| `ifran_manage_ues` | configure, connect or disconnect COTS UEs |
| `ifran_manage_subscribers` | register or unregister UEs in the core |
| `ifran_ping` | ping an address from UEs, through the interface of their 5G session, which it finds; with an interval, a size and other `options` of ping |
| `ifran_run_command` | run a command on nodes or RUs over SSH, on UEs (COTS ones over SSH, containerized ones in their pod) or in the pods of core, RIC and RAN components; only with `--allow-commands` |

Each tool's name starts with `ifran_`, so an agent connected to other servers, such as `nador-mcp`, can tell them
apart.

Three resources give the agent context. `ifran://deployment` is the merged metamodel and deployment model, with
credentials such as passwords, tokens, the Kubernetes join command and SIM keys hidden. `ifran://guide/networks` tells
the agent how to write a network, and `ifran://examples/benetel` is a whole network on a Benetel RU of R2Lab.

## How it behaves

Actions take minutes, so the tools that act on the network start them in the background and return an `action`
handle at once. `ifran_get_actions(action=..., wait_seconds=100)` answers when the action is done or has failed, and
why, or after 100 seconds if it is still running, in which case the agent calls it again. The wait is capped at 110
seconds so that each call stays under the 120-second limit of MCP clients. Only one action runs at a time.
`ifran_deploy(layer="network")` is a single action: it provisions the machines that are not provisioned yet, deploys
every layer that is not deployed yet, and stops at the first layer that fails. A layer also fails when its pods
do not stay ready for 20 seconds after their installation.

The server reads its two files again whenever they change on disk, for example after a notebook or a hand edit,
except while an action runs. After each action, it writes the updated deployment model back to its file and records
the action in `ifran_actions.jsonl` next to it, with the time, the tool, its arguments and the outcome. Long answers,
such as log lines and the list of actions, come in pages: passing an answer's `next_cursor` back as `cursor` gives the
next page.

Several options limit what an agent can do. `--read-only` leaves out every tool that acts on the network.
`ifran_run_command` can change anything on the machines, so it is served only with `--allow-commands`.
`ifran_prepare_fronthaul`, `ifran_unprovision`, `ifran_remove` and `ifran_run_command` are marked destructive, so clients ask before each call.
Tool calls are limited to 60 a minute.

The server has no authentication. It talks over stdio to the client that started it or, with `--http PORT`, over HTTP
on 127.0.0.1 only. It logs on stderr, at the level `--log-level` sets (`INFO` by default).

## Passwords

A provisioner's parameters can refer to an environment variable of the server, as in `password: ${R2LAB_PASSWORD}`.
The server reads the value only when an action runs, so the password is never in the conversation, the saved model, the
session record or the exported script. Set the variables in your shell, and pass them on in the client's configuration:

```json
"ifran": {
  "command": "ifran-mcp",
  "env": {"R2LAB_EMAIL": "${R2LAB_EMAIL}", "R2LAB_PASSWORD": "${R2LAB_PASSWORD}"}
}
```

Claude Code replaces `${...}` in that file with your shell's values; with a client that does not, start it from a shell
where they are set and leave `env` out. Ansible needs the password in its own files while an action runs. The server
removes it from them when the action ends, unless the server is killed before.

## A new network

An agent can write the network itself from a request such as "OCUDU ZMQ, 2 CUs, 3 DUs and 3 UEs on 6 xlarge VMs".
The `new_network` prompt guides it through four steps.

1. The agent reads `ifran://guide/networks` and writes the two models. The guide gives IFRAN's defaults, the
   references between components, the node roles and provisioners, and the rules of each implementation.
2. `ifran_check_network` checks the models as IFRAN would, without creating anything. It reports unknown fields and
   wrong values with their path, as IFRAN's parser does. It resolves every reference between components, such as a
   DU's CU-CP, a UE's DU or a gNB's AMF, the way IFRAN resolves them when it deploys each layer: it builds each layer's
   manager in turn, on copies of the models, with the layers before it marked as installed. It also checks what IFRAN
   meets only while deploying, which is each machine's provisioner and the node roles that let Kubernetes place each
   component. Finally, it checks what IFRAN does not check at all: identities that must differ (gNB IDs, the DU IDs
   and cells of one CU, SUPIs), and one UE per DU with OCUDU over ZMQ.
3. The agent shows the user the summary: the machines with their flavor and what each may run, and the components
   with what they connect to.
4. `ifran_new_network` saves both files, keeping the previous ones with the time as a suffix. Then
   `ifran_deploy(layer="network")` creates the machines and deploys every layer.

## A Benetel RU

IFRAN deploys a gNB or DU on an O-RAN 7.2 RU once its machine and the RU are prepared, which IFRAN's `examples/benetel`
notebook does by hand. `ifran_prepare_fronthaul` runs the same Ansible roles: SR-IOV interfaces, interrupts, CPU settings
and PTP on the machine, then the RU's configuration, followed by its reboot. It takes the interfaces and the VLAN from
`miscellaneous.fronthaul` in the deployment model, and the radio settings from the metamodel, so that the RU and the DU
always agree. An OAI gNB or DU then gets a chart that drives the RU, with the metrics parser that NADOR's `ran_kpis`
needs. `ifran_deploy` refuses the RAN until the RU is prepared, and again when these settings change after it.

The roles are copied from IFRAN's example, because IFRAN's package does not contain them. This is temporary, until IFRAN has a
design for the preparation of radios. The chart renders, but has not
run on the machines yet.

## From a notebook

In a notebook, `serve` runs the server in the background over HTTP, reachable from this machine only:

```python
from ifran_mcp import IfranTools, build_server, serve

tools = IfranTools(ran.metamodel, ran.deployment_model, "deployment_model.yaml")
mcp = await serve(build_server(tools))
print(mcp.client_command())  # claude mcp add --transport http ifran http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent did so far
await mcp.stop()
```

## For servers built on IFRAN

A server for a library built on IFRAN, such as `nador-mcp`, is made from the same parts, so an agent uses both
servers the same way. `ifran_mcp.serving` declares tools, resources and prompts (`Tool`, `Resource`, `Prompt`) with
their annotations (`READS`, `CHANGES`, `REMOVES`, `RUNS`). Its `make_server` names each tool after its server and adds
the rate limit, and it also provides pages (`Cursor`), waiting for an action (`WaitSeconds`) and `serve` over HTTP.
`ifran_mcp.actions` provides `ActionRunner`, which runs actions one at a time behind handles and records them in a
JSON-lines file.

IFRAN owns the deployment model. Only `ifran-mcp` writes it, and the other server reads that file. When the other
server needs settings in the network, it says which ones, and the agent applies them with `ifran_configure` before
deploying the layer.
