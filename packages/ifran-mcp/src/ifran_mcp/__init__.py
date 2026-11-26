"""An MCP server, so AI agents can deploy and act on the network: ``ifran-mcp`` (with ``pip install "ifran[mcp]"``).

- ``tools.py``: what each of IFRAN's tools does; ``results.py``: what they return;
- ``server.py``: IFRAN's server and the ``ifran-mcp`` command;
- ``actions.py`` and ``serving.py``: what any server built on IFRAN uses (actions with handles, tool declarations,
  the rate limit, serving on stdio or over HTTP), so NADOR's own server follows the same conventions.
"""

from ifran.mcp.actions import ActionRunner
from ifran.mcp.server import build_server
from ifran.mcp.serving import CHANGES, READS, REMOVES, RUNS, Resource, RunningServer, Tool, make_server, serve
from ifran.mcp.tools import IfranTools

__all__ = [
    "CHANGES",
    "READS",
    "REMOVES",
    "RUNS",
    "ActionRunner",
    "IfranTools",
    "Resource",
    "RunningServer",
    "Tool",
    "build_server",
    "make_server",
    "serve",
]
