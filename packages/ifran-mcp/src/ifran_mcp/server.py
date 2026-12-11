"""IFRAN's MCP server: its tools, in the order they are listed, and the ``ifran-mcp`` command.

```sh
ifran-mcp --metamodel metamodel.yaml --deployment-model deployment_model.yaml
```

When neither file exists yet, the server starts with no network: the agent writes one (``ifran_check_network``,
``ifran_new_network``), saved to these two files.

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

from ifran_mcp.serving import (
    CHANGES,
    MAX_CALLS_PER_MINUTE,
    READS,
    REMOVES,
    RUNS,
    Prompt,
    Resource,
    Tool,
    add_options,
    in_files_folder,
    make_server,
    start,
)
from ifran_mcp.tools import IfranTools

INSTRUCTIONS = """\
IFRAN deploys a 5G network: it provisions the machines if needed, deploys a Kubernetes cluster on them, then the
core, the RIC, the RAN and the containerized UEs; COTS UEs (phones, modems) are configured, then connected.
Read ifran_get_status first; ifran://deployment is the whole model, long: read it only for what the status lacks.
A new network is written as two YAML models, following ifran://guide/networks: check them with ifran_check_network
until it finds no problem, show the user its summary and warnings, then ifran_new_network makes them the network.
To change it later (a slice, a UE, an SMF, a gNB), ifran_update_network takes the new metamodel and keeps the machines:
new components are then installed with ifran_deploy of their layer, which installs only what is not installed yet.
To bring the whole network up, ifran_deploy(layer="network") provisions the machines, then deploys every layer not
deployed yet, in order; ifran_remove(layer="network") takes it down.
The tools that act start an action and return an `action` handle at once: actions take minutes, so follow them with
ifran_get_actions(action=..., wait_seconds=100), which answers when they end. One action runs at a time.
Long answers (logs, actions) come in pages: pass next_cursor back as cursor for the next one.
IFRAN only deploys and acts on the network. When another server (such as NADOR's monitoring) needs settings in the
network, it says which ones: apply them with ifran_configure before deploying the layer. If the user wants NADOR's
monitoring, deploy layer by layer rather than the network at once: ask which metrics first (some need RAN settings),
then provision, kubernetes, core, ran, NADOR's monitoring, and the UEs last, so it sees them attach.
Commands on the machines or in the pods (a UE's ping) need ifran-mcp started with --allow-commands, which serves
ifran_run_command; without it, say so to the user rather than looking for another way.
"""


def ifran_tools(tools: IfranTools, *, allow_commands: bool = False) -> list[Tool]:
    """IFRAN's tools, in the order they are listed, served as ``ifran_<name>``; run_command only with allow_commands."""
    listed = [
        Tool(tools.get_status, "Deployment status", READS),
        Tool(tools.get_logs, "Component logs", READS),
        Tool(tools.get_actions, "Actions and their state", READS),
        Tool(tools.check_network, "Check a network before creating it", READS),
        Tool(tools.new_network, "Make a checked network the server's", CHANGES),
        Tool(tools.update_network, "Change the network's metamodel", CHANGES),
        Tool(tools.provision, "Reserve or provision machines", CHANGES),
        Tool(tools.unprovision, "Unprovision machines", REMOVES),
        Tool(tools.configure, "Configure components", CHANGES),
        Tool(tools.deploy, "Deploy the network or a layer", CHANGES),
        Tool(tools.remove, "Remove the network or a layer", REMOVES),
        Tool(tools.manage_ues, "Configure, connect or disconnect COTS UEs", CHANGES),
        Tool(tools.manage_subscribers, "Register or unregister subscribers", CHANGES),
    ]
    if allow_commands:
        listed.append(Tool(tools.run_command, "Run a command on machines or in pods", RUNS))
    return listed


def new_network(request: str) -> str:
    """Bring up the network you describe, such as "OCUDU ZMQ, 2 CUs, 3 DUs and 3 UEs on 6 xlarge VMs"."""
    return f"""\
I want this network: {request}

1. Read ifran://guide/networks, then ifran_get_status: if a network is still up, tell me and stop. Ask me whether I
   want NADOR's monitoring, and which metrics, if I said nothing about it.
2. Write the metamodel and the deployment model for it. Keep IFRAN's defaults wherever I said nothing.
3. Check them with ifran_check_network, and fix them until it finds no problem.
4. Show me the summary in a few lines (machines, with flavor and what runs where; RAN components and their UEs), the
   warnings, and each choice you made that I did not ask for. Then wait for my go-ahead.
5. ifran_new_network, then ifran_deploy(layer="network"), or layer by layer with monitoring (see the instructions).
   Follow each with ifran_get_actions(action=..., wait_seconds=100) until it ends.
6. Report each layer as done or failed. For a failure, read the logs of the failed components (ifran_get_logs) and
   quote the lines that say why.
"""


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
        resources=[
            Resource("ifran://deployment", tools.deployment),
            Resource("ifran://guide/networks", tools.guide, mime_type="text/markdown"),
        ],
        prompts=[] if read_only else [Prompt(new_network, "Bring up a new network")],
        instructions=INSTRUCTIONS,
        read_only=read_only,
        max_calls_per_minute=max_calls_per_minute,
    )


def main(argv: list[str] | None = None) -> None:
    """``ifran-mcp``: serve a deployment to an AI agent over stdio, or HTTP with ``--http``."""
    parser = argparse.ArgumentParser(
        prog="ifran-mcp",
        description="Serve an IFRAN deployment to an AI agent. Its files are in ~/.ifran-mcp, or the folder "
        "$IFRAN_MCP_FILES names, unless options name them.",
    )
    parser.add_argument("--metamodel", help="the metamodel file (YAML); may not exist yet (default: metamodel.yaml)")
    parser.add_argument(
        "--deployment-model",
        help="the deployment model file (YAML), updated after each action; when neither file exists, no network yet "
        "(default: deployment_model.yaml)",
    )
    parser.add_argument("--read-only", action="store_true", help="leave out the tools that act on the network")
    parser.add_argument(
        "--allow-commands", action="store_true", help="serve ifran_run_command, which runs any command on the machines"
    )
    add_options(parser)
    args = parser.parse_args(argv)
    if args.read_only and args.allow_commands:
        parser.error("--read-only and --allow-commands cannot be used together")
    tools = IfranTools.from_files(
        args.metamodel or in_files_folder("metamodel.yaml"),
        args.deployment_model or in_files_folder("deployment_model.yaml"),
    )
    start(build_server(tools, read_only=args.read_only, allow_commands=args.allow_commands), args)


if __name__ == "__main__":
    main()
