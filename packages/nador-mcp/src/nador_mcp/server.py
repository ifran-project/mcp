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
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from nador.deployment import MonitoringManagement

from ifran_mcp.serving import CHANGES, MAX_CALLS_PER_MINUTE, READS, REMOVES, Resource, Tool, make_server
from nador_mcp.tools import NadorTools

INSTRUCTIONS = """\
NADOR monitors a 5G network deployed by IFRAN (core, RAN, UEs). It never changes the network: IFRAN's MCP server
deploys and changes it. Read the nador://network and nador://profile resources first.
nador_get_monitoring says at once what is monitored (the profile's metrics) and what can be read (the catalog
metrics, for nador_query_metric); nador_check_monitoring checks with Prometheus that data comes in.
nador_search_logs searches the pods' logs; nador_get_ue_context maps the UEs (IMSI, IP, slice, RNTI).
nador_set_metric makes a metric run (deploying it if needed) or stops it; deploying runs in the background and
returns an action handle: follow it with nador_get_actions(action=..., wait_seconds=300), which answers when it ends.
ran_kpis and csi need settings in the RAN, applied before IFRAN deploys the RAN: nador_get_ran_settings gives them as
the arguments of ifran_configure (nador_set_metric refuses those metrics until they are applied).
Handover: nador_watch_handover before triggering it, then nador_get_handover_report with the watch it returned.
Experiments: nador_start_experiment returns a handle; pass it to nador_run_traffic (iperf3 from the UEs, recorded as
a section) and nador_mark_section (where a part of the experiment, such as a handover, starts), then
nador_finish_experiment collects the evidence. nador_read_run reads a run.
Long answers (log lines, actions, runs) come in pages: pass next_cursor back as cursor for the next one.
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
        Tool(tools.watch_handover, "Watch a handover", READS),
        Tool(tools.get_handover_report, "Get a handover report", READS),
        Tool(tools.list_runs, "List the experiment runs", READS),
        Tool(tools.read_run, "Read an experiment run", READS),
        Tool(tools.get_actions, "What the tools changed", READS),
        Tool(tools.set_metric, "Run or stop a metric", CHANGES),
        Tool(tools.remove_metric, "Remove a metric", REMOVES),
        Tool(tools.start_experiment, "Start an experiment", RECORDS),
        Tool(tools.run_traffic, "Run an iperf3 test", RECORDS),
        Tool(tools.mark_section, "Mark a section of an experiment", RECORDS),
        Tool(tools.finish_experiment, "Finish an experiment", RECORDS),
    ]


def build_server(
    tools: NadorTools, *, read_only: bool = False, max_calls_per_minute: int = MAX_CALLS_PER_MINUTE
) -> MCPServer:
    """NADOR's MCP server on ``tools``; ``read_only`` leaves out every tool that changes something."""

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
        ],
        instructions=INSTRUCTIONS,
        read_only=read_only,
        max_calls_per_minute=max_calls_per_minute,
    )


def main(argv: list[str] | None = None) -> None:
    """``nador-mcp``: serve NADOR's tools on stdio for an MCP client (Claude Desktop, Claude Code, an agent)."""
    parser = argparse.ArgumentParser(prog="nador-mcp", description="Serve NADOR's tools to an MCP client, on stdio.")
    parser.add_argument("--metamodel", required=True, help="IFRAN meta model (YAML) of the network")
    parser.add_argument("--model", required=True, help="deployment model saved after monitoring.deploy() (YAML)")
    parser.add_argument(
        "--ifran-model", help="IFRAN's deployment model file, as ifran-mcp saves it: the network is read from it"
    )
    parser.add_argument("--runs", default="results", help="folder of the experiment runs (default: results)")
    parser.add_argument("--prometheus-url", help="reach Prometheus at this URL instead of an SSH tunnel")
    parser.add_argument("--loki-url", help="reach Loki at this URL instead of an SSH tunnel")
    parser.add_argument("--read-only", action="store_true", help="leave out the tools that change something")
    args = parser.parse_args(argv)
    monitoring = MonitoringManagement.from_yaml_files(args.metamodel, args.model)
    tools = NadorTools(
        monitoring,
        runs=args.runs,
        ifran_model_file=args.ifran_model,
        prometheus_url=args.prometheus_url,
        loki_url=args.loki_url,
    )
    build_server(tools, read_only=args.read_only).run("stdio")
