"""Analysing a recorded run with NADOR's ``nador.analysis``: timeline, shifts, windows."""

import asyncio
from collections.abc import Callable
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from nador import analysis
from nador.artifacts.prometheus_export import timeseries_path
from pydantic import Field

from ifran_mcp.serving import PAGE, Cursor, next_cursor, read_cursor
from nador_mcp import results
from nador_mcp.base import NadorBase

RunName = Annotated[str, Field(description="A run from nador_list_runs")]
Window = Annotated[
    str | None,
    Field(
        description='A section of the run, "start:end" in seconds from its first section such as "12:30", or none '
        "for the whole run"
    ),
]


class AnalysisTools(NadorBase):
    """Analyse a recorded run."""

    async def find_shifts(
        self,
        run: RunName,
        kind: Annotated[
            Literal["shift", "starts", "stops"],
            Field(description="shift: changes level; starts: begins after the run started; stops: ends before"),
        ] = "shift",
        contains: Annotated[str | None, Field(description="Only series or queries containing this text")] = None,
        cursor: Cursor = None,
    ) -> results.RunShifts:
        """Where each series of a recorded run changes level, starts or stops, found in the series itself.

        No window is taken as a reference, whatever the experiment: a shift splits a series in two parts whose medians
        differ by many times its sample-to-sample noise and by a real share of its query's scale. Each finding is
        evidence to cite (series, query, medians before and after, samples, when); those that stand out most first.
        """
        loaded = await self._load_run(run)
        found = await self._cached_shifts(run, loaded)
        counts = {name: sum(shift.kind == name for shift in found) for name in ("shift", "starts", "stops")}
        chosen = [
            s for s in found if s.kind == kind and (not contains or contains in s.about.series + s.about.query_name)
        ]
        start = read_cursor(cursor)
        return results.RunShifts(
            run=run,
            counts=counts,
            shifts=[_run_shift(shift) for shift in chosen[start : start + PAGE]],
            next_cursor=next_cursor(start, PAGE, len(chosen)),
        )

    async def summarize(
        self,
        run: RunName,
        contains: Annotated[str, Field(min_length=1, description="Only series or queries containing this text")],
        window: Window = None,
        cursor: Cursor = None,
    ) -> results.RunSummaries:
        """Series of a recorded run over a window: samples, range, mean, median, percentiles, spread, trend, gaps."""
        loaded = await self._load_run(run)
        rows = await self._run_analysis(analysis.summarize, loaded, window, contains)
        start = read_cursor(cursor)
        return results.RunSummaries(
            run=run,
            summaries=[
                results.SeriesSummary(about=_series_about(row.about), summary=_window_summary(row))
                for row in rows[start : start + PAGE]
            ],
            next_cursor=next_cursor(start, PAGE, len(rows)),
        )

    async def compare_windows(
        self,
        run: RunName,
        a: Window,
        b: Window,
        contains: Annotated[str | None, Field(description="Only series or queries containing this text")] = None,
        cursor: Cursor = None,
    ) -> results.RunDifferences:
        """Series of a recorded run in two windows you choose, most different first; neither is a reference.

        The change is the median of b minus the median of a, also in the series' noise and as a share of its scale.
        """
        loaded = await self._load_run(run)
        rows = await self._run_analysis(analysis.compare_windows, loaded, a, b, contains)
        start = read_cursor(cursor)
        return results.RunDifferences(
            run=run,
            differences=[
                results.WindowDifference(
                    about=_series_about(row.about),
                    a=_window_summary(row.a),
                    b=_window_summary(row.b),
                    change=row.change,
                    noise=row.noise,
                    share=row.share,
                )
                for row in rows[start : start + PAGE]
            ],
            next_cursor=next_cursor(start, PAGE, len(rows)),
        )

    async def get_timeline(self, run: RunName, window: Window = None, cursor: Cursor = None) -> results.RunTimeline:
        """A recorded run's events in time order: sections, UEs, error bursts in its logs, the shifts standing out most.

        UEs are seen, lost or moved to another gNB; nador_find_shifts gives the evidence of each shift. Events close
        in time are worth reading together (nador_get_around); whether one caused another is checked with another run.
        """
        loaded = await self._load_run(run)
        found = await self._cached_shifts(run, loaded)
        events = await self._run_analysis(analysis.timeline, loaded, found, 30, window)
        return _timeline_page(run, events, cursor)

    async def get_around(
        self,
        run: RunName,
        offset: Annotated[float, Field(description="The moment: seconds from the run's first section")],
        within: Annotated[float, Field(gt=0, le=300, description="Seconds before and after")] = 5.0,
        cursor: Cursor = None,
    ) -> results.RunTimeline:
        """Everything within a few seconds of a moment of a recorded run, nearest first: every shift, UE, error burst
        and section mark. What changed together with something.
        """  # noqa: D205
        loaded = await self._load_run(run)
        found = await self._cached_shifts(run, loaded)
        events = await self._run_analysis(analysis.around, loaded, offset, within, found)
        return _timeline_page(run, events, cursor)

    async def _run_analysis[T](self, function: Callable[..., T], *args: object) -> T:
        """An analysis, in a thread: it reads large runs; a bad window is a tool error that lists the run's sections."""
        try:
            return await asyncio.to_thread(function, *args)
        except ValueError as error:
            raise ToolError(str(error)) from error

    async def _cached_shifts(self, run: str, loaded: analysis.Run) -> list[analysis.Shift]:
        """The run's shifts, computed once per loaded run."""
        if run not in self._shifts_found or self._shifts_found[run][0] is not loaded:
            self._shifts_found = {run: (loaded, await self._run_analysis(analysis.shifts, loaded))}  # the last run only
        return self._shifts_found[run][1]

    async def _load_run(self, run: str) -> analysis.Run:
        """The run read for analysis, again only when its series file changed."""
        directory = self._run_folder(run)
        series_file = timeseries_path(directory)  # compressed, or the CSV of a run recorded before
        mtime = series_file.stat().st_mtime if series_file.is_file() else 0.0
        cached = self._loaded_run.get(run)
        if cached is None or cached[0] != mtime:
            try:
                loaded = await asyncio.to_thread(analysis.load_run, directory)
            except ValueError as error:  # no timeline: not a recorded experiment run
                raise ToolError(str(error)) from error
            self._loaded_run = {run: (mtime, loaded)}  # the last run only: a run can take hundreds of MB
        return self._loaded_run[run][1]


def _series_about(about: analysis.About) -> results.SeriesAbout:
    """What a series is, as a tool returns it."""
    return results.SeriesAbout(**vars(about))


def _window_summary(summary: analysis.Summary) -> results.WindowSummary:
    """A series' summary over a window, as a tool returns it."""
    return results.WindowSummary(**{key: value for key, value in vars(summary).items() if key != "about"})


def _run_shift(shift: analysis.Shift) -> results.RunShift:
    """A shift, as a tool returns it."""
    fields = {key: value for key, value in vars(shift).items() if key not in ("about", "time")}
    return results.RunShift(about=_series_about(shift.about), **fields)


def _timeline_page(run: str, events: list[analysis.Event], cursor: str | None) -> results.RunTimeline:
    """A page of a run's events."""
    start = read_cursor(cursor)
    return results.RunTimeline(
        run=run,
        events=[
            results.RunEvent(offset=e.offset, kind=e.kind, what=e.what, evidence=e.evidence)
            for e in events[start : start + PAGE]
        ],
        next_cursor=next_cursor(start, PAGE, len(events)),
    )
