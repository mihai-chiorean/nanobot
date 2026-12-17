"""Payload for ``GET /api/webui/models``: the gateway's model list for the app.

The app shows a model picker from this payload. The runtime asks its
inference gateway for the list (``nanobot.providers.gateway_models``) and
answers with its own copy::

    {
      "models": [<allowlisted entry>, ...],
      "default_model": "<id of the entry marked default>" | null,
      "checked_at": "<RFC 3339 UTC of the last good gateway answer>" | null,
      "source": "live" | "cached" | "unavailable"
    }

``source`` is ``live`` when the gateway answered within the last cache
window, ``cached`` when it could not be reached and the last good list is
returned, and ``unavailable`` (with ``models: []``) when no list was ever
fetched. The ETag is computed over the body without ``checked_at``, so an
unchanged list keeps its ETag across refreshes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from nanobot.providers.gateway_models import ModelsResult, default_model_id

MODELS_PATH = "/api/webui/models"


def _rfc3339(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def models_payload(result: ModelsResult) -> dict[str, Any]:
    """The route's JSON object for one client result."""
    models = [dict(entry) for entry in result.models]
    return {
        "models": models,
        "default_model": default_model_id(models),
        "checked_at": _rfc3339(result.checked_at),
        "source": result.source,
    }


def _encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def encode_models_payload(payload: dict[str, Any]) -> tuple[bytes, str]:
    """Return the body bytes and the quoted ETag for ``payload``.

    The ETag is the sha256 of the same encoding with ``checked_at`` left out.
    """
    body = _encode(payload)
    hashed = {key: value for key, value in payload.items() if key != "checked_at"}
    etag = '"' + hashlib.sha256(_encode(hashed)).hexdigest() + '"'
    return body, etag


UNAVAILABLE_BODY, UNAVAILABLE_ETAG = encode_models_payload(
    models_payload(ModelsResult(models=(), source="unavailable", checked_at=None))
)
"""The route's answer when building the real payload fails: nothing listed."""
