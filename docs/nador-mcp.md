# MCP server

NADOR's MCP server lets an AI agent (Claude Code, Claude Desktop or any client of the
[Model Context Protocol](https://modelcontextprotocol.io)) read the monitoring of a deployment and record
experiments: metrics, logs, UEs, probes, handovers and experiment runs, each as a tool with bounded answers.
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

## What the agent gets

Resources give the context: `nador://network` (core and RAN components, nodes, UEs; no credentials),
`nador://profile` (the deployed monitoring profile) and `nador://metrics` (the metric catalog).

Tools that only read:

| Tool | What it returns |
| --- | --- |
| `list_metrics` | the catalog metrics and their PromQL, filtered by name |
| `query_metric` | one catalog metric over the last minutes (at most 60), at most 120 points per series |
| `check_metrics` | the scrape targets that fail, and which metrics have data |
| `search_logs` | the last log lines (at most 500) of pods, filtered by namespace, pod, container and text |
| `ue_context` | the UEs of the UE mapper (IMSI, IP, slice, tunnels) and their RNTI in the RAN |
| `probe_status` | each metric of the profile: running, and whether it can be started or stopped |
| `watch_handover`, `handover_report` | the step-by-step report of an F1 handover ([Handover report](handover.md)) |
| `list_runs`, `read_run` | the experiment runs: outcome, timeline, collection errors, iperf results, files |

Tools that change something, marked as such for the client and left out by `--read-only`:

| Tool | What it does |
| --- | --- |
| `start_metric`, `stop_metric` | start, stop or rescope a probe metric (rtt, throughput, host probes...) without reinstalling |
| `start_experiment`, `start_section`, `end_section`, `finish_experiment` | record an experiment run and collect its evidence ([Experiments](experiments.md)) |

`query_metric` only reads catalog metrics, not arbitrary PromQL, and every answer says what it was computed from
(query, selector, time range), so an agent's conclusion can be checked.

## Limits

- Changing the monitoring profile (`deploy_probe`, a redeploy) is not a tool: do it in the notebook.
- `start_metric` and `stop_metric` change the running probes, not the saved deployment model.
- Metrics that need RAN settings (`ran_kpis` with OCUDU, `csi`) are set up with `configure_ran_monitoring`
  before the RAN is deployed, not through the server.
