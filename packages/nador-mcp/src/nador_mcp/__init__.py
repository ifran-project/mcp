"""An MCP server, so AI agents can monitor the network with NADOR: ``nador-mcp`` (with ``pip install nador-mcp``).

Its tools deploy NADOR's monitoring and read its metrics, logs, UEs, handovers and experiment runs. It runs next to
IFRAN's server, ``ifran-mcp``, and is built with its parts (``ifran_mcp.serving``, ``ifran_mcp.actions``).
"""

from ifran_mcp.serving import RunningServer, serve
from nador_mcp.server import build_server
from nador_mcp.tools import NadorTools

__all__ = ["NadorTools", "RunningServer", "build_server", "serve"]
