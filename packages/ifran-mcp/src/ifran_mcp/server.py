"""IFRAN's MCP server: its instructions, tools, resources and prompt, and the ``ifran-mcp`` command."""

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
    add_common_options,
    make_server,
    run_server,
    shared_file_path,
)
from ifran_mcp.tools import IfranTools

INSTRUCTIONS = """\
IFRAN deploys a 5G network: it provisions the machines if needed, deploys a Kubernetes cluster on them, then the
core, the RIC, the RAN and the containerized UEs; COTS UEs (phones, modems) are configured, then connected.
The user says what they want, not how: work out the steps and their order yourself. ifran_get_status says what to do
next: read it first, and again after each action, and follow it. Ask the user only for what you cannot know (a choice
between two networks, a machine's name) and before a step that removes or reboots something.
ifran://deployment is the whole model, long: read it only for what the status lacks.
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
monitoring, deploy layer by layer rather than the network at once: ask which metrics first unless they said (some need
RAN settings), then provision, kubernetes, core, ran, NADOR's monitoring, and the UEs last, so it sees them attach.
A gNB or DU on an O-RAN 7.2 RU (Benetel) also goes layer by layer: ifran_prepare_fronthaul comes between the core and
the RAN, and reboots the RU, so ask the user first; ifran://examples/benetel is a whole network of this kind.
ifran_ping pings from the UEs. Any other command on the machines or in the pods needs ifran-mcp started with
--allow-commands, which serves ifran_run_command; without it, say so to the user rather than looking for another way.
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
        Tool(tools.prepare_fronthaul, "Prepare an O-RAN 7.2 RU and its machine", REMOVES),
        Tool(tools.unprovision, "Unprovision machines", REMOVES),
        Tool(tools.configure, "Configure components", CHANGES),
        Tool(tools.deploy, "Deploy the network or a layer", CHANGES),
        Tool(tools.remove, "Remove the network or a layer", REMOVES),
        Tool(tools.manage_ues, "Configure, connect or disconnect COTS UEs", CHANGES),
        Tool(tools.manage_subscribers, "Register or unregister subscribers", CHANGES),
        Tool(tools.ping, "Ping from UEs", CHANGES),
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
2. Write the metamodel and the deployment model for it. Keep IFRAN's defaults wherever I said nothing, except the RIC:
   leave it out unless I ask for one. Never ask me for a password: the guide says how to refer to one.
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
    """IFRAN's MCP server on ``tools``: read only, or with ifran_run_command, as asked."""
    return make_server(
        "ifran",
        tools=ifran_tools(tools, allow_commands=allow_commands),
        resources=[
            Resource("ifran://deployment", tools.deployment),
            Resource("ifran://guide/networks", tools.guide, mime_type="text/markdown"),
            Resource("ifran://examples/benetel", tools.benetel_example, mime_type="application/yaml"),
        ],
        prompts=[] if read_only else [Prompt(new_network, "Bring up a new network")],
        instructions=INSTRUCTIONS,
        read_only=read_only,
        max_calls_per_minute=max_calls_per_minute,
        sessions=tools.deployment_model_file.with_name("sessions"),
    )


def parse_options(argv: list[str] | None = None) -> argparse.Namespace:
    """The options of ``ifran-mcp``, read from ``argv`` or the command line."""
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
    add_common_options(parser)
    args = parser.parse_args(argv)
    if args.read_only and args.allow_commands:
        parser.error("--read-only and --allow-commands cannot be used together")
    return args


def server_for(args: argparse.Namespace) -> MCPServer:
    """The server that ``ifran-mcp`` serves with these options."""
    tools = IfranTools.from_files(
        args.metamodel or shared_file_path("metamodel.yaml"),
        args.deployment_model or shared_file_path("deployment_model.yaml"),
    )
    return build_server(tools, read_only=args.read_only, allow_commands=args.allow_commands)


def main(argv: list[str] | None = None) -> None:
    """Run ``ifran-mcp``: serve the network's files to an agent over stdio, or HTTP with ``--http``."""
    args = parse_options(argv)
    run_server(server_for(args), args)


if __name__ == "__main__":
    main()
