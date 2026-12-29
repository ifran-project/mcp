# nador-mcp

NADOR's MCP server lets an AI agent read the monitoring of a 5G deployment and record experiments on it. The agent
can be Claude Code, Claude Desktop or any other client of the [Model Context Protocol](https://modelcontextprotocol.io),
and it gets metrics, logs, UEs, handovers, iperf3 tests and experiment runs, always in bounded answers. NADOR does not
change the network itself. Deploying or reconfiguring the core and the RAN is IFRAN's part, through IFRAN's own MCP
server, `ifran-mcp`. The two servers run side by side and each also works alone, as
[With IFRAN's server](#with-ifrans-server) explains.

The documentation, with the reference of every tool, is at <https://ifran-project.github.io/mcp/>.

## Starting it

```bash
pip install nador-mcp
claude mcp add nador -- nador-mcp
```

Installing `nador-mcp` installs `ifran-mcp` too, because NADOR's server is built from its parts. Other clients take the
same command in their `mcpServers` configuration, as the
[repository's README](https://github.com/ifran-project/mcp#readme) shows.

The server reads the network from IFRAN's files and keeps its own files next to them, in `~/.ifran-mcp` or in the
folder that the environment variable `IFRAN_MCP_FILES` names. When no monitoring is deployed yet, the agent writes a
profile, checks it with `nador_check_profile` and deploys it with `nador_deploy_monitoring`. A monitoring deployed
from a notebook is served as soon as the notebook saves it in that folder:

```python
from pathlib import Path

files = Path("~/.ifran-mcp").expanduser()
monitoring.output(
    metamodel_file=str(files / "metamodel.yaml"), deployment_model_file=str(files / "monitoring_model.yaml")
)
```

NADOR's own Ansible runs, which deploy the monitoring and collect an experiment's evidence, go to the same
`ansible-runner` folder as IFRAN's, next to IFRAN's deployment model file, unless that model names another folder.

The monitoring model holds the cluster's join token, so keep the folder private. The server never returns the token.

| Option | Default | What it does |
| --- | --- | --- |
| `--metamodel`, `--model` | `metamodel.yaml`, `monitoring_model.yaml` | The network, and the monitoring model: saved after each change; when it does not exist yet, `nador_deploy_monitoring` deploys the monitoring and writes it |
| `--ifran-model` | `deployment_model.yaml` | IFRAN's deployment model file, as `ifran-mcp` saves it: the network is read from it, again each time it changes. Without the option and without that file, a saved monitoring keeps the network saved with it |
| `--runs` | `runs` | Folder where experiment runs are written and read |
| `--prometheus-url`, `--loki-url` | SSH tunnel | Reach Prometheus or Loki directly instead of through the control node |
| `--read-only` | off | Leave out every tool that changes something |

All the default files are in `~/.ifran-mcp`, or in `$IFRAN_MCP_FILES` when it is set.

### From a notebook

In a notebook, `serve` serves the notebook's live deployment over HTTP, in the background, with the same tools. There
are no files to save, and an experiment the agent records goes to the same `results` folder as yours.

```python
from nador_mcp import NadorTools, build_server, serve

tools = NadorTools(monitoring)  # same options as nador-mcp: runs, prometheus_url...
mcp = await serve(build_server(tools))  # http://127.0.0.1:8765/mcp
print(mcp.client_command())  # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent changed so far
await mcp.stop()
```

The server has no authentication, so it listens only on this machine, on a loopback address.

## What the agent gets

Four resources give the agent context. `nador://network` lists the core and RAN components, the nodes and the UEs,
without credentials. `nador://profile` is the deployed monitoring profile, `nador://metrics` is the metric catalog,
and `nador://guide/profiles` tells the agent how to write a profile.

Each tool's name starts with `nador_`, so an agent connected to IFRAN's server too can tell them apart. Each tool does
one thing an agent wants rather than one step of NADOR's Python API. Reads are kept apart from changes, so
`--read-only` keeps every read. There are 25 tools, and 17 of them only read.

These tools only read:

| Tool | What it returns |
| --- | --- |
| `nador_get_monitoring` | at once, without querying anything: each metric of the profile (running, and whether it can be stopped and started without reinstalling), and the catalog metrics `nador_query_metric` reads, filtered by name: where to start |
| `nador_check_monitoring` | whether data comes in: the scrape targets that fail, and which catalog metrics have data (one Prometheus query per metric checked) |
| `nador_query_metric` | one catalog metric over the last minutes (at most 60), at most 120 points per series |
| `nador_search_logs` | the last log lines of pods, in pages of at most 500, filtered by namespace, pod, container and text; `quiet_layers` leaves out RAN log layers below `keep_from`, as an experiment run's `loki_drop` does ([Logs](https://ifran-project.github.io/nador/guide/logs.html)) |
| `nador_get_ue_context` | the UEs of the UE mapper (IMSI, IP, slice, tunnels) and their RNTI in the RAN |
| `nador_get_ran_settings` | the settings `ran_kpis` or `csi` need in the RAN, as the arguments of `ifran_configure`, and the steps in order, also on a deployed RAN (see below) |
| `nador_check_profile` | checks a monitoring profile (YAML) against the network IFRAN deployed, without deploying anything; `metrics: [rtt, throughput]` is enough, the targets are then found in the network. It also gives the RAN settings `ran_kpis` or `csi` need first (with an OAI RAN, NADOR's OAI charts for `ran_kpis`), UEs already attached |
| `nador_watch_handover`, `nador_get_handover_report` | the step-by-step report of an F1 handover ([Handover report](https://ifran-project.github.io/nador/guide/handover.html)): `nador_watch_handover` returns a `watch` handle for the report |
| `nador_list_runs`, `nador_read_run` | the experiment runs, in pages: outcome, warnings (caveats about the collected data, such as an OAI pod with several cells), timeline, collection errors, iperf results, files |
| `nador_get_timeline` | a recorded run's sections, UEs seen, lost or moved, error bursts in its logs and its largest shifts, in time order |
| `nador_find_shifts` | where each series of a recorded run changes level, starts or stops, found in the series itself, largest first, with its evidence (query, medians before and after, samples, when) |
| `nador_get_around` | everything within a few seconds of a moment of a run, nearest first: what changed together |
| `nador_summarize` | series of a run over any window (a section or start:end seconds): range, percentiles, spread, trend, gaps |
| `nador_compare_windows` | series of a run in two windows the agent chooses, most different first |
| `nador_get_actions` | an action started by a tool below (with `wait_seconds`, it answers when the action ends), or what the tools changed, newest first, in pages (see below) |

These tools change something. They are marked as such for the client, and `--read-only` leaves them out:

| Tool | What it does |
| --- | --- |
| `nador_deploy_monitoring` | deploys NADOR's monitoring with a profile `nador_check_profile` accepts, on a network with no monitoring yet (after the RAN, before the UEs attach), in the background, with an `action` handle for `nador_get_actions`; then saves the monitoring model |
| `nador_set_metric` | make a metric run, with its scope (UEs, slices, gNB/UPF), or stop it: a deployed probe metric is switched without reinstalling; a metric not deployed yet, or given `options`, is deployed on the running monitoring (Helm releases), in the background, with an `action` handle for `nador_get_actions` |
| `nador_remove_metric` | undeploy a metric (Helm releases nothing else needs are uninstalled), in the background |
| `nador_remove_monitoring` | remove all of NADOR's monitoring (every Helm release), in the background; recorded runs stay |
| `nador_start_experiment`, `nador_finish_experiment` | record an experiment run and collect its evidence ([Experiments](https://ifran-project.github.io/nador/guide/experiments.html)); `nador_start_experiment` returns an `experiment` handle, one experiment at a time; with `all_metrics`, the run also records every RAN, core and probe metric of NADOR's metric registry; with `max_minutes`, a run left recording is finished then, with a warning. When `nador-mcp` stops, it finishes the run still recording, so its evidence is collected |
| `nador_run_traffic` | run iperf3 tests from UEs to a server node: for each UE, uplink, downlink or both, one test after the other (each at most 120 s), with TCP and 4 streams, or other iperf3 `options` (streams, UDP, bitrate, window, congestion control...); iperf3 is installed and the UEs' addresses found the first time, then reused. Tests lasting at most 60 s in all answer with their throughput; longer ones run in the background, with an `action` handle for `nador_get_actions`, whose output gives each test's throughput. With an `experiment`, each test is a section of the run and its report is saved there |
| `nador_mark_section` | mark where a named part of an experiment starts (a handover, a load level); it ends at the next mark, or when the experiment ends |

`nador_query_metric` reads only catalog metrics, never arbitrary PromQL. Every answer says what it was computed
from, such as the query and the time range, so anyone can check an agent's conclusion.

## How it follows MCP

Every tool declares its inputs and outputs. A tool's `inputSchema` carries its limits, such as `minutes` from 1 to 60,
at most 500 log lines or iperf3 tests of at most 120 seconds, and describes each parameter, so the model sees them
before calling and a call outside them is refused. A tool's `outputSchema` describes its answer, which comes as the
matching `structuredContent` and, for older clients, as the same JSON in text.

Errors that the agent can fix are tool errors. An unknown metric, a metric that needs RAN settings or an unreachable
Prometheus comes back as a tool result marked `isError`, with a message that says what to do. An unexpected failure
gives only the tool's name, and the details stay in the server's log.

No state is hidden between calls. An experiment and a watched handover are kept under a handle (`experiment`,
`watch`) that one tool returns and the next calls take. Handles last until the server stops.

Long work runs in the background. Deploying or removing the monitoring or a metric installs or uninstalls Helm
releases, and iperf3 tests can last minutes, so these tools return an `action` handle at once and
`nador_get_actions` tells when the action is done or has failed. Only one action runs at a time. Long answers come in
pages: log lines, actions, runs and the analysis of a run all give a `next_cursor`, which the agent passes back as
`cursor` to get the next page.

Each tool says what it may do. It has a title and annotations that say whether it only reads or changes something, and
whether a change is destructive (`nador_remove_metric`) or safe to repeat. Clients treat these as hints. At most 60
tool calls a minute are accepted, and a call over the limit is refused with the time to wait. The tools are listed in
a fixed order, given by `nador_tools` in `nador_mcp/server.py`.

The code follows the same split. `tools.py` gathers the tools from one module per concern (`metrics.py`,
`monitoring.py`, `traffic.py`, `handover.py`, `experiments.py`, `run_analysis.py`), which share their state through
`base.py`. `results.py` defines what each tool returns, and `server.py` holds the list of tools and the `nador-mcp`
command. Everything else, from the tool declarations and the rate limit to the actions and serving on stdio and HTTP,
comes from IFRAN's server (`ifran_mcp`), so both servers follow the same conventions.

## Seeing what the agent changed

Every call of a tool that changes something is recorded as an action, even when it fails. The record says when it
happened, which tool ran with which arguments, the outcome and, for a metric, its state before and after. A call
refused before it starts, such as one naming an unknown metric or a metric that is not deployed, is an error and
changes nothing.

There are three ways to read the record. `nador_actions.jsonl`, in the runs folder, has one JSON line when an action
starts and one when it ends. The agent itself reads it with `nador_get_actions`. In the notebook that runs `serve`,
`tools.actions.lines()` prints it:

```text
12:04:31 nador_set_metric {'metric': 'rtt', 'running': True, 'options': {...}, ...}: done in 41.2 s
12:05:10 nador_run_traffic {'clients': ['sim_ue'], 'directions': ['downlink'], ...}: done in 10.6 s
12:06:02 nador_set_metric {'metric': 'rtt', 'running': False, ...}: done in 1.4 s
```

## With IFRAN's server

IFRAN's MCP server, `ifran-mcp`, deploys and changes the network: machines, Kubernetes, core, RAN and UEs. NADOR's
server only monitors it. Register both with the same client and the agent uses both, with the same conventions for
handles, actions, errors and annotations:

```bash
claude mcp add ifran -- ifran-mcp
claude mcp add nador -- nador-mcp
```

The servers never call each other; the agent does. What connects them is IFRAN's deployment model file, in the folder
both use by default. IFRAN's server writes it after each action, and NADOR's server reads it (`--ifran-model`) again
each time it changes, so NADOR always sees the network as IFRAN left it. NADOR never writes that file.

### The RAN settings monitoring needs

Two metrics need settings in the RAN, applied before the RAN is deployed. `ran_kpis` needs OCUDU's metrics stream or,
for OAI, NADOR's OAI charts with the metrics parser, and `csi` needs the CSI logger. These settings are fields of
IFRAN's deployment model (`advanced_config`, `image`, `extra_env_vars`, `custom_chart_path`,
`custom_rendered_files`). NADOR says which fields, and IFRAN applies them, in four steps:

1. `nador_get_ran_settings`, given the metric and its options, returns the arguments of `ifran_configure`: for each RAN
   component, the fields to set. Anything only you can fix, such as OCUDU's log settings or a RAN already deployed
   without them, is listed in `problems`. The tool only reads, so it is available in `--read-only` too, for planning
   before the RAN is deployed.
2. `ifran_configure`, called with these arguments, checks the fields against IFRAN's models and keeps them. The RAN
   must not be installed at this point, so remove it first with `ifran_remove(layer="ran")` if needed.
3. `ifran_deploy(layer="ran")` deploys the RAN with the new settings.
4. `nador_set_metric` then deploys the metric. Called before step 2, it refuses and answers with the same
   `ifran_configure` call.

In a notebook, `configure_ran_monitoring` does steps 1 and 2 at once, before `ran.deploy()`.

## Limits

`nador-mcp` saves the monitoring model (`--model`) after `nador_deploy_monitoring`, `nador_set_metric` and
`nador_remove_metric`, so that it starts again from what is deployed. With `serve`, the tools change the notebook's own
`monitoring` object, which you save as usual.

`nador_deploy_monitoring` deploys the monitoring once, on a network that has none yet, and the metric tools change it
afterwards. What the RAN needs for `ran_kpis` and `csi` (for an OAI RAN, NADOR's OAI charts with the metrics parser)
is applied with `ifran_configure` before the RAN is deployed, and `nador_check_profile` gives the arguments even before
then. For `csi`, the settings point to chart and template files of NADOR's installed package, so IFRAN's server must
run on the same machine, which `ifran_configure` checks.

The server has no authentication. `serve` listens only on a loopback address, and `nador-mcp` talks only to the client
that started it over stdio or, with `--http PORT`, over HTTP on 127.0.0.1. It logs on stderr, at the level
`--log-level` sets.

The analysis tools are NADOR's (`nador.analysis`) and assume nothing about what a run's sections mean: no section is
taken as a baseline. The `analyze_run` prompt asks the agent to work out what the experiment did and to answer in four
parts: what it observed, each fact with its evidence; the likely explanation, as a hypothesis; how to check it; and
what would rule it out.
