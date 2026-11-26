"""The IFRAN MCP server: the list of tools, the rate limit, and the ``ifran-mcp`` command.

```sh
ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
```
"""

import argparse
import time
from collections import deque
from importlib.metadata import version
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations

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

# (method of IfranTools, title, annotations), in the order the tools are listed.
TOOLS = (
    ("get_status", "Deployment status", READS),
    ("get_logs", "Component logs", READS),
    ("get_action", "Action state", READS),
    ("list_actions", "Actions of this session", READS),
    ("provision", "Reserve or provision machines", CHANGES),
    ("unprovision", "Unprovision machines", REMOVES),
    ("deploy", "Deploy a layer", CHANGES),
    ("remove", "Remove a layer", REMOVES),
    ("manage_ues", "Configure, connect or disconnect COTS UEs", CHANGES),
    ("manage_subscribers", "Register or unregister subscribers", CHANGES),
    ("run_command", "Run a command on machines", RUNS),
)
ACTING_TOOLS = {"provision", "unprovision", "deploy", "remove", "manage_ues", "manage_subscribers", "run_command"}
MAX_CALLS_PER_MINUTE = 60
MINUTE = 60.0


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


def build_server(
    tools: IfranTools,
    *,
    read_only: bool = False,
    allow_commands: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
) -> MCPServer:
    """The MCP server of ``tools``.

    With ``read_only``, without the tools that act on the network; ``run_command`` only with ``allow_commands``.
    """
    server = MCPServer(
        "ifran",
        title="IFRAN",
        version=version("ifran"),
        instructions=INSTRUCTIONS,
        middleware=[RateLimit(max_calls_per_minute)],
    )

    @server.resource("ifran://deployment", mime_type="application/json", description=tools.deployment.__doc__)
    def deployment() -> dict[str, Any]:
        return tools.deployment()

    for name, title, annotations in TOOLS:
        if (read_only and name in ACTING_TOOLS) or (name == "run_command" and not allow_commands):
            continue
        server.add_tool(getattr(tools, name), name=name, title=title, annotations=annotations, structured_output=True)
    return server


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
    tools = IfranTools(args.metamodel, args.deployment_model)
    build_server(tools, read_only=args.read_only, allow_commands=args.allow_commands).run("stdio")


if __name__ == "__main__":
    main()
