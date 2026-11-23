"""NADOR for AI agents: an MCP server whose tools read the metrics, logs, UEs, probes, handovers and experiment runs.

Needs the ``mcp`` extra: ``pip install "nador[mcp]"``. See the guide page "MCP server".
"""

from nador.mcp.server import RunningServer, build_server, serve
from nador.mcp.tools import NadorTools

__all__ = ["NadorTools", "RunningServer", "build_server", "serve"]
