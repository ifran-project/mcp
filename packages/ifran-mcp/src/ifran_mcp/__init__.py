"""An MCP server, so AI agents can deploy and act on the network: ``ifran-mcp`` (with ``pip install "ifran[mcp]"``)."""

from ifran.mcp.server import build_server
from ifran.mcp.tools import IfranTools

__all__ = ["IfranTools", "build_server"]
