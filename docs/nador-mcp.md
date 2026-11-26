# MCP server

NADOR's MCP server lets an AI agent (Claude Code, Claude Desktop or any client of the
[Model Context Protocol](https://modelcontextprotocol.io)) read the monitoring of a deployment and record
experiments: metrics, logs, UEs, probes, handovers, iperf3 tests and experiment runs, each as a tool with bounded
answers.
NADOR does not change the 5G network itself: deploying or reconfiguring the core and the RAN is IFRAN's part.

## Starting it

Install the `mcp` extra and save the deployment once monitoring is deployed:

```bash
pip install "nador[mcp]"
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
| `--runs` | `results` | Folder where experiment runs are written and read |
| `--prometheus-url`, `--loki-url` | SSH tunnel | Reach Prometheus or Loki directly instead of through the control node |
| `--read-only` | off | Leave out every tool that changes something |

### From a notebook

`nador.mcp.serve` serves the live deployment of a notebook over HTTP, in the background, with the same tools: no
files to save, and an experiment the agent records goes to the same `results` folder as yours.

```python
from nador.mcp import serve

mcp = await serve(monitoring)      # http://127.0.0.1:8765/mcp; same options as nador-mcp
print(mcp.client_command())        # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
...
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
| `search_logs` | the last log lines (at most 500) of pods, filtered by namespace, pod, container and text; `quiet_layers` leaves out RAN log layers below `keep_from`, as an experiment run's `loki_drop` does ([Logs](logs.md)) |
| `get_ue_context` | the UEs of the UE mapper (IMSI, IP, slice, tunnels) and their RNTI in the RAN |
| `get_probe_status` | each metric of the profile: running, and whether it can be started or stopped |
| `watch_handover`, `get_handover_report` | the step-by-step report of an F1 handover ([Handover report](handover.md)): `watch_handover` returns a `watch` handle for the report |
| `list_runs`, `read_run` | the experiment runs: outcome, warnings (caveats about the collected data, such as an OAI pod with several cells), timeline, collection errors, iperf results, files |
| `list_changes` | what the tools changed (see below) |

Tools that change something, marked as such for the client and left out by `--read-only`:

| Tool | What it does |
| --- | --- |
| `start_metric`, `stop_metric` | start, stop or rescope a probe metric (rtt, throughput, host probes...) without reinstalling |
| `deploy_metric`, `remove_metric` | deploy a metric with its options, or undeploy it, on the running monitoring (Helm releases are installed, upgraded or uninstalled) |
| `setup_traffic`, `run_traffic` | install iperf3 on a server node and the UEs (`setup_traffic` returns a `traffic` handle), then run a test from a UE (at most 120 s), saved in an experiment if one is given |
| `start_experiment`, `start_section`, `end_section`, `finish_experiment` | record an experiment run and collect its evidence ([Experiments](experiments.md)); `start_experiment` returns an `experiment` handle that the others take, one experiment at a time |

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
- **Each tool says what it may do.** Every tool has a title and annotations: read only, or changes something, and
  whether that is destructive (`remove_metric`) or can be repeated safely. Clients treat them as hints.
- **Calls are rate-limited**: at most 60 tool calls a minute; a call over the limit is refused with the time to wait.
- **The tools are listed in a fixed order** (`TOOLS` in `nador/mcp/server.py`).

The code is in three files: `tools.py` (what each tool does), `results.py` (what each tool returns) and `server.py`
(the list of tools, the rate limit and the change record, and how the server is started).

## Seeing what the agent changed

Every call of a tool that changes something is recorded, even when it fails: when, which tool, with which arguments,
its outcome and, for a metric, its state before and after (deployed, running, options). The record is:

- `nador_changes.jsonl` in the runs folder, one JSON line per change, kept across restarts;
- the `list_changes` tool and the `nador://changes` resource, for the agent itself;
- `mcp.changes()` in the notebook that runs `serve`:

```text
12:04:31 deploy_metric rtt: off -> running
12:05:10 run_traffic sim_ue: 98.8 Mbps received
12:06:02 stop_metric rtt: running -> deployed, stopped
12:06:40 remove_metric ngap: FAILED ngap is not deployed
```

## Limits

- `nador-mcp` does not rewrite the saved deployment model: after `deploy_metric`, `remove_metric`, `start_metric`
  or `stop_metric`, the cluster and the saved file differ. With `serve`, the tools change the notebook's own
  `monitoring`, which you can save as usual.
- Metrics that need RAN settings (`ran_kpis` with OCUDU, `csi`) are set up with `configure_ran_monitoring`
  before the RAN is deployed, not through the server.
- The server has no authentication: `serve` only listens on a loopback address, and `nador-mcp` talks only to the
  client that started it (stdio).
