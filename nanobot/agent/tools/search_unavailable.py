"""What a run does when web search fails: say so, and stop hammering the provider.

A failed ``web_search`` used to come back as a bare provider error plus the
runtime's generic "try a different approach" hint. A scheduled run whose
search failed seven times in a row took that literally: it fetched
search-engine results pages with ``web_fetch``, 165 times with a different
query each time, until the 200-step limit, and never reached the rest of its
job. A provider failure now says that search is unavailable, that rephrasing
or going through ``web_fetch`` will not help, and that the task should go on
without web research.

The run-level half is a breaker. Only the runtime knows what a run is, so its
state lives in the tool-execution path, in the per-run
``external_lookup_counts`` dict that the repeated-lookup throttle and the
browser budget already use; a new run starts closed.

- It opens after :data:`HARD_FAILURE_LIMIT` hard failures (exception,
  timeout, HTTP error, refusal) or :data:`NO_RESULTS_LIMIT` ambiguous empty
  answers, each with no success in between. An ambiguous empty answer is
  ddgs's "No results found.", which ddgs raises both for a page with zero
  matches and for a request DuckDuckGo did not answer; on its own it is a
  normal "no results", so it takes more of them to call it an outage.
- While open, ``web_search`` is answered at once without calling the
  provider, except for one probe once :data:`PROBE_INTERVAL_S` have passed
  since the last real provider call. A time-based probe bounds provider
  traffic to one call a minute per run however fast the model loops, and
  never stacks provider timeouts; a probe that succeeds closes the breaker.
  A probe that fails, or returns nothing again, is answered like the
  breaker's own answers.
- The answers are tool errors, so the run goes on. A model that keeps calling
  ``web_search`` while the provider stays down is still bounded by the
  runner's failing-call guard.
"""

from __future__ import annotations

import time
from typing import Any

from loguru import logger

from nanobot.agent.tools.base import ToolResult

WEB_SEARCH_TOOL = "web_search"
# Hard failures in a row, within one run, after which the breaker opens. Two,
# not one: a single timeout can be a blip, and the first failure already tells
# the model not to retry.
HARD_FAILURE_LIMIT = 2
# Ambiguous empty answers in a row after which the breaker opens. Two
# over-specific queries can both find nothing on a working engine; four
# different queries in a row that all find nothing are an outage in practice
# (the scheduled run above got seven of seven).
NO_RESULTS_LIMIT = 4
# While open, the first call this long after the last real provider call goes
# through to the provider as a probe.
PROBE_INTERVAL_S = 60.0
# Every hard failure starts with this, which is how the breaker tells a
# provider failure from an argument error (an empty query or a bad timeRange
# is the model's to fix and says nothing about whether search works).
SEARCH_UNAVAILABLE_PREFIX = "Error: web search is unavailable"
# Added to an ambiguous empty answer; also how the breaker recognises one.
NO_RESULTS_NOTE = "If every search in this run returns nothing, web search may be down."
_SKIP_ADVICE = (
    "Continue the task without web research and say in your answer that web "
    "research was skipped."
)
_NO_WORKAROUND = "do not open search-engine results pages with web_fetch"
# Keys in ``external_lookup_counts``. The repeated-lookup throttle keys are
# ``web_search:<query>``, so keys outside that namespace cannot collide.
_HARD_KEY = "search-breaker:hard-failures"
_EMPTY_KEY = "search-breaker:no-results"
_LAST_CALL_KEY = "search-breaker:last-provider-call-ms"
# The clock, as a module attribute so tests can replace it.
_monotonic = time.monotonic


def _now_ms() -> int:
    return int(_monotonic() * 1000)


def search_unavailable_error(detail: str) -> ToolResult:
    """The result of a web_search whose provider failed or refused."""
    detail = " ".join(detail.split()).rstrip(".")
    reason = f" ({detail})" if detail else ""
    return ToolResult.error(
        f"{SEARCH_UNAVAILABLE_PREFIX}{reason}. Do not rephrase the query and search "
        f"again, and {_NO_WORKAROUND}. {_SKIP_ADVICE}",
        retry_hint=False,
    )


def no_results_maybe_down(query: str) -> ToolResult:
    """An empty answer that may mean "nothing matches" or "the engine refused"."""
    return ToolResult(f"No results for: {query}\n\n{NO_RESULTS_NOTE}")


def _open_answer(counts: dict[str, int]) -> ToolResult:
    hard = counts.get(_HARD_KEY, 0)
    if hard >= HARD_FAILURE_LIMIT:
        why = f"the search provider failed {hard} times in a row"
    else:
        why = (
            f"the search provider returned nothing for {counts.get(_EMPTY_KEY, 0)} "
            "different searches in a row"
        )
    return ToolResult.error(
        f"{SEARCH_UNAVAILABLE_PREFIX} in this run: {why}. web_search now answers "
        "without contacting the provider, apart from a check at most once a minute. "
        f"Do not call web_search again in this run, and {_NO_WORKAROUND}. {_SKIP_ADVICE}",
        retry_hint=False,
    )


def _is_open(counts: dict[str, int]) -> bool:
    return (
        counts.get(_HARD_KEY, 0) >= HARD_FAILURE_LIMIT
        or counts.get(_EMPTY_KEY, 0) >= NO_RESULTS_LIMIT
    )


def search_breaker_answer(name: str, counts: dict[str, int]) -> ToolResult | None:
    """The immediate answer for a web_search while the breaker is open.

    None means call the provider: the breaker is closed, or a probe is due.
    """
    if name != WEB_SEARCH_TOOL or not _is_open(counts):
        return None
    last = counts.get(_LAST_CALL_KEY)
    if last is not None and _now_ms() - last >= PROBE_INTERVAL_S * 1000:
        return None
    return _open_answer(counts)


def record_search_outcome(
    name: str, result: Any, status: Any, counts: dict[str, int],
) -> ToolResult | None:
    """Count one web_search that reached the provider.

    Returns the result to give the model instead, for a probe made while the
    breaker was open that failed or found nothing again; otherwise None.
    """
    if name != WEB_SEARCH_TOOL:
        return None
    text = str(result)
    hard = status == "error" and text.startswith(SEARCH_UNAVAILABLE_PREFIX)
    empty = status == "ok" and text.rstrip().endswith(NO_RESULTS_NOTE)
    if status == "ok" and not empty:
        if _is_open(counts):
            logger.info("web_search probe succeeded; calling the provider again")
        for key in (_HARD_KEY, _EMPTY_KEY, _LAST_CALL_KEY):
            counts.pop(key, None)
        return None
    if not (hard or empty):
        # An argument error or a call refused before it ran: says nothing
        # about the provider.
        return None
    was_open = _is_open(counts)
    counts[_LAST_CALL_KEY] = _now_ms()
    key = _HARD_KEY if hard else _EMPTY_KEY
    counts[key] = counts.get(key, 0) + 1
    if was_open:
        return _open_answer(counts)
    if _is_open(counts):
        logger.warning(
            "web_search breaker open ({} failures, {} empty answers in a row); "
            "probing the provider at most every {:g} s for the rest of this run",
            counts.get(_HARD_KEY, 0),
            counts.get(_EMPTY_KEY, 0),
            PROBE_INTERVAL_S,
        )
    return None
