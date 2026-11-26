"""The NADOR MCP server, called over the protocol as an agent calls it, with stand-ins of Prometheus, Loki, cluster."""

import json
from contextlib import asynccontextmanager

import pytest
import yaml
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from support import manager, matrix, options, profile

from nador.artifacts import collectors
from nador.artifacts.loki_export import log_query, ran_log_filter
from nador.handover import HandoverReport
from nador.handover.report import Step
from nador.mcp import NadorTools, build_server
from nador.mcp import server as mcp_server
from nador.mcp import tools as mcp_tools

SESSION = {"rtt": options("rtt")}
WRITE_TOOLS = {
    *("start_metric", "stop_metric", "deploy_metric", "remove_metric", "setup_traffic", "run_traffic"),
    *("start_experiment", "start_section", "end_section", "finish_experiment"),
}


def nador(metrics=None, *, read_only=False, **kwargs):
    return build_server(NadorTools(manager(profile(metrics=metrics)), **kwargs), read_only=read_only)


async def call(server: MCPServer, tool: str, /, **arguments):
    """The tool's answer as JSON, or the error the agent reads."""
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    if result.is_error:
        raise AssertionError(text)
    return json.loads(text)


async def error(server: MCPServer, tool: str, /, **arguments) -> str:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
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


async def test_the_network_resource_has_no_credentials():
    network = json.loads(await resource(nador(), "nador://network"))
    assert network["ran"]["gnb"] == {
        "type": "gnb",
        "implementation": "oai",
        "namespace": "ran",
        "node": "node1",
        "installed": False,
    }
    assert network["nodes"] == ["node1"]
    text = json.dumps(network)
    assert "ssh" not in text
    assert "token" not in text


async def test_the_profile_resource_is_the_deployed_profile():
    deployed = yaml.safe_load(await resource(nador(SESSION), "nador://profile"))
    assert deployed["metrics"]["e2e"]["rtt"]["at"] == ["gnb", "upf"]
    assert "components" not in deployed


# Metrics


async def test_metrics_are_listed_by_name():
    answer = await call(nador(), "list_metrics", contains="NGAP_PDU_session_setup_p95")
    assert answer["metrics"] == [
        {
            "name": "ngap_pdu_session_setup_p95_ms_30s",
            "query": NadorTools(manager(profile())).catalog["ngap_pdu_session_setup_p95_ms_30s"],
        }
    ]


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
        ({"name": "latency"}, "Unknown metric 'latency': list_metrics gives the metric names"),
        ({"name": "n3_throughput_bps", "minutes": 600}, "minutes must be between 1 and 60"),
        ({"name": "n3_throughput_bps", "max_series": 0}, "max_series must be between 1 and 50"),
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
        patch.setattr(mcp_tools, "prometheus_connection", refused)
        answer = await error(tools, "query_metric", name="n3_throughput_bps")
    assert "Prometheus is not reachable: Prometheus SSH tunnel failed: Permission denied" in answer


async def test_check_metrics_names_the_failing_targets_and_the_silent_metrics(http):
    targets = [
        {"labels": {"job": "upf"}, "health": "up"},
        {"labels": {"job": "gnb"}, "health": "down", "lastError": "connection refused"},
    ]
    http.routes["/api/v1/targets"] = lambda q: {"status": "success", "data": {"activeTargets": targets}}
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(1.0, "3")])) if "gtp" in q["query"] else matrix()
    answer = await call(
        nador(prometheus_url=http.url), "check_metrics", names=["n3_throughput_bps", "oai_mac_dl_goodput_mbps"]
    )
    assert answer["scrape_targets"]["count"] == 2
    assert [t["labels"]["job"] for t in answer["scrape_targets"]["unhealthy"]] == ["gnb"]
    assert answer["metrics"] == {"available": ["n3_throughput_bps"], "empty": ["oai_mac_dl_goodput_mbps"]}
    assert "Unknown metrics: ['latency']" in await error(nador(), "check_metrics", names=["latency"])


async def test_every_metric_is_checked_by_default(http):
    http.routes["/api/v1/targets"] = lambda q: {"status": "success", "data": {"activeTargets": []}}
    http.routes["/api/v1/query_range"] = lambda q: {"status": "error", "error": "bad query"}
    answer = await call(nador(prometheus_url=http.url), "check_metrics")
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
    assert query["query"] == answer["selector"] == '{namespace="ran", pod=~"oai\\\\-gnb.*"} |= "RRC \\"complete\\""'
    assert (query["direction"], query["limit"]) == ("backward", "5")
    assert answer["lines"] == [
        {"time_ns": 1700000000000000000, "pod": "oai-gnb-0", "container": "gnb", "line": line[:500]}
    ]


async def test_chatty_ran_layers_can_be_left_out_of_a_search(http):
    http.routes["/loki/api/v1/query_range"] = lambda q: {
        "status": "success",
        "data": {"resultType": "streams", "result": []},
    }
    server = nador({"ran_logs": True}, loki_url=http.url)
    answer = await call(server, "search_logs", namespace="ran", quiet_layers=["PHY"], keep_from="warning")
    ((_, query),) = http.requests
    assert answer["dropped_lines_matching"] == ran_log_filter(["PHY"], "warning")
    assert query["query"] == answer["selector"] == log_query('{namespace="ran"}', ran_log_filter(["PHY"], "warning"))
    assert "Unknown RAN log layer 'RADIO'" in await error(server, "search_logs", quiet_layers=["RADIO"])
    assert "keep_from must be one of" in await error(server, "search_logs", quiet_layers=["MAC"], keep_from="loud")


async def test_logs_need_a_log_metric_or_a_loki_url(http):
    assert "No logs are collected" in await error(nador(), "search_logs")
    http.routes["/loki/api/v1/query_range"] = lambda q: (500, {"error": "too many outstanding requests"})
    answer = await error(nador(loki_url=http.url), "search_logs", container="amf", limit=1)
    assert "Loki: Loki query returned HTTP 500" in answer


# UEs and probes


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
    answer = await call(server, "ue_context", limit=10)
    assert answer["ues"] == [{"imsi": "001010000000001", "ue_ip": "10.45.0.2"}]
    assert answer["rntis"] == [rnti]
    assert asked == [
        ("get", "--raw", "/api/v1/namespaces/monitoring/services/http:ue-mapper-api:8080/proxy/inventory/ues?limit=10")
    ]
    assert "The UE mapper is not deployed" in await error(nador(), "ue_context")


async def test_the_inventory_is_read_on_the_control_node(monkeypatch):
    commands = []

    async def run_node_command(self, *, command, nodes, **_):
        commands.append((nodes, command))
        return "{}"

    monkeypatch.setattr(mcp_tools.ProvisioningManagement, "run_node_command", run_node_command)
    assert await NadorTools(manager(profile()))._kubectl("version") == "{}"
    assert commands == [(["node1"], ["kubectl", "--kubeconfig", "/etc/kubernetes/admin.conf", "version"])]


async def test_probes_are_listed_and_switched(ansible):
    monitoring = manager(profile(metrics=SESSION | {"ngap": options("ngap")}))
    await monitoring.deploy(quiet=True)
    server = build_server(NadorTools(monitoring))
    status = {m["metric"]: m for m in (await call(server, "probe_status"))["metrics"]}
    assert status["rtt"] == {"metric": "rtt", "profile_path": "metrics.e2e.rtt", "running": True, "switchable": True}
    assert status["ngap"]["switchable"] is False
    ansible.clear()
    assert await call(server, "stop_metric", metric="rtt") == {"metric": "rtt", "running": False}
    assert await call(server, "start_metric", metric="rtt", imsis=["001010000000001"]) == {
        "metric": "rtt",
        "running": True,
    }
    assert ansible.controller_settings() == [
        {"rtt": {"enabled": False}},
        {"rtt": {"enabled": True, "imsis": ["001010000000001"]}},
    ]
    assert "ngap is not started or stopped by the controller" in await error(server, "start_metric", metric="ngap")
    assert "ngap is not started or stopped by the controller" in await error(server, "stop_metric", metric="ngap")


async def test_every_change_is_recorded_with_the_state_before_and_after(ansible, tmp_path):
    monitoring = manager(profile(metrics=SESSION))
    await monitoring.deploy(quiet=True)
    tools = NadorTools(monitoring, runs=tmp_path)
    server = build_server(tools)
    await call(server, "stop_metric", metric="rtt")
    await error(server, "remove_metric", metric="ngap")
    changes = (await call(server, "list_changes"))["changes"]
    stop, failed = changes
    assert stop["tool"] == "stop_metric"
    assert stop["arguments"] == {"metric": "rtt"}
    assert (stop["before"]["running"], stop["after"]["running"]) == (True, False)
    assert stop["after"]["options"]["on_demand"] is True
    assert failed["error"] == "ngap is not deployed"
    assert "after" not in failed
    logged = [json.loads(line) for line in (tmp_path / "nador_changes.jsonl").read_text().splitlines()]
    assert logged == changes
    assert json.loads(await resource(server, "nador://changes"))["count"] == 2
    lines = [line[9:] for line in mcp_server.RunningServer(None, None, "", tools).changes().splitlines()]
    assert lines == ["stop_metric rtt: running -> deployed, stopped", "remove_metric ngap: FAILED ngap is not deployed"]


def test_the_change_lines_of_traffic_and_experiments():
    def line(tool, arguments, **outcome):
        return mcp_server._change_line(
            {"time": "2026-11-24T12:00:00+00:00", "tool": tool, "arguments": arguments} | outcome
        )

    assert (
        line("run_traffic", {"client": "ue1"}, result={"received_mbps": 98.8})
        == "12:00:00 run_traffic ue1: 98.8 Mbps received"
    )
    assert (
        line("run_traffic", {"client": "ue1"}, result={"error": "no server"}) == "12:00:00 run_traffic ue1: no server"
    )
    assert line("start_experiment", {"name": "load"}, result={"run": "x"}) == "12:00:00 start_experiment load"
    assert line("end_section", {}, result=None) == "12:00:00 end_section"
    deployed = {"deployed": True, "running": True}
    assert (
        line("deploy_metric", {"metric": "rtt"}, before=None, after=deployed)
        == "12:00:00 deploy_metric rtt: off -> running"
    )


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
    monkeypatch.setattr(mcp_tools, "HandoverWatch", Watch)
    monkeypatch.setattr(mcp_tools, "RANManagement", lambda preceding: preceding)
    server = nador()
    assert "Call watch_handover before" in await error(server, "handover_report", ue="1")
    assert await call(server, "watch_handover", source="du1", target="du2") == {
        "watching": {"cucp": "cucp", "source": "du1", "target": "du2"}
    }
    report = await call(server, "handover_report", ue="1")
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


async def test_an_experiment_is_recorded_section_by_section(tmp_path, http, monkeypatch):
    http.routes["/api/v1/query_range"] = lambda q: matrix(({}, [(float(q["start"]), "1")]))
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    options = {"collect_setup": False, "collect_ue_context": False}
    server = nador(runs=tmp_path, run_options=options)
    assert "No experiment is recording" in await error(server, "start_section", name="x")
    assert "No section is open" in await error(server, "end_section")
    started = await call(server, "start_experiment", name="iperf load")
    assert started["run"].endswith("-iperf_load")
    assert "is still recording" in await error(server, "start_experiment", name="again")
    await call(server, "start_section", name="downlink")
    assert "The section 'downlink' is open" in await error(server, "start_section", name="uplink")
    await call(server, "end_section")
    assert "Duplicate section 'downlink'" in await error(server, "start_section", name="downlink")
    await call(server, "start_section", name="uplink")
    run = await call(server, "finish_experiment")  # also ends the open section
    assert run["metadata"]["status"] == "completed"
    assert [line for line in run["timeline"] if "uplink" in line or "downlink" in line]
    assert "experiment_metadata.json" in run["files"]
    assert await call(server, "list_runs") == {
        "runs": [{"run": run["run"], "name": "iperf load", "status": "completed", "warnings": 0}]
    }
    assert await call(server, "read_run", run=run["run"]) == run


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
    assert await call(server, "list_runs") == {"runs": []}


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


def test_the_command_serves_the_saved_deployment_on_stdio(monkeypatch):
    served = []
    monkeypatch.setattr(mcp_server.MonitoringManagement, "from_yaml_files", lambda m, d: manager(profile()))
    monkeypatch.setattr(MCPServer, "run", lambda self, transport: served.append((self, transport)))
    mcp_server.main(["--metamodel", "m.yaml", "--model", "d.yaml", "--read-only", "--prometheus-url", "http://p"])
    ((server, transport),) = served
    assert transport == "stdio"
    assert server.name == "nador"


# Changing what is monitored


async def test_a_metric_is_deployed_and_removed_on_the_running_monitoring(ansible):
    monitoring = manager(profile())
    await monitoring.deploy(quiet=True)
    server = build_server(NadorTools(monitoring))
    ansible.clear()
    answer = await call(server, "deploy_metric", metric="rtt", options=options("rtt"))
    assert answer == {"metric": "rtt", "profile_path": "metrics.e2e.rtt", "deployed": True}
    assert "monitoring-controller" in ansible.releases("install")
    assert monitoring.deployment_model.monitoring.metrics.available("rtt")
    assert await call(server, "remove_metric", metric="rtt") == {"metric": "rtt", "deployed": False}
    assert not monitoring.deployment_model.monitoring.metrics.available("rtt")
    assert "rtt is not deployed" in await error(server, "remove_metric", metric="rtt")
    assert "Unknown metric 'latency'" in await error(server, "deploy_metric", metric="latency")
    async with Client(build_server(NadorTools(monitoring), read_only=True)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert "deploy_metric" not in tools


# Traffic


class FakeIperf:
    managers = []

    def __init__(self, manager, clients):
        self.ue_ips = {client: f"10.45.0.{i + 2}" for i, client in enumerate(clients)}

    @classmethod
    async def setup(cls, manager, *, server, interface, clients):
        if server == "node9":
            raise ValueError("Unknown server node 'node9'; nodes: ['node1']")
        cls.managers.append(type(manager).__name__)
        return cls(manager, clients)

    async def run(self, client, direction, duration):
        if direction == "uplink":
            return {"error": "unable to connect to server"}
        received = {"bits_per_second": 98.765e6}
        return {"end": {"sum_sent": {"bits_per_second": 1e8, "retransmits": 3}, "sum_received": received}}


class UEManagement:
    """IFRAN's UE manager, which needs the gNB addresses of a deployed RAN."""

    def __init__(self, preceding):
        self.deployment_model = preceding.deployment_model


async def test_a_ran_without_addresses_cannot_run_traffic():
    answer = await error(nador(), "setup_traffic", server="node1", interface="oaitun_ue1", clients=["sim_ue"])
    assert "reference gNB/DU 'gnb' with unknown address" in answer


async def test_traffic_runs_from_the_ues_and_is_saved_in_the_recording_run(tmp_path, http, monkeypatch):
    monkeypatch.setattr(mcp_tools, "Iperf", FakeIperf)
    monkeypatch.setattr(mcp_tools, "UEManagement", UEManagement)
    http.routes["/api/v1/query_range"] = lambda q: matrix()
    monkeypatch.setattr(collectors, "prometheus_connection", through(http.url))
    server = nador(runs=tmp_path, run_options={"collect_setup": False, "collect_ue_context": False})
    assert "Call setup_traffic first" in await error(server, "run_traffic", client="ue1", direction="downlink")
    assert "Unknown server node 'node9'" in await error(
        server, "setup_traffic", server="node9", interface="oaitun_ue1", clients=["ue1"]
    )
    setup = await call(server, "setup_traffic", server="node1", interface="oaitun_ue1", clients=["ue1"])
    assert setup == {"server": "node1", "ue_addresses": {"ue1": "10.45.0.2"}}
    await call(server, "setup_traffic", server="node1", interface="ppp0", clients=["ue1"], physical_ues=True)
    assert FakeIperf.managers[-2:] == ["UEManagement", "ProvisioningManagement"]
    assert "Unknown client 'ue2'" in await error(server, "run_traffic", client="ue2", direction="downlink")
    assert "seconds must be between 1 and 120" in await error(
        server, "run_traffic", client="ue1", direction="downlink", seconds=600
    )
    test = await call(server, "run_traffic", client="ue1", direction="downlink", seconds=5)
    assert test == {
        "test": "ue1_downlink_1",
        "seconds": 5,
        "saved": None,
        "sent_mbps": 100.0,
        "received_mbps": 98.77,
        "retransmits": 3,
    }
    await call(server, "start_experiment", name="load")
    failed = await call(server, "run_traffic", client="ue1", direction="uplink")
    assert failed["error"] == "unable to connect to server"
    assert failed["saved"].endswith("ue1_uplink_2.json")
    run = await call(server, "finish_experiment")
    assert run["iperf"] == ["ue1_uplink_2  ERROR unable to connect to server"]
