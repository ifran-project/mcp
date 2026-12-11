"""What any MCP server built on IFRAN needs: tool, resource and prompt declarations, the rate limit, and serving.

IFRAN's server uses it (``server.py``), and so can the server of a library built on IFRAN, such as NADOR: each
library runs its own server, with its own tools, and both follow the same conventions. Each tool's name starts with
its server's (``ifran_deploy``, ``nador_query_metric``), so an agent connected to both tells them apart.

```python
server = make_server("nador", tools=[Tool(tools.query_metric, "Query a metric", READS)], instructions="...")
server.run("stdio")                        # for a client that starts the server
start(server, parser.parse_args())         # from a command line: stdio, or HTTP with --http
running = await serve(server)              # or over HTTP, from a notebook
```
"""

import argparse
import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import socket
import sys
import sysconfig
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

# What a tool may do, for the client: only read, change something, or change something in a way that is hard to undo.
READS = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
CHANGES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
RUNS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
MAX_CALLS_PER_MINUTE = 60
MINUTE = 60.0
PAGE = 20  # items of a page of a list (actions, runs)

# A page's cursor, as the previous page gave it (``next_cursor``).
Cursor = Annotated[str | None, Field(description="next_cursor of the previous page; the first page when not given")]
MAX_WAIT = (
    110  # seconds <server>_get_actions may wait: clients such as Claude Code move calls past 120 s to the background
)
# How long <server>_get_actions waits for the action it is given to end, so an agent asks once rather than every second.
WaitSeconds = Annotated[
    int, Field(ge=0, le=MAX_WAIT, description="With action: answer when it ends, or after these seconds")
]


# Terminal colors in log lines (ESC [ ... m), as OAI writes them: noise to an agent
COLORS = re.compile(r"\x1b\[[0-9;]*m")


def log_lines(text: str) -> list[str]:
    """The lines of a log as an agent reads them: without terminal colors, and without blank lines."""
    return [line for line in COLORS.sub("", text).splitlines() if line.strip()]


def page_start(cursor: str | None) -> int:
    """Where the page of ``cursor`` starts: 0 for the first page, else the offset the previous page gave."""
    if cursor is None:
        return 0
    if not cursor.isdigit():
        raise ToolError(f"Invalid cursor {cursor!r}: pass back the next_cursor of the previous page")
    return int(cursor)


def next_cursor(start: int, size: int, total: int) -> str | None:
    """The cursor of the page after the one of ``size`` items from ``start``, or None after the last page."""
    return str(start + size) if start + size < total else None


@dataclass(frozen=True)
class Tool:
    """A tool of a server: the function that runs it (and names it, after the server), its title, what it may do."""

    function: Callable[..., Any]
    title: str
    annotations: ToolAnnotations


@dataclass(frozen=True)
class Resource:
    """A resource of a server: its URI and the function that gives its content (its docstring describes it)."""

    uri: str
    function: Callable[[], Any]
    mime_type: str = "application/json"


@dataclass(frozen=True)
class Prompt:
    """A prompt of a server: a ready-made request the user picks; the function's parameters are its arguments.

    The function returns the text sent to the agent as the user's message; its docstring describes the prompt.
    """

    function: Callable[..., str]
    title: str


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


def find_ansible() -> None:
    """Put this Python's scripts folder (ansible-playbook, installed with IFRAN) first on the PATH, if not there."""
    scripts = sysconfig.get_path("scripts")
    path = os.environ.get("PATH", "")
    if scripts not in path.split(os.pathsep):
        os.environ["PATH"] = os.pathsep.join([scripts, path]) if path else scripts


def make_server(  # noqa: PLR0913 - the parts of a server
    name: str,
    *,
    tools: Sequence[Tool],
    resources: Sequence[Resource] = (),
    prompts: Sequence[Prompt] = (),
    instructions: str = "",
    read_only: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
    lifespan: Callable[[MCPServer], contextlib.AbstractAsyncContextManager[None]] | None = None,
) -> MCPServer:
    """An MCP server with these tools, listed in this order, and these resources and prompts.

    ``name`` is the installed package the server belongs to (it gives the version) and starts each tool's name
    (``ifran`` serves ``get_status`` as ``ifran_get_status``). With ``read_only``, the tools not marked read only are
    left out. Two tools with one name are refused. ``lifespan`` runs from the start of the server to its end.

    IFRAN runs ``ansible-playbook`` from the PATH: this Python's scripts folder, where it was installed with IFRAN, is
    put first on it (an MCP client starts the server from its path, without activating its environment).
    """
    find_ansible()
    server = MCPServer(
        name,
        title=name.upper(),
        version=version(name),
        instructions=instructions,
        middleware=[RateLimit(max_calls_per_minute)],
        lifespan=lifespan,
    )
    for resource in resources:
        server.resource(resource.uri, mime_type=resource.mime_type, description=resource.function.__doc__)(
            resource.function
        )
    for prompt in prompts:
        server.prompt(name=prompt.function.__name__, title=prompt.title)(prompt.function)
    names: set[str] = set()
    for tool in tools:
        tool_name = f"{name}_{tool.function.__name__}"
        if tool_name in names:
            raise ValueError(f"Two tools are named {tool_name!r}")
        names.add(tool_name)
        if read_only and not tool.annotations.read_only_hint:
            continue
        server.add_tool(
            tool.function, name=tool_name, title=tool.title, annotations=tool.annotations, structured_output=True
        )
    return server


FILES_VARIABLE = "IFRAN_MCP_FILES"  # moves the folder of the network's files, which both servers share
FILES_FOLDER = "~/.ifran-mcp"


def in_files_folder(name: str) -> Path:
    """A file of the folder both servers keep the network in: $IFRAN_MCP_FILES, or ~/.ifran-mcp; made if missing."""
    folder = Path(os.environ.get(FILES_VARIABLE) or FILES_FOLDER).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / name


def add_options(parser: argparse.ArgumentParser) -> None:
    """Add the options of every server's command: how it is served and what it logs."""
    parser.add_argument("--http", type=int, metavar="PORT", help="serve over HTTP on 127.0.0.1:PORT instead of stdio")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="what is logged on stderr"
    )


def start(server: MCPServer, args: argparse.Namespace) -> None:
    """Serve ``server`` as the options of ``add_options`` say; the log goes to stderr, as stdout may carry MCP."""
    logging.basicConfig(
        level=args.log_level, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if args.http is None:
        server.run("stdio")
    else:  # no authentication: on this machine only, as serve() does
        server.run("streamable-http", host="127.0.0.1", port=args.http)


class RunningServer:
    """A server running in the background of a notebook; ``url`` is where clients connect."""

    def __init__(self, name: str, uvicorn_server: Any, task: asyncio.Task, url: str) -> None:
        self.name = name
        self._server = uvicorn_server
        self._task = task
        self.url = url

    @property
    def running(self) -> bool:
        """Whether the server still answers."""
        return not self._task.done()

    def client_command(self) -> str:
        """The command that registers this server with Claude Code."""
        return f"claude mcp add --transport http {self.name} {self.url}"

    async def stop(self) -> None:
        """Stop answering and close the connections of the clients."""
        self._server.should_exit = True
        await self._task


async def serve(server: MCPServer, *, port: int = 8765, host: str = "127.0.0.1") -> RunningServer:
    """Serve ``server`` over HTTP, in the background of the notebook, until ``stop()``.

    The server has no authentication: it only listens on this machine (``host`` must be a loopback address), and
    only accepts requests addressed to that host. ``port=0`` lets the system choose a free port.
    """
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("The MCP server has no authentication: serve it on a loopback address only")
    app = server.streamable_http_app(host=host)
    import uvicorn  # noqa: PLC0415 - a dependency of the MCP SDK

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
    return RunningServer(server.name, uvicorn_server, task, f"http://{host}:{bound}/mcp")


def _uvicorn(config: Any) -> Any:
    """The uvicorn server without its signal handlers: a notebook kernel keeps its own (interrupt, shutdown)."""
    import uvicorn  # noqa: PLC0415 - a dependency of the MCP SDK

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    return Server(config)
