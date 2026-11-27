# nador-mcp

NADOR's MCP server lets an AI agent (Claude Code, Claude Desktop or any client of the
[Model Context Protocol](https://modelcontextprotocol.io)) read the monitoring of a deployment and record
experiments: metrics, logs, UEs, probes, handovers, iperf3 tests and experiment runs, each as a tool with bounded
answers.
NADOR does not change the 5G network itself: deploying or reconfiguring the core and the RAN is IFRAN's part, through
IFRAN's own MCP server (`ifran-mcp`). The two servers run side by side, and each works alone; see
[With IFRAN's server](#with-ifrans-server).

## Starting it

Install it and save the deployment once monitoring is deployed:

```bash
pip install nador-mcp
```

```python
await monitoring.deploy()
monitoring.output(metamodel_file="metamodel.yaml", deployment_model_file="monitoring_model.yaml")
```

The saved deployment model holds the cluster's join token: keep it with your private files. The server never
returns it.

Then register the server with your MCP client. With Claude Code:

```bash
claude mcp add nador -- nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml --runs results
```

It installs `ifran-mcp` too: NADOR's server is built with its parts.

With Claude Desktop or another client, add it to the client's `mcpServers` configuration:

```json
{
  "mcpServers": {
    "nador": {
      "command": "nador-mcp",
      "args": ["--metamodel", "/path/to/metamodel.yaml", "--model", "/path/to/monitoring_model.yaml"]
    }
  }
}
```

| Option | Default | What it does |
| --- | --- | --- |
| `--metamodel`, `--model` | required | The network and the deployed monitoring |
| `--ifran-model` | none | IFRAN's deployment model file, as `ifran-mcp` saves it: the network is read from it, again each time it changes |
| `--runs` | `results` | Folder where experiment runs are written and read |
| `--prometheus-url`, `--loki-url` | SSH tunnel | Reach Prometheus or Loki directly instead of through the control node |
| `--read-only` | off | Leave out every tool that changes something |

### From a notebook

`serve` serves the live deployment of a notebook over HTTP, in the background, with the same tools: no files to
save, and an experiment the agent records goes to the same `results` folder as yours.

```python
from nador_mcp import NadorTools, build_server, serve

tools = NadorTools(monitoring)  # same options as nador-mcp: runs, prometheus_url...
mcp = await serve(build_server(tools))  # http://127.0.0.1:8765/mcp
print(mcp.client_command())  # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent changed so far
await mcp.stop()
```

The server has no authentication, so it only listens on this machine (a loopback address).

## What the agent gets

Resources give the context: `nador://network` (core and RAN components, nodes, UEs; no credentials),
`nador://profile` (the deployed monitoring profile) and `nador://metrics` (the metric catalog).

Tools that only read:

| Tool | What it returns |
| --- | --- |
| `list_metrics` | the catalog metrics and their PromQL, filtered by name |
| `query_metric` | one catalog metric over the last minutes (at most 60), at most 120 points per series |
| `check_metrics` | the scrape targets that fail, and which metrics have data |
| `search_logs` | the last log lines (at most 500) of pods, filtered by namespace, pod, container and text; `quiet_layers` leaves out RAN log layers below `keep_from`, as an experiment run's `loki_drop` does ([Logs](https://nador.readthedocs.io/en/latest/guide/logs.html)) |
| `get_ue_context` | the UEs of the UE mapper (IMSI, IP, slice, tunnels) and their RNTI in the RAN |
| `get_probe_status` | each metric of the profile: running, and whether it can be started or stopped |
| `get_ran_settings` | the settings `ran_kpis` and `csi` need in the RAN, for IFRAN's `configure` (see below) |
| `watch_handover`, `get_handover_report` | the step-by-step report of an F1 handover ([Handover report](https://nador.readthedocs.io/en/latest/guide/handover.html)): `watch_handover` returns a `watch` handle for the report |
| `list_runs`, `read_run` | the experiment runs: outcome, warnings (caveats about the collected data, such as an OAI pod with several cells), timeline, collection errors, iperf results, files |
| `get_action`, `list_actions` | an action started by a tool below, and what the tools changed (see below) |

Tools that change something, marked as such for the client and left out by `--read-only`:

| Tool | What it does |
| --- | --- |
| `start_metric`, `stop_metric` | start, stop or rescope a probe metric (rtt, throughput, host probes...) without reinstalling |
| `deploy_metric`, `remove_metric` | deploy a metric with its options, or undeploy it, on the running monitoring (Helm releases are installed, upgraded or uninstalled), in the background: they return an `action` handle for `get_action` |
| `setup_traffic`, `run_traffic` | install iperf3 on a server node and the UEs (`setup_traffic` returns a `traffic` handle), then run a test from a UE (at most 120 s), saved in an experiment if one is given |
| `start_experiment`, `start_section`, `end_section`, `finish_experiment` | record an experiment run and collect its evidence ([Experiments](https://nador.readthedocs.io/en/latest/guide/experiments.html)); `start_experiment` returns an `experiment` handle that the others take, one experiment at a time |

`query_metric` only reads catalog metrics, not arbitrary PromQL, and every answer says what it was computed from
(query, selector, time range), so an agent's conclusion can be checked.

## How it follows MCP

- **Inputs and outputs are declared.** Each tool's `inputSchema` carries its limits (`minutes` from 1 to 60, at most
  500 log lines, iperf3 tests of at most 120 s...) and a description of each parameter, so the model sees them before
  calling; a call outside them is refused. Each tool has an `outputSchema`, and its answer is the matching
  `structuredContent`, with the same JSON as text for older clients.
- **Errors the agent can fix are tool errors.** An unknown metric, a closed section or an unreachable Prometheus comes
  back as a tool result with `isError` and a message that says what to do; an unexpected failure gives only the
  tool's name, the details staying in the server's log.
- **No hidden state between calls.** An experiment, a watched handover and an iperf3 setup are kept under a handle
  that a tool returns and the next calls take (`experiment`, `watch`, `traffic`). Handles last until the server
  stops.
- **Long work runs in the background.** `deploy_metric` and `remove_metric` reinstall Helm releases, which takes
  minutes: they return an `action` handle at once, and `get_action` tells when it is done or failed. One action runs
  at a time.
- **Each tool says what it may do.** Every tool has a title and annotations: read only, or changes something, and
  whether that is destructive (`remove_metric`) or can be repeated safely. Clients treat them as hints.
- **Calls are rate-limited**: at most 60 tool calls a minute; a call over the limit is refused with the time to wait.
- **The tools are listed in a fixed order** (`nador_tools` in `nador_mcp/server.py`).

The code is in three files: `tools.py` (what each tool does), `results.py` (what each tool returns) and `server.py`
(the list of tools and the `nador-mcp` command). The rest (tool declarations, rate limit, actions, serving on stdio
and HTTP) is IFRAN's (`ifran_mcp`), shared by both servers, so they follow the same conventions.

## Seeing what the agent changed

Every call of a tool that changes something is recorded as an action, even when it fails: when, which tool, with
which arguments, its outcome and, for a metric, its state before and after. A call refused before it starts (an
unknown metric, a metric that is not deployed) is an error and changes nothing. The record is:

- `nador_actions.jsonl` in the runs folder, one JSON line when an action starts and one when it ends;
- the `list_actions` and `get_action` tools, for the agent itself;
- `tools.actions.lines()` in the notebook that runs `serve`:

```text
12:04:31 deploy_metric {'metric': 'rtt', 'options': {...}}: done in 41.2 s
12:05:10 run_traffic {'traffic': 'traffic-3f9a1c2b', 'client': 'sim_ue', ...}: done in 10.6 s
12:06:02 stop_metric {'metric': 'rtt'}: done in 1.4 s
```

## With IFRAN's server

IFRAN's MCP server (`ifran-mcp`) deploys and changes the network: machines, Kubernetes, core, RAN, UEs. NADOR's
server only monitors it. Register both with the same client and the agent uses both, with the same conventions
(handles, actions, errors, annotations):

```bash
claude mcp add ifran -- ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
claude mcp add nador -- nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml \
    --ifran-model deployment_model.yaml
```

The servers never call each other: the agent does. What connects them is IFRAN's deployment model file. IFRAN's server
writes it after each action; NADOR's reads it (`--ifran-model`), again each time it changes, so NADOR always sees the
network as IFRAN left it. NADOR never writes it.

### The RAN settings monitoring needs

`ran_kpis` (OCUDU's metrics stream) and `csi` (the CSI logger) need settings in the RAN, applied before the RAN is
deployed: fields of IFRAN's deployment model (`advanced_config`, `image`, `extra_env_vars`, `custom_chart_path`,
`custom_rendered_files`). NADOR says which; IFRAN applies them:

1. `get_ran_settings` (NADOR), with the metric and its options, gives the fields to set for each RAN component, and
   what only you can fix (OCUDU log settings, a RAN already deployed without them).
2. `configure` (IFRAN), with `layer: ran` and these components, checks the fields against IFRAN's models and keeps
   them. The RAN must not be installed: remove it with IFRAN first.
3. `deploy` (IFRAN), with `layer: ran`, deploys the RAN with them.
4. `deploy_metric` (NADOR) then deploys the metric. Before step 2, it refuses with these steps.

In a notebook, `configure_ran_monitoring` does steps 1 and 2 at once, before `ran.deploy()`.

## Limits

- `nador-mcp` does not rewrite the saved monitoring model: after `deploy_metric`, `remove_metric`, `start_metric`
  or `stop_metric`, the cluster and the saved file differ. With `serve`, the tools change the notebook's own
  `monitoring`, which you can save as usual.
- For `csi`, the settings point to chart and template files of NADOR's installed package: IFRAN's server must run on
  the same machine, which `configure` checks.
- The server has no authentication: `serve` only listens on a loopback address, and `nador-mcp` talks only to the
  client that started it (stdio).
