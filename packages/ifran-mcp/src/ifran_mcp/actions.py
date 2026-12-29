"""Actions: work started by a tool, followed with a handle, one at a time, and recorded in a JSON-lines file."""

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ifran_mcp.results import Action, ActionList
from ifran_mcp.serving import COLORS, PAGE, next_cursor, read_cursor

log = logging.getLogger(__name__)

MAX_ERROR = 4000  # characters kept of why an action failed: a traceback says it at its end

# What an action runs: it may return what it reports, such as what a command printed on each machine.
Work = Callable[[], Awaitable[dict[str, str] | None]]


class ActionRunner:
    """Runs the actions of the ``server`` (``ifran``, ``nador``), one at a time, and records them in ``record_file``."""

    def __init__(self, server: str, record_file: str | Path) -> None:
        """Run the actions of ``server`` and record them in ``record_file``."""
        self.server = server
        self.record_file = Path(record_file)
        self.actions: dict[str, Action] = {}
        self._tasks: dict[str, asyncio.Task] = {}  # the running actions' tasks, by handle
        self._read_record_file()

    def start(
        self, tool: str, arguments: dict[str, Any], work: Work, *, when_done: Callable[[], None] | None = None
    ) -> Action:
        """Start ``work`` in the background and return its handle; ``when_done`` runs after it, even if it failed."""
        self._refuse_if_running()
        action = self._new_action(tool, arguments)
        task = asyncio.create_task(self._run_in_background(action, work, when_done))
        self._tasks[action.action] = task  # keep a reference until it ends
        task.add_done_callback(lambda _: self._tasks.pop(action.action, None))
        return action

    async def wait(self, handle: str, seconds: float) -> Action:
        """The action of ``handle`` once it ends, or after ``seconds`` if it still runs."""
        action = self.get(handle)
        task = self._tasks.get(handle)
        if task is not None and seconds > 0:
            await asyncio.wait({task}, timeout=seconds)
        return action

    async def run(self, tool: str, arguments: dict[str, Any], work: Work) -> Action:
        """Run ``work`` now, for a short change, recorded as an action; a failure is recorded, then raised again."""
        self._refuse_if_running()
        action = self._new_action(tool, arguments)
        await self._run_and_record(action, work)
        return action

    def get(self, handle: str) -> Action:
        """The action of ``handle``."""
        if handle not in self.actions:
            raise ToolError(f"Unknown action {handle!r}: {self.server}_get_actions without action lists them")
        return self.actions[handle]

    async def get_actions(self, handle: str | None, cursor: str | None, wait_seconds: float) -> ActionList:
        """Answer ``<server>_get_actions``: one action (waiting for it to end), or a page of them."""
        if wait_seconds and handle is None:
            raise ToolError("wait_seconds needs an action: the handle of the action to wait for")
        if handle is not None:
            await self.wait(handle, wait_seconds)
        return self.page(handle, cursor)

    def page(self, handle: str | None = None, cursor: str | None = None) -> ActionList:
        """The action of ``handle``, or a page of the actions, newest first."""
        if handle is not None:
            return ActionList(actions=[self.get(handle)])
        newest = list(reversed(self.actions.values()))
        start = read_cursor(cursor)
        return ActionList(actions=newest[start : start + PAGE], next_cursor=next_cursor(start, PAGE, len(newest)))

    def running(self) -> Action | None:
        """The action being run, if any."""
        return next((action for action in self.actions.values() if action.state == "running"), None)

    def summary_lines(self) -> str:
        """The actions, one line each: ``12:04:31 deploy {'layer': 'core'}: done in 183.2 s``, or why it failed."""
        lines = []
        for action in self.actions.values():
            line = f"{action.started[11:19]} {action.tool} {action.arguments}: {action.state}"
            if action.seconds is not None:
                line += f" in {action.seconds} s"
            lines.append(f"{line}: {action.error}" if action.error else line)
        return "\n".join(lines) or "No action yet"

    def _refuse_if_running(self) -> None:
        """Refuse a new action while one runs."""
        running = self.running()
        if running:
            raise ToolError(
                f"{running.action} ({running.tool}) is still running: {self.server}_get_actions tells when it ends"
            )

    def _new_action(self, tool: str, arguments: dict[str, Any]) -> Action:
        """A new running action of the tool ``tool`` (named without the server's prefix), kept and recorded."""
        action = Action(
            action=f"action-{secrets.token_hex(4)}",
            tool=f"{self.server}_{tool}",
            arguments=arguments,
            state="running",
            started=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        self.actions[action.action] = action
        self._append_to_record_file(action)
        log.info("%s (%s) started", action.action, action.tool)
        return action

    async def _run_in_background(self, action: Action, work: Work, when_done: Callable[[], None] | None) -> None:
        """Run ``work`` in the background: a failure is kept in the action, not raised."""
        with suppress(Exception):
            await self._run_and_record(action, work, when_done)

    async def _run_and_record(self, action: Action, work: Work, when_done: Callable[[], None] | None = None) -> None:
        """Run ``work`` for ``action`` and record how it ended; a failure is raised again."""
        start = time.monotonic()
        try:
            action.output = await work()
            action.state = "done"
        except BaseException as exc:
            action.state = "failed"
            if isinstance(exc, asyncio.CancelledError):
                action.error = "The server stopped during the action"
            else:
                action.error = why_it_failed(exc)
            if isinstance(exc, Exception) and not isinstance(exc, ToolError):
                log.exception("%s (%s) failed", action.action, action.tool)
            raise
        finally:
            action.seconds = round(time.monotonic() - start, 1)
            if when_done:
                when_done()
            self._append_to_record_file(action)
            log.info("%s (%s) %s in %s s", action.action, action.tool, action.state, action.seconds)

    def _read_record_file(self) -> None:
        """Take back the actions of the server's earlier runs; one that was running then did not finish."""
        if not self.record_file.is_file():
            return
        for line in self.record_file.read_text(encoding="utf-8").splitlines():
            with suppress(ValueError):  # a line cut short when the server was killed
                action = Action.model_validate_json(line)
                self.actions[action.action] = action
        for action in self.actions.values():
            if action.state == "running":
                action.state = "failed"
                action.error = "The server stopped during the action"

    def _append_to_record_file(self, action: Action) -> None:
        """Append the action's state to the record file."""
        self.record_file.parent.mkdir(parents=True, exist_ok=True)
        with self.record_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(action.model_dump(mode="json")) + "\n")


def why_it_failed(exc: BaseException) -> str:
    """An error with the errors that caused it: IFRAN's own names the resource, and its cause says why."""
    if isinstance(exc, ToolError):  # written for the agent, whole
        return str(exc)
    reasons: list[str] = []
    error: BaseException | None = exc
    while error is not None:
        text = COLORS.sub("", str(error)) or type(error).__name__
        if not any(text in reason for reason in reasons):
            reasons.append(text)
        error = error.__cause__
    text = "\n".join(reasons)
    half = MAX_ERROR // 2
    return text if len(text) <= MAX_ERROR else f"{text[:half]}\n[...]\n{text[-half:]}"


def write_atomically(path: Path, text: str) -> None:
    """Write ``path`` whole or not at all (a temporary file, then a rename)."""
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def archive_with_time(paths: list[Path]) -> list[str]:
    """Rename the existing files with the time as a suffix; return their new names."""

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return [str(p.rename(p.with_name(f"{p.stem}.{stamp}{p.suffix}"))) for p in paths if p.exists()]
