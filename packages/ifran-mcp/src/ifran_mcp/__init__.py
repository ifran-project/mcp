"""IFRAN's MCP server, so AI agents can deploy and act on a 5G network.

- ``tools.py``: what each tool does; ``results.py``: what it returns; ``server.py``: the server and its command;
- ``networks.py``: checking a network before it exists; ``networks.md``: the guide the agent reads to write one;
- ``actions.py``, ``serving.py``: what NADOR's server shares (actions with handles, declarations, serving).
"""

from ifran_mcp.actions import ActionRunner
from ifran_mcp.server import build_server
from ifran_mcp.serving import CHANGES, READS, REMOVES, RUNS, Prompt, Resource, RunningServer, Tool, make_server, serve
from ifran_mcp.tools import IfranTools

__all__ = [
    "CHANGES",
    "READS",
    "REMOVES",
    "RUNS",
    "ActionRunner",
    "IfranTools",
    "Prompt",
    "Resource",
    "RunningServer",
    "Tool",
    "build_server",
    "make_server",
    "serve",
]
