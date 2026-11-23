"""The NADOR MCP server: NADOR's tools over the Model Context Protocol, for AI agents.

Run it on the notebook host, with the deployment NADOR monitors::

    nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml --runs results

Read-only tools observe; the tools that change something (start or stop a probe, record an experiment) are marked
as such for the client, and ``--read-only`` leaves them out.
"""

import argparse
import functools
from collections.abc import Callable
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from nador.deployment import MonitoringManagement
from nador.mcp.tools import NadorTools, ToolFailure

INSTRUCTIONS = """\
NADOR monitors a 5G network deployed by IFRAN (core, RAN, UEs). Read the network and profile resources first.
Metrics: list_metrics gives the names, query_metric reads one over the last minutes, check_metrics tells which
have data. search_logs reads the pods' logs, ue_context maps UEs (IMSI, IP, slice, RNTI). For an F1 handover, call
watch_handover before it is triggered and handover_report after. Experiments: start_experiment, start_section and
end_section around each test, finish_experiment collects the evidence. NADOR does not change the 5G network itself.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
RECORD = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def _explained(method: Callable[..., Any]) -> Callable[..., Any]:
    """A tool whose expected failures reach the agent with their reason."""

    @functools.wraps(method)
    async def tool(*args: Any, **kwargs: Any) -> Any:
        try:
            result = method(*args, **kwargs)
            return await result if hasattr(result, "__await__") else result
        except ToolFailure as failure:
            raise ToolError(str(failure)) from failure

    return tool


def build_server(tools: NadorTools, *, read_only: bool = False) -> MCPServer:
    """The MCP server of these tools; ``read_only`` leaves out the tools that change something."""
    server = MCPServer("nador", instructions=INSTRUCTIONS)

    @server.resource("nador://network", mime_type="application/json", description=tools.network.__doc__)
    def network() -> dict[str, Any]:
        return tools.network()

    @server.resource("nador://profile", mime_type="application/yaml", description=tools.profile.__doc__)
    def profile() -> str:
        return yaml.safe_dump(tools.profile(), sort_keys=False)

    @server.resource("nador://metrics", mime_type="application/json", description=tools.list_metrics.__doc__)
    def metrics() -> dict[str, Any]:
        return tools.list_metrics()

    readers = (
        tools.list_metrics,
        tools.query_metric,
        tools.check_metrics,
        tools.search_logs,
        tools.ue_context,
        tools.probe_status,
        tools.watch_handover,
        tools.handover_report,
        tools.list_runs,
        tools.read_run,
    )
    for method in readers:
        server.tool(annotations=READ)(_explained(method))
    if not read_only:
        for method in (tools.start_metric, tools.stop_metric):
            server.tool(annotations=CHANGE)(_explained(method))
        for method in (tools.start_experiment, tools.start_section, tools.end_section, tools.finish_experiment):
            server.tool(annotations=RECORD)(_explained(method))
    return server


def main(argv: list[str] | None = None) -> None:
    """``nador-mcp``: serve NADOR's tools on stdio for an MCP client (Claude Desktop, Claude Code, an agent)."""
    parser = argparse.ArgumentParser(prog="nador-mcp", description="Serve NADOR's tools to an MCP client, on stdio.")
    parser.add_argument("--metamodel", required=True, help="IFRAN meta model (YAML) of the network")
    parser.add_argument("--model", required=True, help="deployment model saved after monitoring.deploy() (YAML)")
    parser.add_argument("--runs", default="results", help="folder of the experiment runs (default: results)")
    parser.add_argument("--prometheus-url", help="reach Prometheus at this URL instead of an SSH tunnel")
    parser.add_argument("--loki-url", help="reach Loki at this URL instead of an SSH tunnel")
    parser.add_argument("--read-only", action="store_true", help="leave out the tools that change something")
    args = parser.parse_args(argv)
    monitoring = MonitoringManagement.from_yaml_files(args.metamodel, args.model)
    tools = NadorTools(monitoring, runs=args.runs, prometheus_url=args.prometheus_url, loki_url=args.loki_url)
    build_server(tools, read_only=args.read_only).run("stdio")
