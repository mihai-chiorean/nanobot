"""Tool for pausing a turn until the user answers."""

from __future__ import annotations

from typing import Any, Mapping, cast

from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.schema import ArraySchema, StringSchema, tool_parameters_schema

# The transcript helpers live in the session layer (MIT-2368) so the session
# store can keep the ask ledger; they are re-exported here unchanged.
# ``X as X`` marks each name as an explicit re-export.
from nanobot.session.ask_ledger import (
    ASK_USER_ANSWER_MAX_AGE_S as ASK_USER_ANSWER_MAX_AGE_S,
)
from nanobot.session.ask_ledger import ASK_USER_TOOL_NAME as ASK_USER_TOOL_NAME
from nanobot.session.ask_ledger import (
    _assistant_tool_calls as _assistant_tool_calls,  # pyright: ignore[reportPrivateUsage]
)
from nanobot.session.ask_ledger import (
    _parse_timestamp as _parse_timestamp,  # pyright: ignore[reportPrivateUsage]
)
from nanobot.session.ask_ledger import (
    _tool_call_arguments as _tool_call_arguments,  # pyright: ignore[reportPrivateUsage]
)
from nanobot.session.ask_ledger import (
    _tool_call_name as _tool_call_name,  # pyright: ignore[reportPrivateUsage]
)
from nanobot.session.ask_ledger import (
    ask_user_call_is_expired as ask_user_call_is_expired,
)
from nanobot.session.ask_ledger import pending_ask_user_id as pending_ask_user_id

STRUCTURED_BUTTON_CHANNELS = frozenset({"telegram", "websocket"})


# Metadata key a session-bound cron run carries (``nanobot.cron.session_turns``);
# spelled here rather than imported so this leaf module stays import-light.
_CRON_TRIGGER_META = "_cron_trigger"
# Stamped by the gateway's heartbeat job on its turns (MIT-2369). They run in
# the ``heartbeat`` session, which no person can type into.
HEARTBEAT_TURN_META = "_heartbeat_turn"


def ask_user_unanswerable(
    metadata: Mapping[str, Any] | None,
    session_key: str | None = None,
) -> bool:
    """True when nobody can answer an ``ask_user`` raised by this turn.

    A scheduled (cron) Work run executes in a dedicated ``cron:<job>`` session
    that no person ever writes to, so a question parked there waits forever
    while the cron work runner records the task ``succeeded``. A session-bound
    cron turn is unattended by definition too, and so is a heartbeat turn
    (MIT-2369): its session is never written by a person, so a question it
    parked could only be "answered" by the next heartbeat prompt. Background
    (non-scheduled) Work is deliberately *not* included: its
    ``waiting -> message -> running`` flow delivers the owner's reply back into
    the parked turn.
    """
    if isinstance(metadata, Mapping):
        if metadata.get("work_mode") == "scheduled":
            return True
        if metadata.get(_CRON_TRIGGER_META):
            return True
        if metadata.get(HEARTBEAT_TURN_META) is True:
            return True
    return bool(session_key) and str(session_key).startswith("cron:")


def ask_user_unavailable_message() -> str:
    return (
        "Error: Tool 'ask_user' is unavailable in a scheduled run: nobody is present "
        "to answer. Make a reasonable assumption, state it, and continue."
    )


class AskUserInterrupt(BaseException):
    """Internal signal: the runner should stop and wait for user input."""

    def __init__(self, question: str, options: list[str] | None = None) -> None:
        self.question = question
        self.options = [str(option) for option in (options or []) if str(option)]
        super().__init__(question)


@tool_parameters(
    tool_parameters_schema(
        question=StringSchema(
            "The question to ask before continuing. Use this only when the task needs the user's answer."
        ),
        options=ArraySchema(
            StringSchema("A possible answer label"),
            description="Optional choices. The user may still reply with free text.",
        ),
        required=["question"],
    )
)
class AskUserTool(Tool):
    """Ask the user a blocking question."""

    @property
    def name(self) -> str:
        return ASK_USER_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            "Pause and ask the user a question when their answer is required to continue. "
            "Use options for likely answers; the user's reply, typed or selected, is returned as the tool result. "
            "For non-blocking notifications or buttons, use the message tool instead."
        )

    @property
    def exclusive(self) -> bool:
        return True

    async def execute(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        question: str,
        options: list[str] | None = None,
        **_: Any,
    ) -> Any:
        raise AskUserInterrupt(question=question, options=options)


def ask_user_tool_result_messages(
    system_prompt: str,
    history: list[dict[str, Any]],
    tool_call_id: str,
    content: str,
) -> list[dict[str, Any]]:
    """Resume a parked turn: the user's next message becomes the tool result."""
    return [
        {"role": "system", "content": system_prompt},
        *history,
        {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "name": "ask_user",
            "content": content,
        },
    ]


def ask_user_options_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    """Recover the option labels from the trailing ``ask_user`` tool call."""
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        for tool_call in reversed(_assistant_tool_calls(message)):
            if _tool_call_name(tool_call) != "ask_user":
                continue
            options = _tool_call_arguments(tool_call).get("options")
            if isinstance(options, list):
                return [
                    option
                    for option in cast(list[object], options)
                    if isinstance(option, str)
                ]
    return []


def ask_user_call_id_from_messages(messages: list[dict[str, Any]]) -> str | None:
    """The id of the trailing ``ask_user`` call (the one a parked turn waits on)."""
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        for tool_call in reversed(_assistant_tool_calls(message)):
            if _tool_call_name(tool_call) != "ask_user":
                continue
            call_id = tool_call.get("id")
            return call_id if isinstance(call_id, str) and call_id else None
    return None


def ask_user_outbound(
    content: str | None,
    options: list[str],
    channel: str,
) -> tuple[str | None, list[list[str]]]:
    """Render the question for ``channel``: buttons where supported, text otherwise."""
    if not options:
        return content, []
    if channel in STRUCTURED_BUTTON_CHANNELS:
        return content, [options]
    option_text = "\n".join(f"{index}. {option}" for index, option in enumerate(options, 1))
    return f"{content}\n\n{option_text}" if content else option_text, []
