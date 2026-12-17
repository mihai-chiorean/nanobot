"""Gateway-owned title backfill runner (MIT-2256).

The backfill runs as one background task *inside the gateway process*, on the
gateway's own ``SessionManager``: title generation awaits the model for
seconds and the manager's same-object save guard is per process, so a second
process rewriting session files would drop live turns' messages and renames
(and a later gateway save would drop the backfill's titles). One process, one
writer.

The owner HTTP route (``POST``/``GET /api/webui/sessions/backfill-titles``)
starts and observes the run. The route and the runner exchange counts only:
keys, titles and message text never leave the process through this surface.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger

from nanobot.session.title_backfill import TitleBackfillResult, backfill_titles

if TYPE_CHECKING:
    from nanobot.session.manager import Session, SessionManager
    from nanobot.utils.llm_runtime import LLMRuntime


@dataclass
class _RunState:
    """The last (or current) run's progress, for the status route."""

    state: str = "idle"
    result: TitleBackfillResult = field(default_factory=TitleBackfillResult)


class TitleBackfillRunner:
    """Own the single in-process title backfill task and its visible counts.

    ``POST`` while a run is active is refused (409 at the route); ``GET``
    reports the current run's counters live and the finished run's counters
    until the next run replaces them. Counts only.
    """

    def __init__(
        self,
        sessions: SessionManager,
        resolve_runtime: Callable[[Session], LLMRuntime],
        *,
        sleep_s: float = 1.0,
    ) -> None:
        self._sessions = sessions
        self._resolve_runtime = resolve_runtime
        self._sleep_s = sleep_s
        self._task: asyncio.Task[TitleBackfillResult] | None = None
        self._state = _RunState()

    @property
    def running(self) -> bool:
        task = self._task
        return task is not None and not task.done()

    def status(self) -> dict[str, Any]:
        """The status payload: ``state`` plus counters only."""
        result = self._state.result
        return {
            "state": "running" if self.running else "idle",
            "scanned": result.scanned,
            "candidates": result.candidates,
            "titled": result.titled,
            "rejected": result.rejected,
            "failed": result.failed,
            "skipped": result.skipped,
        }

    def start(self, *, limit: int, dry_run: bool) -> bool:
        """Start one run; return ``False`` when one is already active."""
        if self.running:
            return False
        self._state = _RunState(state="running")
        self._task = asyncio.create_task(
            self._run(limit=limit, dry_run=dry_run),
            name="nanobot-webui-title-backfill",
        )
        return True

    async def stop(self) -> None:
        """Cancel an active run and wait for it to unwind (gateway shutdown)."""
        task = self._task
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning("Title backfill: run ended with {}", type(e).__name__)
        self._task = None

    async def _run(self, *, limit: int, dry_run: bool) -> TitleBackfillResult:
        try:
            result = await backfill_titles(
                self._sessions,
                self._resolve_runtime,
                limit=limit,
                dry_run=dry_run,
                sleep_s=self._sleep_s,
            )
        except asyncio.CancelledError:
            logger.info("Title backfill: cancelled")
            raise
        except Exception as e:
            logger.warning(
                "Title backfill: run failed: {}",
                type(e).__name__,
            )
            result = TitleBackfillResult()
        self._state = _RunState(state="idle", result=result)
        return result
