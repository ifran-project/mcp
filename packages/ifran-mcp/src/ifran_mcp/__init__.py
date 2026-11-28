"""An MCP server, so AI agents can deploy and act on the network: ``ifran-mcp`` (with ``pip install ifran-mcp``).

- ``tools.py``: what each of IFRAN's tools does; ``results.py``: what they return;
- ``networks.py``: checking a network an agent writes, before it exists; ``networks.md``: the guide it reads;
- ``server.py``: IFRAN's server and the ``ifran-mcp`` command;
- ``actions.py`` and ``serving.py``: what any server built on IFRAN uses (actions with handles, tool and prompt
  declarations, the rate limit, serving on stdio or over HTTP), so NADOR's own server follows the same conventions.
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
