"""Rerun: a recorded agent session turned into a Python script that makes its tool calls again, without the agent.

``ifran-mcp-export`` reads the session's files, IFRAN's and NADOR's (see ``ifran_mcp.sessions``), and writes a script
that runs both servers in-process and makes the same calls, in the same order and with the same pauses. Where the
agent waited for an action to end, the script waits too. A handle that a call returned, such as an experiment, is read
from that call's result in the script, since a rerun gets new handles. The script calls ``call`` and
``wait_for_action`` of this module.
"""

import argparse
import json
import pprint
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.client import Client

from ifran_mcp.serving import MAX_WAIT

HANDLES = ("action", "experiment", "watch", "run")  # result fields whose values the agent passes to later calls
MIN_PAUSE = 1  # seconds: a shorter pause between two calls is left out of the script
INDENT = " " * 8  # where the calls start in the script
WIDTH = 120  # the script's line length


class Code:
    """Python code among the arguments of a call, such as ``r3['experiment']``: written as it is, not as a string."""

    def __init__(self, code: str) -> None:
        """Keep the code."""
        self.code = code

    def __repr__(self) -> str:
        """The code itself."""
        return self.code


def read_session(files: list[Path]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The first line of each session file (server, versions), and the calls of all of them, in the order made."""
    headers, calls = [], []
    for file in files:
        first, *rest = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
        headers.append(first)
        calls.extend(rest)
    return headers, sorted(calls, key=lambda call: call["time"])


def handles_in(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """The handles in a call's result, each with its path in it, such as ``("action-1f2e", "['action']")``."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in HANDLES and isinstance(item, str):
                yield item, f"{path}[{key!r}]"
            else:
                yield from handles_in(item, f"{path}[{key!r}]")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from handles_in(item, f"{path}[{index}]")


def with_handles(value: Any, handles: dict[str, tuple[int, str]], read: set[int]) -> Any:
    """``value`` with each handle an earlier call returned replaced by the code that reads it from that call's result.

    ``handles`` maps a handle to the call that returned it first and its path in the result; ``read`` gets that call.
    """
    if isinstance(value, str) and value in handles:
        number, path = handles[value]
        read.add(number)
        return Code(f"r{number}{path}")
    if isinstance(value, dict):
        return {key: with_handles(item, handles, read) for key, item in value.items()}
    if isinstance(value, list):
        return [with_handles(item, handles, read) for item in value]
    return value


def waited_until_ended(call: dict[str, Any]) -> bool:
    """Whether ``call``, a ``<server>_get_actions``, waited for one action and answered once that action had ended."""
    result = call.get("result")
    actions = result.get("actions", []) if isinstance(result, dict) else []
    return "action" in call["arguments"] and len(actions) == 1 and actions[0]["state"] != "running"


def literal(arguments: dict[str, Any], column: int) -> str:
    """The arguments as a Python literal, its lines after the first indented to start at ``column``."""
    text = pprint.pformat(arguments, width=max(WIDTH - len(INDENT) - column, 40), sort_dicts=False)
    return text.replace("\n", "\n" + " " * column)


def statement(call: dict[str, Any], arguments: dict[str, Any], result: str) -> str:
    """The statement that makes ``call`` again with ``arguments``, after its time; its result kept in ``result``."""
    tool, server = call["tool"], call["tool"].split("_")[0]
    clock = datetime.fromtimestamp(call["time"], UTC).strftime("%H:%M:%S")
    if tool.endswith("_get_actions"):
        return f"# {clock}\nawait wait_for_action({server}, {tool!r}, {arguments['action']!r})"
    start = f"{result} = " if result else ""
    start += f"await call({server}, {tool!r}, "
    code = f"{start}{literal(arguments, len(start))})"
    if "error" in call:
        error = call["error"].splitlines()[0] if call["error"] else "no message"
        commented = "\n".join(f"# {line}" for line in code.splitlines())
        return f"# {clock} failed in the session, so not made again: {error}\n{commented}"
    return f"# {clock}\n{code}"


def script_body(calls: list[dict[str, Any]]) -> list[str]:
    """The statements that make the session's calls again, in order, with the pauses between them."""
    steps: list[tuple[int, dict[str, Any], dict[str, Any], int]] = []  # (number, call, arguments, pause before it)
    handles: dict[str, tuple[int, str]] = {}  # handle -> the call that returned it first, and its path in the result
    read: set[int] = set()  # the calls whose result a later call reads
    previous_end = None
    for number, call in enumerate(calls, start=1):
        pause = round(call["time"] - previous_end) if previous_end is not None else 0
        previous_end = call["time"] + call["seconds"]
        if call["tool"].endswith("_get_actions") and not waited_until_ended(call):
            continue  # a look at the actions, or a wait that answered before its action ended
        steps.append((number, call, with_handles(call["arguments"], handles, read), pause))
        if "error" not in call:
            for handle, path in handles_in(call.get("result")):
                handles.setdefault(handle, (number, path))
    body = []
    for number, call, arguments, pause in steps:
        if pause >= MIN_PAUSE:
            body.append(f"await asyncio.sleep({pause})")
        body.append(statement(call, arguments, f"r{number}" if number in read else ""))
    return body


def export(files: list[Path]) -> str:
    """The Python script that makes the calls of the session recorded in ``files`` again, without the agent."""
    headers, calls = read_session(files)
    servers = [header["server"] for header in headers]
    versions = ", ".join(f"{name} {number}" for header in headers for name, number in header["versions"].items())
    started = datetime.fromtimestamp(calls[0]["time"], UTC).strftime("%Y-%m-%d %H:%M UTC") if calls else "(no call)"
    allow_commands = ["--allow-commands"] if any(call["tool"] == "ifran_run_command" for call in calls) else []
    imports = "\n".join(f"from {server}_mcp import server as {server}_server" for server in servers)
    clients = "\n".join(
        f"{INDENT}Client({server}_server.server_for({server}_server.parse_options("
        f"{allow_commands if server == 'ifran' else []}))) as {server},"
        for server in servers
    )
    body = "\n".join(INDENT + line for step in script_body(calls) for line in step.splitlines()) or INDENT + "pass"
    return f'''\
"""The agent session of {started}, made again without the agent: python <this file> [FOLDER].

Written by ifran-mcp-export from {", ".join(file.name for file in files)}, recorded with {versions}.
FOLDER (default: rerun) holds the network's files, as ~/.ifran-mcp did in the session: start from an empty folder, or
from a copy of the files the session started with. The script makes the same tool calls to the same servers, in the
same order and with the same pauses, and waits for an action wherever the agent waited for it. Calls that failed in
the session are left as comments. The servers record this run as they recorded the session, in FOLDER/sessions.
"""

import asyncio
import os
import sys

from mcp.client import Client

from ifran_mcp.rerun import call, wait_for_action
{imports}


async def main() -> None:
    os.environ["IFRAN_MCP_FILES"] = sys.argv[1] if len(sys.argv) > 1 else "rerun"
    async with (
{clients}
    ):
{body}


asyncio.run(main())
'''


# What the exported scripts call.


async def call(client: Client, tool: str, arguments: dict[str, Any]) -> Any:
    """Call ``tool`` and return its structured result; stop the script if the call failed."""
    result = await client.call_tool(tool, arguments)
    if result.is_error:
        text = "\n".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(f"{tool} failed: {text}")
    return result.structured_content


async def wait_for_action(client: Client, tool: str, action: str) -> None:
    """Wait for ``action`` to end, with ``tool`` (``<server>_get_actions``) as the agent did; stop if it failed."""
    while True:
        (state,) = (await call(client, tool, {"action": action, "wait_seconds": MAX_WAIT}))["actions"]
        if state["state"] == "failed":
            raise RuntimeError(f"{state['tool']} failed: {state['error']}")
        if state["state"] != "running":
            return


def main(argv: list[str] | None = None) -> None:
    """``ifran-mcp-export``: write the script that makes a recorded session again."""
    parser = argparse.ArgumentParser(
        prog="ifran-mcp-export",
        description="Write a Python script that makes the tool calls of a recorded agent session again, without the "
        "agent. Give the session's files, IFRAN's and NADOR's, from the sessions folder (~/.ifran-mcp/sessions).",
    )
    parser.add_argument("files", nargs="+", type=Path, help="the session's files, one per server")
    parser.add_argument("-o", "--output", type=Path, help="write the script to this file instead of the screen")
    args = parser.parse_args(argv)
    script = export(args.files)
    if args.output:
        args.output.write_text(script, encoding="utf-8")
    else:
        sys.stdout.write(script)
