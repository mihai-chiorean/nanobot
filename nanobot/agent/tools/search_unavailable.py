"""What a run does when web search fails: say so, and stop calling the provider.

A failed ``web_search`` used to come back as a bare provider error plus the
runtime's generic "try a different approach" hint. A scheduled run whose
search failed seven times in a row took that literally: it fetched
search-engine results pages with ``web_fetch``, 165 times with a different
query each time, until the 200-step limit, and never reached the rest of its
job. The failure text now says that search is unavailable, that rephrasing or
going through ``web_fetch`` will not help, and that the task should go on
without web research.

The run-level half is a breaker. Only the runtime knows what a run is, so the
count lives in the tool-execution path, in the per-run
``external_lookup_counts`` dict that the repeated-lookup throttle and the
browser budget already use. After :data:`SEARCH_FAILURE_LIMIT` provider
failures in a row, further ``web_search`` calls in that run are answered at
once with :func:`search_unavailable_for_run_error`, without calling the
provider. The answer is an ordinary tool error, so the run goes on and can
finish the rest of its work; a model that keeps calling anyway is still bound
by the runner's failing-call guard. A new run starts with a fresh dict, so
search is tried again.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from nanobot.agent.tools.base import ToolResult

WEB_SEARCH_TOOL = "web_search"
# Provider failures in a row, within one run, after which web_search stops
# calling the provider for the rest of that run. Two, not one: a single
# timeout can be a blip, and the first failure already tells the model not to
# retry. A success in between starts the count again.
SEARCH_FAILURE_LIMIT = 2
# Every provider failure starts with this, which is how the breaker tells a
# provider failure from an argument error (a bad timeRange is the model's to
# fix and says nothing about whether search works).
SEARCH_UNAVAILABLE_PREFIX = "Error: web search is unavailable"
_SKIP_ADVICE = (
    "Continue the task without web research and say in your answer that web "
    "research was skipped."
)
_NO_WORKAROUND = "do not open search-engine results pages with web_fetch"
# Key in ``external_lookup_counts``. The repeated-lookup throttle keys are
# ``web_search:<query>``, so a key outside that namespace cannot collide.
_KEY = "search-breaker:web_search"


def search_unavailable_error(detail: str) -> ToolResult:
    """The result of a web_search whose provider failed or refused."""
    detail = " ".join(detail.split()).rstrip(".")
    reason = f" ({detail})" if detail else ""
    return ToolResult.error(
        f"{SEARCH_UNAVAILABLE_PREFIX}{reason}. Do not rephrase the query and search "
        f"again, and {_NO_WORKAROUND}. {_SKIP_ADVICE}",
        retry_hint=False,
    )


def search_unavailable_for_run_error(failures: int) -> ToolResult:
    """The answer to a web_search made after the breaker opened."""
    return ToolResult.error(
        f"{SEARCH_UNAVAILABLE_PREFIX} for the rest of this run: it failed {failures} "
        "times in a row, so web_search no longer contacts the search provider in "
        f"this run. Do not call web_search again in this run, and {_NO_WORKAROUND}. "
        f"{_SKIP_ADVICE}",
        retry_hint=False,
    )


def search_breaker_answer(name: str, counts: dict[str, int]) -> ToolResult | None:
    """The immediate answer for a web_search once the breaker is open, else None."""
    if name != WEB_SEARCH_TOOL:
        return None
    failures = counts.get(_KEY, 0)
    if failures < SEARCH_FAILURE_LIMIT:
        return None
    return search_unavailable_for_run_error(failures)


def record_search_outcome(
    name: str, result: Any, status: Any, counts: dict[str, int],
) -> None:
    """Count one executed web_search: a provider failure, or a success that resets."""
    if name != WEB_SEARCH_TOOL:
        return
    if status == "ok":
        counts.pop(_KEY, None)
        return
    if status != "error" or not str(result).startswith(SEARCH_UNAVAILABLE_PREFIX):
        return
    counts[_KEY] = counts.get(_KEY, 0) + 1
    if counts[_KEY] == SEARCH_FAILURE_LIMIT:
        logger.warning(
            "web_search failed {} times in a row; not calling the provider again "
            "in this run",
            SEARCH_FAILURE_LIMIT,
        )
