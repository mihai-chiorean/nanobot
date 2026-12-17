"""Owner-bearer ``GET``/``POST /api/webui/chat-model``: one chat's model (MIT-2378).

Same credential gate as ``GET /api/webui/models`` (``test_models_route``): the
owner API token only, checked before anything else; never the trusted-proxy
marker, a room credential or a WebSocket-handshake token. 404 when the active
provider has no ``inferenceGateway`` flag. Gateway answers come from the
gateway's own fixture file; every host, token and id here is made up.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from chat_model_route_support import (
    CHAT,
    PARTICIPANT_ID,
    ROOM_CHAT,
    ROOM_ID,
    Env,
    call,
    isolated_gateway_registry,
    response_json,
    set_choice,
    stored_choice,
)
from models_route_support import GATEWAY_FIXTURES, connect_error

from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY, chat_model_from_metadata


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with isolated_gateway_registry(tmp_path, monkeypatch):
        yield


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


# -- Reading --------------------------------------------------------------------------


async def test_a_chat_without_a_choice_runs_the_default(env: Env) -> None:
    response = await call(env)

    assert response.status_code == 200, response.body
    assert response.headers["Content-Type"].startswith("application/json")
    assert response_json(response) == {
        "chat_id": CHAT,
        "model": None,
        "thinking": None,
        "effective": {"model": "chat", "thinking": True, "reason": "default"},
        "settable": True,
    }


async def test_without_a_list_the_default_is_the_configured_model(env: Env) -> None:
    env.gateway.fail = connect_error

    payload = response_json(await call(env))

    assert payload["effective"] == {
        "model": "configured-model",
        "thinking": None,
        "reason": "default",
    }


async def test_a_room_chat_is_not_settable(env: Env) -> None:
    payload = response_json(await call(env, chat_id=ROOM_CHAT))

    assert payload["settable"] is False
    assert payload["effective"]["reason"] == "room_chat"
    assert payload["effective"]["model"] == "chat"


async def test_unknown_chat_is_404(env: Env) -> None:
    response = await call(env, chat_id="chat_missing")
    assert response.status_code == 404
    assert response_json(response)["error"] == "chat_not_found"


@pytest.mark.parametrize("chat_id", [None, "", "bad id", "x" * 65])
async def test_a_bad_chat_id_is_400(env: Env, chat_id: str | None) -> None:
    response = await call(env, chat_id=chat_id)
    assert response.status_code == 400
    assert response_json(response)["error"] == "invalid_request"


# -- Setting --------------------------------------------------------------------------


async def test_set_a_model_and_read_it_back(env: Env) -> None:
    response = await set_choice(env, model="fast", thinking=False)

    assert response.status_code == 200, response.body
    expected = {
        "chat_id": CHAT,
        "model": "fast",
        "thinking": False,
        "effective": {"model": "fast", "thinking": False, "reason": None},
        "settable": True,
    }
    assert response_json(response) == expected
    assert stored_choice(env) == {"model": "fast", "thinking": False}
    assert response_json(await call(env)) == expected


async def test_a_missing_key_keeps_that_part(env: Env) -> None:
    await set_choice(env, model="code", thinking=True)

    payload = response_json(await set_choice(env, thinking=False))

    assert (payload["model"], payload["thinking"]) == ("code", False)


async def test_the_listed_id_isstored_choice(env: Env) -> None:
    payload = response_json(await set_choice(env, model="glm-5.3-flash"))
    assert payload["model"] == "GLM-5.3-Flash"


async def test_nulls_clear_the_choice(env: Env) -> None:
    await set_choice(env, model="fast", thinking=True)

    payload = response_json(await set_choice(env, model=None, thinking=None))

    assert (payload["model"], payload["thinking"]) == (None, None)
    assert payload["effective"]["reason"] == "default"
    assert stored_choice(env) is None
    assert chat_model_from_metadata({CHAT_MODEL_METADATA_KEY: None}) is None


async def test_thinking_alone_applies_to_the_default(env: Env) -> None:
    payload = response_json(await set_choice(env, thinking=False))
    assert payload["effective"] == {"model": "chat", "thinking": False, "reason": "default"}


async def test_unknown_model_is_400(env: Env) -> None:
    response = await set_choice(env, model="not-a-model")

    assert response.status_code == 400
    assert response_json(response)["error"] == "unknown_model"
    assert stored_choice(env) == "absent"


def _without_thinking(model_id: str) -> Any:
    raw = json.loads(json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]))
    for entry in raw["data"]:
        if entry["id"] == model_id:
            entry["thinking"] = {"supported": False, "default": False}
    return lambda request: httpx.Response(200, content=json.dumps(raw).encode())


@pytest.mark.parametrize("thinking", [True, False])
async def test_thinking_on_a_model_that_cannot_think_is_400(env: Env, thinking: bool) -> None:
    env.gateway.fail = _without_thinking("fast")

    response = await set_choice(env, model="fast", thinking=thinking)

    assert response.status_code == 400
    assert response_json(response)["error"] == "thinking_unsupported"
    assert stored_choice(env) == "absent"


async def test_switching_to_a_model_that_cannot_think_drops_the_stored_switch(
    env: Env,
) -> None:
    env.gateway.fail = _without_thinking("fast")
    await set_choice(env, model="code", thinking=True)

    payload = response_json(await set_choice(env, model="fast"))

    assert (payload["model"], payload["thinking"]) == ("fast", None)
    assert payload["effective"]["thinking"] is False


async def test_a_room_chat_answers_409(env: Env) -> None:
    response = await call(env, method="POST", body={"chat_id": ROOM_CHAT, "model": "fast"})

    assert response.status_code == 409
    assert response_json(response)["error"] == "room_chat"
    assert stored_choice(env, ROOM_CHAT) == "absent"


async def test_no_list_ever_is_503_for_a_choice_but_clearing_works(env: Env) -> None:
    env.gateway.fail = connect_error

    response = await set_choice(env, model="fast")
    cleared = await set_choice(env, model=None)

    assert response.status_code == 503
    assert response_json(response)["error"] == "models_unavailable"
    assert cleared.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"model": "fast"},
        {"chat_id": CHAT, "model": 7},
        {"chat_id": CHAT, "model": "two words"},
        {"chat_id": CHAT, "thinking": "yes"},
    ],
)
async def test_a_bad_body_is_400(env: Env, body: Any) -> None:
    response = await call(env, method="POST", body=body)
    assert response.status_code == 400
    assert response_json(response)["error"] == "invalid_request"


async def test_invalid_json_is_400(env: Env) -> None:
    response = await call(env, method="POST", raw_body=b"{not json")
    assert response.status_code == 400


async def test_a_large_body_is_413(env: Env) -> None:
    response = await call(env, method="POST", raw_body=b"{" + b" " * 5000 + b"}")
    assert response.status_code == 413


# -- Removed model and restart ------------------------------------------------------------


async def test_a_removed_model_is_kept_and_reported(env: Env) -> None:
    await set_choice(env, model="vision", thinking=True)
    raw = json.loads(json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]))
    raw["data"] = [entry for entry in raw["data"] if entry["id"] != "vision"]
    env.gateway.fail = lambda request: httpx.Response(200, content=json.dumps(raw).encode())
    env.clock.advance(60)

    payload = response_json(await call(env))

    assert payload["model"] == "vision"
    assert payload["effective"] == {"model": "chat", "thinking": True, "reason": "model_removed"}
    assert stored_choice(env) == {"model": "vision", "thinking": True}


async def test_the_choice_survives_a_restart(env: Env) -> None:
    await set_choice(env, model="code", thinking=False)

    env.restart()
    payload = response_json(await call(env))

    assert (payload["model"], payload["thinking"]) == ("code", False)
    session = env.sessions.get_or_create(f"websocket:{CHAT}")
    assert chat_model_from_metadata(session.metadata).model == "code"  # type: ignore[union-attr]


async def test_a_set_reaches_a_cached_session_object(env: Env) -> None:
    # The agent loop holds the same cached Session; its next turn must see it.
    session = env.sessions.get_or_create(f"websocket:{CHAT}")

    await set_choice(env, model="fast")

    assert chat_model_from_metadata(session.metadata).model == "fast"  # type: ignore[union-attr]


# -- Flag off and credentials ----------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_404_without_a_gateway(env: Env, method: str) -> None:
    env.client = None
    response = await call(env, method=method, body={"chat_id": CHAT, "model": "fast"})
    assert response.status_code == 404
    assert stored_choice(env) == "absent"


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_401_comes_before_the_404(env: Env, method: str) -> None:
    env.client = None
    response = await call(env, method=method, token=None, body={"chat_id": CHAT})
    assert response.status_code == 401


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_missing_or_wrong_token_is_401(env: Env, method: str) -> None:
    for token in (None, "nbwt_not-issued", "tenant-issue-secret"):
        response = await call(
            env, method=method, token=token, body={"chat_id": CHAT, "model": "fast"}
        )
        assert response.status_code == 401
    assert env.gateway.requests == []
    assert stored_choice(env) == "absent"


async def test_trusted_proxy_without_owner_token_is_401(env: Env) -> None:
    response = await call(
        env, method="POST", token=None, proxied=True, body={"chat_id": CHAT, "model": "fast"}
    )
    assert response.status_code == 401
    assert stored_choice(env) == "absent"


async def test_room_credential_is_401(env: Env) -> None:
    assert env.channel.rooms is not None
    room_token, _credential = env.channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id=PARTICIPANT_ID,
        display_name="Guest",
        role="participant",
    )
    for proxied in (False, True):
        for chat_id in (ROOM_CHAT, CHAT):
            response = await call(
                env,
                method="POST",
                token=room_token,
                proxied=proxied,
                body={"chat_id": chat_id, "model": "fast"},
            )
            assert response.status_code == 401
    assert stored_choice(env) == "absent"
    assert stored_choice(env, ROOM_CHAT) == "absent"


async def test_app_client_token_is_accepted(env: Env) -> None:
    client_token = env.channel.gateway.http.tokens.issue_client_token(60)
    response = await call(
        env, method="POST", token=client_token, body={"chat_id": CHAT, "model": "fast"}
    )
    assert response.status_code == 200


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_other_methods_are_405(env: Env, method: str) -> None:
    response = await call(env, method=method)
    assert response.status_code == 405


# -- Review fixes: lost updates and capabilities ----------------------------------------------


async def test_two_partial_posts_across_the_catalog_fetch_both_land(env: Env) -> None:
    import asyncio

    await set_choice(env, model="code", thinking=True)
    assert env.client is not None
    original_get = env.client.get

    async def slow_get() -> Any:
        # Both requests reach the fetch before either one writes.
        for _ in range(5):
            await asyncio.sleep(0)
        return await original_get()

    env.client.get = slow_get  # type: ignore[method-assign]

    first, second = await asyncio.gather(
        set_choice(env, model="fast"),
        set_choice(env, thinking=False),
    )

    assert (first.status_code, second.status_code) == (200, 200)
    assert stored_choice(env) == {"model": "fast", "thinking": False}
    session = env.sessions.get_or_create(f"websocket:{CHAT}")
    assert session.metadata[CHAT_MODEL_METADATA_KEY] == {"model": "fast", "thinking": False}


async def test_a_save_racing_the_metadata_write_cannot_undo_it(env: Env) -> None:
    import threading

    session = env.sessions.get_or_create(f"websocket:{CHAT}")
    store = env.sessions._store
    original = store.update_metadata
    racers: list[threading.Thread] = []

    def update_then_race(*args: Any, **kwargs: Any) -> bool:
        written = original(*args, **kwargs)
        # A turn saves its cached session from a worker thread right now.
        racer = threading.Thread(target=env.sessions.save, args=(session,))
        racer.start()
        racer.join(timeout=0.5)
        racers.append(racer)
        return written

    store.update_metadata = update_then_race  # type: ignore[method-assign]
    response = await set_choice(env, model="fast", thinking=False)
    store.update_metadata = original  # type: ignore[method-assign]
    for racer in racers:
        racer.join()

    assert response.status_code == 200
    assert stored_choice(env) == {"model": "fast", "thinking": False}


def _with_capabilities(model_id: str, **capabilities: Any) -> Any:
    raw = json.loads(json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]))
    for entry in raw["data"]:
        if entry["id"] == model_id:
            entry["capabilities"].update(capabilities)
    return lambda request: httpx.Response(200, content=json.dumps(raw).encode())


async def test_a_model_without_tools_is_refused(env: Env) -> None:
    env.gateway.fail = _with_capabilities("fast", tools=False)

    response = await set_choice(env, model="fast")

    assert response.status_code == 400
    body = response_json(response)
    assert body["error"] == "model_incompatible"
    assert body["message"]
    assert stored_choice(env) == "absent"


async def test_a_model_without_images_can_be_chosen(env: Env) -> None:
    env.gateway.fail = _with_capabilities("fast", images=False)

    response = await set_choice(env, model="fast")

    assert response.status_code == 200
