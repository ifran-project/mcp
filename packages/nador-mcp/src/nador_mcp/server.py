"""The NADOR MCP server: NADOR's tools, in the order they are listed, and the ``nador-mcp`` command.

It is a server of its own, next to IFRAN's, built with IFRAN's parts (``ifran_mcp.serving``: tool declarations, rate
limit, stdio and HTTP; ``ifran_mcp.actions``: actions with handles), so an agent uses both the same way. NADOR only
monitors: IFRAN's server deploys and changes the network, and NADOR reads IFRAN's deployment model file.

```sh
nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml --ifran-model deployment_model.yaml
```

From a notebook, over HTTP, on the live deployment:

```python
tools = NadorTools(monitoring)
mcp = await serve(build_server(tools))
print(mcp.client_command())   # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent changed so far
await mcp.stop()
```
"""

import argparse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from nador.deployment import MonitoringManagement

from ifran_mcp.serving import (
    CHANGES,
    MAX_CALLS_PER_MINUTE,
    READS,
    REMOVES,
    Prompt,
    Resource,
    Tool,
    add_options,
    in_files_folder,
    make_server,
    start,
)
from nador_mcp.tools import NadorTools

INSTRUCTIONS = """\
NADOR monitors a 5G network deployed by IFRAN (core, RAN, UEs). It never changes the network: IFRAN's MCP server
deploys and changes it. Read the nador://network and nador://profile resources first.
With no monitoring deployed yet, ask the user which metrics to collect (or take them from the experiment they
describe): never turn metrics on that nobody asked for. Write a profile following nador://guide/profiles for the
network of nador://network, with those metrics and every other off, check it with nador_check_profile until it finds
no problem, then deploy it with nador_deploy_monitoring, and follow it with nador_get_actions(action=...,
wait_seconds=100). The order with IFRAN: settings ran_kpis or csi need before the RAN is deployed, the monitoring
after the RAN and before the UEs, so its sniffers see them attach; show the user that plan before acting.
Before a step that removes or redeploys part of the network (a check's warning, a RAN metric), ask the user first.
nador_remove_monitoring removes it all; do it before IFRAN removes the network.
nador_get_monitoring says at once what is monitored (the profile's metrics) and what can be read (the catalog
metrics, for nador_query_metric); nador_check_monitoring checks with Prometheus that data comes in.
nador_search_logs searches the pods' logs; nador_get_ue_context maps the UEs (IMSI, IP, slice, RNTI).
nador_set_metric makes a metric run (deploying it if needed) or stops it; deploying runs in the background and
returns an action handle: follow it with nador_get_actions(action=..., wait_seconds=100), which answers when it ends.
ran_kpis and csi need settings in the RAN, applied before IFRAN deploys the RAN: nador_get_ran_settings gives them as
the arguments of ifran_configure, with the steps in order (nador_set_metric refuses those metrics until they are
applied). nador_run_traffic needs no monitoring.
Handover: nador_watch_handover before triggering it, then nador_get_handover_report with the watch it returned.
Experiments: nador_start_experiment returns a handle; pass it to nador_run_traffic (iperf3 tests from the UEs, each
recorded as a section) and nador_mark_section (where a part of the experiment, such as a handover, starts), then
nador_finish_experiment collects the evidence. nador_read_run reads a run.
Analysing a recorded run, whatever the experiment: nador_get_timeline (sections, UEs, error bursts, the shifts that
stand out most), nador_find_shifts (where each series changes level, starts or stops), nador_get_around (what
happened near a moment), nador_summarize and nador_compare_windows (any window: a section or start:end seconds). They
are observations: say what you observed with its evidence, and mark any explanation as a hypothesis to check with
another run.
"""

# A tool that records something (an iperf3 test, an experiment): it changes nothing that exists, and repeating it
# records again.
RECORDS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def nador_tools(tools: NadorTools) -> list[Tool]:
    """NADOR's tools, in the order they are listed (served as ``nador_<name>``)."""
    return [
        Tool(tools.get_monitoring, "What is monitored", READS),
        Tool(tools.check_monitoring, "Check the monitoring", READS),
        Tool(tools.query_metric, "Read a metric", READS),
        Tool(tools.search_logs, "Search the logs", READS),
        Tool(tools.get_ue_context, "Get the UEs", READS),
        Tool(tools.get_ran_settings, "Get the RAN settings a metric needs", READS),
        Tool(tools.check_profile, "Check a monitoring profile", READS),
        Tool(tools.watch_handover, "Watch a handover", READS),
        Tool(tools.get_handover_report, "Get a handover report", READS),
        Tool(tools.list_runs, "List the experiment runs", READS),
        Tool(tools.read_run, "Read an experiment run", READS),
        Tool(tools.get_timeline, "What happened when in a run", READS),
        Tool(tools.find_shifts, "Where the series of a run change", READS),
        Tool(tools.get_around, "What happened around a moment of a run", READS),
        Tool(tools.summarize, "Series of a run over a window", READS),
        Tool(tools.compare_windows, "Series of a run in two windows", READS),
        Tool(tools.get_actions, "What the tools changed", READS),
        Tool(tools.deploy_monitoring, "Deploy the monitoring", CHANGES),
        Tool(tools.set_metric, "Run or stop a metric", CHANGES),
        Tool(tools.remove_metric, "Remove a metric", REMOVES),
        Tool(tools.remove_monitoring, "Remove the monitoring", REMOVES),
        Tool(tools.start_experiment, "Start an experiment", RECORDS),
        Tool(tools.run_traffic, "Run iperf3 tests", RECORDS),
        Tool(tools.mark_section, "Mark a section of an experiment", RECORDS),
        Tool(tools.finish_experiment, "Finish an experiment", RECORDS),
    ]


def new_monitoring(experiment: str = "") -> str:
    """Monitor the network IFRAN deployed, with the metrics you choose."""
    about = f"The experiment: {experiment}\n\n" if experiment else ""
    for_it = " for this experiment" if experiment else ""
    return f"""\
{about}Set up NADOR's monitoring on this network.

1. Read nador://network, nador://profile and nador://guide/profiles. If monitoring is deployed, tell me what runs and
   stop.
2. List the metrics in a few lines, each with what it gives, and ask me which ones I want{for_it}. Propose a choice
   only if I ask for one. Wait for my answer.
3. Write the profile with only those metrics on, and check it with nador_check_profile until it finds no problem.
4. Show me the plan: the metrics, the targets, the warnings, and any step on the network (RAN settings and a RAN
   redeploy for ran_kpis or csi, the UEs redeployed if they attached already). Wait for my go-ahead.
5. Deploy it with nador_deploy_monitoring, follow it with nador_get_actions(action=..., wait_seconds=100), then
   nador_check_monitoring, and report which metrics have data.
"""


def analyze_run(run: str, question: str = "What happened in this run, and what stands out?") -> str:
    """Analyse a recorded experiment run, with evidence for every statement."""
    return f"""\
Analyse the experiment run {run!r}. My question: {question}

1. nador_read_run for its status, warnings and sections; take its warnings into account. Work out from its sections
   and iperf results what the experiment did: do not assume a baseline or any other structure.
2. nador_get_timeline, then nador_find_shifts (shift, then starts) for where things changed.
3. For each moment that matters, nador_get_around: what changed with it. Use nador_summarize and nador_compare_windows
   on the windows that make sense for this experiment, and nador_search_logs around the times that matter.
4. Answer in four parts:
   - Observed: facts only, each with its evidence (series, window or time, values, samples).
   - Likely explanation: marked as a hypothesis, saying which facts support it.
   - How to check it: a query, a log search or a small experiment that would confirm it.
   - What would rule it out.
Do not state a cause the evidence does not show. Say when the data is missing or the run has warnings.
"""


def build_server(
    tools: NadorTools,
    *,
    read_only: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
    finish_on_exit: bool = False,
) -> MCPServer:
    """NADOR's MCP server on ``tools``; ``read_only`` leaves out every tool that changes something.

    With ``finish_on_exit``, experiments still recording are finished when the server stops, so their evidence is
    collected: for a server that runs alone (``nador-mcp``), not one whose tools outlive it (a notebook's).
    """

    @asynccontextmanager
    async def finish_experiments(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await tools.finish_open_experiments()

    def network() -> dict[str, Any]:
        """The 5G network NADOR monitors: core and RAN components, nodes and UEs (no credentials or tokens)."""
        return tools.network()

    def profile() -> str:
        """The monitoring profile as deployed: metrics, targets, images (no chart values)."""
        return yaml.safe_dump(tools.profile(), sort_keys=False)

    def metrics() -> dict[str, str]:
        """The catalog metrics nador_query_metric can read, with their PromQL."""
        return tools.catalog

    return make_server(
        "nador",
        tools=nador_tools(tools),
        resources=[
            Resource("nador://network", network),
            Resource("nador://profile", profile, mime_type="application/yaml"),
            Resource("nador://metrics", metrics),
            Resource("nador://guide/profiles", tools.guide, mime_type="text/markdown"),
        ],
        prompts=[Prompt(new_monitoring, "Monitor the network"), Prompt(analyze_run, "Analyse an experiment run")],
        instructions=INSTRUCTIONS,
        read_only=read_only,
        max_calls_per_minute=max_calls_per_minute,
        lifespan=finish_experiments if finish_on_exit else None,
    )


def main(argv: list[str] | None = None) -> None:
    """``nador-mcp``: serve NADOR's tools to an MCP client over stdio, or HTTP with ``--http``."""
    parser = argparse.ArgumentParser(
        prog="nador-mcp",
        description="Serve NADOR's tools to an MCP client. Its files are next to ifran-mcp's, in ~/.ifran-mcp or "
        "the folder $IFRAN_MCP_FILES names, unless options name them.",
    )
    parser.add_argument("--metamodel", help="IFRAN meta model (YAML) of the network (default: metamodel.yaml)")
    parser.add_argument(
        "--model",
        help="the monitoring model (YAML), saved after monitoring.deploy() and after each change; when it does not "
        "exist yet, nador_deploy_monitoring deploys the monitoring and writes it (default: monitoring_model.yaml)",
    )
    parser.add_argument(
        "--ifran-model",
        help="IFRAN's deployment model file, as ifran-mcp saves it: the network is read from it "
        "(default: deployment_model.yaml)",
    )
    parser.add_argument("--runs", help="folder of the experiment runs (default: runs)")
    parser.add_argument("--prometheus-url", help="reach Prometheus at this URL instead of an SSH tunnel")
    parser.add_argument("--loki-url", help="reach Loki at this URL instead of an SSH tunnel")
    parser.add_argument("--read-only", action="store_true", help="leave out the tools that change something")
    add_options(parser)
    args = parser.parse_args(argv)
    metamodel = args.metamodel or in_files_folder("metamodel.yaml")
    model = Path(args.model or in_files_folder("monitoring_model.yaml"))
    monitoring = MonitoringManagement.from_yaml_files(metamodel, model) if model.is_file() else None
    ifran_model = args.ifran_model or in_files_folder("deployment_model.yaml")
    if not args.ifran_model and monitoring is not None and not ifran_model.is_file():
        ifran_model = None  # saved monitoring and no IFRAN file: the network is the one saved with the monitoring
    tools = NadorTools(
        monitoring,
        runs=args.runs or in_files_folder("runs"),
        ifran_model_file=ifran_model,
        metamodel_file=metamodel,
        model_file=model,
        prometheus_url=args.prometheus_url,
        loki_url=args.loki_url,
    )
    start(build_server(tools, read_only=args.read_only, finish_on_exit=True), args)
