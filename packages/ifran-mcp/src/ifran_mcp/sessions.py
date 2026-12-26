"""Sessions: every tool call an agent makes, recorded, so that ``ifran-mcp-export`` can make them again without it.

Each server records the tool calls it answers in one JSON-lines file per start, in a ``sessions`` folder: a first line
with the server and the versions it runs, then one line per call, with its arguments, its result or error, when it
started and how long it took.
"""

import json
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from pydantic import BaseModel

from ifran_mcp.credentials import arguments_without_passwords


class SessionRecord:
    """Middleware that records each tool call of the server ``server`` in a new file of ``folder``."""

    def __init__(self, server: str, folder: Path) -> None:
        """Record the calls of ``server`` (``ifran``, ``nador``); the file is made at the first call."""
        self.server = server
        self.folder = folder
        self.file: Path | None = None

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        """Answer the call, then record it with what it answered."""
        if ctx.method != "tools/call":
            return await call_next(ctx)
        params = ctx.params or {}
        start = time.time()
        arguments = arguments_without_passwords(params.get("arguments") or {})
        call = {"time": round(start, 3), "tool": params.get("name"), "arguments": arguments}
        try:
            result = await call_next(ctx)
        except BaseException as error:  # also a call the client cancels
            error_text = str(error) or type(error).__name__
            self._record(call | {"seconds": round(time.time() - start, 3), "error": error_text})
            raise
        self._record(call | {"seconds": round(time.time() - start, 3)} | outcome(result))
        return result

    def _record(self, call: dict[str, Any]) -> None:
        """Append ``call`` to the session file; the first call makes the file and writes the versions first."""
        if self.file is None:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.file = self.folder / f"{self.server}-{datetime.now(UTC):%Y%m%dT%H%M%S}Z.jsonl"
            packages = (f"{self.server}-mcp", self.server)
            self._append({"server": self.server, "versions": {package: version(package) for package in packages}})
        self._append(call)

    def _append(self, line: dict[str, Any]) -> None:
        """Append one JSON line to the session file."""
        assert self.file is not None
        with self.file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, default=str) + "\n")


def outcome(result: HandlerResult) -> dict[str, Any]:
    """What a call answered, for the record: its structured result, or its text, or its error."""
    answer = result.model_dump(mode="json", by_alias=True) if isinstance(result, BaseModel) else result or {}
    text = "\n".join(item.get("text", "") for item in answer.get("content", []))
    if answer.get("isError"):
        return {"error": text}
    structured = answer.get("structuredContent")
    return {"result": text if structured is None else structured}
