"""What each tool of the NADOR MCP server returns.

Each tool returns one of these models. The MCP SDK turns the model into the tool's ``outputSchema`` (what the client
can expect) and the returned value into the result's ``structuredContent``, plus the same JSON as text.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

# --- metrics ---------------------------------------------------------------------------------------------------------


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


class ProbeState(BaseModel):
    """A metric of the profile and whether it runs."""

    metric: str
    profile_path: str = Field(description="Where the metric is set in monitoring.yaml")
    running: bool
    switchable: bool = Field(description="Whether nador_set_metric can stop and start it without reinstalling it")


class Monitoring(BaseModel):
    """What is monitored and what can be read (get_monitoring)."""

    profile: list[ProbeState] = Field(description="Each metric of the profile")
    catalog: list[str] = Field(description="Catalog metrics, for nador_query_metric, whose name has the text asked")
    catalog_total: int = Field(description="Catalog metrics in all")
    next: str | None = Field(default=None, description="With no monitoring deployed yet, how to deploy it")


class MonitoringCheck(BaseModel):
    """Whether the monitoring works (check_monitoring)."""

    minutes: int
    scrape_targets: ScrapeTargets
    catalog: dict[str, list[str]] = Field(description="Catalog metrics checked, by status: available, empty...")
    errors: dict[str, str] = Field(description="Catalog metrics whose query failed, with the error")


# --- logs ------------------------------------------------------------------------------------------------------------


class LogLine(BaseModel):
    """One log line of a pod."""

    time_ns: int
    pod: str | None
    container: str | None
    line: str = Field(description="The log line, cut at 500 characters")


class LogLines(BaseModel):
    """The last log lines that matched (search_logs)."""

    query: str = Field(description="The LogQL query that was run")
    dropped_lines_matching: list[str] = Field(description="Patterns of the lines left out (quiet_layers)")
    minutes: int
    lines: list[LogLine]
    next_cursor: str | None = Field(description="Pass it as cursor for the older lines; None when there are no more")


# --- UEs -------------------------------------------------------------------------------------------------------------


class UeContext(BaseModel):
    """The UEs and their RNTIs (get_ue_context)."""

    inventory: dict[str, Any] = Field(description="The UE mapper's inventory: count and one row per UE")
    rntis: list[dict[str, str]] = Field(description="ran_ue_info series: the RNTI, cell and name of each UE")


# --- deploying the monitoring ----------------------------------------------------------------------------------------


class ProfileCheck(BaseModel):
    """Whether a monitoring profile can be deployed on the network, and what it would deploy."""

    ok: bool = Field(description="True when there is no problem: nador_deploy_monitoring accepts it")
    problems: list[str] = Field(description="What NADOR would refuse or fail on, each with where it is")
    warnings: list[str] = Field(description="What may work but deserves a look")
    metrics: list[str] = Field(description="The metrics it turns on")
    targets: list[str] = Field(description="The network functions it watches: component (role, or scraped)")


class RanSettings(BaseModel):
    """The RAN settings a metric needs, for IFRAN's configure (get_ran_settings)."""

    metric: str
    satisfied: bool = Field(description="True when IFRAN's deployment model already has every setting")
    ifran_configure: dict[str, Any] | None = Field(
        description="The arguments to pass to ifran_configure before IFRAN deploys the RAN; None when none are needed"
    )
    steps: str | None = Field(
        default=None, description="The calls to make, in order, when settings are needed; None when none are"
    )
    problems: list[str] = Field(description="What only you can fix, such as OCUDU log settings, or the RAN order")
    warnings: list[str] = Field(description="What may leave the metric without data")


# --- traffic ---------------------------------------------------------------------------------------------------------


class TrafficTest(BaseModel):
    """The result of one iperf3 test (run_traffic)."""

    test: str
    seconds: int
    options: str = Field(description="The iperf3 options it ran with, besides those of every test")
    address: str = Field(description="The UE's tunnel address the test ran from")
    saved: str | None = Field(description="The report file in the experiment run, if one was given")
    ended_section: str | None = Field(
        default=None, description="The marked section this test ended, so that its own section does not overlap it"
    )
    sent_mbps: float | None = None
    received_mbps: float | None = None
    retransmits: int | None = Field(default=None, description="TCP only")
    lost_percent: float | None = Field(default=None, description="UDP only")
    jitter_ms: float | None = Field(default=None, description="UDP only")
    error: str | None = Field(default=None, description="iperf3's error, if the test failed")


class TrafficRun(BaseModel):
    """The iperf3 tests of one nador_run_traffic call."""

    tests: list[TrafficTest] = Field(description="Each test's result, in the order they ran; empty while they run")
    action: str | None = Field(
        default=None,
        description="When the tests run in the background (over 60 s in all): the handle to pass to "
        "nador_get_actions(action=..., wait_seconds=100), whose output gives each test's throughput",
    )
    planned: list[str] = Field(default_factory=list, description="The tests running in the background, in order")


# --- handover --------------------------------------------------------------------------------------------------------


class HandoverWatchStarted(BaseModel):
    """A handover being watched, ready for get_handover_report (watch_handover)."""

    watch: str = Field(description="Pass it to nador_get_handover_report")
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


# --- experiments -----------------------------------------------------------------------------------------------------


class ExperimentStarted(BaseModel):
    """An experiment being recorded (start_experiment)."""

    experiment: str = Field(description="Pass it to nador_run_traffic, nador_mark_section and nador_finish_experiment")
    directory: str


class Section(BaseModel):
    """A mark in an experiment (mark_section)."""

    experiment: str
    started: str | None = Field(description="The section that starts here")
    ended: str | None = Field(description="The section that ends here")
    time: float = Field(description="Unix time (s) of the mark")


class RunEntry(BaseModel):
    """An experiment run of the runs folder."""

    run: str
    name: str | None
    status: str | None
    warnings: int = Field(description="Number of warnings: nador_read_run gives them")


class RunList(BaseModel):
    """The experiment runs (list_runs)."""

    runs: list[RunEntry]
    next_cursor: str | None = Field(description="Pass it as cursor for older runs; None at the end")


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


# --- run analysis ----------------------------------------------------------------------------------------------------


class SeriesAbout(BaseModel):
    """What a series of a run is: its query, unit and meaning (from NADOR's metric registry)."""

    series: str = Field(description='The series, as PromQL writes it: ue_dl_brate{pci="1",rnti="4601"}')
    query_name: str
    query: str = Field(description="The PromQL the run recorded it with")
    unit: str | None
    meaning: str | None
    better: Literal["higher", "lower"] | None = Field(description="Which way is better, from the registry: information")
    compared: str = Field(description="values, or increase per second for a running total")


class RunShift(BaseModel):
    """A series changing level, starting or stopping during a run: the evidence of one finding."""

    about: SeriesAbout
    kind: Literal["shift", "starts", "stops"]
    offset: float = Field(description="Seconds from the run's first section")
    before: float | None = Field(description="Median of the samples before; None when it starts")
    after: float | None = Field(description="Median of the samples after; None when it stops")
    samples_before: int
    samples_after: int
    noise: float | None = Field(
        description="The change in the series' noise (from sample to sample or around its levels, the larger): how "
        "much it stands out of how the series moves anyway, which is how shifts rank"
    )
    share: float = Field(description="The change as a share of the query's scale")


class RunShifts(BaseModel):
    """Where the series of a run change (find_shifts)."""

    run: str
    counts: dict[str, int] = Field(description="Findings of each kind: shift, starts, stops")
    shifts: list[RunShift] = Field(
        description="A page of the findings of the kind asked, those that stand out most first: the 5G and probe "
        "metrics before the platform's, and one change seen in several series of a metric once"
    )
    next_cursor: str | None = Field(description="Pass it as cursor for the next page; None at the end")


class WindowSummary(BaseModel):
    """A series' values in one window of a run."""

    window: str
    samples: int
    minimum: float | None
    maximum: float | None
    mean: float | None
    median: float | None
    p5: float | None
    p95: float | None
    stdev: float | None
    first: float | None
    last: float | None
    slope: float | None = Field(description="Trend, per second (least squares)")
    gaps: int = Field(description="Intervals more than 3 times the series' usual interval")


class SeriesSummary(BaseModel):
    """One series of a run, over a window."""

    about: SeriesAbout
    summary: WindowSummary


class RunSummaries(BaseModel):
    """Series of a run over one window (summarize)."""

    run: str
    summaries: list[SeriesSummary]
    next_cursor: str | None = Field(description="Pass it as cursor for the next page; None at the end")


class WindowDifference(BaseModel):
    """One series in two windows, and how much their medians differ."""

    about: SeriesAbout
    a: WindowSummary
    b: WindowSummary
    change: float | None = Field(description="Median of b minus median of a; None if one has no samples")
    noise: float | None = Field(description="The change in sample-to-sample noise of the series")
    share: float = Field(description="The change as a share of the query's scale: how differences rank")


class RunDifferences(BaseModel):
    """Series of a run in two windows, most different first (compare_windows)."""

    run: str
    differences: list[WindowDifference]
    next_cursor: str | None = Field(description="Pass it as cursor for the next page; None at the end")


class RunEvent(BaseModel):
    """Something that happened during a run."""

    offset: float = Field(description="Seconds from the run's first section")
    kind: Literal["section", "ue", "logs", "shift"]
    what: str
    evidence: str


class RunTimeline(BaseModel):
    """A run's events in time order (get_timeline, get_around)."""

    run: str
    events: list[RunEvent]
    next_cursor: str | None = Field(description="Pass it as cursor for the next page; None at the end")
