"""Actions: work that takes minutes, started by a tool and followed with a handle.

A tool that starts an action returns at once an ``Action`` with its handle; the agent then checks it with
``get_action`` until it is done or failed. A short change (seconds) can instead run inline with ``run``: it is
recorded the same way. One action runs at a time, and each one is recorded in a JSON-lines file (one line when it
starts, one when it ends), so a person can see what an agent did.

``ActionRunner`` is used by IFRAN's server, and by the servers of libraries built on IFRAN, such as NADOR.
"""

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ifran_mcp.results import Action, ActionList

# What an action runs: it may return what it reports, such as what a command printed on each machine.
Work = Callable[[], Awaitable[dict[str, str] | None]]


class ActionRunner:
    """Runs actions in the background, one at a time, and records them in ``record_file``."""

    def __init__(self, record_file: str | Path) -> None:
        self.record_file = Path(record_file)
        self.actions: dict[str, Action] = {}
        self._tasks: set[asyncio.Task] = set()

    def start(
        self, tool: str, arguments: dict[str, Any], work: Work, *, when_done: Callable[[], None] | None = None
    ) -> Action:
        """Start ``work`` in the background and return its handle; ``when_done`` runs after it, even if it failed."""
        running = self.running()
        if running:
            raise ToolError(f"{running.action} ({running.tool}) is still running; get_action tells when it ends")
        action = self._new(tool, arguments)
        task = asyncio.create_task(self._run(action, work, when_done))
        self._tasks.add(task)  # keep a reference until it ends
        task.add_done_callback(self._tasks.discard)
        return action

    async def run(self, tool: str, arguments: dict[str, Any], work: Work) -> Action:
        """Run ``work`` now, for a short change, recorded as an action; a failure is recorded, then raised again."""
        running = self.running()
        if running:
            raise ToolError(f"{running.action} ({running.tool}) is still running; get_action tells when it ends")
        action = self._new(tool, arguments)
        start = time.monotonic()
        try:
            action.output = await work()
            action.state = "done"
        except BaseException as exc:
            action.state = "failed"
            action.error = str(exc) or type(exc).__name__
            raise
        finally:
            action.seconds = round(time.monotonic() - start, 1)
            self._record(action)
        return action

    def get(self, handle: str) -> Action:
        """The action of ``handle``."""
        if handle not in self.actions:
            raise ToolError(f"Unknown action {handle!r}: list_actions gives the actions of this session")
        return self.actions[handle]

    def list(self) -> ActionList:
        """The actions started since the server started, oldest first."""
        return ActionList(actions=list(self.actions.values()))

    def running(self) -> Action | None:
        """The action being run, if any."""
        return next((action for action in self.actions.values() if action.state == "running"), None)

    def lines(self) -> str:
        """The actions, one line each: ``12:04:31 deploy {'layer': 'core'}: done in 183.2 s``, or why it failed."""
        lines = []
        for action in self.actions.values():
            line = f"{action.started[11:19]} {action.tool} {action.arguments}: {action.state}"
            if action.seconds is not None:
                line += f" in {action.seconds} s"
            lines.append(f"{line}: {action.error}" if action.error else line)
        return "\n".join(lines) or "No action yet"

    def _new(self, tool: str, arguments: dict[str, Any]) -> Action:
        """A new running action, kept and recorded."""
        action = Action(
            action=f"action-{secrets.token_hex(4)}",
            tool=tool,
            arguments=arguments,
            state="running",
            started=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.actions[action.action] = action
        self._record(action)
        return action

    async def _run(self, action: Action, work: Work, when_done: Callable[[], None] | None) -> None:
        start = time.monotonic()
        try:
            action.output = await work()
            action.state = "done"
        except Exception as exc:  # the failure is the action's outcome, read with get_action
            action.state = "failed"
            action.error = str(exc) or type(exc).__name__
        except asyncio.CancelledError:
            action.state = "failed"
            action.error = "The server stopped during the action"
            raise
        finally:
            action.seconds = round(time.monotonic() - start, 1)
            if when_done:
                when_done()
            self._record(action)

    def _record(self, action: Action) -> None:
        self.record_file.parent.mkdir(parents=True, exist_ok=True)
        with self.record_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(action.model_dump(mode="json")) + "\n")
