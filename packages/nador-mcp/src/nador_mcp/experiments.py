"""Recording experiment runs: start, sections, finish, and reading the runs back."""

import asyncio
import json
import time
from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from nador.artifacts import ExperimentRun, iperf_summary
from nador.artifacts.timeline import safe_name
from pydantic import Field

from ifran_mcp.serving import PAGE, Cursor, next_cursor, read_cursor
from nador_mcp import results
from nador_mcp.base import Experiment, NadorBase

MINUTE = 60.0  # seconds
ExperimentHandle = Annotated[str, Field(description="The experiment handle nador_start_experiment returned")]


class ExperimentTools(NadorBase):
    """Record experiment runs and read them."""

    async def start_experiment(
        self,
        name: Annotated[str, Field(min_length=1, max_length=80, description="Name of the experiment")],
        all_metrics: Annotated[
            bool,
            Field(
                description="Also record every RAN, core and probe metric NADOR's registry lists, not only its "
                "named queries: a larger run that the analysis tools see in full"
            ),
        ] = False,
        max_minutes: Annotated[
            int | None,
            Field(ge=1, le=1440, description="Finish the run by itself after these minutes, if it still records"),
        ] = None,
    ) -> results.ExperimentStarted:
        """Start recording an experiment run: setup snapshot, UE context and, at the end, metrics and logs.

        One experiment is recorded at a time: pass its handle to nador_run_traffic and nador_mark_section, and end it
        with nador_finish_experiment. With all_metrics, the run records every metric of NADOR's metric registry. When
        csi is monitored, the run also gets the CSI file. With max_minutes, a run left recording is finished then, with
        a warning.
        """
        if self._experiments:
            (recording,) = self._experiments
            raise ToolError(f"The experiment {recording!r} is still recording: nador_finish_experiment first")
        directory = self.runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_name(name)}"
        with_csi = self.monitoring.deployment_model.monitoring.metrics.csi is not None
        options: dict[str, Any] = {
            "collect_csi": with_csi,
            **self.run_options,
            **({"record_registry_metrics": True} if all_metrics else {}),
        }
        run = ExperimentRun(directory, name=name, monitoring=self.monitoring, **options)
        handle = directory.name

        async def finish_later(minutes: int) -> None:
            """Finish the run after ``minutes`` if it still records."""
            await asyncio.sleep(minutes * MINUTE)
            await self._end_experiment(handle, f"finished after max_minutes ({minutes})")

        async def work() -> dict[str, str]:
            """Start the run, and its time limit if any."""
            recording = Experiment(run)
            await recording.open()
            if max_minutes is not None:
                recording.timer = asyncio.create_task(finish_later(max_minutes))
            self._experiments[handle] = recording
            return {"experiment": handle}

        arguments = {"name": name, "all_metrics": all_metrics, "max_minutes": max_minutes}
        await self._run_now("start_experiment", arguments, work)
        return results.ExperimentStarted(experiment=handle, directory=str(directory))

    async def mark_section(
        self,
        experiment: ExperimentHandle,
        name: Annotated[
            str | None,
            Field(min_length=1, description="Name of the section (a handover, a load level...); none only ends one"),
        ] = None,
    ) -> results.Section:
        """Mark where a named part of the experiment starts: it ends at the next mark, or when the experiment ends.

        The marks are in the run's timeline, so its metrics and logs can be read part by part.
        """
        recording = self._get_experiment(experiment)
        ended = recording.section[0] if recording.section else None
        if name is None and ended is None:
            raise ToolError("No section is open: pass a name to start one")

        async def work() -> None:
            """End the open section, or start the named one."""
            if name is None:
                recording.end_section()
            else:
                recording.start_section(name)

        await self._run_now("mark_section", {"experiment": experiment, "name": name}, work)
        return results.Section(experiment=experiment, started=name, ended=ended, time=time.time())

    async def finish_experiment(self, experiment: ExperimentHandle) -> results.Run:
        """End the experiment (and its marked section) and collect its evidence (metrics, logs...); return the run."""
        self._get_experiment(experiment)

        async def work() -> dict[str, str]:
            """End the run, which collects its evidence."""
            await self._end_experiment(experiment)
            return {"status": str(self.read_run(experiment).status)}

        await self._run_now("finish_experiment", {"experiment": experiment}, work)
        return self.read_run(experiment)

    async def finish_open_experiments(self) -> None:
        """Finish the experiments still recording, as the server stops, so their evidence is collected."""
        for handle in list(self._experiments):
            await self._end_experiment(handle, "finished when nador-mcp stopped")

    def list_runs(self, cursor: Cursor = None) -> results.RunList:
        """List the experiment runs of the runs folder, newest first, with their number of warnings."""
        paths = sorted(self.runs.glob("*/experiment_metadata.json"), reverse=True)
        start = read_cursor(cursor)
        entries = []
        for path in paths[start : start + PAGE]:
            metadata = json.loads(path.read_text())
            entries.append(
                results.RunEntry(
                    run=path.parent.name,
                    name=metadata.get("name"),
                    status=metadata.get("status"),
                    warnings=len(metadata.get("warnings", [])),
                )
            )
        return results.RunList(runs=entries, next_cursor=next_cursor(start, PAGE, len(paths)))

    def read_run(
        self, run: Annotated[str, Field(description="A run from nador_list_runs (or an experiment handle)")]
    ) -> results.Run:
        """Read an experiment run: its outcome, warnings, timeline, collection errors, iperf3 results and files."""
        directory = self._run_folder(run)
        metadata = json.loads((directory / "experiment_metadata.json").read_text())
        recap = directory / "timeline_recap.txt"
        iperf = iperf_summary(directory)
        return results.Run(
            run=run,
            status=metadata.get("status"),
            warnings=metadata.get("warnings", []),
            metadata=metadata,
            timeline=recap.read_text().splitlines() if recap.is_file() else [],
            iperf=[] if iperf.startswith("No iperf report") else iperf.splitlines(),
            files=sorted(path.name + ("/" if path.is_dir() else "") for path in directory.iterdir()),
        )
