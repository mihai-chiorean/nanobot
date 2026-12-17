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
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger

from nanobot.session.title_backfill import TitleBackfillResult, backfill_titles

if TYPE_CHECKING:
    from nanobot.session.manager import Session, SessionManager
    from nanobot.utils.llm_runtime import LLMRuntime

RunOutcome = Literal["completed", "failed", "cancelled"]

# Same bound as the gateway's other shutdown steps (``task_wait_timeout``).
DEFAULT_STOP_TIMEOUT_S = 15.0


class TitleBackfillRunner:
    """Own the single in-process title backfill task and its visible counts.

    ``POST`` while a run is active is refused (409 at the route); ``GET``
    reports the current run's counters live, and the last run's counters and
    terminal outcome (``completed``, ``failed`` or ``cancelled``) until the
    next run replaces them. Counts only.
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
        # The engine updates this object in place, so status reads it live.
        self._result = TitleBackfillResult()
        self._outcome: RunOutcome | None = None
        self._stopped = False

    @property
    def running(self) -> bool:
        task = self._task
        return task is not None and not task.done()

    def status(self) -> dict[str, Any]:
        """The status payload: ``state``, ``last_outcome`` and counters only."""
        result = self._result
        running = self.running
        return {
            "state": "running" if running else "idle",
            "last_outcome": None if running else self._outcome,
            "scanned": result.scanned,
            "candidates": result.candidates,
            "titled": result.titled,
            "rejected": result.rejected,
            "failed": result.failed,
            "skipped": result.skipped,
        }

    def start(self, *, limit: int, dry_run: bool) -> bool:
        """Start one run; return ``False`` when one is active or after ``stop``."""
        if self.running or self._stopped:
            return False
        self._result = TitleBackfillResult()
        self._outcome = None
        self._task = asyncio.create_task(
            self._run(self._result, limit=limit, dry_run=dry_run),
            name="nanobot-webui-title-backfill",
        )
        return True

    async def stop(self, *, timeout: float = DEFAULT_STOP_TIMEOUT_S) -> None:
        """Stop for gateway shutdown: cancel the run and wait at most ``timeout``.

        The stopped flag is set first, so a model answer that still arrives
        (a provider that ignores cancellation) commits nothing, and no new run
        can start. If the task has not unwound within ``timeout`` it is left
        behind and shutdown goes on.
        """
        self._stopped = True
        task = self._task
        if task is None or task.done():
            return
        task.cancel()
        done, _pending = await asyncio.wait({task}, timeout=timeout)
        if not done:
            logger.warning(
                "Title backfill: run did not stop within {}s; leaving it behind",
                timeout,
            )
            return
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.warning("Title backfill: run ended with {}", type(exc).__name__)

    async def _run(
        self,
        result: TitleBackfillResult,
        *,
        limit: int,
        dry_run: bool,
    ) -> TitleBackfillResult:
        try:
            await backfill_titles(
                self._sessions,
                self._resolve_runtime,
                limit=limit,
                dry_run=dry_run,
                sleep_s=self._sleep_s,
                result=result,
                should_stop=lambda: self._stopped,
            )
        except asyncio.CancelledError:
            logger.info("Title backfill: cancelled")
            self._outcome = "cancelled"
            raise
        except Exception as e:
            logger.warning(
                "Title backfill: run failed: {}",
                type(e).__name__,
            )
            # Partial counts stay visible next to the failed outcome.
            self._outcome = "failed"
            return result
        self._outcome = "cancelled" if self._stopped else "completed"
        return result
