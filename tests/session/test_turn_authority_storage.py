"""The stored turn authority survives other writers and damaged files (MIT-1827 step 3).

A session's ``turn_authority`` only ever narrows. Two things could lose it:
another session manager over the same directory (or a stale object of this
one) writing the whole record back without it, and a damaged metadata record
that loads as empty. Both go through the real ``SessionManager`` and files.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nanobot.agent.turn_authority import (
    ABSENT,
    TURN_AUTHORITY_METADATA_KEY,
    AuthorityRefused,
    TurnAuthority,
    from_stored,
    resolve,
)
from nanobot.session.manager import Session, SessionManager

KEY = "websocket:work-chat"
NARROW = TurnAuthority(tools=frozenset({"read_file"})).to_stored()
WIDER = TurnAuthority(tools=frozenset({"read_file", "write_file"})).to_stored()


def _stored(workspace: Path) -> Any:
    record = SessionManager(workspace).read_session_metadata(KEY)
    assert record is not None
    return record["metadata"].get(TURN_AUTHORITY_METADATA_KEY, ABSENT)


def _seed(workspace: Path, **metadata: Any) -> SessionManager:
    manager = SessionManager(workspace)
    session = manager.get_or_create(KEY)
    session.add_message("user", "hello")
    session.metadata.update(metadata)
    manager.save(session)
    return manager


def _refuses(stored: Any) -> bool:
    try:
        resolve(stored, None, None, None)
    except AuthorityRefused:
        return True
    return False


# -- a full save never drops or widens the value on disk --------------------------


def test_a_stale_manager_save_keeps_a_restriction_written_by_another(tmp_path: Path) -> None:
    stale = _seed(tmp_path)
    session = stale.get_or_create(KEY)
    other = SessionManager(tmp_path)
    assert other.update_session_metadata(KEY, {TURN_AUTHORITY_METADATA_KEY: NARROW}, fsync=True)

    session.add_message("assistant", "hi")
    stale.save(session)

    assert _stored(tmp_path) == NARROW
    assert session.metadata[TURN_AUTHORITY_METADATA_KEY] == NARROW


def test_a_stale_object_of_the_same_manager_keeps_the_restriction(tmp_path: Path) -> None:
    manager = _seed(tmp_path)
    held = manager.get_or_create(KEY)
    manager.invalidate(KEY)  # e.g. /new or a reload; a background task still holds ``held``
    fresh = manager.get_or_create(KEY)
    assert fresh is not held
    assert manager.update_session_metadata(KEY, {TURN_AUTHORITY_METADATA_KEY: NARROW}, fsync=True)

    held.add_message("assistant", "late")
    manager.save(held)

    assert _stored(tmp_path) == NARROW


def test_a_wider_value_in_memory_does_not_widen_the_file(tmp_path: Path) -> None:
    stale = _seed(tmp_path, **{TURN_AUTHORITY_METADATA_KEY: WIDER})
    session = stale.get_or_create(KEY)
    assert SessionManager(tmp_path).update_session_metadata(
        KEY, {TURN_AUTHORITY_METADATA_KEY: NARROW}, fsync=True
    )
    stale.save(session)
    assert from_stored(_stored(tmp_path)) == from_stored(NARROW)


def test_a_narrower_value_in_memory_is_written(tmp_path: Path) -> None:
    manager = _seed(tmp_path, **{TURN_AUTHORITY_METADATA_KEY: WIDER})
    session = manager.get_or_create(KEY)
    session.metadata[TURN_AUTHORITY_METADATA_KEY] = NARROW
    manager.save(session)
    assert _stored(tmp_path) == NARROW


def test_two_skills_that_cannot_be_merged_refuse(tmp_path: Path) -> None:
    one = TurnAuthority(skill="one").to_stored()
    two = TurnAuthority(skill="two").to_stored()
    stale = _seed(tmp_path, **{TURN_AUTHORITY_METADATA_KEY: one})
    session = stale.get_or_create(KEY)
    assert SessionManager(tmp_path).update_session_metadata(
        KEY, {TURN_AUTHORITY_METADATA_KEY: two}, fsync=True
    )
    stale.save(session)
    assert _refuses(_stored(tmp_path))


# -- damaged outer metadata fails closed ----------------------------------------


def _damage_metadata(manager: SessionManager, value: Any, *, extra_line: str | None = None) -> None:
    path = manager._get_session_path(KEY)  # pyright: ignore[reportPrivateUsage]
    lines = path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    assert header["_type"] == "metadata"
    header["metadata"] = value
    lines[0] = json.dumps(header)
    if extra_line is not None:
        lines.append(extra_line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("value", [["not", "an", "object"], "garbled", 7, None])
def test_damaged_outer_metadata_loads_as_a_refusing_authority(tmp_path: Path, value: Any) -> None:
    manager = _seed(tmp_path, **{TURN_AUTHORITY_METADATA_KEY: NARROW})
    _damage_metadata(manager, value)
    loaded = SessionManager(tmp_path).get_or_create(KEY)
    assert loaded.messages  # the conversation itself still loads
    assert _refuses(loaded.metadata.get(TURN_AUTHORITY_METADATA_KEY, ABSENT))


def test_damaged_metadata_in_a_file_that_needs_repair_still_refuses(tmp_path: Path) -> None:
    manager = _seed(tmp_path)
    _damage_metadata(manager, "garbled", extra_line="{not json")
    loaded = SessionManager(tmp_path).get_or_create(KEY)
    assert loaded.messages
    assert _refuses(loaded.metadata.get(TURN_AUTHORITY_METADATA_KEY, ABSENT))


def test_the_refusal_survives_saves_and_metadata_updates(tmp_path: Path) -> None:
    manager = _seed(tmp_path)
    _damage_metadata(manager, ["x"])
    reader = SessionManager(tmp_path)
    assert reader.update_session_metadata(KEY, {"title": "renamed"})
    assert _refuses(_stored(tmp_path))
    session = reader.get_or_create(KEY)
    session.add_message("assistant", "still here")
    reader.save(session)
    assert _refuses(_stored(tmp_path))


def test_a_session_built_with_non_mapping_metadata_refuses() -> None:
    session = Session(key=KEY, metadata="garbled")  # type: ignore[arg-type]
    assert _refuses(session.metadata.get(TURN_AUTHORITY_METADATA_KEY, ABSENT))


def test_a_plain_session_is_untouched() -> None:
    assert Session(key=KEY).metadata == {}
    assert Session(key=KEY, metadata={"title": "x"}).metadata == {"title": "x"}
