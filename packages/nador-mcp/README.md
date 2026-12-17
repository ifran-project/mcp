# nador-mcp

NADOR's MCP server lets an AI agent (Claude Code, Claude Desktop or any client of the
[Model Context Protocol](https://modelcontextprotocol.io)) read the monitoring of a deployment and record
experiments: metrics, logs, UEs, handovers, iperf3 tests and experiment runs, with bounded answers.
NADOR does not change the 5G network itself: deploying or reconfiguring the core and the RAN is IFRAN's part, through
IFRAN's own MCP server (`ifran-mcp`). The two servers run side by side, and each works alone; see
[With IFRAN's server](#with-ifrans-server).

Documentation, with the reference of every tool: <https://ifran-project.github.io/mcp/>.

## Starting it

```bash
pip install nador-mcp
claude mcp add nador -- nador-mcp
```

It installs `ifran-mcp` too: NADOR's server is built with its parts. Other clients take the same command in their
`mcpServers` configuration (see the [repository's README](https://github.com/ifran-project/mcp#readme)).

The server reads the network from IFRAN's files and keeps its own next to them, in `~/.ifran-mcp` (or the folder the
environment variable `IFRAN_MCP_FILES` names). With no monitoring deployed yet, the agent writes a profile and deploys
it (`nador_check_profile`, `nador_deploy_monitoring`). A monitoring deployed from a notebook is served once saved there:

```python
from pathlib import Path

files = Path("~/.ifran-mcp").expanduser()
monitoring.output(
    metamodel_file=str(files / "metamodel.yaml"), deployment_model_file=str(files / "monitoring_model.yaml")
)
```

The monitoring model holds the cluster's join token: keep the folder private. The server never returns it.

| Option | Default | What it does |
| --- | --- | --- |
| `--metamodel`, `--model` | `metamodel.yaml`, `monitoring_model.yaml` | The network, and the monitoring model: saved after each change; when it does not exist yet, `nador_deploy_monitoring` deploys the monitoring and writes it |
| `--ifran-model` | `deployment_model.yaml` | IFRAN's deployment model file, as `ifran-mcp` saves it: the network is read from it, again each time it changes. Without the option and without that file, a saved monitoring keeps the network saved with it |
| `--runs` | `runs` | Folder where experiment runs are written and read |
| `--prometheus-url`, `--loki-url` | SSH tunnel | Reach Prometheus or Loki directly instead of through the control node |
| `--read-only` | off | Leave out every tool that changes something |

The default files are in `~/.ifran-mcp` (or `$IFRAN_MCP_FILES`).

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
`nador://profile` (the deployed monitoring profile), `nador://metrics` (the metric catalog) and
`nador://guide/profiles` (how to write a profile).

Each tool's name starts with `nador_`, so an agent connected to IFRAN's server too tells them apart. Each tool does
one thing an agent wants, not one step of NADOR's Python API, and reads are kept apart from changes, so `--read-only`
keeps every read: 25 tools, 17 of them reads.

Tools that only read:

| Tool | What it returns |
| --- | --- |
| `nador_get_monitoring` | at once, without querying anything: each metric of the profile (running, and whether it can be stopped and started without reinstalling), and the catalog metrics `nador_query_metric` reads, filtered by name: where to start |
| `nador_check_monitoring` | whether data comes in: the scrape targets that fail, and which catalog metrics have data (one Prometheus query per metric checked) |
| `nador_query_metric` | one catalog metric over the last minutes (at most 60), at most 120 points per series |
| `nador_search_logs` | the last log lines of pods, in pages of at most 500, filtered by namespace, pod, container and text; `quiet_layers` leaves out RAN log layers below `keep_from`, as an experiment run's `loki_drop` does ([Logs](https://ifran-project.github.io/nador/guide/logs.html)) |
| `nador_get_ue_context` | the UEs of the UE mapper (IMSI, IP, slice, tunnels) and their RNTI in the RAN |
| `nador_get_ran_settings` | the settings `ran_kpis` or `csi` need in the RAN, as the arguments of `ifran_configure`, and the steps in order, also on a deployed RAN (see below) |
| `nador_check_profile` | checks a monitoring profile (YAML) against the network IFRAN deployed, without deploying anything: every metric and option written out, each target found, the RAN settings `ran_kpis` or `csi` need first (with an OAI RAN, NADOR's OAI charts for `ran_kpis`), UEs already attached |
| `nador_watch_handover`, `nador_get_handover_report` | the step-by-step report of an F1 handover ([Handover report](https://ifran-project.github.io/nador/guide/handover.html)): `nador_watch_handover` returns a `watch` handle for the report |
| `nador_list_runs`, `nador_read_run` | the experiment runs, in pages: outcome, warnings (caveats about the collected data, such as an OAI pod with several cells), timeline, collection errors, iperf results, files |
| `nador_get_timeline` | a recorded run's sections, UEs seen, lost or moved, error bursts in its logs and its largest shifts, in time order |
| `nador_find_shifts` | where each series of a recorded run changes level, starts or stops, found in the series itself, largest first, with its evidence (query, medians before and after, samples, when) |
| `nador_get_around` | everything within a few seconds of a moment of a run, nearest first: what changed together |
| `nador_summarize` | series of a run over any window (a section or start:end seconds): range, percentiles, spread, trend, gaps |
| `nador_compare_windows` | series of a run in two windows the agent chooses, most different first |
| `nador_get_actions` | an action started by a tool below (with `wait_seconds`, it answers when the action ends), or what the tools changed, newest first, in pages (see below) |

Tools that change something, marked as such for the client and left out by `--read-only`:

| Tool | What it does |
| --- | --- |
| `nador_deploy_monitoring` | deploys NADOR's monitoring with a profile `nador_check_profile` accepts, on a network with no monitoring yet (after the RAN, before the UEs attach), in the background, with an `action` handle for `nador_get_actions`; then saves the monitoring model |
| `nador_set_metric` | make a metric run, with its scope (UEs, slices, gNB/UPF), or stop it: a deployed probe metric is switched without reinstalling; a metric not deployed yet, or given `options`, is deployed on the running monitoring (Helm releases), in the background, with an `action` handle for `nador_get_actions` |
| `nador_remove_metric` | undeploy a metric (Helm releases nothing else needs are uninstalled), in the background |
| `nador_remove_monitoring` | remove all of NADOR's monitoring (every Helm release), in the background; recorded runs stay |
| `nador_start_experiment`, `nador_finish_experiment` | record an experiment run and collect its evidence ([Experiments](https://ifran-project.github.io/nador/guide/experiments.html)); `nador_start_experiment` returns an `experiment` handle, one experiment at a time; with `all_metrics`, the run also records every RAN, core and probe metric of NADOR's metric registry; with `max_minutes`, a run left recording is finished then, with a warning. When `nador-mcp` stops, it finishes the run still recording, so its evidence is collected |
| `nador_run_traffic` | run iperf3 tests from UEs to a server node: for each UE, uplink, downlink or both, one test after the other (each at most 120 s); iperf3 is installed and the UEs' addresses found the first time, then reused. Tests lasting at most 60 s in all answer with their throughput; longer ones run in the background, with an `action` handle for `nador_get_actions`, whose output gives each test's throughput. With an `experiment`, each test is a section of the run and its report is saved there |
| `nador_mark_section` | mark where a named part of an experiment starts (a handover, a load level); it ends at the next mark, or when the experiment ends |

`nador_query_metric` only reads catalog metrics, not arbitrary PromQL, and every answer says what it was computed from
(query, time range), so an agent's conclusion can be checked.

## How it follows MCP

- **Inputs and outputs are declared.** Each tool's `inputSchema` carries its limits (`minutes` from 1 to 60, at most
  500 log lines, iperf3 tests of at most 120 s...) and a description of each parameter, so the model sees them before
  calling; a call outside them is refused. Each tool has an `outputSchema`, and its answer is the matching
  `structuredContent`, with the same JSON as text for older clients.
- **Errors the agent can fix are tool errors.** An unknown metric, a metric that needs RAN settings or an unreachable
  Prometheus comes back as a tool result with `isError` and a message that says what to do; an unexpected failure gives
  only the tool's name, the details staying in the server's log.
- **No hidden state between calls.** An experiment and a watched handover are kept under a handle that a tool returns
  and the next calls take (`experiment`, `watch`). Handles last until the server stops.
- **Long work runs in the background.** Deploying or removing the monitoring or a metric installs or uninstalls Helm
  releases, and iperf3 tests may last minutes: these tools then return an `action` handle at once, and
  `nador_get_actions` tells when it is done or failed. One action runs at a time.
- **Long answers come in pages.** Log lines, actions, runs and the analysis of a run: an answer's `next_cursor`,
  passed back as `cursor`, gives the next page.
- **Each tool says what it may do.** Every tool has a title and annotations: read only, or changes something, and
  whether that is destructive (`nador_remove_metric`) or can be repeated safely. Clients treat them as hints.
- **Calls are rate-limited**: at most 60 tool calls a minute; a call over the limit is refused with the time to wait.
- **The tools are listed in a fixed order** (`nador_tools` in `nador_mcp/server.py`).

The code: `tools.py` gathers what each tool does from one module per concern (`metrics.py`, `monitoring.py`,
`traffic.py`, `handover.py`, `experiments.py`, `run_analysis.py`) on the state they share (`base.py`); `results.py` is
what each tool returns and `server.py` the list of tools and the `nador-mcp` command. The rest (tool declarations,
rate limit, actions, serving on stdio and HTTP) is IFRAN's (`ifran_mcp`), shared by both servers, so they follow the
same conventions.

## Seeing what the agent changed

Every call of a tool that changes something is recorded as an action, even when it fails: when, which tool, with
which arguments, its outcome and, for a metric, its state before and after. A call refused before it starts (an
unknown metric, a metric that is not deployed) is an error and changes nothing. The record is:

- `nador_actions.jsonl` in the runs folder, one JSON line when an action starts and one when it ends;
- the `nador_get_actions` tool, for the agent itself;
- `tools.actions.lines()` in the notebook that runs `serve`:

```text
12:04:31 nador_set_metric {'metric': 'rtt', 'running': True, 'options': {...}, ...}: done in 41.2 s
12:05:10 nador_run_traffic {'clients': ['sim_ue'], 'directions': ['downlink'], ...}: done in 10.6 s
12:06:02 nador_set_metric {'metric': 'rtt', 'running': False, ...}: done in 1.4 s
```

## With IFRAN's server

IFRAN's MCP server (`ifran-mcp`) deploys and changes the network: machines, Kubernetes, core, RAN, UEs. NADOR's
server only monitors it. Register both with the same client and the agent uses both, with the same conventions
(handles, actions, errors, annotations):

```bash
claude mcp add ifran -- ifran-mcp
claude mcp add nador -- nador-mcp
```

The servers never call each other: the agent does. What connects them is IFRAN's deployment model file, in the folder
both use by default. IFRAN's server writes it after each action; NADOR's reads it (`--ifran-model`), again each time it
changes, so NADOR always sees the network as IFRAN left it. NADOR never writes it.

### The RAN settings monitoring needs

`ran_kpis` (OCUDU's metrics stream, or NADOR's OAI charts with the metrics parser) and `csi` (the CSI logger) need
settings in the RAN, applied before the RAN is deployed: fields of IFRAN's deployment model (`advanced_config`, `image`,
`extra_env_vars`, `custom_chart_path`, `custom_rendered_files`). NADOR says which; IFRAN applies them:

1. `nador_get_ran_settings`, with the metric and its options, gives the arguments of `ifran_configure`: for each RAN
   component, the fields to set. What only you can fix (OCUDU log settings, a RAN already deployed without them) is
   in `problems`. It is a read, so it is there in `--read-only` too, for planning before the RAN is deployed.
2. `ifran_configure`, with these arguments, checks the fields against IFRAN's models and keeps them. The RAN must not
   be installed: `ifran_remove(layer="ran")` first.
3. `ifran_deploy(layer="ran")` deploys the RAN with them.
4. `nador_set_metric` then deploys the metric. Before step 2, it refuses with the same `ifran_configure` call.

In a notebook, `configure_ran_monitoring` does steps 1 and 2 at once, before `ran.deploy()`.

## Limits

- `nador-mcp` saves the monitoring model (`--model`) after `nador_deploy_monitoring`, `nador_set_metric` and
  `nador_remove_metric`, so it starts again from what is deployed. With `serve`, the tools change the notebook's own
  `monitoring`, which you can save as usual.
- `nador_deploy_monitoring` deploys monitoring once, on a network with no monitoring yet; afterwards the metric tools
  change it. What the RAN needs (`ran_kpis`, `csi`: for an OAI RAN, NADOR's OAI charts with the metrics parser) is
  applied with `ifran_configure` before the RAN is deployed: `nador_check_profile` gives the arguments, even before
  the RAN is deployed.
- For `csi`, the settings point to chart and template files of NADOR's installed package: IFRAN's server must run on
  the same machine, which `ifran_configure` checks.
- The server has no authentication: `serve` only listens on a loopback address, and `nador-mcp` talks only to the
  client that started it (stdio) or, with `--http PORT`, over HTTP on 127.0.0.1. It logs on stderr (`--log-level`).
- The analysis tools are NADOR's (`nador.analysis`) and assume nothing about what a run's sections mean: no section is
  a baseline. The `analyze_run` prompt asks the agent to work out what the experiment did and to answer in four parts:
  what it observed (each fact with its evidence), the likely explanation (as a hypothesis), how to check it, and what
  would rule it out.
