"""Watching a handover and reporting how it went."""

import secrets
from typing import Annotated

from ifran.deployment import RANManagement
from mcp.server.mcpserver.exceptions import ToolError
from nador.handover import HandoverWatch
from pydantic import Field

from nador_mcp import results
from nador_mcp.base import NadorBase


class HandoverTools(NadorBase):
    """Watch handovers and report them."""

    async def watch_handover(
        self,
        source: Annotated[str, Field(description="The source DU")],
        target: Annotated[str, Field(description="The target DU")],
        cucp: Annotated[str, Field(description="The CU (OAI) or CU-CP (OCUDU) of both DUs")] = "cucp",
    ) -> results.HandoverWatchStarted:
        """Note the RAN containers before an F1 handover from source to target; trigger the handover after this."""
        try:
            watch = await HandoverWatch(
                RANManagement(preceding=self._ifran_network()), source=source, target=target, cucp=cucp
            ).start()
        except ValueError as error:
            raise ToolError(str(error)) from error
        handle = _new_handle("watch")
        self._watches[handle] = watch
        return results.HandoverWatchStarted(watch=handle, cucp=cucp, source=source, target=target)

    async def get_handover_report(
        self,
        watch: Annotated[str, Field(description="The handle watch_handover returned")],
        ue: Annotated[
            str, Field(description="The CU UE ID with OAI; the C-RNTI in the source cell (0x4601) with OCUDU")
        ],
    ) -> results.HandoverResult:
        """Get each step of the watched handover, proved or not by a log line, and why the first missing one failed."""
        handover = self._watches.get(watch)
        if handover is None:
            raise ToolError(f"Unknown watch {watch!r}: call nador_watch_handover before triggering the handover")
        identifier: int | str = ue
        if handover.implementation == "oai":
            if not ue.isdigit():
                raise ToolError(f"With OAI, ue is the CU UE ID (a number), not {ue!r}")
            identifier = int(ue)
        report = await handover.report(identifier, quiet=True)
        steps = [
            results.HandoverStep(step=s.key, title=s.title, ok=s.ok, detail=s.detail, evidence=s.evidence)
            for s in report.steps
        ]
        return results.HandoverResult(
            implementation=report.implementation,
            ue=report.ue,
            source=report.source,
            target=report.target,
            success=report.success,
            diagnosis=report.diagnosis,
            steps=steps,
            aftermath=report.aftermath,
            rntis=report.rntis,
            ue_location=report.ue_location,
            restarts=report.restarts,
        )


def _new_handle(kind: str) -> str:
    """A new handle: its kind and a random part (``watch-3f9a1c2b``)."""
    return f"{kind}-{secrets.token_hex(4)}"
