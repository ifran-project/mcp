"""What every server built on IFRAN shares: tool declarations, rate limit, pages, files folder, stdio and HTTP."""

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

import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from ifran_mcp.sessions import SessionRecord

# What a tool may do, for the client: only read, change, remove (hard to undo) or run anything.
READS = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
CHANGES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
RUNS = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)

MAX_CALLS_PER_MINUTE = 60
MINUTE = 60.0
PAGE = 20  # items in a page of a list (actions, runs)
MAX_WAIT = 110  # seconds a get_actions call may wait: MCP clients move calls past 120 s to the background
FILES_VARIABLE = "IFRAN_MCP_FILES"  # moves the folder of the network's files, which both servers share
FILES_FOLDER = "~/.ifran-mcp"
COLORS = re.compile(r"\x1b\[[0-9;]*m")  # terminal colors in log lines, as OAI writes them

Cursor = Annotated[str | None, Field(description="next_cursor of the previous page; the first page when not given")]
WaitSeconds = Annotated[
    int, Field(ge=0, le=MAX_WAIT, description="With action: answer when it ends, or after these seconds")
]


def log_lines(text: str) -> list[str]:
    """The lines of a log, without terminal colors and blank lines."""
    return [line for line in COLORS.sub("", text).splitlines() if line.strip()]


def read_cursor(cursor: str | None) -> int:
    """The offset where the page of ``cursor`` starts (0 for the first page)."""
    if cursor is None:
        return 0
    if not cursor.isdigit():
        raise ToolError(f"Invalid cursor {cursor!r}: pass back the next_cursor of the previous page")
    return int(cursor)


def next_cursor(start: int, size: int, total: int) -> str | None:
    """The cursor of the next page, or None after the last one."""
    return str(start + size) if start + size < total else None


@dataclass(frozen=True)
class Tool:
    """A tool: the function that runs it (and names it), its title, and what it may do."""

    function: Callable[..., Any]
    title: str
    annotations: ToolAnnotations


@dataclass(frozen=True)
class Resource:
    """A resource: its URI and the function that gives its content (its docstring describes it)."""

    uri: str
    function: Callable[[], Any]
    mime_type: str = "application/json"


@dataclass(frozen=True)
class Prompt:
    """A prompt: a ready-made request; the function takes its arguments and returns the text sent to the agent."""

    function: Callable[..., str]
    title: str


class RateLimit:
    """Middleware that refuses tool calls beyond ``max_calls`` a minute."""

    def __init__(self, max_calls: int) -> None:
        """Allow ``max_calls`` tool calls a minute."""
        self.max_calls = max_calls
        self.calls: deque[float] = deque()

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        """Count tool calls and refuse one over the limit, with the time to wait."""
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


def put_scripts_on_path() -> None:
    """Put this Python's scripts folder first on the PATH: IFRAN runs ansible-playbook from it."""
    scripts = sysconfig.get_path("scripts")
    path = os.environ.get("PATH", "")
    if scripts not in path.split(os.pathsep):
        os.environ["PATH"] = os.pathsep.join([scripts, path]) if path else scripts


def make_server(
    name: str,
    *,
    tools: Sequence[Tool],
    resources: Sequence[Resource] = (),
    prompts: Sequence[Prompt] = (),
    instructions: str = "",
    read_only: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
    lifespan: Callable[[MCPServer], contextlib.AbstractAsyncContextManager[None]] | None = None,
    sessions: Path | None = None,
) -> MCPServer:
    """An MCP server of the package ``name``, whose tools are served as ``<name>_<function>``, in this order.

    With ``sessions``, the tool calls are recorded in a new file of that folder (see ``ifran_mcp.sessions``).
    """
    put_scripts_on_path()  # an MCP client starts the server without activating its Python environment
    server = MCPServer(
        name,
        title=name.upper(),
        version=version(name),
        instructions=instructions,
        middleware=[RateLimit(max_calls_per_minute), *([SessionRecord(name, sessions)] if sessions else [])],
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
            continue  # checked for duplicates all the same
        server.add_tool(
            tool.function, name=tool_name, title=tool.title, annotations=tool.annotations, structured_output=True
        )
    return server


def shared_file_path(name: str) -> Path:
    """A file of the folder both servers share ($IFRAN_MCP_FILES or ~/.ifran-mcp), made if missing."""
    folder = Path(os.environ.get(FILES_VARIABLE) or FILES_FOLDER).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / name


def add_common_options(parser: argparse.ArgumentParser) -> None:
    """Add the options every server's command shares: --http and --log-level."""
    parser.add_argument("--http", type=int, metavar="PORT", help="serve over HTTP on 127.0.0.1:PORT instead of stdio")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="what is logged on stderr"
    )


def run_server(server: MCPServer, args: argparse.Namespace) -> None:
    """Serve ``server`` over stdio or HTTP, logging on stderr (stdout may carry MCP)."""
    logging.basicConfig(
        level=args.log_level, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if args.http is None:
        server.run("stdio")
    else:  # no authentication: on this machine only, as serve() does
        server.run("streamable-http", host="127.0.0.1", port=args.http)


class RunningServer:
    """A server running in the background of a notebook; ``url`` is where clients connect."""

    def __init__(self, name: str, uvicorn_server: uvicorn.Server, task: asyncio.Task, url: str) -> None:
        """Keep what ``serve`` started."""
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
    """Serve ``server`` over HTTP in the background of a notebook, on a loopback address only (no authentication)."""
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("The MCP server has no authentication: serve it on a loopback address only")
    app = server.streamable_http_app(host=host)
    listener = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        listener.bind((host, port))
    except OSError as error:
        listener.close()
        raise OSError(f"Cannot serve on {host}:{port}: {error.strerror}") from error
    bound = listener.getsockname()[1]
    uvicorn_server = _NotebookServer(uvicorn.Config(app, host=host, port=bound, log_level="warning"))
    task = asyncio.create_task(uvicorn_server.serve(sockets=[listener]))
    while not uvicorn_server.started:
        if task.done():
            await task
            raise RuntimeError("The MCP server stopped while starting")
        await asyncio.sleep(0.05)
    return RunningServer(server.name, uvicorn_server, task, f"http://{host}:{bound}/mcp")


class _NotebookServer(uvicorn.Server):
    """A uvicorn server that leaves the signals to the notebook kernel (interrupt, shutdown)."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Install no signal handler."""
        yield
