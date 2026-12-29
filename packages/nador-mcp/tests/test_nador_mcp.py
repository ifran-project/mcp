"""The NADOR MCP server, called over the protocol as an agent calls it, with stand-ins of Prometheus, Loki, cluster."""

import asyncio
import csv
import gzip
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nador.artifacts import collectors
from nador.artifacts.loki_export import log_query, ran_log_filter
from nador.config import validate_deployment
from nador.deployment import MonitoringManagement
from nador.handover import HandoverReport
from nador.handover.report import Step
from support import TARGETS as PROFILE_TARGETS
from support import manager, matrix, network, options, profile

from ifran_mcp import fronthaul
from ifran_mcp.serving import PAGE
from nador_mcp import NadorTools, base, build_server, experiments, handover
from nador_mcp import monitoring as monitoring_tools
from nador_mcp import server as mcp_server
from nador_mcp import tools as mcp_tools
from nador_mcp import traffic as traffic_tools

SESSION = {"rtt": options("rtt")}
WRITE_TOOLS = {
    f"nador_{name}"
    for name in (
        "deploy_monitoring",
        "remove_monitoring",
        "set_metric",
        "remove_metric",
        "start_experiment",
        "run_traffic",
        "mark_section",
        "finish_experiment",
    )
}
TARGETS = {"status": "success", "data": {"activeTargets": []}}


def nador(metrics=None, *, read_only=False, **kwargs):
    return build_server(NadorTools(manager(profile(metrics=metrics)), **kwargs), read_only=read_only)


async def call(server: MCPServer, tool: str, /, **arguments):
    """The answer of the tool (named without nador_) as JSON, or the error the agent reads."""
    async with Client(server) as client:
        result = await client.call_tool(f"nador_{tool}", arguments)
    text = result.content[0].text
    if result.is_error:
        raise AssertionError(text)
    return json.loads(text)


async def error(server: MCPServer, tool: str, /, **arguments) -> str:
    async with Client(server) as client:
        result = await client.call_tool(f"nador_{tool}", arguments)
    assert result.is_error
    return result.content[0].text


async def resource(server: MCPServer, uri: str) -> str:
    async with Client(server) as client:
        return (await client.read_resource(uri)).contents[0].text


# What the agent sees


async def test_tools_that_change_something_are_marked_and_can_be_left_out():
    async with Client(nador()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert tools.keys() > WRITE_TOOLS
    assert all(not tools[name].annotations.read_only_hint for name in WRITE_TOOLS)
    assert all(tool.annotations.read_only_hint for name, tool in tools.items() if name not in WRITE_TOOLS)
    async with Client(nador(read_only=True)) as client:
        assert not WRITE_TOOLS & {tool.name for tool in (await client.list_tools()).tools}


async def test_every_tool_declares_its_title_inputs_and_outputs_in_a_fixed_order():
    async with Client(nador()) as client:
        tools = (await client.list_tools()).tools
    expected = [f"nador_{t.function.__name__}" for t in mcp_server.nador_tools(NadorTools(manager(profile())))]
    assert [tool.name for tool in tools] == expected
    assert len(tools) == 25
    assert all(tool.title and tool.description and tool.output_schema for tool in tools)
    minutes = next(tool for tool in tools if tool.name == "nador_query_metric").input_schema["properties"]["minutes"]
    assert (minutes["minimum"], minutes["maximum"]) == (1, 60)  # the model sees the limits before calling


async def test_an_answer_is_structured_as_its_output_schema_and_also_given_as_text(tmp_path):
    async with Client(nador(runs=tmp_path)) as client:
        (tool,) = [t for t in (await client.list_tools()).tools if t.name == "nador_list_runs"]
        result = await client.call_tool("nador_list_runs", {})
    assert not result.is_error
    assert json.loads(result.content[0].text) == result.structured_content
    assert set(result.structured_content) == set(tool.output_schema["properties"]) == {"runs", "next_cursor"}


async def test_tool_calls_are_rate_limited_and_a_refused_call_changes_nothing(tmp_path):
    tools = NadorTools(manager(profile()), runs=tmp_path)
    server = build_server(tools, max_calls_per_minute=2)
    stop = {"metric": "rtt", "running": False}
    async with Client(server) as client:
        assert not (await client.call_tool("nador_list_runs", {})).is_error
        assert "rtt is not deployed" in (await client.call_tool("nador_set_metric", stop)).content[0].text
        refused = await client.call_tool("nador_set_metric", stop)
    assert refused.is_error
    assert "Too many tool calls: at most 2 a minute; retry in" in refused.content[0].text
    assert tools.actions.page().actions == []  # neither call changed anything


async def test_the_network_resource_has_no_credentials():
    network = json.loads(await resource(nador(), "nador://network"))
    assert network["ran"]["gnb"] == {
        "type": "gnb",
        "implementation": "oai",
        "namespace": "ran",
        "node": "node1",
        "installed": False,
    }
    assert network["nodes"] == {"node1": None}
    text = json.dumps(network)
    assert "ssh" not in text
    assert "token" not in text


async def test_the_profile_resource_is_the_deployed_profile():
    deployed = yaml.safe_load(await resource(nador(SESSION), "nador://profile"))
    assert deployed["metrics"]["e2e"]["rtt"]["at"] == ["gnb", "upf"]
    assert "components" not in deployed


# Metrics


async def test_the_catalog_metrics_are_a_resource_with_their_promql():
    catalog = json.loads(await resource(nador(), "nador://metrics"))
    assert catalog == NadorTools(manager(profile())).catalog
    assert "ngap_pdu_session_setup_p95_ms_30s" in catalog


async def test_a_metric_is_read_over_a_bounded_window(http):
    http.routes["/api/v1/query_range"] = lambda q: matrix(
        ({"pod": "upf-0", "direction": "ul"}, [(1.0, "12.5"), (2.0, "NaN")]),
        ({"pod": "upf-0", "direction": "dl"}, [(1.0, "99")]),
    )
    answer = await call(
        nador(prometheus_url=http.url), "query_metric", name="n3_throughput_bps", minutes=10, labels={"direction": "ul"}
    )
    ((path, query),) = http.requests
    assert query["query"] == answer["query"] == '8 * rate(gtp_throughput_bytes_total{probe_role="upf"}[5s])'
    assert query["step"] == "5s"  # 120 points over 10 minutes
    assert float(query["end"]) - float(query["start"]) == pytest.approx(600)
    assert answer["series"] == [
        {"labels": {"pod": "upf-0", "direction": "ul"}, "points": [[1.0, 12.5], [2.0, None]], "last": None}
    ]
    assert (answer["series_total"], answer["truncated"]) == (1, False)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"name": "latency"}, "Unknown metric 'latency': nador_get_monitoring(contains=...) lists the catalog metrics"),
        ({"name": "n3_throughput_bps", "minutes": 600}, "less than or equal to 60"),  # the input schema's limit
        ({"name": "n3_throughput_bps", "max_series": 0}, "greater than or equal to 1"),
    ],
)
async def test_a_metric_query_out_of_bounds_is_explained(arguments, message):
    assert message in await error(nador(), "query_metric", **arguments)


async def test_an_unreachable_prometheus_is_explained():
    answer = await error(nador(prometheus_url="http://127.0.0.1:9"), "query_metric", name="n3_throughput_bps")
    assert "Prometheus:" in answer


async def test_a_prometheus_that_cannot_be_tunnelled_to_is_explained():
    server = nador()
    tools = server  # the deployment of support has a control node, but no ssh to reach it here

    @asynccontextmanager
    async def refused(monitoring):
        raise RuntimeError("Prometheus SSH tunnel failed: Permission denied")
        yield  # pragma: no cover

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(base, "prometheus_connection", refused)
        answer = await error(tools, "query_metric", name="n3_throughput_bps")
    assert "Prometheus is not reachable: Prometheus SSH tunnel failed: Permission denied" in answer


async def test_the_monitoring_check_names_the_failing_targets_and_the_silent_metrics(http):
    targets = [
        {"labels": {"job": "upf"}, "health": "up"},
        {"labels": {"job": "gnb"}, "health": "down", "lastError": "connection refused"},
    ]
    http.routes["/api/v1/targets"] = lambda q: {"status": "success", "data": {"activeTargets": targets}}
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(1.0, "3")])) if "gtp" in q["query"] else matrix()
    answer = await call(
        nador(prometheus_url=http.url), "check_monitoring", names=["n3_throughput_bps", "oai_mac_dl_goodput_mbps"]
    )
    assert answer["scrape_targets"]["count"] == 2
    assert [t["labels"]["job"] for t in answer["scrape_targets"]["unhealthy"]] == ["gnb"]
    assert answer["catalog"] == {"available": ["n3_throughput_bps"], "empty": ["oai_mac_dl_goodput_mbps"]}
    assert "Unknown catalog metrics: ['latency']; nador_get_monitoring lists them" in await error(
        nador(), "check_monitoring", names=["latency"]
    )


async def test_every_metric_is_checked_by_default(http):
    http.routes["/api/v1/targets"] = lambda q: TARGETS
    http.routes["/api/v1/query_range"] = lambda q: {"status": "error", "error": "bad query"}
    answer = await call(nador(prometheus_url=http.url), "check_monitoring")
    assert len(answer["errors"]) == len(NadorTools(manager(profile())).catalog)
    assert set(answer["errors"].values()) == {"bad query"}


# Logs


async def test_logs_are_searched_by_pod_and_text_and_cut(http):
    line = "x" * 600
    stream = {"stream": {"pod": "oai-gnb-0", "container": "gnb"}, "values": [["1700000000000000000", line]]}
    http.routes["/loki/api/v1/query_range"] = lambda q: {
        "status": "success",
        "data": {"resultType": "streams", "result": [stream]},
    }
    server = nador({"ran_logs": True}, loki_url=http.url)
    answer = await call(server, "search_logs", namespace="ran", pod="oai-gnb", contains='RRC "complete"', limit=5)
    ((_, query),) = http.requests
    expected = '{namespace="ran", pod=~"oai\\\\-gnb.*"} |= "RRC \\"complete\\"" !~ `^\\s*$`'  # blank lines left out
    assert query["query"] == answer["query"] == expected
    assert (query["direction"], query["limit"]) == ("backward", "5")
    assert answer["lines"] == [
        {"time_ns": 1700000000000000000, "pod": "oai-gnb-0", "container": "gnb", "line": line[:500]}
    ]
    assert answer["next_cursor"] is None  # fewer lines than the limit: no older page


async def test_older_log_lines_come_in_pages_before_the_oldest_line_read(http):
    stream = {"stream": {"pod": "amf-0"}, "values": [["1700000000000000002", "b"], ["1700000000000000001", "a"]]}
    http.routes["/loki/api/v1/query_range"] = lambda q: {
        "status": "success",
        "data": {"resultType": "streams", "result": [stream]},
    }
    server = nador({"core_logs": True}, loki_url=http.url)
    page = await call(server, "search_logs", namespace="core", limit=2)
    await call(server, "search_logs", namespace="core", limit=2, cursor=page["next_cursor"])
    assert page["next_cursor"] == "1700000000000000001"
    assert http.requests[1][1]["end"] == "1700000000000000001"


async def test_log_lines_come_without_terminal_colors_or_blank_lines(http):
    values = [["1700000000000000003", "\x1b[0m[NR_MAC]   I Frame.Slot 128.0"], ["1700000000000000002", ""]]
    values.append(["1700000000000000001", "\x1b[0m"])  # OAI ends a stats block with a color reset alone
    stream = {"stream": {"pod": "oai-gnb-0", "container": "gnb"}, "values": values}
    http.routes["/loki/api/v1/query_range"] = lambda q: {
        "status": "success",
        "data": {"resultType": "streams", "result": [stream]},
    }
    answer = await call(nador({"ran_logs": True}, loki_url=http.url), "search_logs", limit=3)
    assert [line["line"] for line in answer["lines"]] == ["[NR_MAC]   I Frame.Slot 128.0"]
    assert answer["next_cursor"] == "1700000000000000001"  # the oldest line read, even when left out


async def test_chatty_ran_layers_can_be_left_out_of_a_search(http):
    http.routes["/loki/api/v1/query_range"] = lambda q: {
        "status": "success",
        "data": {"resultType": "streams", "result": []},
    }
    server = nador({"ran_logs": True}, loki_url=http.url)
    answer = await call(server, "search_logs", namespace="ran", quiet_layers=["PHY"], keep_from="warning")
    ((_, query),) = http.requests
    dropped = [r"^\s*$", *ran_log_filter(["PHY"], "warning")]
    assert answer["dropped_lines_matching"] == dropped
    assert query["query"] == answer["query"] == log_query('{namespace="ran"}', dropped)
    assert "Unknown RAN log layer 'RADIO'" in await error(server, "search_logs", quiet_layers=["RADIO"])
    answer = await error(server, "search_logs", quiet_layers=["MAC"], keep_from="loud")
    assert "Input should be 'info', 'warning', 'error' or 'none'" in answer


async def test_logs_need_a_log_metric_or_a_loki_url(http):
    assert "No logs are collected: nador_set_metric" in await error(nador(), "search_logs")
    http.routes["/loki/api/v1/query_range"] = lambda q: (500, {"error": "too many outstanding requests"})
    answer = await error(nador(loki_url=http.url), "search_logs", container="amf", limit=1)
    assert "Loki: Loki query returned HTTP 500" in answer


# UEs and the metrics of the profile


async def test_the_ue_context_joins_the_mapper_and_the_rnti_mapper(http, monkeypatch):
    inventory = {"count": 1, "limit": 10, "ues": [{"imsi": "001010000000001", "ue_ip": "10.45.0.2", "secret": 1}]}
    asked = []

    async def kubectl(self, *args):
        asked.append(args)
        return json.dumps(inventory)

    monkeypatch.setattr(NadorTools, "_kubectl", kubectl)
    rnti = {"ran_component": "gnb", "rnti": "4601", "imsi": "001010000000001", "ue_name": "ue1"}
    http.routes["/api/v1/query"] = lambda q: {"status": "success", "data": {"result": [{"metric": rnti}]}}
    server = nador(SESSION | {"ran_kpis": options("ran_kpis")}, prometheus_url=http.url)
    answer = await call(server, "get_ue_context", limit=10)
    assert answer["inventory"]["ues"] == [{"imsi": "001010000000001", "ue_ip": "10.45.0.2"}]
    assert answer["rntis"] == [rnti]
    assert asked == [
        ("get", "--raw", "/api/v1/namespaces/monitoring/services/http:ue-mapper-api:8080/proxy/inventory/ues?limit=10")
    ]
    assert "The UE mapper is not deployed" in await error(nador(), "get_ue_context")


async def test_the_inventory_is_read_on_the_control_node(monkeypatch):
    commands = []

    async def run_node_command(self, *, command, nodes, **_):
        commands.append((nodes, command))
        return "{}"

    monkeypatch.setattr(base.ProvisioningManagement, "run_node_command", run_node_command)
    assert await NadorTools(manager(profile()))._kubectl("version") == "{}"
    assert commands == [(["node1"], ["kubectl", "--kubeconfig", "/etc/kubernetes/admin.conf", "version"])]


async def test_what_is_monitored_and_what_can_be_read_is_given_without_querying_anything():
    server = nador(SESSION, prometheus_url="http://127.0.0.1:9")  # nothing listens there
    answer = await call(server, "get_monitoring", contains="NGAP_PDU_session_setup_p95")
    assert answer["profile"] == [
        {"metric": "rtt", "profile_path": "metrics.e2e.rtt", "running": True, "switchable": True}
    ]
    assert answer["catalog"] == ["ngap_pdu_session_setup_p95_ms_30s"]
    assert answer["catalog_total"] == len(NadorTools(manager(profile())).catalog)


async def test_the_metrics_of_the_profile_are_switched_without_reinstalling(ansible):
    monitoring = manager(profile(metrics=SESSION | {"ngap": options("ngap")}))
    await monitoring.deploy(quiet=True)
    server = build_server(NadorTools(monitoring))
    status = {m["metric"]: m for m in (await call(server, "get_monitoring"))["profile"]}
    assert status["rtt"] == {"metric": "rtt", "profile_path": "metrics.e2e.rtt", "running": True, "switchable": True}
    assert status["ngap"]["switchable"] is False
    ansible.clear()
    stopped = await call(server, "set_metric", metric="rtt", running=False)
    assert (stopped["state"], stopped["output"]) == ("done", {"before": "running", "after": "deployed, stopped"})
    started = await call(server, "set_metric", metric="rtt", imsis=["001010000000001"])
    assert started["output"] == {"before": "deployed, stopped", "after": "running"}
    assert ansible.controller_settings() == [
        {"rtt": {"enabled": False}},
        {"rtt": {"enabled": True, "imsis": ["001010000000001"]}},
    ]
    assert ansible.releases("install") == []  # switched, not reinstalled
    not_switchable = "ngap is not started or stopped by the controller"
    assert not_switchable in await error(server, "set_metric", metric="ngap")
    assert not_switchable in await error(server, "set_metric", metric="ngap", running=False)


async def test_every_change_is_recorded_with_the_state_before_and_after(ansible, tmp_path):
    monitoring = manager(profile(metrics=SESSION))
    await monitoring.deploy(quiet=True)
    tools = NadorTools(monitoring, runs=tmp_path)
    server = build_server(tools)
    await call(server, "set_metric", metric="rtt", running=False)
    assert "ngap is not deployed" in await error(server, "remove_metric", metric="ngap")  # refused: not recorded
    (stop,) = (await call(server, "get_actions"))["actions"]
    assert (stop["tool"], stop["state"]) == ("nador_set_metric", "done")
    assert stop["arguments"] == {
        "metric": "rtt",
        "running": False,
        "options": None,
        "imsis": None,
        "slices": None,
        "at": None,
    }
    assert stop["output"] == {"before": "running", "after": "deployed, stopped"}
    logged = [json.loads(line) for line in (tmp_path / "nador_actions.jsonl").read_text().splitlines()]
    assert [line["state"] for line in logged] == ["running", "done"]
    assert tools.actions.summary_lines().startswith(stop["started"][11:19] + " nador_set_metric {'metric': 'rtt'")
    assert tools.actions.summary_lines().endswith(": done in 0.0 s")


# Handover


class Watch:
    implementation = "oai"
    started = []

    def __init__(self, ran, *, source, target, cucp):
        if target == "du9":
            raise ValueError("Unknown RAN components: ['du9']")
        self.args = (source, target, cucp)

    async def start(self):
        Watch.started.append(self.args)
        return self

    async def report(self, ue, *, quiet):
        report = HandoverReport("OAI", f"CU UE ID {ue}", "du1", "du2", success=False, diagnosis="du2 did not prepare")
        report.steps = [Step("decision", True, "RNTI 7e3e", "Handover triggered"), Step("preparation", False)]
        return report


async def test_a_handover_is_watched_then_reported(monkeypatch):
    monkeypatch.setattr(handover, "HandoverWatch", Watch)
    monkeypatch.setattr(handover, "RANManagement", lambda preceding: preceding)
    server = nador()
    assert "call nador_watch_handover before" in await error(server, "get_handover_report", watch="watch-0", ue="1")
    watching = await call(server, "watch_handover", source="du1", target="du2")
    assert watching["watch"].startswith("watch-")
    assert (watching["cucp"], watching["source"], watching["target"]) == ("cucp", "du1", "du2")
    assert "the CU UE ID (a number)" in await error(server, "get_handover_report", watch=watching["watch"], ue="0x4601")
    report = await call(server, "get_handover_report", watch=watching["watch"], ue="1")
    assert (report["ue"], report["success"], report["diagnosis"]) == ("CU UE ID 1", False, "du2 did not prepare")
    assert report["steps"][0] == {
        "step": "decision",
        "title": "CU-CP triggers the handover",
        "ok": True,
        "detail": "RNTI 7e3e",
        "evidence": "Handover triggered",
    }
    assert "Unknown RAN components: ['du9']" in await error(server, "watch_handover", source="du1", target="du9")


# Experiments


def through(url):
    @asynccontextmanager
    async def connection(monitoring):
        yield url

    return connection


async def test_an_experiment_is_recorded_then_read_as_a_run(tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(float(q["start"]), "1")]))
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    options = {"collect_setup": False, "collect_ue_context": False}
    server = nador(runs=tmp_path, run_options=options)
    assert "No experiment 'x' is recording" in await error(server, "finish_experiment", experiment="x")
    started = await call(server, "start_experiment", name="iperf load")
    experiment = started["experiment"]
    assert experiment.endswith("-iperf_load")
    assert "is still recording: nador_finish_experiment first" in await error(server, "start_experiment", name="again")
    assert "No section is open" in await error(server, "mark_section", experiment=experiment)
    marked = await call(server, "mark_section", experiment=experiment, name="before handover")
    assert (marked["started"], marked["ended"]) == ("before handover", None)
    marked = await call(server, "mark_section", experiment=experiment, name="after handover")
    assert (marked["started"], marked["ended"]) == ("after handover", "before handover")
    assert "Duplicate section 'before handover'" in await error(
        server, "mark_section", experiment=experiment, name="before handover"
    )
    run = await call(server, "finish_experiment", experiment=experiment)  # also ends "after handover"
    assert run["run"] == experiment
    assert "No experiment" in await error(server, "finish_experiment", experiment=experiment)  # finished
    assert run["metadata"]["status"] == "completed"
    assert "experiment_metadata.json" in run["files"]
    events = [json.loads(line) for line in (tmp_path / experiment / "timeline_events.jsonl").read_text().splitlines()]
    sections = [(e["phase"], e["name"]) for e in events if e["level"] == "section"]
    assert sections == [
        ("start", "before handover"),
        ("end", "before handover"),
        ("start", "after handover"),
        ("end", "after handover"),
    ]
    assert await call(server, "list_runs") == {
        "runs": [{"run": run["run"], "name": "iperf load", "status": "completed", "warnings": 0}],
        "next_cursor": None,
    }
    assert await call(server, "read_run", run=run["run"]) == run


async def test_a_server_running_alone_finishes_the_open_experiment_when_it_stops(tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(float(q["start"]), "1")]))
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    options = {"collect_setup": False, "collect_ue_context": False}
    tools = NadorTools(manager(profile()), runs=tmp_path, run_options=options)
    server = build_server(tools, finish_on_exit=True)
    experiment = (await call(server, "start_experiment", name="left open"))["experiment"]  # the client then leaves
    metadata = json.loads((tmp_path / experiment / "experiment_metadata.json").read_text())
    assert metadata["status"] == "completed"
    assert metadata["warnings"] == ["nador-mcp: finished when nador-mcp stopped"]


async def test_an_experiment_left_recording_is_finished_after_max_minutes(tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(float(q["start"]), "1")]))
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    monkeypatch.setattr(experiments, "MINUTE", 0.01)
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="forgotten", max_minutes=1))["experiment"]
    await asyncio.sleep(0.5)
    assert "No experiment" in await error(server, "finish_experiment", experiment=experiment)
    run = await call(server, "read_run", run=experiment)
    assert run["metadata"]["warnings"] == ["nador-mcp: finished after max_minutes (1)"]


async def test_runs_are_listed_newest_first_in_pages(tmp_path):
    for number in range(PAGE + 2):
        (tmp_path / f"run{number:02}").mkdir()
        (tmp_path / f"run{number:02}" / "experiment_metadata.json").write_text("{}")
    server = nador(runs=tmp_path)
    first = await call(server, "list_runs")
    second = await call(server, "list_runs", cursor=first["next_cursor"])
    assert [run["run"] for run in first["runs"]][:2] == [f"run{PAGE + 1}", f"run{PAGE}"]
    assert len(first["runs"]) == PAGE
    assert [run["run"] for run in second["runs"]] == ["run01", "run00"]
    assert second["next_cursor"] is None


async def test_the_warnings_of_a_run_come_first(tmp_path):
    run = tmp_path / "run1"
    run.mkdir()
    warning = "prometheus: OAI gNB/DU pods with several cells: ran/metrics-ran-du1. Their L1 metrics ..."
    (run / "experiment_metadata.json").write_text(
        json.dumps({"name": "load", "status": "completed", "warnings": [warning]})
    )
    server = nador(runs=tmp_path)
    assert (await call(server, "list_runs"))["runs"] == [
        {"run": "run1", "name": "load", "status": "completed", "warnings": 1}
    ]
    assert (await call(server, "read_run", run="run1"))["warnings"] == [warning]


async def test_only_runs_of_the_runs_folder_can_be_read(tmp_path):
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "experiment_metadata.json").write_text("{}")
    server = nador(runs=tmp_path / "results")
    assert "Unknown run '../secret'" in await error(server, "read_run", run="../secret")
    assert await call(server, "list_runs") == {"runs": [], "next_cursor": None}


async def test_a_run_linked_into_the_runs_folder_is_listed_and_read(tmp_path):
    kept = tmp_path / "archive" / "run1"
    kept.mkdir(parents=True)
    (kept / "experiment_metadata.json").write_text(json.dumps({"name": "load", "status": "completed"}))
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "linked").symlink_to(kept)
    server = nador(runs=tmp_path / "results")
    assert [run["run"] for run in (await call(server, "list_runs"))["runs"]] == ["linked"]
    assert (await call(server, "read_run", run="linked"))["status"] == "completed"
    assert "Unknown run 'linked/..'" in await error(server, "read_run", run="linked/..")


async def test_a_run_with_iperf_reports_lists_them(tmp_path):
    run = tmp_path / "run1"
    run.mkdir()
    (run / "experiment_metadata.json").write_text(json.dumps({"name": "load", "status": "failed"}))
    report = {"end": {"sum_sent": {"bits_per_second": 2e7, "retransmits": 0}, "sum_received": {"bits_per_second": 1e7}}}
    (run / "uplink.json").write_text(json.dumps(report))
    answer = await call(nador(runs=tmp_path), "read_run", run="run1")
    assert answer["iperf"] == ["uplink  sent    20.0 Mbps  received    10.0 Mbps  retransmits 0"]
    assert answer["timeline"] == []


# Command line


def test_the_command_serves_the_saved_deployment_on_stdio_or_http(monkeypatch, tmp_path):
    served = []
    saved = tmp_path / "d.yaml"
    saved.write_text("{}")
    monkeypatch.setattr(mcp_server.MonitoringManagement, "from_yaml_files", lambda m, d: manager(profile()))
    monkeypatch.setattr(MCPServer, "run", lambda self, transport, **where: served.append((self, transport, where)))
    mcp_server.main(["--metamodel", "m.yaml", "--model", str(saved), "--read-only", "--prometheus-url", "http://p"])
    mcp_server.main(["--metamodel", "m.yaml", "--model", str(saved), "--http", "8123"])
    (server, transport, _), (_, http, where) = served
    assert transport == "stdio"
    assert server.name == "nador"
    assert (http, where) == ("streamable-http", {"host": "127.0.0.1", "port": 8123})


def test_the_files_default_to_the_folder_of_ifran_mcps_and_options_name_others(monkeypatch, tmp_path):
    made = []
    monkeypatch.setattr(mcp_server, "NadorTools", lambda monitoring, **files: made.append((monitoring, files)))
    monkeypatch.setattr(mcp_server, "build_server", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, "run_server", lambda server, args: None)
    mcp_server.main([])
    mcp_server.main(["--runs", str(tmp_path / "elsewhere")])
    (monitoring, files), (_, moved) = made
    folder = tmp_path / "files"
    assert monitoring is None  # nothing deployed yet
    assert {name: files[name] for name in ("metamodel_file", "model_file", "ifran_model_file", "runs")} == {
        "metamodel_file": folder / "metamodel.yaml",
        "model_file": folder / "monitoring_model.yaml",
        "ifran_model_file": folder / "deployment_model.yaml",  # IFRAN's, which it may write later
        "runs": folder / "runs",
    }
    assert moved["runs"] == str(tmp_path / "elsewhere")


# Changing what is monitored


async def ended(server, action):
    """The action once it ended, checked as the agent does, with get_actions."""
    for _ in range(200):
        (state,) = (await call(server, "get_actions", action=action["action"]))["actions"]
        if state["state"] != "running":
            return state
        await asyncio.sleep(0.01)
    raise AssertionError("the action never ended")


async def test_a_metric_is_deployed_and_removed_on_the_running_monitoring(ansible, tmp_path):
    monitoring = manager(profile())
    await monitoring.deploy(quiet=True)
    tools = NadorTools(monitoring, runs=tmp_path)
    server = build_server(tools)
    ansible.clear()
    started = await call(server, "set_metric", metric="rtt", options=options("rtt"))
    assert started["state"] == "running"
    deployed = await ended(server, started)
    assert (deployed["state"], deployed["output"]) == ("done", {"before": "off", "after": "running"})
    assert "monitoring-controller" in ansible.releases("install")
    assert tools.monitoring.deployment_model.monitoring.metrics.available("rtt")
    removed = await ended(server, await call(server, "remove_metric", metric="rtt"))
    assert removed["output"] == {"before": "running", "after": "off"}
    assert not tools.monitoring.deployment_model.monitoring.metrics.available("rtt")
    assert "rtt is not deployed" in await error(server, "remove_metric", metric="rtt")
    assert "Unknown metric 'latency'" in await error(server, "set_metric", metric="latency")
    async with Client(build_server(NadorTools(monitoring), read_only=True)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert "nador_set_metric" not in tools


# Traffic


class FakeIperf:
    managers = []
    options = []
    pause = 0.0  # seconds the setup and each server start take

    def __init__(self, manager, clients):
        self.ue_ips = {client: f"10.45.0.{i + 2}" for i, client in enumerate(clients)}

    @classmethod
    async def setup(cls, manager, *, server, interface, clients):
        if server == "node9":
            raise ValueError("Unknown server node 'node9'; nodes: ['node1']")
        cls.managers.append(type(manager).__name__)
        await asyncio.sleep(cls.pause)
        return cls(manager, clients)

    async def serve(self, port):
        await asyncio.sleep(self.pause)

    async def client(self, client, direction, duration, port, *options):
        self.options.append(options)
        gate = getattr(type(self), "gate", None)
        if gate is not None:
            await gate.wait()
        if direction == "uplink":
            return {"error": "unable to connect to server"}
        received = {"bits_per_second": 98.765e6}
        return {"end": {"sum_sent": {"bits_per_second": 1e8, "retransmits": 3}, "sum_received": received}}


class UEManagement:
    """IFRAN's UE manager, which needs the gNB addresses of a deployed RAN."""

    def __init__(self, preceding):
        self.deployment_model = preceding.deployment_model


TEST = {"server": "node1", "interface": "oaitun_ue1"}


async def test_a_ran_without_addresses_cannot_run_traffic():
    answer = await error(nador(), "run_traffic", clients=["sim_ue"], directions=["downlink"], **TEST)
    assert "reference gNB/DU 'gnb' with unknown address" in answer


async def test_traffic_runs_from_the_ues_and_is_recorded_in_the_experiment(tmp_path, http, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    FakeIperf.managers.clear()
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    assert "Unknown server node 'node9'" in await error(
        server, "run_traffic", clients=["ue1"], directions=["downlink"], server="node9", interface="oaitun_ue1"
    )
    assert "less than or equal to 120" in await error(
        server, "run_traffic", clients=["ue1"], directions=["downlink"], seconds=600, **TEST
    )
    answer = await call(server, "run_traffic", clients=["ue1"], directions=["downlink"], seconds=5, **TEST)
    assert (answer["action"], answer["planned"]) == (None, [])  # 5 s: answered at once
    (test,) = answer["tests"]
    assert test == {
        "test": "ue1_downlink_1",
        "seconds": 5,
        "options": "--parallel 4",
        "address": "10.45.0.2",
        "saved": None,
        "sent_mbps": 100.0,
        "received_mbps": 98.77,
        "retransmits": 3,
        "lost_percent": None,
        "jitter_ms": None,
        "error": None,
        "ended_section": None,
    }
    await call(server, "run_traffic", clients=["ue1"], directions=["downlink"], **TEST)  # set up once, then reused
    assert FakeIperf.managers == ["UEManagement"]
    (other,) = (await call(server, "run_traffic", clients=["ue2"], directions=["downlink"], **TEST))["tests"]  # for ue2
    assert (other["test"], other["address"]) == ("ue2_downlink_3", "10.45.0.3")
    await call(
        server,
        "run_traffic",
        clients=["ue1"],
        directions=["downlink"],
        server="node1",
        interface="ppp0",
        physical_ues=True,
    )
    assert FakeIperf.managers == ["UEManagement", "UEManagement", "ProvisioningManagement"]
    experiment = (await call(server, "start_experiment", name="load"))["experiment"]
    traffic = {"clients": ["ue1"], "directions": ["uplink"], "experiment": experiment}
    (failed,) = (await call(server, "run_traffic", **traffic, **TEST))["tests"]
    assert failed["error"] == "unable to connect to server"
    assert failed["saved"].endswith("ue1_uplink_5.json")
    run = await call(server, "finish_experiment", experiment=experiment)
    assert run["iperf"] == ["ue1_uplink_5  ERROR unable to connect to server"]
    assert [line for line in run["timeline"] if "ue1_uplink_5" in line]  # the test is a section of the run


async def test_a_traffic_test_ends_the_marked_section_so_sections_never_overlap(tmp_path, http, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="load"))["experiment"]
    await call(server, "mark_section", experiment=experiment, name="idle")
    traffic = {"clients": ["ue1"], "directions": ["downlink"], "experiment": experiment}
    (test,) = (await call(server, "run_traffic", **traffic, **TEST))["tests"]
    assert test["ended_section"] == "idle"
    assert "No section is open" in await error(server, "mark_section", experiment=experiment)  # nothing left open
    await call(server, "finish_experiment", experiment=experiment)
    events = [json.loads(line) for line in (tmp_path / experiment / "timeline_events.jsonl").read_text().splitlines()]
    sections = [(e["name"], e["phase"]) for e in events if e.get("level") == "section"]
    assert sections == [("idle", "start"), ("idle", "end"), (test["test"], "start"), (test["test"], "end")]


async def test_a_test_section_holds_the_traffic_only_not_the_iperf3_setup(tmp_path, http, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    monkeypatch.setattr(FakeIperf, "pause", 0.3)
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="load"))["experiment"]
    await call(server, "mark_section", experiment=experiment, name="idle")
    traffic = {"clients": ["ue1"], "directions": ["downlink"], "experiment": experiment}
    (test,) = (await call(server, "run_traffic", **traffic, **TEST))["tests"]
    await call(server, "finish_experiment", experiment=experiment)
    events = [json.loads(line) for line in (tmp_path / experiment / "timeline_events.jsonl").read_text().splitlines()]
    when = {(e["name"], e["phase"]): e["epoch"] for e in events if e.get("level") == "section"}
    assert when[test["test"], "start"] - when["idle", "end"] >= 0.6  # the setup and the server start: no section
    assert when[test["test"], "end"] - when[test["test"], "start"] < 0.3  # the traffic only


class TimedIperf(FakeIperf):
    """iperf3 with a report that times the test: it started at T0 and lasted 20 s."""

    async def client(self, client, direction, duration, port, *options):
        report = await super().client(client, direction, duration, port, *options)
        report["start"] = {"timestamp": {"timesecs": 1_700_000_005}}
        report["end"]["sum_sent"]["end"] = 20.0
        return report


async def test_a_test_section_is_the_traffic_as_iperf3_times_it(tmp_path, http, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", TimedIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="load"))["experiment"]
    traffic = {"clients": ["ue1"], "directions": ["downlink"], "experiment": experiment}
    (test,) = (await call(server, "run_traffic", **traffic, **TEST))["tests"]
    await call(server, "finish_experiment", experiment=experiment)
    events = [json.loads(line) for line in (tmp_path / experiment / "timeline_events.jsonl").read_text().splitlines()]
    when = {e["phase"]: e["epoch"] for e in events if e["name"] == test["test"]}
    assert when == {"start": 1_700_000_005.0, "end": 1_700_000_025.0}


async def test_traffic_takes_iperf3_s_options_and_gives_udp_s_loss(tmp_path, monkeypatch):
    class UdpIperf(FakeIperf):
        async def client(self, *args):
            report = await super().client(*args)
            report["end"]["sum"] = {"lost_percent": 1.234, "jitter_ms": 0.63539}
            return report

    monkeypatch.setattr(traffic_tools, "Iperf", UdpIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    server = nador(runs=tmp_path)
    traffic = {"clients": ["ue1"], "directions": ["downlink"], **TEST}
    (test,) = (await call(server, "run_traffic", **traffic, options={"udp": True, "bitrate": "50M"}))["tests"]
    assert FakeIperf.options[-1] == ("--parallel", "1", "--udp", "--bitrate", "50M")
    assert (test["options"], test["lost_percent"], test["jitter_ms"]) == (
        "--parallel 1 --udp --bitrate 50M",
        1.23,
        0.635,
    )
    await call(server, "run_traffic", **traffic, options={"parallel": 8, "set_mss": 1200, "no_delay": True})
    assert FakeIperf.options[-1] == ("--parallel", "8", "--set-mss", "1200", "--no-delay")


@pytest.mark.parametrize(
    "options", [{"logfile": "/etc/passwd"}, {"file": "/etc/shadow"}, {"congestion": "bbr --file x"}, {"bitrate": "-1"}]
)
async def test_traffic_refuses_what_is_not_a_safe_iperf3_option(tmp_path, monkeypatch, options):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    ran = len(FakeIperf.options)
    await error(nador(runs=tmp_path), "run_traffic", clients=["ue1"], directions=["downlink"], options=options, **TEST)
    assert len(FakeIperf.options) == ran


def test_the_seconds_iperf3_omits_are_not_in_the_section():
    report = {
        "start": {"timestamp": {"timesecs": 100}, "test_start": {"omit": 3}},
        "end": {"sum_sent": {"end": 10.0}},
    }
    assert traffic_tools._iperf_time_window(report) == (103.0, 113.0)


async def test_iperf3_is_set_up_again_when_ifran_changes_the_network(tmp_path, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    FakeIperf.managers.clear()
    files = ifran_files(tmp_path)
    server = build_server(NadorTools(manager(profile()), runs=tmp_path, ifran_model_file=files["ifran_model_file"]))
    traffic = {"clients": ["ue1"], "directions": ["downlink"], **TEST}
    await call(server, "run_traffic", **traffic)
    await call(server, "run_traffic", **traffic)
    assert FakeIperf.managers == ["UEManagement"]  # reused
    later = files["ifran_model_file"].stat().st_mtime + 10
    os.utime(files["ifran_model_file"], (later, later))  # IFRAN deployed the UEs again: they may have new addresses
    await call(server, "run_traffic", **traffic)
    assert FakeIperf.managers == ["UEManagement", "UEManagement"]


async def test_several_ues_and_both_directions_run_in_one_call_one_test_after_the_other(tmp_path, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    FakeIperf.managers.clear()
    server = nador(runs=tmp_path)
    answer = await call(server, "run_traffic", clients=["ue1", "ue2", "ue1"], directions=["downlink", "uplink"], **TEST)
    assert [t["test"] for t in answer["tests"]] == ["ue1_downlink_1", "ue1_uplink_2", "ue2_downlink_3", "ue2_uplink_4"]
    assert [t["address"] for t in answer["tests"]] == ["10.45.0.2", "10.45.0.2", "10.45.0.3", "10.45.0.3"]
    assert FakeIperf.managers == ["UEManagement"]  # iperf3 set up once, for both UEs


async def test_a_long_batch_runs_in_the_background_and_holds_the_experiment(tmp_path, http, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    gate = asyncio.Event()
    monkeypatch.setattr(FakeIperf, "gate", gate, raising=False)
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="load"))["experiment"]
    traffic = {"clients": ["ue1", "ue2"], "directions": ["downlink"], "seconds": 90, "experiment": experiment}
    started = await call(server, "run_traffic", **traffic, **TEST)  # 2 x 90 s: over 120 s, in the background
    assert started["tests"] == []
    assert started["planned"] == ["ue1 downlink", "ue2 downlink"]
    assert "still running" in await error(server, "finish_experiment", experiment=experiment)
    gate.set()
    done = await ended(server, {"action": started["action"]})
    assert done["output"] == {
        "ue1_downlink_1": "sent 100.0 Mb/s, received 98.77 Mb/s, retransmits 3 (--parallel 4)",
        "ue2_downlink_2": "sent 100.0 Mb/s, received 98.77 Mb/s, retransmits 3 (--parallel 4)",
    }
    run = await call(server, "finish_experiment", experiment=experiment)
    assert run["iperf"][0].startswith("ue1_downlink_1")


# What the RAN needs, through IFRAN


async def test_a_deployed_ran_gets_the_steps_to_deploy_it_again_with_the_settings(tmp_path):
    net = network(ran="ocudu")
    gnb = net.deployment_model.ran.components["gnb"]
    gnb.is_installed, gnb.network_info = True, "10.244.0.9"  # deployed without the settings
    server = build_server(NadorTools(manager(profile(), net), runs=tmp_path))
    refused = await error(server, "set_metric", metric="ran_kpis", options=options("ran_kpis"))
    assert "ran_kpis needs settings in the RAN first: ifran_remove(layer='ues'), ifran_remove(layer='ran')" in refused
    needed = await call(server, "get_ran_settings", metric="ran_kpis")  # true: the options' defaults
    assert (needed["satisfied"], needed["problems"]) == (False, [])
    assert needed["steps"].endswith("then nador_set_metric('ran_kpis'), then ifran_deploy(layer='ues')")
    assert needed["ifran_configure"]["layer"] == "ran"
    assert gnb.is_installed  # IFRAN's model is left as it is


async def test_without_ifran_s_file_nador_runs_alone_on_its_saved_model(tmp_path):
    server = build_server(NadorTools(manager(profile()), runs=tmp_path, ifran_model_file=tmp_path / "missing.yaml"))
    assert "IFRAN's deployment model file" in await error(server, "set_metric", metric="rtt", running=False)
    alone = build_server(NadorTools(manager(profile()), runs=tmp_path))
    assert "rtt is not deployed" in await error(alone, "set_metric", metric="rtt", running=False)


def recorded_run(runs, name="run1"):
    """A run folder as ExperimentRun saves it: a baseline, a traffic section, and an RTT that rises with traffic."""
    directory = runs / name
    directory.mkdir(parents=True)
    t0 = 1_700_000_000.0
    (directory / "experiment_metadata.json").write_text(json.dumps({"name": "iperf", "status": "completed"}))
    events = [("baseline", 0, 10), ("traffic", 10, 30)]
    (directory / "timeline_events.jsonl").write_text(
        "".join(
            json.dumps({"level": "section", "phase": phase, "name": section, "epoch": t0 + at, "status": "completed"})
            + "\n"
            for section, start, end in events
            for phase, at in (("start", start), ("end", end))
        )
    )
    query = "rate(gtp_teid_latency_observed_ns_sum[5s]) / rate(gtp_teid_latency_observed_ns_count[5s]) / 1000000"
    rows = ["query_name,query,timestamp,value,metric_json"]
    for t in range(30):
        value = 10 + (0.5 if t % 2 else -0.5) + (30 if t >= 15 else 0)
        labels = json.dumps({"imsi": "001010000000101", "probe_role": "upf"}).replace('"', '""')
        rows.append(f'direct_mean_ms_5s,"{query}",{t0 + t},{value},"{labels}"')
    (directory / "prometheus_timeseries.csv").write_text("\n".join(rows) + "\n")
    return name


async def test_where_a_run_changed_comes_with_its_evidence(tmp_path):
    run = recorded_run(tmp_path)
    server = nador(runs=tmp_path)
    found = await call(server, "find_shifts", run=run)
    assert found["counts"] == {"shift": 1, "starts": 0, "stops": 0}
    (shift,) = found["shifts"]
    assert shift["about"]["series"] == '{imsi="001010000000101",probe_role="upf"}'
    assert (shift["offset"], shift["before"], shift["after"]) == (15.0, 9.5, 40.5)
    assert (shift["about"]["unit"], shift["about"]["better"]) == ("ms", "lower")
    assert shift["about"]["query"].startswith("rate(gtp_teid_latency_observed_ns_sum")


def compressed_run(runs, rise_at, name="run2"):
    """A run as NADOR records it now: its samples in prometheus_timeseries.csv.gz, the query text in the summary."""
    directory = runs / name
    directory.mkdir(parents=True, exist_ok=True)
    t0 = 1_700_000_000.0
    (directory / "experiment_metadata.json").write_text(json.dumps({"name": "iperf", "status": "completed"}))
    (directory / "timeline_events.jsonl").write_text(
        "".join(
            json.dumps({"level": "section", "phase": phase, "name": "run", "epoch": t0 + at, "status": "completed"})
            + "\n"
            for phase, at in (("start", 0), ("end", 30))
        )
    )
    query = "rate(gtp_teid_latency_observed_ns_sum[5s]) / rate(gtp_teid_latency_observed_ns_count[5s]) / 1000000"
    summary = {"queries": [{"name": "direct_mean_ms_5s", "query": query, "rows": 30}]}
    (directory / "prometheus_export_summary.json").write_text(json.dumps(summary))
    with gzip.open(directory / "prometheus_timeseries.csv.gz", "wt", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["query_name", "timestamp", "value", "metric_json"])
        for t in range(30):
            value = 10 + (0.5 if t % 2 else -0.5) + (30 if t >= rise_at else 0)
            writer.writerow(["direct_mean_ms_5s", t0 + t, value, json.dumps({"imsi": "001010000000101"})])
    return name


async def test_a_compressed_run_is_analysed_and_read_again_when_it_changes(tmp_path):
    server = nador(runs=tmp_path)
    run = compressed_run(tmp_path, rise_at=15)
    (shift,) = (await call(server, "find_shifts", run=run))["shifts"]
    assert shift["offset"] == 15.0
    assert shift["about"]["query"].startswith("rate(gtp_teid_latency_observed_ns_sum")  # from the summary
    compressed_run(tmp_path, rise_at=20)  # collected again: the cached reading is stale
    samples = tmp_path / run / "prometheus_timeseries.csv.gz"
    os.utime(samples, (samples.stat().st_atime, samples.stat().st_mtime + 10))
    (shift,) = (await call(server, "find_shifts", run=run))["shifts"]
    assert shift["offset"] == 20.0


async def test_only_the_last_run_read_is_kept_in_memory(tmp_path):
    tools = NadorTools(manager(profile()), runs=tmp_path)
    server = build_server(tools)
    first, second = recorded_run(tmp_path, "run1"), recorded_run(tmp_path, "run2")
    await call(server, "find_shifts", run=first)
    await call(server, "find_shifts", run=second)
    assert list(tools._loaded_run) == list(tools._shifts_found) == [second]


def test_the_example_profile_of_the_guide_is_one_nador_accepts():
    guide = (Path(mcp_tools.__file__).parent / "profiles.md").read_text()
    example = re.search(r"## Example.*?```yaml\n(.*?)```", guide, re.DOTALL).group(1)
    validate_deployment(yaml.safe_load(example))


async def test_windows_are_summarized_and_compared_as_the_agent_chooses(tmp_path):
    run = recorded_run(tmp_path)
    server = nador(runs=tmp_path)
    (summary,) = (await call(server, "summarize", run=run, contains="001010000000101", window="15:30"))["summaries"]
    (difference,) = (await call(server, "compare_windows", run=run, a="baseline", b="15:30"))["differences"]
    assert (summary["summary"]["window"], summary["summary"]["samples"]) == ("15:30", 15)
    assert (summary["summary"]["minimum"], summary["summary"]["maximum"]) == (39.5, 40.5)
    assert (difference["a"]["median"], difference["b"]["median"], difference["change"]) == (10.0, 40.5, 30.5)


async def test_the_timeline_and_what_happened_around_a_moment(tmp_path):
    run = recorded_run(tmp_path)
    server = nador(runs=tmp_path)
    timeline = await call(server, "get_timeline", run=run)
    near = await call(server, "get_around", run=run, offset=15, within=1)
    assert [event["what"] for event in timeline["events"]][:2] == [
        "section baseline started",
        "section baseline ended (completed)",
    ]
    assert near["events"][0]["kind"] == "shift"
    assert near["events"][0]["offset"] == 15.0


async def test_an_unknown_run_or_window_is_a_tool_error_that_says_what_exists(tmp_path):
    run = recorded_run(tmp_path)
    async with Client(nador(runs=tmp_path)) as client:
        unknown = await client.call_tool("nador_find_shifts", {"run": "../etc"})
        window = await client.call_tool("nador_summarize", {"run": run, "contains": "x", "window": "idle"})
        prompts = (await client.list_prompts()).prompts
        prompt = await client.get_prompt("analyze_run", {"run": run})
    assert unknown.is_error
    assert "Unknown run" in unknown.content[0].text
    assert window.is_error
    assert "['baseline', 'traffic']" in window.content[0].text
    assert [p.name for p in prompts] == ["new_monitoring", "analyze_run"]
    assert "do not assume a baseline" in prompt.messages[0].content.text


async def test_an_experiment_can_record_every_metric_of_the_registry(tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(float(q["start"]), "1")]))
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    experiment = (await call(server, "start_experiment", name="all", all_metrics=True))["experiment"]
    await call(server, "mark_section", experiment=experiment, name="work")
    await call(server, "finish_experiment", experiment=experiment)
    summary = json.loads((tmp_path / experiment / "prometheus_export_summary.json").read_text())
    assert {"registry_ran", "registry_core", "registry_user_plane"} <= {query["name"] for query in summary["queries"]}


# Deploying the monitoring


def ifran_files(directory, *, installed=True):
    """The two files ifran-mcp keeps: an Open5GS core and an OAI gNB, deployed up to the RAN."""
    net = network()
    model = net.deployment_model.model_dump(mode="json")
    for layer in ("core", "ran"):
        for index, component in enumerate(model[layer]["components"].values()):
            component["is_installed"] = installed
            if installed:
                component["network_info"] = f"10.244.0.{index + 2}"  # IFRAN records the pod address on install
    metamodel, deployment = directory / "metamodel.yaml", directory / "deployment_model.yaml"
    metamodel.write_text(yaml.safe_dump(net.metamodel.model_dump(mode="json")))
    deployment.write_text(yaml.safe_dump(model))
    return {"metamodel_file": metamodel, "ifran_model_file": deployment}


def undeployed(tmp_path, **kwargs):
    return NadorTools(None, runs=tmp_path, model_file=tmp_path / "monitoring_model.yaml", **kwargs)


async def test_with_no_monitoring_yet_the_tools_say_how_to_deploy_it(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    assert (await call(server, "get_monitoring"))["next"].startswith("No monitoring deployed yet")
    assert yaml.safe_load(await resource(server, "nador://profile"))["next"].startswith("No monitoring deployed yet")
    assert sorted(json.loads(await resource(server, "nador://network"))["ran"]) == ["gnb"]
    assert "## Targets" in await resource(server, "nador://guide/profiles")


async def test_a_profile_is_checked_against_the_network_before_anything_is_deployed(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    good = await call(server, "check_profile", profile=yaml.safe_dump(profile(metrics={"rtt": options("rtt")})))
    assert good["ok"], good["problems"]
    assert good["metrics"] == ["rtt"]
    assert "gnb (gnb)" in good["targets"]
    unknown = profile(targets=[{**PROFILE_TARGETS["gnb"], "component": "gnb9"}])
    assert not (await call(server, "check_profile", profile=yaml.safe_dump(unknown)))["ok"]
    assert "not valid YAML" in (await call(server, "check_profile", profile="metrics: ["))["problems"][0]


async def test_a_short_profile_names_its_metrics_and_the_targets_are_found(ansible, tmp_path):
    tools = undeployed(tmp_path, **ifran_files(tmp_path))
    server = build_server(tools)
    short = "metrics: [throughput, ran_logs, {rtt: {packet_pairing: true}}]"
    checked = await call(server, "check_profile", profile=short)
    assert checked["ok"], checked["problems"]
    assert checked["metrics"] == ["ran_logs", "throughput", "rtt"]
    assert sorted(checked["targets"]) == ["amf (amf)", "gnb (gnb)", "smf (smf)", "upf (upf)"]
    deployed = await ended(server, await call(server, "deploy_monitoring", profile=short))
    assert deployed["state"] == "done", deployed["error"]
    deployed_profile = tools.monitoring.deployment_model.monitoring
    assert deployed_profile.metrics.rtt.packet_pairing
    assert deployed_profile.metrics.ngap is None
    assert {target.component: target.metrics_port for target in deployed_profile.targets} == {
        "amf": 9090,
        "smf": 9090,
        "upf": 9090,
        "gnb": None,  # an OAI gNB exports nothing without ran_kpis
    }


@pytest.mark.parametrize(
    ("ran", "layout", "metrics", "targets"),
    [
        (
            "oai",
            "cucp-cuup-2du",
            {"ran": {"ran_kpis": True}},
            {"cucp": None, "cuup": "gnb", "du01": None, "du02": None},
        ),
        ("oai", "cucp-cuup-2du", {"ran": {"ran_kpis": False}}, {"cuup": "gnb"}),
        ("ocudu", "cu-du", {"ran": {"ran_kpis": {}}}, {"cu": "gnb"}),  # NADOR finds OCUDU's KPIs by itself
    ],
)
def test_the_usual_targets_follow_the_ran_s_split(ran, layout, metrics, targets):
    model = network(ran=ran, layout=layout).deployment_model
    found = [target for target in monitoring_tools._usual_targets(model, metrics) if target["category"] == "ran"]
    assert {target["component"]: target.get("role") for target in found} == targets
    assert all(
        target.get("metrics_port") == (9090 if ran == "oai" and metrics["ran"]["ran_kpis"] else None)
        for target in found
    )


async def test_a_short_profile_says_what_it_cannot_do(tmp_path):
    files = ifran_files(tmp_path)
    server = build_server(undeployed(tmp_path, **files))
    (unknown,) = (await call(server, "check_profile", profile="metrics: [latency]"))["problems"]
    assert unknown.startswith("metrics: unknown metric 'latency'; metrics: ran_kpis, csi")
    model = yaml.safe_load(files["ifran_model_file"].read_text())
    model["core"]["components"]["upf"]["multus"] = {"enabled": True}
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    (multus,) = (await call(server, "check_profile", profile="metrics: [throughput]"))["problems"]
    assert multus == "targets: upf uses Multus: write the targets, with the interface to capture on"


async def test_ran_kpis_on_an_oai_ran_deployed_without_nador_s_charts_asks_to_deploy_it_again_with_them(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    kpis = profile(metrics={"ran_kpis": options("ran_kpis")})
    (problem,) = (await call(server, "check_profile", profile=yaml.safe_dump(kpis)))["problems"]
    assert problem.startswith("ran_kpis or csi need settings in the RAN, applied before it is deployed. Call ifran_co")
    assert "assets/ran/oai/oai-gnb" in problem  # NADOR's OAI charts: the metrics-parser sidecar
    assert "ifran_remove(layer='ran') first, since the RAN is deployed without them" in problem


async def test_a_metrics_port_an_oai_gnb_does_not_serve_yet_is_a_warning(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    scraped = profile(targets=[{**PROFILE_TARGETS["gnb"], "metrics_port": 9090}])
    checked = await call(server, "check_profile", profile=yaml.safe_dump(scraped))
    assert checked["ok"], checked["problems"]
    assert checked["warnings"] == [
        (
            "gnb: nothing serves metrics_port 9090 before ran_kpis is on (NADOR's OAI charts): its scrape target is "
            "down until then"
        )
    ]


async def test_before_the_ran_is_deployed_the_check_says_what_it_needs(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path, installed=False)))
    kpis = profile(metrics={"ran_kpis": options("ran_kpis")})
    settings, not_deployed = (await call(server, "check_profile", profile=yaml.safe_dump(kpis)))["problems"]
    assert "assets/ran/oai/oai-gnb" in settings
    assert "then ifran_deploy(layer='ran'), then check the profile again" in settings
    assert not_deployed.startswith("The RAN is not deployed (gnb)")


async def test_the_ran_must_be_deployed_before_the_monitoring(tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path, installed=False)))
    (problem,) = (await call(server, "check_profile", profile=yaml.safe_dump(profile())))["problems"]
    assert problem.startswith("The RAN is not deployed (gnb): ifran_deploy(layer='ran') first")


async def test_the_monitoring_is_deployed_saved_and_then_changed_by_metric(ansible, tmp_path):
    files = ifran_files(tmp_path)
    tools = undeployed(tmp_path, **files)
    server = build_server(tools)

    def restarted():  # what nador-mcp reads at its next start
        model = tmp_path / "monitoring_model.yaml"
        return MonitoringManagement.from_yaml_files(files["metamodel_file"], model).deployment_model.monitoring

    started = await call(server, "deploy_monitoring", profile=yaml.safe_dump(profile(metrics={"rtt": options("rtt")})))
    deployed = await ended(server, started)
    assert deployed["state"] == "done", deployed["error"]
    assert deployed["output"]["metrics"] == "rtt"
    assert "monitoring-controller" in ansible.releases("install")
    assert restarted().metrics.available("rtt")
    assert [m["metric"] for m in (await call(server, "get_monitoring"))["profile"]] == ["rtt"]
    assert "deployed already" in await error(server, "deploy_monitoring", profile=yaml.safe_dump(profile()))
    await ended(server, await call(server, "remove_metric", metric="rtt"))
    assert not restarted().metrics.available("rtt")  # the file follows each change


async def test_a_profile_with_every_metric_off_deploys_the_base_only(ansible, tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    deployed = await ended(server, await call(server, "deploy_monitoring", profile=yaml.safe_dump(profile())))
    assert deployed["state"] == "done", deployed["error"]
    assert deployed["output"]["metrics"] == ""
    assert "monitoring-controller" not in ansible.releases("install")


async def test_options_left_out_take_their_defaults_and_wrong_ones_are_refused_before_anything_starts(
    ansible, tmp_path
):
    net = network()
    net.deployment_model.nodes["node1"].ssh_info.hostname = "192.0.2.7"
    tools = NadorTools(manager(profile(), net), runs=tmp_path)
    await tools.monitoring.deploy(quiet=True)
    server = build_server(tools)
    refused = await error(server, "set_metric", metric="upf_transit", options={"peer": "node1"})
    assert "Invalid options for upf_transit" in refused  # test_port has no default
    assert not (await call(server, "get_actions"))["actions"]  # refused in the call: no action started
    started = await call(server, "set_metric", metric="upf_transit", options={"peer": "node1", "test_port": 5201})
    assert (await ended(server, started))["state"] == "done"
    transit = tools.monitoring.deployment_model.monitoring.metrics.upf_transit
    assert (str(transit.peer), transit.on_demand) == ("192.0.2.7", False)  # the node's address, the default
    await ended(server, await call(server, "set_metric", metric="rtt", options={"at": ["upf"]}))
    assert tools.monitoring.deployment_model.monitoring.metrics.rtt.packet_pairing is False


async def test_traffic_needs_no_monitoring(tmp_path, monkeypatch):
    monkeypatch.setattr(traffic_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(traffic_tools, "UEManagement", UEManagement)
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    (test,) = (await call(server, "run_traffic", clients=["ue1"], directions=["downlink"], seconds=5, **TEST))["tests"]
    assert test["received_mbps"] == 98.77
    files = ifran_files(tmp_path)
    files["ifran_model_file"].unlink()  # IFRAN has no network yet
    server = build_server(undeployed(tmp_path, **files))
    assert "does not exist: IFRAN writes it" in await error(
        server, "run_traffic", clients=["ue1"], directions=["downlink"], **TEST
    )


async def test_the_monitoring_is_removed_and_its_model_kept_aside(ansible, tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    run_options = {"collect_setup": False, "collect_ue_context": False}
    tools = undeployed(tmp_path, **ifran_files(tmp_path), run_options=run_options)
    server = build_server(tools)
    await ended(server, await call(server, "deploy_monitoring", profile=yaml.safe_dump(profile())))
    experiment = (await call(server, "start_experiment", name="idle"))["experiment"]
    assert "nador_finish_experiment first" in await error(server, "remove_monitoring")
    await call(server, "finish_experiment", experiment=experiment)
    removed = await ended(server, await call(server, "remove_monitoring"))
    assert removed["state"] == "done", removed["error"]
    assert removed["output"]["previous"].startswith(str(tmp_path / "monitoring_model."))
    assert not (tmp_path / "monitoring_model.yaml").exists()
    assert "nador_deploy_monitoring" in (await call(server, "get_monitoring"))["next"]
    assert "nothing to remove" in await error(server, "remove_monitoring")


async def test_the_monitoring_is_forgotten_when_ifran_s_cluster_is_gone(ansible, tmp_path):
    files = ifran_files(tmp_path)
    model = yaml.safe_load(files["ifran_model_file"].read_text())
    model["nodes"]["node1"]["k8s_status"] = "in_cluster"
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    server = build_server(undeployed(tmp_path, **files))
    await ended(server, await call(server, "deploy_monitoring", profile=yaml.safe_dump(profile())))
    assert (await call(server, "get_monitoring"))["profile"] == []
    model["nodes"]["node1"]["k8s_status"] = "not_configured"  # ifran_remove(layer='k8s')
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    assert "no Kubernetes cluster any more" in await error(server, "get_monitoring")
    assert not (tmp_path / "monitoring_model.yaml").exists()


async def test_the_ran_settings_are_given_before_any_monitoring_with_a_node_for_csi(tmp_path):
    files = ifran_files(tmp_path, installed=False)
    model = yaml.safe_load(files["ifran_model_file"].read_text())
    model["ran"]["components"]["gnb"]["node_name"] = None
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    server = build_server(undeployed(tmp_path, **files))
    kpis = await call(server, "get_ran_settings", metric="ran_kpis")
    csi = await call(server, "get_ran_settings", metric="csi")
    assert kpis["steps"].endswith("then ifran_deploy(layer='ran'), then nador_deploy_monitoring")
    assert not csi["problems"]
    gnb = csi["ifran_configure"]["components"]["gnb"]
    assert gnb["node_name"] == "node1"
    assert gnb["extra_env_vars"]["CSI_LOGGING_ENABLED"] == "1"


async def test_a_profile_names_a_node_as_peer_once_it_has_an_address(tmp_path):
    files = ifran_files(tmp_path)
    transit = profile(metrics={"upf_transit": options("upf_transit", peer="node1", test_port=5201)})
    server = build_server(undeployed(tmp_path, **files))
    transit["targets"][0]["container"] = "amf1"
    no_address, container = (await call(server, "check_profile", profile=yaml.safe_dump(transit)))["problems"]
    assert "node1 has no address yet" in no_address
    assert container == "target amf: its container is named amf, not amf1"
    transit["targets"][0]["container"] = "amf"
    model = yaml.safe_load(files["ifran_model_file"].read_text())
    model["nodes"]["node1"]["ssh_info"]["hostname"] = "192.0.2.7"
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    checked = await call(server, "check_profile", profile=yaml.safe_dump(transit))
    assert checked["ok"], checked["problems"]


async def test_one_way_probes_at_several_anchors_need_no_image_in_the_profile(tmp_path):
    files = ifran_files(tmp_path)
    second = {**PROFILE_TARGETS["gnb"], "component": "gnb2"}
    several = profile(metrics={"n3_one_way": options("n3_one_way")}, targets=[*PROFILE_TARGETS, second])
    problems = (
        await call(build_server(undeployed(tmp_path, **files)), "check_profile", profile=yaml.safe_dump(several))
    )["problems"]
    assert problems == ["targets: Unknown ran component 'gnb2'"]  # not images.controller


async def test_a_missing_core_or_network_is_said_with_what_to_do(tmp_path):
    files = ifran_files(tmp_path)
    model = yaml.safe_load(files["ifran_model_file"].read_text())
    for component in model["core"]["components"].values():
        component |= {"namespace": None, "is_installed": False}
    files["ifran_model_file"].write_text(yaml.safe_dump(model))
    server = build_server(undeployed(tmp_path, **files))
    (problem,) = (await call(server, "check_profile", profile=yaml.safe_dump(profile())))["problems"]
    assert problem == "The core is not deployed (amf, smf, upf): ifran_deploy(layer='core') first"
    files["ifran_model_file"].unlink()
    network_resource = json.loads(await resource(server, "nador://network"))
    assert network_resource["network"] is None
    assert "ifran_new_network" in network_resource["next"]


async def test_before_any_network_the_checks_say_to_make_one(tmp_path):
    files = {"metamodel_file": tmp_path / "metamodel.yaml", "ifran_model_file": tmp_path / "deployment_model.yaml"}
    server = build_server(undeployed(tmp_path, **files))
    for tool, arguments in (
        ("get_ran_settings", {"metric": "ran_kpis"}),
        ("get_ran_settings", {"metric": "csi"}),
        ("check_profile", {"profile": yaml.safe_dump(profile())}),
    ):
        assert "No network yet: IFRAN's server makes one" in await error(server, tool, **arguments)


@pytest.fixture
def fronthaul_files(tmp_path):
    """IFRAN's files, with a chart of its own on a gNB that is not deployed."""

    def written(**fields):
        files = ifran_files(tmp_path, installed=False)
        model = yaml.safe_load(files["ifran_model_file"].read_text())
        model["ran"]["components"]["gnb"] |= fields
        files["ifran_model_file"].write_text(yaml.safe_dump(model))
        return files

    return written


async def test_the_o_ran_7_2_chart_gets_the_metrics_parser_and_the_user_s_own_one_a_warning(tmp_path, fronthaul_files):
    server = build_server(undeployed(tmp_path, **fronthaul_files(custom_chart_path=str(fronthaul.CHART))))
    ours = await call(server, "get_ran_settings", metric="ran_kpis")
    changed = ours["ifran_configure"]["components"]["gnb"]
    assert list(changed) == ["extra_env_vars"]  # its chart stays
    assert "oai-gnb-metrics-parser" in changed["extra_env_vars"]["METRICS_PARSER_IMAGE"]
    assert ours["warnings"] == []
    server = build_server(undeployed(tmp_path, **fronthaul_files(custom_chart_path=str(fronthaul.CHART), **changed)))
    assert (await call(server, "get_ran_settings", metric="ran_kpis"))["satisfied"]
    (tmp_path / "templates").mkdir()
    server = build_server(undeployed(tmp_path, **fronthaul_files(custom_chart_path=str(tmp_path))))
    (warning,) = (await call(server, "get_ran_settings", metric="ran_kpis"))["warnings"]
    assert warning.startswith("gnb: ran_kpis finds no metrics-parser container")


async def test_tcp_flows_names_a_secret_that_is_created_when_missing(ansible, tmp_path, monkeypatch):
    commands = []

    async def run_node_command(self, *, command, nodes, **_):
        commands.append((nodes, command))
        return ""

    monkeypatch.setattr(base.ProvisioningManagement, "run_node_command", run_node_command)
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    unwritten = await call(server, "check_profile", profile=yaml.safe_dump(profile(metrics={"tcp_flows": True})))
    assert any("the name of a Kubernetes Secret, not its value" in problem for problem in unwritten["problems"])
    flows = options("tcp_flows") | {"identity_secret": "packet-identity"}
    text = yaml.safe_dump(profile(metrics={"tcp_flows": flows}))
    deployed = await ended(server, await call(server, "deploy_monitoring", profile=text))
    assert deployed["state"] == "done", deployed["error"]
    ((nodes, (*_, script)),) = commands
    assert nodes == ["node1"]
    assert "kubectl create secret generic packet-identity -n monitoring --from-file=key=/dev/stdin" in script
    assert "probe-tcp" in ansible.releases("install")


async def test_a_deployment_that_fails_can_be_read_then_removed(ansible, tmp_path):
    server = build_server(undeployed(tmp_path, **ifran_files(tmp_path)))
    text = yaml.safe_dump(profile(metrics={"rtt": options("rtt")}))
    ansible.fail = ("install", "monitoring-controller")
    failed = await ended(server, await call(server, "deploy_monitoring", profile=text))
    assert failed["state"] == "failed"
    assert "monitoring-controller failed" in failed["error"]
    assert "nador_remove_monitoring, then nador_deploy_monitoring" in failed["error"]
    assert "nador_remove_monitoring first" in await error(server, "deploy_monitoring", profile=text)
    installed = set(ansible.releases("install")) - {"monitoring-controller"}
    ansible.fail = None
    assert (await ended(server, await call(server, "remove_monitoring")))["state"] == "done"
    assert installed
    assert installed <= set(ansible.releases("uninstall"))
    assert (await ended(server, await call(server, "deploy_monitoring", profile=text)))["state"] == "done"


async def test_traffic_uses_the_port_that_the_one_way_probes_watch():
    transit = options("upf_transit", peer="192.0.2.7", test_port=5299)
    assert NadorTools(manager(profile(metrics={"upf_transit": transit})))._port_watched() == 5299
    assert NadorTools(manager(profile()))._port_watched() is None


async def test_an_experiment_collects_the_csi_file_when_csi_is_monitored(tmp_path, monkeypatch):
    asked = []

    class Run:
        def __init__(self, *_, **run_options):
            asked.append(run_options["collect_csi"])
            raise ToolError("stop here")

    monkeypatch.setattr(experiments, "ExperimentRun", Run)
    for metrics in ({"csi": options("csi")}, {}):
        await error(nador(metrics, runs=tmp_path), "start_experiment", name="csi")
    assert asked == [True, False]
