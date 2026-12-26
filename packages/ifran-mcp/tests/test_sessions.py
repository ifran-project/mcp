"""Tests of the session records and of the scripts ifran-mcp-export writes from them: the RAN is a fake."""

import asyncio
import json
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from ifran.deployment import BaseManagement
from mcp.client import Client

from ifran_mcp import rerun, server
from ifran_mcp import tools as mcp_tools
from ifran_mcp.sessions import SessionRecord

HERE = Path(__file__).parent
DEPLOYED = []


class FakeRAN(BaseManagement):
    """Deploys the RAN in the deployment model only."""

    async def deploy(self, **kwargs):
        DEPLOYED.append(kwargs)
        for component in self.deployment_model.ran.components.values():
            component.is_installed = True


@pytest.fixture
def files(tmp_path, monkeypatch):
    """A files folder holding the test network, as ~/.ifran-mcp would, with a fake RAN."""
    folder = tmp_path / "files"
    folder.mkdir()
    for name in ("metamodel.yaml", "deployment_model.yaml"):
        shutil.copy(HERE / name, folder / name)
    monkeypatch.setenv("IFRAN_MCP_FILES", str(folder))
    monkeypatch.setitem(mcp_tools.MANAGERS, "ran", FakeRAN)
    DEPLOYED.clear()
    return folder


async def a_session() -> None:
    """An agent's session: a look, a deployment it waits for, and a call that fails."""
    async with Client(server.server_for(server.parse_options([]))) as ifran:
        await ifran.call_tool("ifran_get_status", {})
        handle = (await ifran.call_tool("ifran_deploy", {"layer": "ran"})).structured_content["action"]
        await ifran.call_tool("ifran_get_actions", {"action": handle, "wait_seconds": 5})
        await ifran.call_tool("ifran_deploy", {"layer": "everything"})


def calls_in(folder: Path) -> list[dict]:
    """The calls recorded in the one session file of ``folder``."""
    (file,) = folder.glob("ifran-*.jsonl")
    return [json.loads(line) for line in file.read_text().splitlines()[1:]]


def test_each_call_is_recorded_with_its_arguments_and_result_or_error(files):
    asyncio.run(a_session())

    (file,) = (files / "sessions").glob("ifran-*.jsonl")
    first = json.loads(file.read_text().splitlines()[0])
    calls = calls_in(files / "sessions")
    assert first == {"server": "ifran", "versions": {"ifran-mcp": "0.1.0", "ifran": first["versions"]["ifran"]}}
    assert [call["tool"] for call in calls] == ["ifran_get_status", "ifran_deploy", "ifran_get_actions", "ifran_deploy"]
    assert calls[1]["arguments"] == {"layer": "ran"}
    assert calls[1]["result"]["state"] == "running"
    assert calls[2]["result"]["actions"][0]["state"] == "done"
    assert "everything" in calls[3]["error"]
    assert "result" not in calls[3]
    assert all(call["time"] > 0 and call["seconds"] >= 0 for call in calls)


def test_the_exported_script_makes_the_session_again_without_the_agent(files, tmp_path, monkeypatch):
    asyncio.run(a_session())
    script = tmp_path / "rerun.py"
    rerun.main([*map(str, (files / "sessions").glob("*.jsonl")), "-o", str(script)])
    again = tmp_path / "again"
    again.mkdir()
    for name in ("metamodel.yaml", "deployment_model.yaml"):
        shutil.copy(HERE / name, again / name)
    DEPLOYED.clear()

    monkeypatch.setattr(sys, "argv", ["rerun.py", str(again)])
    runpy.run_path(str(script))

    assert len(DEPLOYED) == 1  # the RAN, deployed again
    tools = [call["tool"] for call in calls_in(again / "sessions")]
    assert tools == ["ifran_get_status", "ifran_deploy", "ifran_get_actions"]  # the failed call is left out


def session_file(tmp_path: Path, server: str, calls: list[dict]) -> Path:
    """A session file of ``server`` holding ``calls``."""
    file = tmp_path / f"{server}-20261224T120000Z.jsonl"
    lines = [{"server": server, "versions": {f"{server}-mcp": "0.1.0", server: "1.0"}}, *calls]
    file.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return file


def test_the_script_reads_handles_from_results_keeps_pauses_and_waits_where_the_agent_did(tmp_path):
    def done(handle, state):
        return {"actions": [{"action": handle, "tool": "ifran_deploy", "state": state}]}

    ifran = session_file(
        tmp_path,
        "ifran",
        [
            {"time": 0, "seconds": 1, "tool": "ifran_deploy", "arguments": {"layer": "ran"},
             "result": {"action": "action-1", "state": "running"}},
            {"time": 2, "seconds": 100, "tool": "ifran_get_actions", "arguments": {"action": "action-1"},
             "result": done("action-1", "running")},
            {"time": 103, "seconds": 50, "tool": "ifran_get_actions", "arguments": {"action": "action-1"},
             "result": done("action-1", "done")},
            {"time": 160, "seconds": 1, "tool": "ifran_get_actions", "arguments": {}, "result": {"actions": []}},
            {"time": 230, "seconds": 1, "tool": "ifran_deploy", "arguments": {"layer": "everything"},
             "error": "Input should be 'network', 'kubernetes'..."},
        ],
    )  # fmt: skip
    nador = session_file(
        tmp_path,
        "nador",
        [
            {"time": 161.5, "seconds": 1, "tool": "nador_start_experiment", "arguments": {"name": "load"},
             "result": {"experiment": "20261224-120241-load", "directory": "runs/20261224-120241-load"}},
            {"time": 200, "seconds": 1, "tool": "nador_mark_section",
             "arguments": {"experiment": "20261224-120241-load", "name": "stimulus"}, "result": {"time": 200}},
        ],
    )  # fmt: skip

    script = rerun.export([ifran, nador])

    compile(script, "rerun.py", "exec")
    assert "r1 = await call(ifran, 'ifran_deploy', {'layer': 'ran'})" in script
    assert script.count("wait_for_action") == 2  # imported, then the one wait that saw the action end
    assert "await wait_for_action(ifran, 'ifran_get_actions', r1['action'])" in script
    assert "r5 = await call(nador, 'nador_start_experiment', {'name': 'load'})" in script
    assert "await asyncio.sleep(38)\n" in script  # between the experiment's start and its section, as the agent did
    assert "{'experiment': r5['experiment'], 'name': 'stimulus'}" in script
    assert "failed in the session, so not made again: Input should be" in script
    assert "        # await call(ifran, 'ifran_deploy', {'layer': 'everything'})" in script
    assert "from nador_mcp import server as nador_server" in script


async def test_a_call_the_client_cancels_is_recorded(tmp_path):
    record = SessionRecord("ifran", tmp_path)
    call = SimpleNamespace(method="tools/call", params={"name": "ifran_get_actions", "arguments": {}})

    async def never(ctx):
        await asyncio.Event().wait()

    task = asyncio.create_task(record(call, never))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (cancelled,) = calls_in(tmp_path)
    assert (cancelled["tool"], cancelled["error"]) == ("ifran_get_actions", "CancelledError")
