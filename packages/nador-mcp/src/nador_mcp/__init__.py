"""NADOR for AI agents: an MCP server whose tools read the metrics, logs, UEs, probes, handovers and experiment runs.

Needs the ``mcp`` extra: ``pip install nador-mcp``. It runs next to IFRAN's MCP server and is built with IFRAN's
parts (``ifran_mcp``). See the guide page "MCP server".
"""

from ifran_mcp.serving import RunningServer, serve
from nador_mcp.server import build_server
from nador_mcp.tools import NadorTools

__all__ = ["NadorTools", "RunningServer", "build_server", "serve"]
