"""iperf3 tests between UEs and a server, recorded as sections of the experiment."""

import time
from typing import Annotated, Any, Literal

from ifran.deployment import ProvisioningManagement, UEManagement
from nador.traffic import PORTS, Iperf
from pydantic import BaseModel, ConfigDict, Field

from nador_mcp import results
from nador_mcp.base import Experiment, NadorBase

MAX_TRAFFIC_UES = 50  # UEs in one nador_run_traffic call
TCP_STREAMS = 4  # one TCP stream often stops at what the UE can receive, below what the network gives
MAX_INLINE_TRAFFIC_SECONDS = 60  # longer batches run in the background: with setup, a call must end within 120 s


class IperfOptions(BaseModel):
    """The iperf3 options a test may set, each named after iperf3's own: none reads or writes a file on a machine."""

    model_config = ConfigDict(extra="forbid")

    parallel: int | None = Field(
        default=None, ge=1, le=128, description="Streams at once; 4 with TCP and 1 with UDP by default"
    )
    udp: bool = Field(default=False, description="UDP instead of TCP: measures loss and jitter at a chosen bitrate")
    bitrate: str | None = Field(
        default=None,
        pattern=r"^\d+(\.\d+)?[KMG]?$",
        description="Rate of each stream, such as 50M; by default no limit with TCP and 1M with UDP",
    )
    length: str | None = Field(default=None, pattern=r"^\d+[KM]?$", description="Bytes of each write or UDP datagram")
    window: str | None = Field(default=None, pattern=r"^\d+[KMG]?$", description="Socket buffer size, such as 4M")
    set_mss: int | None = Field(default=None, ge=88, le=9216, description="TCP maximum segment size")
    congestion: str | None = Field(
        default=None, pattern=r"^[a-z][a-z0-9_]*$", description="TCP algorithm: cubic, bbr..."
    )
    no_delay: bool = Field(default=False, description="Send small TCP segments at once (no Nagle's algorithm)")
    omit: int | None = Field(
        default=None, ge=1, le=60, description="Seconds to run before measuring, to skip TCP's slow start"
    )
    dscp: int | None = Field(default=None, ge=0, le=63, description="DSCP value of the packets")

    def arguments(self) -> list[str]:
        """The options as iperf3 takes them on its command line."""
        values = {"parallel": 1 if self.udp else TCP_STREAMS} | self.model_dump(exclude_defaults=True)
        arguments = []
        for name, value in values.items():
            arguments += [f"--{name.replace('_', '-')}"] + ([] if value is True else [str(value)])
        return arguments


class TrafficTools(NadorBase):
    """Run iperf3 tests."""

    async def run_traffic(
        self,
        clients: Annotated[
            list[str], Field(min_length=1, max_length=MAX_TRAFFIC_UES, description="The UEs to test from")
        ],
        directions: Annotated[
            list[Literal["uplink", "downlink"]],
            Field(min_length=1, max_length=2, description="uplink, downlink or both, for each UE"),
        ],
        *,
        server: Annotated[str, Field(description="The node that runs the iperf3 server")],
        interface: Annotated[str, Field(description="The UEs' tunnel interface (oaitun_ue1, tun_srsue...)")],
        seconds: Annotated[int, Field(ge=1, le=120, description="Duration of each test")] = 10,
        options: Annotated[
            IperfOptions | None, Field(description="iperf3's own options; TCP with 4 streams without")
        ] = None,
        physical_ues: Annotated[bool, Field(description="UE machines reached over SSH, not UE containers")] = False,
        experiment: Annotated[
            str | None, Field(description="Record each test, as a section with its report, in this experiment")
        ] = None,
    ) -> results.TrafficRun:
        """Run iperf3 tests from UEs to a server node: for each UE, each direction, one test after the other.

        Each test runs alone. More streams or UDP that give more than one TCP stream mean that the stream was the limit,
        not the network; each result has the iperf3 options it ran with. iperf3 is
        installed and the UEs' tunnel addresses found the first time, then reused until IFRAN's network changes. Tests
        lasting at most 60 s in all run now and the answer has their throughput; longer, they run in the background
        and the answer has an action handle: nador_get_actions(action=..., wait_seconds=100) gives each test's
        throughput when they end. In an experiment, each test is its own section, holding its traffic only: a section
        nador_mark_section opened and left open is ended first, before the iperf3 setup, so sections never overlap
        (mark a new one after the tests if the experiment goes on).
        """
        recording = self._get_experiment(experiment) if experiment else None
        ues = list(dict.fromkeys(clients))  # each UE once, in the order given
        unique_directions: list[Literal["uplink", "downlink"]] = list(dict.fromkeys(directions))
        plan: list[tuple[str, Literal["uplink", "downlink"]]] = [(ue, way) for ue in ues for way in unique_directions]
        tests: list[results.TrafficTest] = []
        iperf_options = options or IperfOptions()

        async def work() -> dict[str, str]:
            """Set iperf3 up, then run each test in turn."""
            ended = recording.section[0] if recording and recording.section else None  # reported by the first test
            if recording is not None:
                recording.end_section()  # before the iperf3 setup, which belongs to no section
            iperf = await self._iperf_setup(ues, server, interface, physical_ues)
            output = {}
            for client, direction in plan:
                test = await self._run_iperf_test(
                    iperf,
                    recording,
                    client=client,
                    direction=direction,
                    seconds=seconds,
                    options=iperf_options,
                    ended=ended,
                )
                ended = None
                tests.append(test)
                output[test.test] = _test_summary(test)
            return output

        arguments = {"clients": ues, "directions": directions, "server": server, "interface": interface}
        arguments |= {"seconds": seconds, "physical_ues": physical_ues, "experiment": experiment}
        arguments["options"] = iperf_options.model_dump(exclude_defaults=True)
        if len(plan) * (seconds + (iperf_options.omit or 0)) <= MAX_INLINE_TRAFFIC_SECONDS:
            await self._run_now("run_traffic", arguments, work)
            return results.TrafficRun(tests=tests)
        action = self.actions.start("run_traffic", arguments, work)
        return results.TrafficRun(tests=[], action=action.action, planned=[f"{ue} {way}" for ue, way in plan])

    async def _iperf_setup(self, clients: list[str], server: str, interface: str, physical_ues: bool) -> Iperf:
        """The iperf3 setup of this server and interface, extended to the UEs it does not know yet."""
        base = self._ifran_network()  # reads IFRAN's file again if it changed, which drops the setups
        key = (server, interface, physical_ues)
        iperf = self._iperf_setups.get(key)
        if iperf is None or any(client not in iperf.ue_ips for client in clients):
            every: list[str] = sorted({*clients, *(iperf.ue_ips if iperf else [])})
            manager = ProvisioningManagement(preceding=base) if physical_ues else UEManagement(preceding=base)
            iperf = await Iperf.setup(manager, server=server, interface=interface, clients=every)
            self._iperf_setups[key] = iperf
        return iperf

    def _port_watched(self) -> int | None:
        """The one port that NADOR's one-way probes measure while upf_transit is monitored."""
        if self._monitoring is None:
            return None
        transit = self.monitoring.deployment_model.monitoring.metrics.upf_transit
        return transit.test_port if transit else None

    async def _run_iperf_test(
        self,
        iperf: Iperf,
        recording: Experiment | None,
        *,
        client: str,
        direction: Literal["uplink", "downlink"],
        seconds: int,
        options: IperfOptions,
        ended: str | None,
    ) -> results.TrafficTest:
        """Run one iperf3 test; in an experiment, record it as a section timed by iperf3's report."""
        self._tests_run += 1
        name = f"{client}_{direction}_{self._tests_run}"
        port = self._port_watched() or next(PORTS)
        await iperf.serve(port)
        called = time.time()
        report = await iperf.client(client, direction, seconds, port, *options.arguments())
        saved = None
        if recording is not None:
            recording.run.add_section(name, *(_iperf_time_window(report) or (called, time.time())))
            saved = str(recording.run.save_json(f"{name}.json", report))
        return results.TrafficTest(
            test=name,
            seconds=seconds,
            options=" ".join(options.arguments()),
            address=iperf.ue_ips[client],
            saved=saved,
            ended_section=ended,
            **_throughput(report),
        )


def _test_summary(test: results.TrafficTest) -> str:
    """One test's result in an action's output: its throughput, or its error."""
    if test.error:
        return f"error: {test.error}"
    quality = (
        f"retransmits {test.retransmits}"
        if test.lost_percent is None
        else f"lost {test.lost_percent} %, jitter {test.jitter_ms} ms"
    )
    return f"sent {test.sent_mbps} Mb/s, received {test.received_mbps} Mb/s, {quality} ({test.options})"


def _throughput(report: dict[str, Any]) -> dict[str, Any]:
    """Sent and received throughput of an iperf3 report, with TCP's retransmissions or UDP's loss; or its error."""
    if "end" not in report:
        return {"error": report.get("error", "no iperf3 report")}
    udp = report["end"].get("sum", {})  # only in the report of a UDP test
    sent, received = report["end"].get("sum_sent", udp), report["end"].get("sum_received", {})
    return {
        "sent_mbps": round(sent["bits_per_second"] / 1e6, 2) if "bits_per_second" in sent else None,
        "received_mbps": round(received["bits_per_second"] / 1e6, 2) if "bits_per_second" in received else None,
        "retransmits": sent.get("retransmits"),
        "lost_percent": round(udp["lost_percent"], 2) if "lost_percent" in udp else None,
        "jitter_ms": round(udp["jitter_ms"], 3) if "jitter_ms" in udp else None,
    }


def _iperf_time_window(report: dict[str, Any]) -> tuple[float, float] | None:
    """When the traffic ran, from an iperf3 report: its start (to the second) and its length; None without one.

    The seconds left out with ``omit`` come before what iperf3 measures.
    """
    try:
        start = float(report["start"]["timestamp"]["timesecs"]) + report["start"].get("test_start", {}).get("omit", 0)
        return start, start + float(report["end"]["sum_sent"]["end"])
    except (KeyError, TypeError, ValueError):
        return None
