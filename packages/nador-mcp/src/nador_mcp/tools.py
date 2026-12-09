"""NADOR's tools: each public method of ``NadorTools`` is one tool (CONTRIBUTING.md says how to read one).

``NadorTools`` gathers one module per concern (metrics and logs, monitoring, traffic, handover, experiments, run
analysis) on the state they share (``base.py``). NADOR never changes the network: it reads IFRAN's deployment model
file again whenever IFRAN's server saves it, and when a metric needs settings in the RAN, ``set_metric`` refuses it with
the exact settings to pass to ``ifran_configure``.
"""

from nador_mcp.experiments import ExperimentTools
from nador_mcp.handover import HandoverTools
from nador_mcp.metrics import MetricTools
from nador_mcp.monitoring import MonitoringTools
from nador_mcp.run_analysis import AnalysisTools
from nador_mcp.traffic import TrafficTools


class NadorTools(MetricTools, MonitoringTools, TrafficTools, HandoverTools, ExperimentTools, AnalysisTools):
    """The tools of the NADOR MCP server, on one deployment (see ``NadorBase`` for its options)."""
