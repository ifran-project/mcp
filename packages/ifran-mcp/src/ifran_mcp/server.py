"""The IFRAN MCP server: its tools, the rate limit, and how it is served (``ifran-mcp`` on stdio, ``serve`` over HTTP).

```sh
ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
```

A library built on IFRAN, such as NADOR, adds its own tools to this same server with an ``Extension``: the agent then
uses one server, with one deployment model, one rate limit and one record of actions.
"""

import argparse
import asyncio
import contextlib
import ipaddress
import socket
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations

from ifran.mcp.results import Action
from ifran.mcp.tools import IfranTools

INSTRUCTIONS = """\
IFRAN deploys a 5G network: it provisions the machines if needed, deploys a Kubernetes cluster on them, then the
core, the RIC, the RAN and the containerized UEs; COTS UEs (phones, modems) are configured, then connected.
Read ifran://deployment and get_status first.
The tools that act start an action and return an `action` handle at once: actions take minutes, so check them with
get_action until they are done or failed. One action runs at a time.
"""

READS = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
CHANGES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
RUNS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
MAX_CALLS_PER_MINUTE = 60
MINUTE = 60.0


@dataclass(frozen=True)
class Tool:
    """A tool of the server: the function that runs it (its name is the tool's name), its title, what it may do."""

    function: Callable[..., Any]
    title: str
    annotations: ToolAnnotations


@dataclass(frozen=True)
class Resource:
    """A resource of the server: its URI and the function that gives its content (its docstring describes it)."""

    uri: str
    function: Callable[[], Any]
    mime_type: str = "application/json"


@dataclass(frozen=True)
class Extension:
    """Tools, resources and instructions served together; IFRAN's own are one, a library built on IFRAN adds its own."""

    tools: Sequence[Tool]
    resources: Sequence[Resource] = ()
    instructions: str = ""


def ifran_extension(tools: IfranTools, *, allow_commands: bool = False) -> Extension:
    """IFRAN's tools and resource, in the order they are listed; ``run_command`` only with ``allow_commands``."""
    listed = [
        Tool(tools.get_status, "Deployment status", READS),
        Tool(tools.get_logs, "Component logs", READS),
        Tool(tools.get_action, "Action state", READS),
        Tool(tools.list_actions, "Actions of this session", READS),
        Tool(tools.provision, "Reserve or provision machines", CHANGES),
        Tool(tools.unprovision, "Unprovision machines", REMOVES),
        Tool(tools.deploy, "Deploy a layer", CHANGES),
        Tool(tools.remove, "Remove a layer", REMOVES),
        Tool(tools.manage_ues, "Configure, connect or disconnect COTS UEs", CHANGES),
        Tool(tools.manage_subscribers, "Register or unregister subscribers", CHANGES),
    ]
    if allow_commands:
        listed.append(Tool(tools.run_command, "Run a command on machines", RUNS))
    return Extension(
        tools=listed, resources=[Resource("ifran://deployment", tools.deployment)], instructions=INSTRUCTIONS
    )


class RateLimit:
    """Middleware that refuses tool calls beyond ``max_calls`` a minute, with the time to wait."""

    def __init__(self, max_calls: int) -> None:
        self.max_calls = max_calls
        self.calls: deque[float] = deque()

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        """Count tool calls and refuse one over the limit; other requests pass through unchanged."""
        if ctx.method != "tools/call":
            return await call_next(ctx)
        now = time.monotonic()
        while self.calls and now - self.calls[0] > MINUTE:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls:
            wait = MINUTE - (now - self.calls[0])
            text = f"Too many tool calls: at most {self.max_calls} a minute; retry in {wait:.0f} s"
            return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
        self.calls.append(now)
        return await call_next(ctx)


def build_server(  # noqa: PLR0913 - the options of the server
    tools: IfranTools,
    *,
    extensions: Sequence[Extension] = (),
    read_only: bool = False,
    allow_commands: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
    name: str = "ifran",
) -> MCPServer:
    """The MCP server of ``tools``, with the tools of ``extensions`` after IFRAN's.

    With ``read_only``, the tools that are not read only are left out; ``run_command`` is only served with
    ``allow_commands``. ``name`` is the installed package that names the server and gives its version.
    """
    served = [ifran_extension(tools, allow_commands=allow_commands), *extensions]
    server = MCPServer(
        name,
        title=name.upper(),
        version=version(name),
        instructions="\n".join(extension.instructions for extension in served if extension.instructions),
        middleware=[RateLimit(max_calls_per_minute)],
    )
    names: set[str] = set()
    for extension in served:
        for resource in extension.resources:
            server.resource(resource.uri, mime_type=resource.mime_type, description=resource.function.__doc__)(
                resource.function
            )
        for tool in extension.tools:
            if tool.function.__name__ in names:
                raise ValueError(f"Two tools are named {tool.function.__name__!r}")
            names.add(tool.function.__name__)
            if read_only and not tool.annotations.read_only_hint:
                continue
            server.add_tool(tool.function, title=tool.title, annotations=tool.annotations, structured_output=True)
    return server


# Serving from a notebook, over HTTP.


class RunningServer:
    """The MCP server running in the background of a notebook; ``url`` is where clients connect."""

    def __init__(self, uvicorn_server: Any, task: asyncio.Task, url: str, tools: IfranTools) -> None:
        self._server = uvicorn_server
        self._task = task
        self.url = url
        self.tools = tools

    def actions(self) -> str:
        """The actions the agent started so far, one line each: when, which tool, with what, and the outcome."""
        return "\n".join(_action_line(action) for action in self.tools.actions.values()) or "No action yet"

    @property
    def running(self) -> bool:
        """Whether the server still answers."""
        return not self._task.done()

    def client_command(self, name: str = "ifran") -> str:
        """The command that registers this server with Claude Code."""
        return f"claude mcp add --transport http {name} {self.url}"

    async def stop(self) -> None:
        """Stop answering and close the connections of the clients."""
        self._server.should_exit = True
        await self._task


async def serve(  # noqa: PLR0913 - the options of the server
    tools: IfranTools,
    *,
    extensions: Sequence[Extension] = (),
    port: int = 8765,
    host: str = "127.0.0.1",
    read_only: bool = False,
    allow_commands: bool = False,
    name: str = "ifran",
) -> RunningServer:
    """Serve ``tools`` over HTTP, in the background of the notebook, until ``stop()``.

    ```python
    mcp = await serve(IfranTools(ran.metamodel, ran.deployment_model, "deployment_model.yaml"))
    print(mcp.client_command())  # claude mcp add --transport http ifran http://127.0.0.1:8765/mcp
    ```

    The server has no authentication: it only listens on this machine (``host`` must be a loopback address), and
    only accepts requests addressed to that host. ``port=0`` lets the system choose a free port.
    """
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("The MCP server has no authentication: serve it on a loopback address only")
    server = build_server(tools, extensions=extensions, read_only=read_only, allow_commands=allow_commands, name=name)
    app = server.streamable_http_app(host=host)
    import uvicorn  # noqa: PLC0415 - comes with the mcp extra

    listener = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        listener.bind((host, port))
    except OSError as error:
        listener.close()
        raise OSError(f"Cannot serve on {host}:{port}: {error.strerror}") from error
    bound = listener.getsockname()[1]
    uvicorn_server = _uvicorn(uvicorn.Config(app, host=host, port=bound, log_level="warning"))
    task = asyncio.create_task(uvicorn_server.serve(sockets=[listener]))
    while not uvicorn_server.started:
        if task.done():
            await task
            raise RuntimeError("The MCP server stopped while starting")
        await asyncio.sleep(0.05)
    return RunningServer(uvicorn_server, task, f"http://{host}:{bound}/mcp", tools)


def _uvicorn(config: Any) -> Any:
    """The uvicorn server without its signal handlers: a notebook kernel keeps its own (interrupt, shutdown)."""
    import uvicorn  # noqa: PLC0415 - comes with the mcp extra

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return Server(config)


def _action_line(action: Action) -> str:
    """An action as a line: ``12:04:31 deploy {'layer': 'core'}: done in 183.2 s``, or why it failed."""
    line = f"{action.started[11:19]} {action.tool} {action.arguments}: {action.state}"
    if action.seconds is not None:
        line += f" in {action.seconds} s"
    return f"{line}: {action.error}" if action.error else line


# Serving to a local client, over stdio.


def main() -> None:
    """``ifran-mcp``: serve a deployment to an AI agent over stdio."""
    parser = argparse.ArgumentParser(
        prog="ifran-mcp", description="Serve an IFRAN deployment to an AI agent, on stdio."
    )
    parser.add_argument("--metamodel", required=True, help="the metamodel file (YAML)")
    parser.add_argument(
        "--deployment-model", required=True, help="the deployment model file (YAML), updated after each action"
    )
    parser.add_argument("--read-only", action="store_true", help="leave out the tools that act on the network")
    parser.add_argument(
        "--allow-commands", action="store_true", help="serve run_command, which runs any command on the machines"
    )
    args = parser.parse_args()
    if args.read_only and args.allow_commands:
        parser.error("--read-only and --allow-commands cannot be used together")
    tools = IfranTools.from_files(args.metamodel, args.deployment_model)
    build_server(tools, read_only=args.read_only, allow_commands=args.allow_commands).run("stdio")


if __name__ == "__main__":
    main()
