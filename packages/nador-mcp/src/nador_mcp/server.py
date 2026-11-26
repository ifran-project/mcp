"""The NADOR MCP server: NADOR's tools over the Model Context Protocol, for AI agents.

Run it on the notebook host, with the deployment NADOR monitors::

    nador-mcp --metamodel metamodel.yaml --model monitoring_model.yaml --runs results

or from a notebook, on the live deployment, for a client that connects over HTTP::

    mcp = await nador.mcp.serve(monitoring)        # http://127.0.0.1:8765/mcp
    # claude mcp add --transport http nador http://127.0.0.1:8765/mcp
    await mcp.stop()

This file only puts NADOR's tools (``tools.py``) on MCP: ``TOOLS`` lists them, with what each may change, and
``Guard`` sees every call to limit the call rate and record what changed. ``--read-only`` leaves out every tool that
changes something.
"""

import argparse
import asyncio
import contextlib
import ipaddress
import socket
import time
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

import yaml
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel

from nador.deployment import MonitoringManagement
from nador.mcp.tools import NadorTools

INSTRUCTIONS = """\
NADOR monitors a 5G network deployed by IFRAN (core, RAN, UEs); it does not change the network itself.
Read the nador://network and nador://profile resources first.
Metrics: list_metrics names them, query_metric reads one, check_metrics tells which have data.
search_logs reads the pods' logs; get_ue_context maps the UEs (IMSI, IP, slice, RNTI).
Handover: watch_handover before triggering it, then get_handover_report with the watch it returned.
Experiments: start_experiment returns an experiment handle for start_section, end_section, run_traffic and
finish_experiment; setup_traffic returns a traffic handle for run_traffic (iperf3 from the UEs).
deploy_metric and remove_metric change what is monitored (they reinstall Helm releases).
"""

# What a tool may do, for the client (clients treat annotations as hints, not guarantees)
READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CHANGES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
RECORDS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)

# Every tool, in the order clients list them: the NadorTools method, its title, and what it may do
TOOLS = (
    ("list_metrics", "List the metrics", READS),
    ("query_metric", "Read a metric", READS),
    ("check_metrics", "Check the metrics", READS),
    ("search_logs", "Search the logs", READS),
    ("get_ue_context", "Get the UEs", READS),
    ("get_probe_status", "Get the probes", READS),
    ("watch_handover", "Watch a handover", READS),
    ("get_handover_report", "Get a handover report", READS),
    ("list_runs", "List the experiment runs", READS),
    ("read_run", "Read an experiment run", READS),
    ("list_changes", "List what the tools changed", READS),
    ("start_metric", "Start a metric", CHANGES),
    ("stop_metric", "Stop a metric", CHANGES),
    ("deploy_metric", "Deploy a metric", CHANGES),
    ("remove_metric", "Remove a metric", REMOVES),
    ("setup_traffic", "Set up iperf3", CHANGES),
    ("run_traffic", "Run an iperf3 test", RECORDS),
    ("start_experiment", "Start an experiment", RECORDS),
    ("start_section", "Start a section", RECORDS),
    ("end_section", "End a section", RECORDS),
    ("finish_experiment", "Finish an experiment", RECORDS),
)
CHANGING_TOOLS = {name for name, _, annotations in TOOLS if not annotations.read_only_hint}

MAX_CALLS_PER_MINUTE = 60  # every tool call counts
MINUTE = 60.0


class Guard:
    """Sees every request to the server: limits the rate of tool calls and records the calls that change something.

    A call over the limit is refused as a tool error, which tells the agent when to try again. A call of a tool that
    changes something is recorded (``NadorTools.record``), even when it fails: when, which tool, its arguments and
    its outcome, and for a metric its state before and after.
    """

    def __init__(self, tools: NadorTools, max_calls_per_minute: int = MAX_CALLS_PER_MINUTE) -> None:
        self.tools = tools
        self.max_calls_per_minute = max_calls_per_minute
        self.calls: deque[float] = deque()  # times of the calls of the last minute

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        """Handle one request: other requests than tool calls pass through unchanged."""
        if ctx.method != "tools/call":
            return await call_next(ctx)
        if wait := self._wait():
            return _tool_error(f"Too many tool calls: at most {self.max_calls_per_minute} a minute; retry in {wait} s")
        params = ctx.params or {}
        tool, arguments = params.get("name"), params.get("arguments") or {}
        if tool not in CHANGING_TOOLS:
            return await call_next(ctx)
        metric = arguments.get("metric") if isinstance(arguments.get("metric"), str) else None
        change: dict[str, Any] = {
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "tool": tool,
            "arguments": arguments,
        }
        if metric:
            change["before"] = self.tools.metric_state(metric)
        try:
            result = await call_next(ctx)
        except Exception as error:
            self.tools.record(change | {"error": str(error)})
            raise
        answer = result.model_dump(by_alias=True) if isinstance(result, BaseModel) else result or {}
        if answer.get("isError"):
            message = " ".join(item.get("text", "") for item in answer.get("content", []))
            change["error"] = message.removeprefix(f"Error executing tool {tool}: ")  # the SDK's prefix
        else:
            change["result"] = answer.get("structuredContent")
            if metric:
                change["after"] = self.tools.metric_state(metric)
        self.tools.record(change)
        return result

    def _wait(self) -> int:
        """Seconds until a new call is allowed; 0 if it is, and then the call is counted."""
        now = time.monotonic()
        while self.calls and now - self.calls[0] >= MINUTE:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls_per_minute:
            return max(1, round(MINUTE - (now - self.calls[0])))
        self.calls.append(now)
        return 0


def build_server(
    tools: NadorTools, *, read_only: bool = False, max_calls_per_minute: int = MAX_CALLS_PER_MINUTE
) -> MCPServer:
    """The MCP server of these tools; ``read_only`` leaves out every tool that changes something."""
    server = MCPServer(
        "nador",
        title="NADOR",
        version=version("nador"),
        instructions=INSTRUCTIONS,
        middleware=[Guard(tools, max_calls_per_minute)],
    )

    # Resources: context the agent (or the user, in the client) can read without calling a tool
    @server.resource("nador://network", mime_type="application/json", description=tools.network.__doc__)
    def network() -> dict[str, Any]:
        return tools.network()

    @server.resource("nador://profile", mime_type="application/yaml", description=tools.profile.__doc__)
    def profile() -> str:
        return yaml.safe_dump(tools.profile(), sort_keys=False)

    @server.resource("nador://metrics", mime_type="application/json", description=tools.list_metrics.__doc__)
    def metrics() -> dict[str, Any]:
        return tools.list_metrics().model_dump()

    @server.resource("nador://changes", mime_type="application/json", description=tools.list_changes.__doc__)
    def changes() -> dict[str, Any]:
        return tools.list_changes(limit=1000).model_dump()

    for name, title, annotations in TOOLS:
        if read_only and name in CHANGING_TOOLS:
            continue
        server.add_tool(getattr(tools, name), name=name, title=title, annotations=annotations, structured_output=True)
    return server


def _tool_error(message: str) -> CallToolResult:
    """A tool result the agent reads as an error (``isError``)."""
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


# --- serving from a notebook, over HTTP --------------------------------------------------------------------------


class RunningServer:
    """The NADOR MCP server running in the background of a notebook; ``url`` is where clients connect."""

    def __init__(self, uvicorn_server: Any, task: asyncio.Task, url: str, tools: NadorTools) -> None:
        self._server = uvicorn_server
        self._task = task
        self.url = url
        self.tools = tools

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

    The server has no authentication: it only listens on this machine (``host`` must be a loopback address), and
    only accepts requests addressed to that host. ``port=0`` lets the system choose a free port.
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


def _uvicorn(config: Any) -> Any:
    """The uvicorn server without its signal handlers: a notebook kernel keeps its own (interrupt, shutdown)."""
    import uvicorn  # noqa: PLC0415 - comes with the mcp extra

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return Server(config)


def _change_line(change: dict[str, Any]) -> str:
    """One change as a line: ``12:04:31 deploy_metric rtt: off -> running``, or the error."""
    arguments = change["arguments"]
    subject = next((arguments[key] for key in ("metric", "name", "client", "server") if arguments.get(key)), None)
    line = f"{change['time'][11:19]} {change['tool']}" + (f" {subject}" if subject else "")
    if "error" in change:
        return f"{line}: FAILED {change['error']}"
    if "before" in change:
        return f"{line}: {_state(change['before'])} -> {_state(change['after'])}"
    result = change.get("result") or {}
    if result.get("received_mbps") is not None:
        return f"{line}: {result['received_mbps']} Mbps received"
    if result.get("error"):
        return f"{line}: {result['error']}"
    return line


def _state(state: dict[str, Any] | None) -> str:
    if not state or not state["deployed"]:
        return "off"
    return "running" if state["running"] else "deployed, stopped"


# --- serving to a local client, over stdio -----------------------------------------------------------------------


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
