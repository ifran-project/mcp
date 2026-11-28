"""IFRAN's MCP server: its tools, in the order they are listed, and the ``ifran-mcp`` command.

```sh
ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
```

From a notebook, over HTTP:

```python
tools = IfranTools(ran.metamodel, ran.deployment_model, "deployment_model.yaml")
mcp = await serve(build_server(tools))
print(mcp.client_command())  # claude mcp add --transport http ifran http://127.0.0.1:8765/mcp
print(tools.actions.lines())  # what the agent did so far
```
"""

import argparse

from mcp.server.mcpserver import MCPServer

from ifran_mcp.serving import CHANGES, MAX_CALLS_PER_MINUTE, READS, REMOVES, RUNS, Resource, Tool, make_server
from ifran_mcp.tools import IfranTools

INSTRUCTIONS = """\
IFRAN deploys a 5G network: it provisions the machines if needed, deploys a Kubernetes cluster on them, then the
core, the RIC, the RAN and the containerized UEs; COTS UEs (phones, modems) are configured, then connected.
Read ifran://deployment and ifran_get_status first.
To bring the whole network up, ifran_deploy(layer="network") deploys every layer not deployed yet, in order;
ifran_remove(layer="network") takes it down.
The tools that act start an action and return an `action` handle at once: actions take minutes, so check them with
ifran_get_actions(action=...) until they are done or failed. One action runs at a time.
Long answers (logs, actions) come in pages: pass next_cursor back as cursor for the next one.
IFRAN only deploys and acts on the network. When another server (such as NADOR's monitoring) needs settings in the
network, it says which ones: apply them with ifran_configure before deploying the layer.
"""


def ifran_tools(tools: IfranTools, *, allow_commands: bool = False) -> list[Tool]:
    """IFRAN's tools, in the order they are listed, served as ``ifran_<name>``; run_command only with allow_commands."""
    listed = [
        Tool(tools.get_status, "Deployment status", READS),
        Tool(tools.get_logs, "Component logs", READS),
        Tool(tools.get_actions, "Actions and their state", READS),
        Tool(tools.provision, "Reserve or provision machines", CHANGES),
        Tool(tools.unprovision, "Unprovision machines", REMOVES),
        Tool(tools.configure, "Configure components", CHANGES),
        Tool(tools.deploy, "Deploy the network or a layer", CHANGES),
        Tool(tools.remove, "Remove the network or a layer", REMOVES),
        Tool(tools.manage_ues, "Configure, connect or disconnect COTS UEs", CHANGES),
        Tool(tools.manage_subscribers, "Register or unregister subscribers", CHANGES),
    ]
    if allow_commands:
        listed.append(Tool(tools.run_command, "Run a command on machines", RUNS))
    return listed


def build_server(
    tools: IfranTools,
    *,
    read_only: bool = False,
    allow_commands: bool = False,
    max_calls_per_minute: int = MAX_CALLS_PER_MINUTE,
) -> MCPServer:
    """IFRAN's MCP server on ``tools``.

    With ``read_only``, without the tools that act on the network; ``ifran_run_command`` only with ``allow_commands``.
    """
    return make_server(
        "ifran",
        tools=ifran_tools(tools, allow_commands=allow_commands),
        resources=[Resource("ifran://deployment", tools.deployment)],
        instructions=INSTRUCTIONS,
        read_only=read_only,
        max_calls_per_minute=max_calls_per_minute,
    )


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
        "--allow-commands", action="store_true", help="serve ifran_run_command, which runs any command on the machines"
    )
    args = parser.parse_args()
    if args.read_only and args.allow_commands:
        parser.error("--read-only and --allow-commands cannot be used together")
    tools = IfranTools.from_files(args.metamodel, args.deployment_model)
    build_server(tools, read_only=args.read_only, allow_commands=args.allow_commands).run("stdio")


if __name__ == "__main__":
    main()
