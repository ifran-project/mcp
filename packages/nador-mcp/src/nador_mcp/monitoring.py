"""Deploying NADOR's monitoring on a network IFRAN brought up, from a profile checked first."""

import json
from typing import Annotated, Any

import yaml
from ifran.utils.utils import ReferenceNotFoundError
from mcp.server.mcpserver.exceptions import ToolError
from nador.config import DEFAULT_IMAGES, Metrics, validate_deployment
from nador.deployment import MonitoringManagement
from nador.ran_kpis import OAI_CHARTS
from pydantic import Field

from ifran_mcp import fronthaul
from ifran_mcp.actions import why_it_failed
from ifran_mcp.networks import PLACEHOLDER_ADDRESS
from ifran_mcp.results import Action
from nador_mcp import results
from nador_mcp.base import NadorBase, charts_without_parser, peer_as_address, ran_changes_needed

ProfileYAML = Annotated[str, Field(description="The monitoring profile (YAML), as nador://guide/profiles describes")]

DEPLOYED_ALREADY = (
    "Monitoring is deployed already: nador_set_metric and nador_remove_metric change it; if its deployment failed, "
    "nador_remove_monitoring first"
)
AFTER_A_FAILURE = (
    "What was installed before stays, and its logs can be searched. To try again, nador_remove_monitoring, then "
    "nador_deploy_monitoring, without the metric whose release failed"
)
TCP_FLOWS_HELP = "identity_secret is the name of a Kubernetes Secret, not its value; it is created when missing"


class MonitoringTools(NadorBase):
    """Check a monitoring profile against the network, and deploy it."""

    def check_profile(self, profile: ProfileYAML) -> results.ProfileCheck:
        """Check a monitoring profile against the network IFRAN deployed, without deploying anything.

        It parses the profile as NADOR does (every metric written out, every option), finds each target in the
        network, and says which RAN settings ran_kpis or csi need first (as ifran_configure arguments). It answers
        with the problems to fix, warnings, and the metrics and targets it would deploy. Read nador://guide/profiles.
        """
        return self._check_and_build(profile)[0]

    async def deploy_monitoring(self, profile: ProfileYAML) -> Action:
        """Deploy NADOR's monitoring on the network with this profile, once nador_check_profile finds no problem.

        Only when no monitoring is deployed yet; afterwards nador_set_metric and nador_remove_metric change it. Deploy
        it after the RAN and before the UEs attach, so the session sniffers see them. It runs in the background (Helm
        releases, a few minutes): follow it with nador_get_actions(action=..., wait_seconds=100). If it fails, what was
        installed stays and can be read (nador_search_logs), until nador_remove_monitoring removes it.
        """
        if self._monitoring is not None:
            raise ToolError(DEPLOYED_ALREADY)
        result, monitoring = self._check_and_build(profile)
        if not result.ok or monitoring is None:
            raise ToolError("nador_check_profile finds problems: " + "; ".join(result.problems))
        # Kept from the start: what is installed can then be read, and removed if the rest fails.
        self._monitoring = monitoring
        self._ifran_times_read = self._ifran_file_times()
        saved = self._save_monitoring_model()

        async def work() -> dict[str, str]:
            """Deploy the monitoring, and save its model again with what was installed."""
            tcp_flows = monitoring.deployment_model.monitoring.metrics.tcp_flows
            try:
                if tcp_flows:
                    await self._create_identity_secret(monitoring, tcp_flows.identity_secret)
                await monitoring.deploy(quiet=True)
            except Exception as error:
                raise ToolError(f"{why_it_failed(error)}\n{AFTER_A_FAILURE}") from error
            finally:
                if self._monitoring is not None:  # IFRAN's network may have been read again meanwhile
                    self._monitoring.deployment_model.monitoring = monitoring.deployment_model.monitoring
                    self._save_monitoring_model()
            output = {"metrics": ", ".join(result.metrics), "targets": ", ".join(result.targets)}
            if saved:
                output["model"] = str(self.model_file)
            if result.warnings:
                output["warnings"] = "; ".join(result.warnings)
            return output

        return self.actions.start("deploy_monitoring", {"metrics": result.metrics}, work)

    async def remove_monitoring(self) -> Action:
        """Remove NADOR's monitoring from the network: every Helm release (Prometheus, Grafana, Loki, sniffers...).

        Its data in Prometheus and Loki goes with it; recorded runs stay. The monitoring model file is kept with the
        time as a suffix. Remove it before IFRAN removes the network, or it is forgotten when the cluster is gone.
        """
        if self._monitoring is None:
            raise ToolError("No monitoring is deployed: there is nothing to remove")
        if self._experiments:
            raise ToolError(
                f"Experiments are recording ({', '.join(self._experiments)}): nador_finish_experiment first"
            )
        monitoring = self.monitoring

        async def work() -> dict[str, str]:
            """Remove the monitoring, then forget it."""
            await monitoring.remove(quiet=True)
            kept = self._forget_monitoring()
            return {"removed": "monitoring", **({"previous": kept[0]} if kept else {})}

        return self.actions.start("remove_monitoring", {}, work)

    def _check_and_build(self, profile: str) -> tuple[results.ProfileCheck, MonitoringManagement | None]:
        """The check of a profile, and the monitoring it would deploy when there is no problem."""

        warnings: list[str] = []

        def refused(*problems: str) -> tuple[results.ProfileCheck, None]:
            """A check that found these problems."""
            check = results.ProfileCheck(ok=False, problems=list(problems), warnings=warnings, metrics=[], targets=[])
            return check, None

        config, parse_problems, no_address = self._parse_profile(profile)
        if config is None:
            return refused(*parse_problems)
        network = self._network_from_ifran_files()
        ran = network.deployment_model.ran.components
        warnings += charts_without_parser(network.deployment_model, config)
        core_problems = _core_problems(network, config)
        problems = no_address + _wrong_containers(network, config) + core_problems + self._ran_problems(config)
        if core_problems or not all(component.is_installed for component in ran.values()):
            return refused(*problems)
        try:
            monitoring = MonitoringManagement(preceding=network, config=config)
            plan = monitoring.plan()
        except (ValueError, KeyError, ReferenceNotFoundError) as error:
            return refused(*problems, f"targets: {error}")
        warnings += _attached_ues_warning(network, config) + _unserved_ports_warning(config, ran)
        metrics = [name for name in Metrics.model_fields if config.metrics.get(name) is not None]
        targets = [f"{target.component} ({target.role or 'scraped'})" for target in plan.targets]
        return (
            results.ProfileCheck(
                ok=not problems, problems=problems, warnings=warnings, metrics=metrics, targets=targets
            ),
            None if problems else monitoring,
        )

    def _ran_problems(self, config: Any) -> list[str]:
        """What the RAN lacks for this profile: settings to apply before deploying it, or being deployed at all."""
        ran = self._network_from_ifran_files().deployment_model.ran.components
        not_installed = sorted(name for name, component in ran.items() if not component.is_installed)
        components, problems = ran_changes_needed(self._network_from_ifran_files(), config)  # on a copy of the network
        if components:
            deploy = "ifran_deploy(layer='ran')"
            if len(not_installed) < len(ran):
                deploy = f"ifran_remove(layer='ran') first, since the RAN is deployed without them, then {deploy}"
            problems.append(
                "ran_kpis or csi need settings in the RAN, applied before it is deployed. Call ifran_configure with "
                f"{json.dumps({'layer': 'ran', 'components': components})}, then {deploy}, then check the profile "
                "again"
            )
        if not_installed:
            problems.append(
                f"The RAN is not deployed ({', '.join(not_installed)}): ifran_deploy(layer='ran') first; monitoring "
                "watches deployed components"
            )
        return problems

    def _parse_profile(self, profile: str) -> tuple[Any, list[str], list[str]]:
        """The profile as NADOR reads it (every metric and option written out), or why it cannot be read.

        The last list says that upf_transit's peer has no address yet, which leaves the rest of the profile to check.
        """
        if self._monitoring is not None:
            return None, [DEPLOYED_ALREADY], []
        try:
            data = yaml.safe_load(profile)
        except yaml.YAMLError as error:
            return None, [f"profile: not valid YAML: {error}"], []
        if not isinstance(data, dict):
            return None, ["profile: a mapping, with namespace, metrics and targets (nador://guide/profiles)"], []
        # NADOR asks for this image, its default one, before it watches several gNBs or UPFs.
        images = data.get("images") or {}
        if isinstance(images, dict):
            data["images"] = {"controller": DEFAULT_IMAGES["controller"]} | images
        no_address = []
        core = (data.get("metrics") or {}).get("core") if isinstance(data.get("metrics"), dict) else None
        if isinstance(core, dict) and isinstance(core.get("upf_transit"), dict):
            model = self._network_from_ifran_files().deployment_model
            try:
                core["upf_transit"] = peer_as_address(core["upf_transit"], model)
            except ToolError as error:
                no_address = [str(error)]
                core["upf_transit"]["peer"] = str(PLACEHOLDER_ADDRESS)
        try:
            return validate_deployment(data, source="Invalid profile", explicit=True), [], no_address
        except ValueError as error:
            problems = [line.strip(" -") for line in str(error).splitlines()[1:]] or [str(error)]
            return None, [f"{p} ({TCP_FLOWS_HELP})" if "identity_secret" in p else p for p in problems], no_address


def _core_problems(network: Any, config: Any) -> list[str]:
    """The core components to watch that IFRAN has not deployed yet: they have no namespace."""
    core = network.deployment_model.core.components
    watched = [target.component for target in config.targets if target.category == "core"]
    missing = [name for name in watched if name in core and not core[name].namespace]
    if not missing:
        return []
    return [f"The core is not deployed ({', '.join(missing)}): ifran_deploy(layer='core') first"]


def _wrong_containers(network: Any, config: Any) -> list[str]:
    """The targets whose container is not the one of IFRAN's charts, which name it after the component's type."""
    model = network.deployment_model
    problems = []
    for target in config.targets:
        components = {"core": model.core.components, "ran": model.ran.components}.get(target.category, {})
        component = components.get(target.component)
        if component is None or not target.container:
            continue
        chart = component.custom_chart_path
        known_chart = not chart or fronthaul.has_our_chart(component) or chart.startswith(str(OAI_CHARTS))
        name = str(component.type).replace("_", "")
        if target.container != name and known_chart:
            problems.append(f"target {target.component}: its container is named {name}, not {target.container}")
    return problems


def _attached_ues_warning(network: Any, config: Any) -> list[str]:
    """A warning when UEs attached before the session sniffers, which then miss their sessions."""
    attached = sorted(name for name, ue in network.deployment_model.ues.items() if getattr(ue, "is_installed", False))
    if not attached or not config.needs_session_stack:
        return []
    warning = (
        f"UEs already attached ({', '.join(attached)}): the NGAP and PFCP sniffers only see sessions set up after "
        "monitoring is deployed; ifran_remove(layer='ues') then ifran_deploy(layer='ues') afterwards"
    )
    return [warning]


def _unserved_ports_warning(config: Any, ran: dict[str, Any]) -> list[str]:
    """The OAI RAN targets whose metrics_port nothing serves: only NADOR's OAI charts, set by ran_kpis, serve it."""
    return [
        f"{target.component}: nothing serves metrics_port {target.metrics_port} before ran_kpis is on (NADOR's OAI "
        "charts): its scrape target is down until then"
        for target in config.targets
        if target.category == "ran"
        and target.metrics_port is not None
        and not config.metrics.ran_kpis
        and target.component in ran
        and str(ran[target.component].implementation) == "oai"
        and (not ran[target.component].custom_chart_path or fronthaul.has_our_chart(ran[target.component]))
    ]
