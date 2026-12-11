"""iperf3 tests between UEs and a server, recorded as sections of the experiment."""

import time
from typing import Annotated, Any, Literal

from ifran.deployment import ProvisioningManagement, UEManagement
from nador.traffic import PORTS, Iperf
from pydantic import Field

from nador_mcp import results
from nador_mcp.base import Experiment, NadorBase

MAX_TRAFFIC_UES = 50  # UEs in one nador_run_traffic call
MAX_INLINE_TRAFFIC_SECONDS = 60  # longer batches run in the background: with setup, a call must end within 120 s


class TrafficTools(NadorBase):
    """Run iperf3 tests."""

    async def run_traffic(  # noqa: PLR0913 - iperf3 tests and where they run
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
        physical_ues: Annotated[bool, Field(description="UE machines reached over SSH, not UE containers")] = False,
        experiment: Annotated[
            str | None, Field(description="Record each test, as a section with its report, in this experiment")
        ] = None,
    ) -> results.TrafficRun:
        """Run iperf3 tests from UEs to a server node: for each UE, each direction, one test after the other.

        Each test runs alone, so it measures the most the network gives that UE in that direction. iperf3 is
        installed and the UEs' tunnel addresses found the first time, then reused until IFRAN's network changes. Tests
        lasting at most 60 s in all run now and the answer has their throughput; longer, they run in the background
        and the answer has an action handle: nador_get_actions(action=..., wait_seconds=100) gives each test's
        throughput when they end. In an experiment, each test is its own section, holding its traffic only: a section
        nador_mark_section opened and left open is ended first, before the iperf3 setup, so sections never overlap
        (mark a new one after the tests if the experiment goes on).
        """
        recording = self._experiment(experiment) if experiment else None
        ues = list(dict.fromkeys(clients))  # each UE once, in the order given
        each: list[Literal["uplink", "downlink"]] = list(dict.fromkeys(directions))
        plan: list[tuple[str, Literal["uplink", "downlink"]]] = [(c, d) for c in ues for d in each]
        tests: list[results.TrafficTest] = []

        async def work() -> dict[str, str]:
            ended = recording.section[0] if recording and recording.section else None
            if recording is not None:
                recording.end_section()  # before the iperf3 setup, which belongs to no section
            iperf = await self._traffic_setup(ues, server, interface, physical_ues)
            output = {}
            for client, direction in plan:
                test = await self._traffic_test(
                    iperf, recording, client=client, direction=direction, seconds=seconds, ended=ended
                )
                ended = None
                tests.append(test)
                output[test.test] = _test_line(test)
            return output

        arguments = {"clients": ues, "directions": directions, "server": server, "interface": interface}
        arguments |= {"seconds": seconds, "experiment": experiment}
        if len(plan) * seconds <= MAX_INLINE_TRAFFIC_SECONDS:
            await self._now("run_traffic", arguments, work)
            return results.TrafficRun(tests=tests)
        action = self.actions.start("run_traffic", arguments, work)
        return results.TrafficRun(tests=[], action=action.action, planned=[f"{c} {d}" for c, d in plan])

    async def _traffic_setup(self, clients: list[str], server: str, interface: str, physical_ues: bool) -> Iperf:
        """The iperf3 setup of this server and interface, extended to the UEs it does not know yet."""
        base = self._ifran()  # reads IFRAN's file again if it changed, which drops the setups
        key = (server, interface, physical_ues)
        iperf = self._traffic.get(key)
        if iperf is None or any(client not in iperf.ue_ips for client in clients):
            every: list[str] = sorted({*clients, *(iperf.ue_ips if iperf else [])})
            manager = ProvisioningManagement(preceding=base) if physical_ues else UEManagement(preceding=base)
            iperf = await Iperf.setup(manager, server=server, interface=interface, clients=every)
            self._traffic[key] = iperf
        return iperf

    async def _traffic_test(  # noqa: PLR0913 - one test and where it is recorded
        self,
        iperf: Iperf,
        recording: "Experiment | None",
        *,
        client: str,
        direction: Literal["uplink", "downlink"],
        seconds: int,
        ended: str | None,
    ) -> results.TrafficTest:
        """One iperf3 test, as its own section of the experiment when there is one: the traffic only, as iperf3's
        report times it, or the client's call when the test left no report.
        """  # noqa: D205
        self._tests += 1
        name = f"{client}_{direction}_{self._tests}"
        port = next(PORTS)
        await iperf.serve(port)
        called = time.time()
        report = await iperf.client(client, direction, seconds, port)
        saved = None
        if recording is not None:
            recording.run.add_section(name, *(_traffic_window(report) or (called, time.time())))
            saved = str(recording.run.save_json(f"{name}.json", report))
        return results.TrafficTest(
            test=name,
            seconds=seconds,
            address=iperf.ue_ips[client],
            saved=saved,
            ended_section=ended,
            **_throughput(report),
        )


def _test_line(test: results.TrafficTest) -> str:
    """One test's result in an action's output: its throughput, or its error."""
    if test.error:
        return f"error: {test.error}"
    return f"sent {test.sent_mbps} Mb/s, received {test.received_mbps} Mb/s, retransmits {test.retransmits}"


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


def _traffic_window(report: dict[str, Any]) -> tuple[float, float] | None:
    """When the traffic ran, from an iperf3 report: its start (to the second) and its length; None without one."""
    try:
        start = float(report["start"]["timestamp"]["timesecs"])
        return start, start + float(report["end"]["sum_sent"]["end"])
    except (KeyError, TypeError, ValueError):
        return None
