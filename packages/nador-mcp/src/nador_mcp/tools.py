"""What the NADOR MCP server does, without the protocol: each method is one tool and returns plain JSON data.

Every answer is bounded (time window, number of series, lines and points), so an agent cannot overload Prometheus
or Loki or flood its own context, and carries what it was computed from (query, selector, time range).
"""

import asyncio
import functools
import inspect
import json
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ifran.deployment import ProvisioningManagement, RANManagement, UEManagement
from ifran.deployment.base import BaseManagement
from ifran.models.deployment import DeploymentModel
from ifran.utils.utils import ReferenceNotFoundError

from nador.artifacts import ExperimentRun, iperf_summary
from nador.artifacts.loki_export import log_query, query_logs, ran_log_filter
from nador.artifacts.metrics_check_cli import check_targets, summarize_query
from nador.artifacts.prometheus_export import http_json, load_queries, query_range
from nador.artifacts.ssh_tunnel import loki_connection, prometheus_connection
from nador.artifacts.timeline import safe_name
from nador.artifacts.ue_sampler import inventory_record
from nador.config import CONTROLLER_METRICS, METRIC_GROUPS, metric_path
from nador.deployment import MonitoringManagement
from nador.handover import HandoverReport, HandoverWatch
from nador.probes import HOST_PROBES
from nador.traffic import Iperf

KUBECONFIG = "/etc/kubernetes/admin.conf"
MAX_MINUTES = 60
MAX_POINTS = 120
MAX_SERIES = 50
MAX_LOG_LINES = 500
MAX_LINE_CHARS = 500
MAX_UES = 500
MAX_TRAFFIC_SECONDS = 120


class ToolFailure(Exception):
    """An expected failure, explained to the agent (unknown metric, no run started, unreachable backend...)."""


def _changes(method: Callable[..., Any]) -> Callable[..., Any]:
    """A tool that changes something: each call is recorded (``NadorTools.changes``), even when it fails."""

    @functools.wraps(method)
    async def tool(self: "NadorTools", *args: Any, **kwargs: Any) -> Any:
        bound = inspect.signature(method).bind(self, *args, **kwargs)
        bound.apply_defaults()
        arguments = {name: value for name, value in bound.arguments.items() if name != "self"}
        metric = arguments.get("metric")
        change: dict[str, Any] = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "tool": method.__name__}
        change |= {"arguments": arguments}
        if metric is not None:
            change["before"] = self._metric_state(metric)
        try:
            result = method(self, *args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except Exception as error:
            self._record(change | {"error": str(error)})
            raise
        if metric is not None:
            change["after"] = self._metric_state(metric)
        self._record(change | {"result": result})
        return result

    return tool


def _bounded(value: int, low: int, high: int, name: str) -> int:
    if not low <= value <= high:
        raise ToolFailure(f"{name} must be between {low} and {high}")
    return value


def _number(value: str) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None


def _quote(value: str) -> str:
    """A LogQL string literal."""
    return json.dumps(value)


class NadorTools:
    """The tools of the NADOR MCP server, on one deployment.

    ``monitoring`` is the deployed monitoring (``MonitoringManagement.from_yaml_files``). Prometheus and Loki are
    reached through SSH tunnels to the Kubernetes control node, or directly at ``prometheus_url`` and ``loki_url``.
    Experiment runs are written and read under ``runs``, with ``run_options`` (``RunOptions`` fields).
    """

    def __init__(
        self,
        monitoring: MonitoringManagement,
        *,
        runs: str | Path = "results",
        prometheus_url: str | None = None,
        loki_url: str | None = None,
        run_options: dict[str, Any] | None = None,
    ) -> None:
        self.monitoring = monitoring
        self.run_options = run_options or {}
        self.runs = Path(runs)
        self.prometheus_url = prometheus_url
        self.loki_url = loki_url
        self.catalog = {query["name"]: query["query"] for query in load_queries(None)}
        self._run: ExperimentRun | None = None
        self._section: tuple[str, AbstractContextManager[None]] | None = None
        self._watch: HandoverWatch | None = None
        self._iperf: Iperf | None = None
        self._tests = 0
        self.changes: list[dict[str, Any]] = []
        self.changes_file = self.runs / "nador_changes.jsonl"

    # --- context ----------------------------------------------------------------------------------------------------

    def profile(self) -> dict[str, Any]:
        """The monitoring profile as deployed: metrics, targets, images (no chart values)."""
        return self.monitoring.deployment_model.monitoring.model_dump(mode="json", exclude={"components"})

    def network(self) -> dict[str, Any]:
        """The 5G network NADOR monitors: core and RAN components, nodes and UEs (no credentials or tokens)."""
        model = self.monitoring.deployment_model

        def components(group: Any) -> dict[str, dict[str, Any]]:
            return {
                name: {
                    "type": str(component.type),
                    "implementation": str(component.implementation),
                    "namespace": component.namespace,
                    "node": component.node_name,
                    "installed": component.is_installed,
                }
                for name, component in group.components.items()
            }

        return {
            "nodes": sorted(model.nodes),
            "kubernetes_control_node": model.params.k8s.master_node,
            "core": components(model.core),
            "ran": components(model.ran),
            "ues": sorted(self.monitoring.metamodel.ues),
        }

    def list_changes(self, limit: int = 50) -> dict[str, Any]:
        """What the tools changed since the server started, newest last, with each outcome.

        Starts, stops, deployments and removals of metrics (with the metric's state before and after), iperf3 tests
        and experiment runs.
        """
        limit = _bounded(limit, 1, 1000, "limit")
        return {"count": len(self.changes), "file": str(self.changes_file), "changes": self.changes[-limit:]}

    def _metric_state(self, metric: Any) -> dict[str, Any] | None:
        """A metric of the profile: deployed, running and its options."""
        metrics = self.monitoring.deployment_model.monitoring.metrics
        if not isinstance(metric, str) or metric not in type(metrics).model_fields:
            return None
        options = metrics.get(metric)
        return {
            "deployed": options is not None,
            "running": metrics.running(metric),
            "options": options.model_dump(mode="json") if options is not None else None,
        }

    def _record(self, change: dict[str, Any]) -> None:
        """Keep a change in memory and append it to nador_changes.jsonl in the runs folder."""
        self.changes.append(change)
        self.changes_file.parent.mkdir(parents=True, exist_ok=True)
        with self.changes_file.open("a") as log:
            log.write(json.dumps(change, default=str) + "\n")

    # --- metrics ----------------------------------------------------------------------------------------------------

    def list_metrics(self, contains: str = "") -> dict[str, Any]:
        """The metrics ``query_metric`` can read, with their PromQL; ``contains`` filters their names."""
        names = [name for name in self.catalog if contains.lower() in name.lower()]
        return {"count": len(names), "metrics": [{"name": name, "query": self.catalog[name]} for name in names]}

    async def query_metric(
        self, name: str, minutes: int = 5, labels: dict[str, str] | None = None, max_series: int = 20
    ) -> dict[str, Any]:
        """The last ``minutes`` of a catalog metric, at most 120 points per series; ``labels`` keeps matching series."""
        if name not in self.catalog:
            raise ToolFailure(f"Unknown metric {name!r}: list_metrics gives the metric names")
        minutes = _bounded(minutes, 1, MAX_MINUTES, "minutes")
        max_series = _bounded(max_series, 1, MAX_SERIES, "max_series")
        end = time.time()
        start = end - minutes * 60
        step = max(1, minutes * 60 // MAX_POINTS)
        query = self.catalog[name]
        async with self._prometheus() as url:
            payload = await _get(query_range, url, query, start, end, f"{step}s")
        if payload.get("status") != "success":
            raise ToolFailure(f"Prometheus: {payload.get('error', payload)}")
        wanted = labels or {}
        series = [
            item for item in payload["data"]["result"] if all(item["metric"].get(k) == v for k, v in wanted.items())
        ]
        return {
            "metric": name,
            "query": query,
            "start": start,
            "end": end,
            "step_s": step,
            "series_total": len(series),
            "truncated": len(series) > max_series,
            "series": [
                {
                    "labels": item["metric"],
                    "points": [[float(t), _number(v)] for t, v in item["values"]],
                    "last": _number(item["values"][-1][1]) if item["values"] else None,
                }
                for item in series[:max_series]
            ],
        }

    async def check_metrics(self, names: list[str] | None = None, minutes: int = 5) -> dict[str, Any]:
        """Scrape targets that fail, and which catalog metrics (``names``, else all) have data in the last minutes."""
        minutes = _bounded(minutes, 1, MAX_MINUTES, "minutes")
        unknown = sorted(set(names or []) - self.catalog.keys())
        if unknown:
            raise ToolFailure(f"Unknown metrics: {unknown}")
        end = time.time()
        start = end - minutes * 60
        status: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        async with self._prometheus() as url:
            targets = await _get(check_targets, url)
            for name in names or list(self.catalog):
                try:
                    payload = await _get(query_range, url, self.catalog[name], start, end, "15s")
                except ToolFailure as error:
                    errors[name] = str(error)
                    continue
                summary = summarize_query(payload)
                if summary["status"] == "error":
                    errors[name] = summary["error"]
                else:
                    status.setdefault(summary["status"], []).append(name)
        unhealthy = [target for target in targets["targets"] if target["health"] != "up"]
        return {
            "minutes": minutes,
            "scrape_targets": {"count": targets["count"], "unhealthy": unhealthy},
            "metrics": status,
            "errors": errors,
        }

    async def search_logs(
        self,
        *,
        namespace: str | None = None,
        pod: str | None = None,
        container: str | None = None,
        contains: str | None = None,
        quiet_layers: list[str] | None = None,
        keep_from: str = "warning",
        minutes: int = 10,
        limit: int = 100,
    ) -> dict[str, Any]:
        """The last ``limit`` log lines of the pods (``pod`` is a name prefix) that contain a text, oldest first.

        ``quiet_layers`` leaves out the gNB/CU/DU log lines of these layers (PHY, MAC, RLC, RRC, NGAP, F1AP...,
        in OCUDU and OAI logs) below ``keep_from`` (info, warning, error, or none: the whole layer), as the
        ``loki_drop`` of an experiment run does; other lines are untouched. Use it to see past chatty layers
        (OCUDU's PHY at info writes a line per slot).
        """
        minutes = _bounded(minutes, 1, MAX_MINUTES, "minutes")
        limit = _bounded(limit, 1, MAX_LOG_LINES, "limit")
        matchers = [f"namespace={_quote(namespace)}" if namespace else 'namespace=~".+"']
        if pod:
            matchers.append(f"pod=~{_quote(re.escape(pod) + '.*')}")
        if container:
            matchers.append(f"container={_quote(container)}")
        try:
            dropped = ran_log_filter(quiet_layers, keep_from) if quiet_layers else []
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        selector = log_query("{" + ", ".join(matchers) + "}" + (f" |= {_quote(contains)}" if contains else ""), dropped)
        end_ns = time.time_ns()
        start_ns = end_ns - minutes * 60 * 1_000_000_000
        async with self._loki() as url:
            try:
                records = await asyncio.to_thread(
                    functools.partial(query_logs, direction="backward"), url, selector, start_ns, end_ns, limit
                )
            except (OSError, ValueError, RuntimeError) as error:
                raise ToolFailure(f"Loki: {error}") from error
        return {
            "selector": selector,
            "dropped_lines_matching": dropped,
            "minutes": minutes,
            "truncated": len(records) >= limit,
            "lines": [
                {
                    "time_ns": int(record["timestamp_ns"]),
                    "pod": record["labels"].get("pod"),
                    "container": record["labels"].get("container"),
                    "line": record["line"][:MAX_LINE_CHARS],
                }
                for record in records
            ],
        }

    # --- UEs --------------------------------------------------------------------------------------------------------

    async def ue_context(self, limit: int = 100) -> dict[str, Any]:
        """The UEs the UE mapper knows (IMSI, IP, slice, tunnels...) and the RNTI of each in the RAN."""
        limit = _bounded(limit, 1, MAX_UES, "limit")
        model = self.monitoring.deployment_model
        if not model.monitoring.needs_session_stack:
            raise ToolFailure("The UE mapper is not deployed: turn on a session metric (rtt, throughput...)")
        path = (
            f"/api/v1/namespaces/{model.monitoring.namespace}/services/http:ue-mapper-api:8080/proxy/"
            f"inventory/ues?limit={limit}"
        )
        inventory = inventory_record(json.loads(await self._kubectl("get", "--raw", path)), limit)
        rntis = []
        if model.monitoring.metrics.ran_kpis or model.monitoring.metrics.csi:
            async with self._prometheus() as url:
                payload = await _get(http_json, f"{url.rstrip('/')}/api/v1/query", {"query": "ran_ue_info"})
            rntis = [item["metric"] for item in payload.get("data", {}).get("result", [])]
        return inventory | {"rntis": rntis}

    # --- probes -----------------------------------------------------------------------------------------------------

    def probe_status(self) -> dict[str, Any]:
        """Each metric of the profile: deployed, running, and whether start_metric/stop_metric can switch it."""
        metrics = self.monitoring.deployment_model.monitoring.metrics
        return {
            "metrics": [
                {
                    "metric": name,
                    "profile_path": metric_path(name),
                    "running": metrics.running(name),
                    "switchable": name in CONTROLLER_METRICS or name in HOST_PROBES,
                }
                for names in METRIC_GROUPS.values()
                for name in names
                if metrics.available(name)
            ]
        }

    @_changes
    async def start_metric(
        self, metric: str, imsis: list[str] | None = None, slices: list[str] | None = None, at: list[str] | None = None
    ) -> dict[str, Any]:
        """Start a deployed probe metric, or change its scope (UEs, slices, gNB/UPF), without reinstalling."""
        try:
            await self.monitoring.start(metric, imsis=imsis, slices=slices, at=at, quiet=True)
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        return {"metric": metric, "running": True}

    @_changes
    async def stop_metric(self, metric: str) -> dict[str, Any]:
        """Stop a deployed probe metric; start_metric resumes it."""
        try:
            await self.monitoring.stop(metric, quiet=True)
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        return {"metric": metric, "running": False}

    @_changes
    async def deploy_metric(self, metric: str, options: dict[str, Any] | bool = True) -> dict[str, Any]:
        """Deploy a metric on the running monitoring, or redeploy it with new options (reinstalls its releases).

        ``options`` are written as in monitoring.yaml: every option of the metric, or true for one without options.
        """
        try:
            await self.monitoring.deploy_probe(metric, options, quiet=True)
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        return {"metric": metric, "profile_path": metric_path(metric), "deployed": True}

    @_changes
    async def remove_metric(self, metric: str) -> dict[str, Any]:
        """Undeploy a metric, uninstalling the releases nothing else needs; its data stops."""
        try:
            await self.monitoring.remove_probe(metric, quiet=True)
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        return {"metric": metric, "deployed": False}

    # --- traffic ----------------------------------------------------------------------------------------------------

    @_changes
    async def setup_traffic(
        self, server: str, interface: str, clients: list[str], physical_ues: bool = False
    ) -> dict[str, Any]:
        """Prepare iperf3 between UEs (``clients``) and a server node: install it, find each UE's tunnel address.

        ``clients`` are UE containers, or UE machines reached over SSH with ``physical_ues``; ``interface`` is their
        tunnel interface (oaitun_ue1, tun_srsue...).
        """
        base = self._ifran()
        try:
            manager = ProvisioningManagement(preceding=base) if physical_ues else UEManagement(preceding=base)
            self._iperf = await Iperf.setup(manager, server=server, interface=interface, clients=clients)
        except (ValueError, RuntimeError, ReferenceNotFoundError) as error:
            raise ToolFailure(str(error)) from error
        return {"server": server, "ue_addresses": self._iperf.ue_ips}

    @_changes
    async def run_traffic(
        self, client: str, direction: Literal["uplink", "downlink"], seconds: int = 10
    ) -> dict[str, Any]:
        """Run an iperf3 test from a UE (uplink or downlink) and return its throughput; saved in the recording run."""
        if self._iperf is None:
            raise ToolFailure("Call setup_traffic first")
        if client not in self._iperf.ue_ips:
            raise ToolFailure(f"Unknown client {client!r}: {sorted(self._iperf.ue_ips)}")
        seconds = _bounded(seconds, 1, MAX_TRAFFIC_SECONDS, "seconds")
        report = await self._iperf.run(client, direction, seconds)
        self._tests += 1
        name = f"{client}_{direction}_{self._tests}"
        saved = None
        if self._run is not None:
            saved = str(self._run.save_json(f"{name}.json", report))
        return {"test": name, "seconds": seconds, "saved": saved} | _throughput(report)

    # --- handover ---------------------------------------------------------------------------------------------------

    async def watch_handover(self, source: str, target: str, cucp: str = "cucp") -> dict[str, Any]:
        """Note the RAN containers before an F1 handover from ``source`` to ``target``; then trigger it."""
        try:
            self._watch = await HandoverWatch(
                RANManagement(preceding=self._ifran()), source=source, target=target, cucp=cucp
            ).start()
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        return {"watching": {"cucp": cucp, "source": source, "target": target}}

    async def handover_report(self, ue: str) -> dict[str, Any]:
        """Each step of the handover watched, proved or not by a log line, and the diagnosis of the first missing one.

        ``ue`` is the CU UE ID with OAI, the C-RNTI in the source cell (``0x4601``) with OCUDU.
        """
        if self._watch is None:
            raise ToolFailure("Call watch_handover before triggering the handover")
        identifier: int | str = int(ue) if self._watch.implementation == "oai" else ue
        return _report(await self._watch.report(identifier, quiet=True))

    # --- experiments ------------------------------------------------------------------------------------------------

    @_changes
    async def start_experiment(self, name: str) -> dict[str, Any]:
        """Start recording an experiment run: setup snapshot, UE context and, at the end, metrics and logs."""
        if self._run is not None:
            raise ToolFailure(f"The run {self._run.name!r} is still recording: finish_experiment first")
        directory = self.runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_name(name)}"
        run = ExperimentRun(directory, name=name, monitoring=self.monitoring, **self.run_options)
        await run.__aenter__()
        self._run = run
        return {"run": directory.name, "directory": str(directory)}

    @_changes
    def start_section(self, name: str) -> dict[str, Any]:
        """Mark the start of a named section (a test, a load level...) of the run."""
        run = self._active_run()
        if self._section is not None:
            raise ToolFailure(f"The section {self._section[0]!r} is open: end_section first")
        section = run.section(name)
        try:
            section.__enter__()
        except ValueError as error:
            raise ToolFailure(str(error)) from error
        self._section = (name, section)
        return {"section": name, "started": time.time()}

    @_changes
    def end_section(self) -> dict[str, Any]:
        """Mark the end of the open section."""
        return self._close_section()

    def _close_section(self) -> dict[str, Any]:
        if self._section is None:
            raise ToolFailure("No section is open")
        name, section = self._section
        section.__exit__(None, None, None)
        self._section = None
        return {"section": name, "ended": time.time()}

    @_changes
    async def finish_experiment(self) -> dict[str, Any]:
        """End the run and collect its evidence (metrics, logs, CSI...); return its summary."""
        run = self._active_run()
        if self._section is not None:
            self._close_section()
        self._run = None
        with suppress(RuntimeError):  # incomplete collection: recorded in the metadata returned below
            await run.__aexit__(None, None, None)
        return self.read_run(run.directory.name)

    def list_runs(self) -> dict[str, Any]:
        """The experiment runs under the runs folder, newest first."""
        runs = []
        for metadata in sorted(self.runs.glob("*/experiment_metadata.json"), reverse=True):
            data = json.loads(metadata.read_text())
            runs.append(
                {
                    "run": metadata.parent.name,
                    "name": data.get("name"),
                    "status": data.get("status"),
                    "warnings": len(data.get("warnings", [])),
                }
            )
        return {"runs": runs}

    def read_run(self, run: str) -> dict[str, Any]:
        """A run's outcome, warnings, timeline, collection errors, iperf results and files.

        ``warnings`` are caveats about the collected data that did not fail the run, such as an OAI gNB or DU pod
        that served several cells (its L1 metrics are then not per cell): take them into account before concluding.
        """
        directory = (self.runs / run).resolve()
        if directory.parent != self.runs.resolve() or not (directory / "experiment_metadata.json").is_file():
            raise ToolFailure(f"Unknown run {run!r}: list_runs gives the runs")
        metadata = json.loads((directory / "experiment_metadata.json").read_text())
        recap = directory / "timeline_recap.txt"
        iperf = iperf_summary(directory)
        return {
            "run": run,
            "warnings": metadata.get("warnings", []),
            "metadata": metadata,
            "timeline": recap.read_text().splitlines() if recap.is_file() else [],
            "iperf": [] if iperf.startswith("No iperf report") else iperf.splitlines(),
            "files": sorted(path.name + ("/" if path.is_dir() else "") for path in directory.iterdir()),
        }

    def _active_run(self) -> ExperimentRun:
        if self._run is None:
            raise ToolFailure("No experiment is recording: start_experiment first")
        return self._run

    # --- access -----------------------------------------------------------------------------------------------------

    @asynccontextmanager
    async def _prometheus(self) -> AsyncIterator[str]:
        """Prometheus' URL: given, or a tunnel open while the context is."""
        async with self._backend("Prometheus", self.prometheus_url, prometheus_connection) as url:
            yield url

    @asynccontextmanager
    async def _loki(self) -> AsyncIterator[str]:
        """Loki's URL: given, or a tunnel open while the context is."""
        if not self.monitoring.deployment_model.monitoring.metrics.log_groups and not self.loki_url:
            raise ToolFailure("No logs are collected: turn on ran.logs, core.logs or host.logs")
        async with self._backend("Loki", self.loki_url, loki_connection) as url:
            yield url

    @asynccontextmanager
    async def _backend(self, name: str, url: str | None, connection: Any) -> AsyncIterator[str]:
        if url:
            yield url
            return
        async with AsyncExitStack() as stack:
            try:
                opened = await stack.enter_async_context(connection(self.monitoring))
            except (RuntimeError, ValueError, TimeoutError) as error:
                raise ToolFailure(f"{name} is not reachable: {error}") from error
            yield opened

    def _ifran(self) -> BaseManagement:
        """The deployment as IFRAN's managers take it: without NADOR's monitoring part."""
        model = self.monitoring.deployment_model.model_dump(exclude={"monitoring"})
        return BaseManagement(
            metamodel=self.monitoring.metamodel, deployment_model=DeploymentModel.model_validate(model)
        )

    async def _kubectl(self, *args: str) -> str:
        master = self.monitoring.deployment_model.params.k8s.master_node
        if master is None:
            raise ToolFailure("The deployment has no Kubernetes control node")
        output = await ProvisioningManagement(preceding=self._ifran()).run_node_command(
            command=["kubectl", "--kubeconfig", KUBECONFIG, *args], nodes=[master], become=True, quiet=True
        )
        return str(output)


async def _get(function: Any, *args: Any) -> Any:
    """An HTTP read of Prometheus in a thread; a failure is explained, not a crash."""
    try:
        return await asyncio.to_thread(function, *args)
    except (OSError, ValueError) as error:
        raise ToolFailure(f"Prometheus: {error}") from error


def _throughput(report: dict[str, Any]) -> dict[str, Any]:
    """Sent and received throughput and retransmissions of an iperf3 report, or its error."""
    if "end" not in report:
        return {"error": report.get("error", "no iperf3 report")}
    sent, received = report["end"].get("sum_sent", {}), report["end"].get("sum_received", {})
    return {
        "sent_mbps": round(sent["bits_per_second"] / 1e6, 2) if "bits_per_second" in sent else None,
        "received_mbps": round(received["bits_per_second"] / 1e6, 2) if "bits_per_second" in received else None,
        "retransmits": sent.get("retransmits"),
    }


def _report(report: HandoverReport) -> dict[str, Any]:
    return {
        "implementation": report.implementation,
        "ue": report.ue,
        "source": report.source,
        "target": report.target,
        "success": report.success,
        "diagnosis": report.diagnosis,
        "steps": [
            {"step": step.key, "title": step.title, "ok": step.ok, "detail": step.detail, "evidence": step.evidence}
            for step in report.steps
        ],
        "aftermath": report.aftermath,
        "rntis": report.rntis,
        "ue_location": report.ue_location,
        "restarts": report.restarts,
    }
