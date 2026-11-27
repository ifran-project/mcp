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
Metrics: list_metrics names them, query_metric reads one, check_metrics tells which have data.
search_logs reads the pods' logs; get_ue_context maps the UEs (IMSI, IP, slice, RNTI).
Handover: watch_handover before triggering it, then get_handover_report with the watch it returned.
Experiments: start_experiment returns an experiment handle for start_section, end_section, run_traffic and
finish_experiment; setup_traffic returns a traffic handle for run_traffic (iperf3 from the UEs).
deploy_metric and remove_metric run in the background and return an action handle: check it with get_action.
list_actions lists what the tools changed. ran_kpis and csi need settings in the RAN: get_ran_settings says which;
apply them with IFRAN's configure (layer ran) before IFRAN deploys the RAN.
"""

# A tool that records something (an iperf3 test, an experiment): it changes nothing that exists, and repeating it
# records again.
RECORDS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def nador_tools(tools: NadorTools) -> list[Tool]:
    """NADOR's tools, in the order they are listed."""
    return [
        Tool(tools.list_metrics, "List the metrics", READS),
        Tool(tools.query_metric, "Read a metric", READS),
        Tool(tools.check_metrics, "Check the metrics", READS),
        Tool(tools.search_logs, "Search the logs", READS),
        Tool(tools.get_ue_context, "Get the UEs", READS),
        Tool(tools.get_probe_status, "Get the probes", READS),
        Tool(tools.get_ran_settings, "Get the RAN settings monitoring needs", READS),
        Tool(tools.watch_handover, "Watch a handover", READS),
        Tool(tools.get_handover_report, "Get a handover report", READS),
        Tool(tools.list_runs, "List the experiment runs", READS),
        Tool(tools.read_run, "Read an experiment run", READS),
        Tool(tools.get_action, "Action state", READS),
        Tool(tools.list_actions, "List what the tools changed", READS),
        Tool(tools.start_metric, "Start a metric", CHANGES),
        Tool(tools.stop_metric, "Stop a metric", CHANGES),
        Tool(tools.deploy_metric, "Deploy a metric", CHANGES),
        Tool(tools.remove_metric, "Remove a metric", REMOVES),
        Tool(tools.setup_traffic, "Set up iperf3", CHANGES),
        Tool(tools.run_traffic, "Run an iperf3 test", RECORDS),
        Tool(tools.start_experiment, "Start an experiment", RECORDS),
        Tool(tools.start_section, "Start a section", RECORDS),
        Tool(tools.end_section, "End a section", RECORDS),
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

    def metrics() -> dict[str, Any]:
        """The metrics query_metric can read, with their PromQL."""
        return tools.list_metrics().model_dump()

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
