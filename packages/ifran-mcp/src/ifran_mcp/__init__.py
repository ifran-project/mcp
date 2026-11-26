"""An MCP server, so AI agents can deploy and act on the network: ``ifran-mcp`` (with ``pip install "ifran[mcp]"``)."""

from ifran.mcp.server import (
    CHANGES,
    READS,
    REMOVES,
    Extension,
    Resource,
    RunningServer,
    Tool,
    build_server,
    serve,
)
from ifran.mcp.tools import IfranTools

__all__ = [
    "CHANGES",
    "READS",
    "REMOVES",
    "Extension",
    "IfranTools",
    "Resource",
    "RunningServer",
    "Tool",
    "build_server",
    "serve",
]
