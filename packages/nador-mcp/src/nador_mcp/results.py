"""What each tool of the NADOR MCP server returns.

Each tool returns one of these models. The MCP SDK turns the model into the tool's ``outputSchema`` (what the client
can expect) and the returned value into the result's ``structuredContent``, plus the same JSON as text.
"""

from typing import Any

from pydantic import BaseModel, Field

# --- metrics -------------------------------------------------------------------------------------------------------


class CatalogMetric(BaseModel):
    """A metric of the catalog."""

    name: str
    query: str = Field(description="The PromQL query behind the metric")


class MetricList(BaseModel):
    """The catalog metrics (list_metrics)."""

    count: int
    metrics: list[CatalogMetric]


class Series(BaseModel):
    """One time series of a metric."""

    labels: dict[str, str]
    points: list[tuple[float, float | None]] = Field(description="[unix time (s), value]; null for NaN or infinity")
    last: float | None = Field(description="The last value")


class MetricValues(BaseModel):
    """The values of a catalog metric over the last minutes (query_metric)."""

    metric: str
    query: str
    start: float = Field(description="Unix time (s)")
    end: float = Field(description="Unix time (s)")
    step_s: int = Field(description="Seconds between two points")
    series_total: int = Field(description="Series that matched, before max_series")
    truncated: bool = Field(description="More series matched than were returned")
    series: list[Series]


class ScrapeTargets(BaseModel):
    """Prometheus' scrape targets."""

    count: int
    unhealthy: list[dict[str, Any]] = Field(description="Targets that are not up, with their last error")


class MetricsCheck(BaseModel):
    """Which scrape targets fail and which metrics have data (check_metrics)."""

    minutes: int
    scrape_targets: ScrapeTargets
    metrics: dict[str, list[str]] = Field(description="Metric names by status: available, empty...")
    errors: dict[str, str] = Field(description="Metrics whose query failed, with the error")


# --- logs ----------------------------------------------------------------------------------------------------------


class LogLine(BaseModel):
    """One log line of a pod."""

    time_ns: int
    pod: str | None
    container: str | None
    line: str = Field(description="The log line, cut at 500 characters")


class LogLines(BaseModel):
    """The last log lines that matched (search_logs)."""

    selector: str = Field(description="The LogQL query that was run")
    dropped_lines_matching: list[str] = Field(description="Patterns of the lines left out (quiet_layers)")
    minutes: int
    truncated: bool = Field(description="More lines matched than were returned")
    lines: list[LogLine]


# --- UEs and probes ------------------------------------------------------------------------------------------------


class UeContext(BaseModel):
    """The UEs and their RNTIs (get_ue_context)."""

    inventory: dict[str, Any] = Field(description="The UE mapper's inventory: count and one row per UE")
    rntis: list[dict[str, str]] = Field(description="ran_ue_info series: the RNTI, cell and name of each UE")


class ProbeState(BaseModel):
    """A metric of the profile and whether it runs."""

    metric: str
    profile_path: str = Field(description="Where the metric is set in monitoring.yaml")
    running: bool
    switchable: bool = Field(description="Whether start_metric and stop_metric can switch it")


class ProbeStatus(BaseModel):
    """Each metric of the profile (get_probe_status)."""

    metrics: list[ProbeState]


class MetricState(BaseModel):
    """A metric after start_metric, stop_metric, deploy_metric or remove_metric."""

    metric: str
    deployed: bool
    running: bool


# --- traffic -------------------------------------------------------------------------------------------------------


class TrafficSetup(BaseModel):
    """An iperf3 setup, ready for run_traffic (setup_traffic)."""

    traffic: str = Field(description="Pass it to run_traffic")
    server: str
    ue_addresses: dict[str, str] = Field(description="Each client UE and its tunnel address")


class TrafficTest(BaseModel):
    """The result of an iperf3 test (run_traffic)."""

    test: str
    seconds: int
    saved: str | None = Field(description="The report file in the experiment run, if one was given")
    sent_mbps: float | None = None
    received_mbps: float | None = None
    retransmits: int | None = None
    error: str | None = Field(default=None, description="iperf3's error, if the test failed")


# --- handover ------------------------------------------------------------------------------------------------------


class HandoverWatchStarted(BaseModel):
    """A handover being watched, ready for get_handover_report (watch_handover)."""

    watch: str = Field(description="Pass it to get_handover_report")
    cucp: str
    source: str
    target: str


class HandoverStep(BaseModel):
    """One step of the handover."""

    step: str
    title: str
    ok: bool | None = Field(description="Proved by a log line (true), disproved (false) or not seen (null)")
    detail: str
    evidence: str = Field(description="The log line that proves the step")


class HandoverResult(BaseModel):
    """The step-by-step report of a handover (get_handover_report)."""

    implementation: str
    ue: str
    source: str
    target: str
    success: bool
    diagnosis: str = Field(description="Why the first missing step failed")
    steps: list[HandoverStep]
    aftermath: list[str]
    rntis: dict[str, str]
    ue_location: dict[str, str]
    restarts: dict[str, int] = Field(description="RAN containers that restarted during the handover")


# --- experiments ---------------------------------------------------------------------------------------------------


class ExperimentStarted(BaseModel):
    """An experiment being recorded (start_experiment)."""

    experiment: str = Field(description="Pass it to start_section, end_section, run_traffic and finish_experiment")
    directory: str


class Section(BaseModel):
    """The start or end of a section of an experiment (start_section, end_section)."""

    experiment: str
    section: str
    time: float = Field(description="Unix time (s) of the start or end")


class RunEntry(BaseModel):
    """An experiment run of the runs folder."""

    run: str
    name: str | None
    status: str | None
    warnings: int = Field(description="Number of warnings: read_run gives them")


class RunList(BaseModel):
    """The experiment runs (list_runs)."""

    runs: list[RunEntry]


class Run(BaseModel):
    """An experiment run (read_run, finish_experiment)."""

    run: str
    status: str | None
    warnings: list[str] = Field(
        description="Caveats about the collected data that did not fail the run, such as an OAI pod with several "
        "cells (its L1 metrics are not per cell): take them into account before concluding"
    )
    metadata: dict[str, Any] = Field(description="experiment_metadata.json: timeline, collection errors...")
    timeline: list[str]
    iperf: list[str] = Field(description="One line per iperf3 report of the run")
    files: list[str]


# --- what the RAN needs ----------------------------------------------------------------------------------------


class RanSettings(BaseModel):
    """The RAN settings the profile needs, for IFRAN's configure (get_ran_settings)."""

    metrics: list[str] = Field(description="The metrics of the profile that need RAN settings (ran_kpis, csi)")
    satisfied: bool = Field(description="True when IFRAN's deployment model already has every setting")
    components: dict[str, dict[str, Any]] = Field(
        description="For each RAN component, the deployment-model fields to set: pass them to IFRAN's configure "
        "(layer ran), then deploy the RAN with IFRAN"
    )
    problems: list[str] = Field(description="What only you can fix, such as OCUDU log settings, or the RAN order")
