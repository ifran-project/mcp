"""Metrics, logs and UEs: reading them, and running or stopping what is monitored."""

import asyncio
import json
import math
import re
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal, get_args

from mcp.server.mcpserver.exceptions import ToolError
from nador.artifacts.loki_export import log_query, query_logs, ran_log_filter
from nador.artifacts.metrics_check_cli import check_targets, summarize_query
from nador.artifacts.prometheus_export import http_json, query_range
from nador.artifacts.ue_sampler import inventory_record
from nador.config import (
    CONTROLLER_METRICS,
    GROUP_OF,
    METRIC_GROUPS,
    Metrics,
    metric_path,
    profile_key,
    validate_deployment,
)
from nador.deployment import MonitoringManagement
from nador.probes import HOST_PROBES
from pydantic import Field

from ifran_mcp.results import Action
from ifran_mcp.serving import Cursor, log_lines, read_cursor
from nador_mcp import results
from nador_mcp.base import NO_MONITORING, NadorBase, charts_without_parser, peer_as_address, ran_changes_needed

MAX_POINTS = 120  # per series
MAX_LINE_CHARS = 500  # per log line
BLANK_LINE = r"^\s*$"  # dropped in Loki, so that a page's limit counts lines with text (OAI writes blank ones)

# The parameters these tools share, with their limits
Minutes = Annotated[int, Field(ge=1, le=60, description="How many minutes back, up to now")]
Metric = Annotated[str, Field(description="A metric of the profile, as nador_get_monitoring lists them (rtt...)")]
RAN_METRICS = ("ran_kpis", "csi")  # the metrics that need settings in the RAN, applied before it is deployed


class MetricTools(NadorBase):
    """Read metrics, logs and UEs; run, stop or remove metrics."""

    async def query_metric(
        self,
        name: Annotated[str, Field(description="A catalog metric, as nador_get_monitoring lists them")],
        minutes: Minutes = 5,
        labels: Annotated[dict[str, str] | None, Field(description="Keep the series with these labels")] = None,
        max_series: Annotated[int, Field(ge=1, le=50, description="At most this many series")] = 20,
    ) -> results.MetricValues:
        """Read the last minutes of a catalog metric, at most 120 points per series."""
        if name not in self.catalog:
            raise ToolError(f"Unknown metric {name!r}: nador_get_monitoring(contains=...) lists the catalog metrics")
        end = time.time()
        start = end - minutes * 60
        step = max(1, minutes * 60 // MAX_POINTS)
        query = self.catalog[name]
        async with self._prometheus() as url:
            payload = await _read_prometheus(query_range, url, query, start, end, f"{step}s")
        if payload.get("status") != "success":
            raise ToolError(f"Prometheus: {payload.get('error', payload)}")
        wanted = labels or {}
        matching = [
            item for item in payload["data"]["result"] if all(item["metric"].get(k) == v for k, v in wanted.items())
        ]
        series = [
            results.Series(
                labels=item["metric"],
                points=[(float(t), _finite_or_none(v)) for t, v in item["values"]],
                last=_finite_or_none(item["values"][-1][1]) if item["values"] else None,
            )
            for item in matching[:max_series]
        ]
        return results.MetricValues(
            metric=name,
            query=query,
            start=start,
            end=end,
            step_s=step,
            series_total=len(matching),
            truncated=len(matching) > max_series,
            series=series,
        )

    def get_monitoring(
        self, contains: Annotated[str, Field(description="Keep the catalog metrics whose name contains this")] = ""
    ) -> results.Monitoring:
        """What is monitored and what can be read, at once and without querying anything.

        The profile's metrics (what nador_set_metric switches): whether each runs and can be stopped and started
        without reinstalling. The catalog metrics: the names nador_query_metric reads. With no monitoring deployed yet,
        both are empty and next says how to deploy it.
        """
        if self._monitoring is None:
            return results.Monitoring(profile=[], catalog=[], catalog_total=0, next=NO_MONITORING)
        metrics = self.monitoring.deployment_model.monitoring.metrics
        profile = [
            results.ProbeState(
                metric=name,
                profile_path=metric_path(name),
                running=metrics.running(name),
                switchable=name in CONTROLLER_METRICS or name in HOST_PROBES,
            )
            for group in METRIC_GROUPS.values()
            for name in group
            if metrics.available(name)
        ]
        catalog = [name for name in self.catalog if contains.lower() in name.lower()]
        return results.Monitoring(profile=profile, catalog=catalog, catalog_total=len(self.catalog))

    async def check_monitoring(
        self,
        names: Annotated[
            list[str] | None,
            Field(description="Only these catalog metrics; all of them when not given, one Prometheus query each"),
        ] = None,
        minutes: Minutes = 5,
    ) -> results.MonitoringCheck:
        """Check that the monitoring works: the failing scrape targets, and which catalog metrics have data."""
        unknown = sorted(set(names or []) - self.catalog.keys())
        if unknown:
            raise ToolError(f"Unknown catalog metrics: {unknown}; nador_get_monitoring lists them")
        end = time.time()
        start = end - minutes * 60
        status: dict[str, list[str]] = {}
        errors: dict[str, str] = {}
        async with self._prometheus() as url:
            targets = await _read_prometheus(check_targets, url)
            for name in names or list(self.catalog):
                try:
                    payload = await _read_prometheus(query_range, url, self.catalog[name], start, end, "15s")
                except ToolError as error:
                    errors[name] = str(error)
                    continue
                summary = summarize_query(payload)
                if summary["status"] == "error":
                    errors[name] = summary["error"]
                else:
                    status.setdefault(summary["status"], []).append(name)
        unhealthy = [target for target in targets["targets"] if target["health"] != "up"]
        return results.MonitoringCheck(
            minutes=minutes,
            scrape_targets=results.ScrapeTargets(count=targets["count"], unhealthy=unhealthy),
            catalog=status,
            errors=errors,
        )

    async def search_logs(
        self,
        *,
        namespace: Annotated[str | None, Field(description="Kubernetes namespace (core, ran...)")] = None,
        pod: Annotated[str | None, Field(description="Beginning of the pod names")] = None,
        container: Annotated[str | None, Field(description="Container name")] = None,
        contains: Annotated[str | None, Field(description="Keep the lines that contain this text")] = None,
        quiet_layers: Annotated[
            list[str] | None,
            Field(description="gNB/CU/DU log layers to quiet (PHY, MAC, RLC, PDCP, RRC, NGAP, F1AP...)"),
        ] = None,
        keep_from: Annotated[
            Literal["info", "warning", "error", "none"],
            Field(description="Lowest level kept of the quiet layers; none leaves them out entirely"),
        ] = "warning",
        minutes: Minutes = 10,
        limit: Annotated[int, Field(ge=1, le=500, description="Lines in a page")] = 100,
        cursor: Cursor = None,
    ) -> results.LogLines:
        """Read the last log lines of the pods, oldest first; next_cursor gives the page of older lines.

        It searches Loki: across pods and containers, and back in time, even for pods that restarted since; terminal
        colors and blank lines are left out. For the current log of one component, without monitoring, IFRAN's
        ifran_get_logs reads it from Kubernetes.

        quiet_layers leaves out the gNB/CU/DU lines of these layers below keep_from, in OCUDU and OAI logs, as an
        experiment run's loki_drop does; use it to see past chatty layers (OCUDU's PHY at info writes a line per slot).
        """
        matchers = [f"namespace={_logql_string(namespace)}" if namespace else 'namespace=~".+"']
        if pod:
            matchers.append(f"pod=~{_logql_string(re.escape(pod) + '.*')}")
        if container:
            matchers.append(f"container={_logql_string(container)}")
        try:
            dropped = [BLANK_LINE, *(ran_log_filter(quiet_layers, keep_from) if quiet_layers else [])]
        except ValueError as error:
            raise ToolError(str(error)) from error
        streams = "{" + ", ".join(matchers) + "}"  # which pods and containers
        text_filter = f" |= {_logql_string(contains)}" if contains else ""
        query = log_query(streams + text_filter, dropped)
        now = time.time_ns()
        start_ns = now - minutes * 60 * 1_000_000_000
        end_ns = read_cursor(cursor) or now  # a cursor is the time of the oldest line read so far
        async with self._loki() as url:
            try:
                records = await asyncio.to_thread(query_logs, url, query, start_ns, end_ns, limit, direction="backward")
            except (OSError, ValueError, RuntimeError) as error:
                raise ToolError(f"Loki: {error}") from error
        lines = [
            results.LogLine(
                time_ns=int(record["timestamp_ns"]),
                pod=record["labels"].get("pod"),
                container=record["labels"].get("container"),
                line=line[:MAX_LINE_CHARS],
            )
            for record in records
            for line in log_lines(record["line"])
        ]
        oldest = min((int(record["timestamp_ns"]) for record in records), default=None)
        return results.LogLines(
            query=query,
            dropped_lines_matching=dropped,
            minutes=minutes,
            lines=lines,
            next_cursor=str(oldest) if len(records) >= limit else None,
        )

    async def get_ue_context(
        self, limit: Annotated[int, Field(ge=1, le=500, description="At most this many UEs")] = 100
    ) -> results.UeContext:
        """Get the UEs the UE mapper knows (IMSI, IP, slice, tunnels...) and the RNTI of each in the RAN."""
        model = self.monitoring.deployment_model
        if not model.monitoring.needs_session_stack:
            raise ToolError("The UE mapper is not deployed: set a session metric (rtt, throughput...) running first")
        path = (
            f"/api/v1/namespaces/{model.monitoring.namespace}/services/http:ue-mapper-api:8080/proxy/"
            f"inventory/ues?limit={limit}"
        )
        inventory = inventory_record(json.loads(await self._kubectl("get", "--raw", path)), limit)
        rntis = []
        if model.monitoring.metrics.ran_kpis or model.monitoring.metrics.csi:
            async with self._prometheus() as url:
                payload = await _read_prometheus(http_json, f"{url.rstrip('/')}/api/v1/query", {"query": "ran_ue_info"})
            rntis = [item["metric"] for item in payload.get("data", {}).get("result", [])]
        return results.UeContext(inventory=inventory, rntis=rntis)

    async def set_metric(
        self,
        metric: Metric,
        *,
        running: Annotated[bool, Field(description="false stops it; true deploys or starts it")] = True,
        options: Annotated[
            dict[str, Any] | bool | None,
            Field(
                description="Deploy (or redeploy) it with every option of the metric, as in monitoring.yaml; true for "
                "a metric without options. Not needed to start a deployed metric again"
            ),
        ] = None,
        imsis: Annotated[list[str] | None, Field(description="Only these UEs (IMSIs)")] = None,
        slices: Annotated[list[str] | None, Field(description="Only these slices (SST-SD)")] = None,
        at: Annotated[list[str] | None, Field(description="Only at these RAN or UPF components")] = None,
    ) -> Action:
        """Make a metric run, with this scope (UEs, slices, gNB/UPF), or stop it.

        A deployed metric is started, rescoped or stopped at once, without reinstalling it. A metric not deployed yet,
        or given options, is deployed in the background (Helm releases): nador_get_actions tells when it is done.
        ran_kpis and csi need settings in the RAN first: set_metric refuses them with the settings to apply with
        ifran_configure (layer ran) before IFRAN deploys the RAN; nador_get_ran_settings gives them without trying.
        """
        if metric not in Metrics.model_fields:
            raise ToolError(f"Unknown metric {metric!r}: nador_get_monitoring lists the metrics of the profile")
        deployed = self.monitoring.deployment_model.monitoring.metrics.get(metric) is not None
        scope = {"imsis": imsis, "slices": slices, "at": at}
        arguments = {"metric": metric, "running": running, "options": options, **scope}
        if not running:
            if not deployed:
                raise ToolError(f"{metric} is not deployed: there is nothing to stop")
            change = self._metric_change_work(metric, lambda m: m.stop(metric, quiet=True))
            return await self._run_now("set_metric", arguments, change)
        if deployed and options is None:
            change = self._metric_change_work(
                metric, lambda m: m.start(metric, imsis=imsis, slices=slices, at=at, quiet=True)
            )
            return await self._run_now("set_metric", arguments, change)
        written = _options_with_defaults(metric, True if options is None else options)
        complete = peer_as_address(written, self.monitoring.deployment_model)
        self._profile_with_options(metric, complete)  # refuses missing or wrong options now, not in the background
        if metric in RAN_METRICS:
            needed = self._ran_settings(metric, complete)
            if needed.problems:
                raise ToolError(f"{metric} needs what only you can fix in the RAN: " + "; ".join(needed.problems))
            if needed.ifran_configure:
                raise ToolError(f"{metric} needs settings in the RAN first: {needed.steps}")

        async def deploy(monitoring: MonitoringManagement) -> None:
            """Deploy the metric, then scope it if asked."""
            await self._deploy_probe(monitoring, metric, complete)
            if any(scope.values()):
                await monitoring.start(metric, imsis=imsis, slices=slices, at=at, quiet=True)

        return self.actions.start("set_metric", arguments, self._metric_change_work(metric, deploy))

    async def remove_metric(self, metric: Metric) -> Action:
        """Remove a metric: uninstall the Helm releases nothing else needs, in the background; its data stops."""
        if not self.monitoring.deployment_model.monitoring.metrics.available(metric):
            raise ToolError(f"{metric} is not deployed: nador_get_monitoring lists the deployed metrics")
        work = self._metric_change_work(metric, lambda m: m.remove_probe(metric, quiet=True))
        return self.actions.start("remove_metric", {"metric": metric}, work)

    def get_ran_settings(
        self,
        metric: Annotated[Literal["ran_kpis", "csi"], Field(description="The metric that needs settings in the RAN")],
        options: Annotated[
            dict[str, Any] | bool,
            Field(description="The metric's options, as in monitoring.yaml; true or options left out: their defaults"),
        ] = True,
    ) -> results.RanSettings:
        """The settings the RAN needs for ran_kpis or csi, as ifran_configure arguments, and what only you can fix.

        NADOR never changes the RAN: apply them with ifran_configure before IFRAN deploys the RAN, then
        nador_set_metric deploys the metric. satisfied says whether IFRAN's deployment model has them already; steps
        says in which order, also when the RAN is deployed already. It needs no monitoring deployed. For csi, a gNB or
        DU not pinned to a node gets the first one with the ran role: change node_name to choose another.
        """
        return self._ran_settings(metric, _options_with_defaults(metric, options))

    def _profile_with_options(self, metric: str, options: dict[str, Any] | bool) -> Any:
        """The monitoring profile (every metric off before any is deployed) with ``metric`` set to ``options``."""
        if self._monitoring is None:
            off = {group: dict.fromkeys(map(profile_key, names), False) for group, names in METRIC_GROUPS.items()}
            data: dict[str, Any] = {"metrics": off}
        else:
            data = self.monitoring.deployment_model.monitoring.model_dump(mode="python")
        data["metrics"][GROUP_OF[metric]][profile_key(metric)] = options
        try:
            return validate_deployment(data, explicit=True)
        except ValueError as error:
            raise ToolError(f"Invalid options for {metric}: {error}") from error

    def _ran_settings(self, metric: str, options: dict[str, Any] | bool) -> results.RanSettings:
        """The RAN settings a metric needs with these options, and the steps to apply them."""
        config = self._profile_with_options(metric, options)
        ran = self._ifran_network()
        installed = any(c.is_installed for c in ran.deployment_model.ran.components.values())
        components, problems = ran_changes_needed(ran, config)
        arguments = {"layer": "ran", "components": components}
        steps = None
        if components:
            steps = f"ifran_configure with {json.dumps(arguments)}, then ifran_deploy(layer='ran')"
            if installed:  # the UEs go first, and come back after the metric, so its sniffers see them attach
                steps = f"ifran_remove(layer='ues'), ifran_remove(layer='ran'), {steps}"
            deploy = "nador_deploy_monitoring" if self._monitoring is None else f"nador_set_metric({metric!r})"
            steps += f", then {deploy}" + (", then ifran_deploy(layer='ues')" if installed else "")
        return results.RanSettings(
            metric=metric,
            satisfied=not components and not problems,
            ifran_configure=arguments if components else None,
            steps=steps,
            problems=problems,
            warnings=charts_without_parser(ran.deployment_model, config),
        )


async def _read_prometheus[T](function: Callable[..., T], *args: object) -> T:
    """A read of Prometheus, in a thread; a failure is a tool error, not a crash."""
    try:
        return await asyncio.to_thread(function, *args)
    except (OSError, ValueError) as error:
        raise ToolError(f"Prometheus: {error}") from error


def _finite_or_none(value: str) -> float | None:
    """A Prometheus value; None for NaN or infinity, which JSON cannot carry."""
    number = float(value)
    return number if math.isfinite(number) else None


def _options_with_defaults(metric: str, options: dict[str, Any] | bool) -> dict[str, Any] | bool:
    """A metric's options, the ones not given at their defaults (required ones stay missing, for NADOR to name)."""
    model = next(arg for arg in get_args(Metrics.model_fields[metric].annotation) if arg is not type(None))
    if options is False or not getattr(model, "model_fields", None):
        return options
    given = options if isinstance(options, dict) else {}
    defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in model.model_fields.items()
        if not field.is_required()
    }
    return defaults | given


def _logql_string(value: str) -> str:
    """A LogQL string literal."""
    return json.dumps(value)
