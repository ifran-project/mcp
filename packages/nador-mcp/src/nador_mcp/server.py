"""The NADOR MCP server: NADOR's tools over the Model Context Protocol, for AI agents.

Run it on the notebook host, with the deployment NADOR monitors::

    nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml --runs results

or from a notebook, on the live deployment, for a client that connects over HTTP::

    mcp = await nador.mcp.serve(monitoring)        # http://127.0.0.1:8765/mcp
    # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
    await mcp.stop()

Read-only tools observe; the tools that change something (start or stop a probe, record an experiment) are marked
as such for the client, and ``--read-only`` (``read_only=True``) leaves them out.
"""

import argparse
import asyncio
import contextlib
import functools
import ipaddress
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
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
end_section around each test, finish_experiment collects the evidence; setup_traffic then run_traffic runs iperf3
from the UEs. deploy_metric and remove_metric change what is monitored (they reinstall Helm releases). NADOR does
not change the 5G network itself.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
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

    @server.resource("nador://changes", mime_type="application/json", description=tools.list_changes.__doc__)
    def changes() -> dict[str, Any]:
        return tools.list_changes(limit=1000)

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
        tools.list_changes,
    )
    for method in readers:
        server.tool(annotations=READ)(_explained(method))
    if not read_only:
        for method in (tools.start_metric, tools.stop_metric, tools.deploy_metric, tools.setup_traffic):
            server.tool(annotations=CHANGE)(_explained(method))
        server.tool(annotations=REMOVE)(_explained(tools.remove_metric))
        recorders = (
            tools.start_experiment,
            tools.start_section,
            tools.end_section,
            tools.finish_experiment,
            tools.run_traffic,
        )
        for method in recorders:
            server.tool(annotations=RECORD)(_explained(method))
    return server


def _uvicorn(config: Any) -> Any:
    """The uvicorn server without its signal handlers: a notebook kernel keeps its own (interrupt, shutdown)."""
    import uvicorn  # noqa: PLC0415 - comes with the mcp extra

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return Server(config)


class RunningServer:
    """The NADOR MCP server running in the background of a notebook; ``url`` is where clients connect."""

    def __init__(self, uvicorn_server: Any, task: asyncio.Task, url: str, tools: NadorTools) -> None:
        self._server, self._task, self.url, self.tools = uvicorn_server, task, url, tools

    def changes(self) -> str:
        """What the agent changed so far, one line each: when, which tool, on what, and the outcome."""
        return "\n".join(_change_line(change) for change in self.tools.changes) or "No change yet"

    @property
    def running(self) -> bool:
        """Whether the server still answers."""
        return not self._task.done()

    def client_command(self, name: str = "nador") -> str:
        """The command that registers this server with Claude Code."""
        return f"claude mcp add --transport http {name} {self.url}"

    async def stop(self) -> None:
        """Stop answering and close the connections of the clients."""
        self._server.should_exit = True
        await self._task


async def serve(  # noqa: PLR0913 - the options of nador-mcp
    monitoring: MonitoringManagement,
    *,
    port: int = 8765,
    host: str = "127.0.0.1",
    runs: str | Path = "results",
    read_only: bool = False,
    prometheus_url: str | None = None,
    loki_url: str | None = None,
) -> RunningServer:
    """Serve NADOR's tools on the live deployment over HTTP, in the background of the notebook, until ``stop()``.

    The server has no authentication: it only listens on this machine (``host`` must be a loopback address).
    ``port=0`` lets the system choose a free port.
    """
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("The NADOR MCP server has no authentication: serve it on a loopback address only")
    tools = NadorTools(monitoring, runs=runs, prometheus_url=prometheus_url, loki_url=loki_url)
    app = build_server(tools, read_only=read_only).streamable_http_app(host=host)
    import uvicorn  # noqa: PLC0415 - comes with the mcp extra

    listener = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        listener.bind((host, port))
    except OSError as error:
        listener.close()
        raise OSError(f"Cannot serve on {host}:{port}: {error.strerror}") from error
    bound = listener.getsockname()[1]
    server = _uvicorn(uvicorn.Config(app, host=host, port=bound, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("The NADOR MCP server stopped while starting")
        await asyncio.sleep(0.05)
    return RunningServer(server, task, f"http://{host}:{bound}/mcp", tools)


def _change_line(change: dict[str, Any]) -> str:
    """One change as a line: ``12:04:31 deploy_metric rtt: off -> running`` or the error."""
    arguments = change["arguments"]
    subject = arguments.get("metric") or arguments.get("name") or arguments.get("client") or arguments.get("server")
    line = f"{change['time'][11:19]} {change['tool']}" + (f" {subject}" if subject else "")
    if "error" in change:
        return f"{line}: FAILED {change['error']}"
    if "before" in change:
        return f"{line}: {_state(change['before'])} -> {_state(change['after'])}"
    result = change.get("result") or {}
    if "received_mbps" in result:
        return f"{line}: {result['received_mbps']} Mbps received"
    if "error" in result:
        return f"{line}: {result['error']}"
    return line


def _state(state: dict[str, Any] | None) -> str:
    if not state or not state["deployed"]:
        return "off"
    return "running" if state["running"] else "deployed, stopped"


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
