"""The inference gateway's model list: client, cache and field allowlist.

A provider with the ``inferenceGateway`` flag talks to a gateway that
publishes its models at ``GET <api base>/models``: an OpenAI-shaped
``{"object": "list", "data": [...]}`` where each entry also says whether the
model is serving now (``status``), what it can take (``capabilities``),
whether it can think (``thinking``) and, for virtual names such as ``code`` or
``fast``, which concrete model it resolves to. Exactly one entry is marked
``default``.

This module is the runtime's only reader of that list:

* :func:`sanitize_models` keeps a fixed set of fields per entry and drops
  everything else at every level, so a field the gateway adds later never
  reaches the app until it is added here. Types are checked tolerantly: an
  entry without a usable string ``id`` is skipped, a wrong-typed optional
  field becomes null, false or empty, and display strings are capped in bytes.
* :class:`GatewayModelsClient` fetches the list with the provider's API key,
  revalidates with ``If-None-Match``, caches the answer for 10 seconds, shares
  one request among concurrent callers and keeps the last good list when the
  gateway cannot be reached. It never logs the key.
* :meth:`GatewayModelsClient.thinking_supported` answers from the cache only,
  without any network call, so a model request never waits on the list.

Clients are shared per (base URL, key hash, proxy) in a process-wide
registry, so every provider instance that points at the same gateway
(including ones rebuilt on a config change) and the WebUI route read one
cache. The registry keeps the most recently used few; an evicted client's
HTTP connection is closed. Each client builds one HTTP client on first use,
in a worker thread (building it loads the TLS context), and reuses it until
the runtime's refresher closes every client on shutdown.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, cast

import httpx
from loguru import logger

CACHE_TTL_S = 10.0
"""How long one gateway answer (or failure) is reused before asking again."""

REFRESH_INTERVAL_S = 60.0
"""Background refresh period, so turns find a list without asking for one."""

CONNECT_TIMEOUT_S = 2.0
TOTAL_TIMEOUT_S = 5.0
MAX_RESPONSE_BYTES = 256 * 1024
MAX_MODELS = 64

ID_MAX_BYTES = 128
DISPLAY_NAME_MAX_BYTES = 48
DESCRIPTION_MAX_BYTES = 200
STATUS_REASON_MAX_BYTES = 120
SHORT_TEXT_MAX_BYTES = 32
STATUS_CODE_MAX_BYTES = 64
TIMESTAMP_MAX_BYTES = 64
ETAG_MAX_BYTES = 256
REGISTRY_MAX_CLIENTS = 8
"""Shared clients kept at once; the least recently used one is closed."""

_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})",
    re.ASCII,
)

Source = Literal["live", "cached", "unavailable"]


# ---------------------------------------------------------------------------
# Field allowlist
# ---------------------------------------------------------------------------


def _encodable(text: str) -> bool:
    """Whether ``text`` round-trips through UTF-8 (``json.loads`` lets lone
    surrogates through, and they would make every later encode raise)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _cap_bytes(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` UTF-8 bytes without splitting a character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _text(value: object, limit: int) -> str | None:
    """Display text: printable, whitespace-collapsed, byte-capped, or None."""
    if not isinstance(value, str):
        return None
    # Bound the work on a huge value before looking at every character.
    raw = value[: limit * 4]
    cleaned = "".join(
        ch if ch.isprintable() and unicodedata.category(ch) != "Cf" else " " for ch in raw
    )
    cleaned = " ".join(cleaned.split())
    if not cleaned or not _encodable(cleaned):
        return None
    return _cap_bytes(cleaned, limit) or None


def _model_id(value: object) -> str | None:
    """A model id the runtime may send back to the gateway, else None.

    Ids are values, not display text: one that is too long or carries
    whitespace or control characters is rejected, never truncated, because a
    shortened id would name a different model.
    """
    if not isinstance(value, str) or not value or not _encodable(value):
        return None
    if len(value.encode("utf-8")) > ID_MAX_BYTES:
        return None
    if any(not ch.isprintable() or ch.isspace() for ch in value):
        return None
    return value


def _bool(value: object) -> bool:
    return value if isinstance(value, bool) else False


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value < 2**53 else None


def _timestamp(value: object) -> str | None:
    """A strict RFC 3339 date-time (ASCII, with an offset) as sent; else None."""
    if not isinstance(value, str) or len(value) > TIMESTAMP_MAX_BYTES:
        return None
    if _RFC3339.fullmatch(value) is None:
        return None
    # The pattern fixes the shape; this rejects impossible dates and times.
    # Python parses at most microseconds, so longer fractions are cut here.
    normalized = re.sub(r"(\.[0-9]{6})[0-9]+", r"\1", value.upper().replace("Z", "+00:00"))
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return value


def _mapping(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def _sanitize_entry(raw: object) -> dict[str, Any] | None:
    """Copy the allowlisted fields of one gateway entry, or None to skip it."""
    if not isinstance(raw, Mapping):
        return None
    entry = cast(Mapping[str, Any], raw)
    model_id = _model_id(entry.get("id"))
    if model_id is None:
        return None
    capabilities = _mapping(entry.get("capabilities"))
    thinking = _mapping(entry.get("thinking"))
    virtual = _bool(entry.get("virtual"))
    out: dict[str, Any] = {
        "id": model_id,
        "display_name": _text(entry.get("display_name"), DISPLAY_NAME_MAX_BYTES),
        "description": _text(entry.get("description"), DESCRIPTION_MAX_BYTES),
        "default": _bool(entry.get("default")),
        "virtual": virtual,
        "status": _text(entry.get("status"), SHORT_TEXT_MAX_BYTES),
        "status_code": _text(entry.get("status_code"), STATUS_CODE_MAX_BYTES),
        "status_reason": _text(entry.get("status_reason"), STATUS_REASON_MAX_BYTES),
        "status_until": _timestamp(entry.get("status_until")),
        "capabilities": {
            "images": _bool(capabilities.get("images")),
            "tools": _bool(capabilities.get("tools")),
            "max_prompt_tokens": _positive_int(capabilities.get("max_prompt_tokens")),
        },
        "thinking": {
            "supported": _bool(thinking.get("supported")),
            "default": _bool(thinking.get("default")),
        },
        "speed_class": _text(entry.get("speed_class"), SHORT_TEXT_MAX_BYTES),
    }
    if virtual:
        out["resolves_to"] = _model_id(entry.get("resolves_to"))
        raw_fallbacks = entry.get("fallbacks")
        fallbacks: list[str] = []
        if isinstance(raw_fallbacks, list):
            for item in cast(list[object], raw_fallbacks)[:MAX_MODELS]:
                target = _model_id(item)
                if target is not None:
                    fallbacks.append(target)
        out["fallbacks"] = fallbacks
    return out


def sanitize_models(payload: object) -> list[dict[str, Any]] | None:
    """Return the allowlisted copy of a gateway list body, or None if unusable.

    ``payload`` is the decoded JSON body. A body that is not an object with a
    ``data`` array is unusable (None); bad entries inside a usable body are
    skipped. Later duplicates of an id are skipped, and only the first entry
    marked ``default`` keeps the mark.
    """
    if not isinstance(payload, Mapping):
        return None
    data = cast(Mapping[str, Any], payload).get("data")
    if not isinstance(data, list):
        return None
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    has_default = False
    for raw in cast(list[object], data):
        if len(models) >= MAX_MODELS:
            break
        entry = _sanitize_entry(raw)
        if entry is None or entry["id"] in seen:
            continue
        seen.add(entry["id"])
        if entry["default"]:
            if has_default:
                entry["default"] = False
            has_default = True
        models.append(entry)
    return models


def default_model_id(models: Sequence[Mapping[str, Any]]) -> str | None:
    """The id of the entry marked ``default``, or None."""
    for entry in models:
        if entry.get("default") is True:
            return cast(str, entry["id"])
    return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelsResult:
    """One answer for a caller of :meth:`GatewayModelsClient.get`.

    ``source`` is ``live`` when the gateway answered within the cache window
    (a 200, or a 304 confirming the cached list), ``cached`` when the last
    attempt failed and an older good list is returned, and ``unavailable``
    when no good list was ever fetched (``models`` is then empty).
    ``checked_at`` is when the gateway last answered successfully.
    """

    models: tuple[dict[str, Any], ...]
    source: Source
    checked_at: datetime | None


@dataclass(slots=True)
class _Outcome:
    ok: bool
    at: float


class GatewayModelsClient:
    """Fetch, cache and revalidate one gateway's model list.

    Use :func:`gateway_models_client` to get the shared instance for a
    provider; construct directly only in tests. ``clock`` (monotonic seconds)
    drives the cache window and ``wall_clock`` stamps ``checked_at``;
    ``transport`` replaces the network.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        proxy: str | None = None,
        local: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
        ttl_s: float = CACHE_TTL_S,
    ) -> None:
        self._url = base_url.rstrip("/") + "/models"
        self._api_key = api_key or ""
        self._proxy = proxy or None
        self._local = local
        self._transport = transport
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._ttl_s = ttl_s
        self._models: tuple[dict[str, Any], ...] | None = None
        self._by_id: dict[str, dict[str, Any]] = {}
        self._by_folded_id: dict[str, dict[str, Any] | None] = {}
        self._etag: str | None = None
        self._checked_at: datetime | None = None
        self._last: _Outcome | None = None
        self._inflight: asyncio.Task[None] | None = None
        self._http: httpx.AsyncClient | None = None
        self._registry_key: tuple[str, str, str] | None = None

    # -- cache reads (no network) ------------------------------------------

    def snapshot(self) -> ModelsResult:
        """The current cache as a result, whatever its age. Never fetches."""
        if self._models is None:
            return ModelsResult(models=(), source="unavailable", checked_at=None)
        fresh = (
            self._last is not None and self._last.ok and self._clock() - self._last.at < self._ttl_s
        )
        return ModelsResult(
            models=self._models,
            source="live" if fresh else "cached",
            checked_at=self._checked_at,
        )

    def model_entry(self, model_id: str) -> dict[str, Any] | None:
        """The allowlisted entry for ``model_id`` in the last good list.

        Matches the id exactly, else case-insensitively when only one entry
        folds onto it. None when no list was ever fetched or the id is not in
        it. Reads the cache only.
        """
        entry = self._by_id.get(model_id)
        if entry is None:
            entry = self._by_folded_id.get(model_id.casefold())
        return entry

    def thinking_supported(self, model_id: str) -> bool | None:
        """``thinking.supported`` of ``model_id`` in the last good list.

        None when no list was ever fetched or the id is not in it. Reads the
        cache only: it never starts a request and never waits for one.
        """
        entry = self.model_entry(model_id)
        if entry is None:
            return None
        return bool(entry["thinking"]["supported"])

    # -- fetch -------------------------------------------------------------

    async def get(self) -> ModelsResult:
        """Return the list, asking the gateway at most once per cache window.

        Concurrent callers share one request. Never raises for a gateway
        problem: a failure returns the last good list as ``cached``, or an
        empty ``unavailable`` result.
        """
        if self._registry_key is not None:
            # A client in use stays registered (and so is closed on shutdown).
            _register(self._registry_key, self)
        if self._last is None or self._clock() - self._last.at >= self._ttl_s:
            task = self._inflight
            if task is None or task.done():
                task = asyncio.ensure_future(self._refresh())
                self._inflight = task
            # A cancelled caller must not cancel the request others share.
            await asyncio.shield(task)
        return self.snapshot()

    async def _refresh(self) -> None:
        try:
            ok = await self._fetch()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let a gateway problem escape
            logger.warning("Gateway model list fetch failed: {}", type(exc).__name__)
            ok = False
        self._last = _Outcome(ok=ok, at=self._clock())

    @property
    def http_client_closed(self) -> bool:
        """Whether no open HTTP client is held (never built, or closed)."""
        return self._http is None or self._http.is_closed

    async def aclose(self) -> None:
        """Close the HTTP client. A later fetch builds a new one."""
        http = self._http
        if http is not None and not http.is_closed:
            await http.aclose()

    async def _http_client(self) -> httpx.AsyncClient:
        """The one HTTP client of this gateway client, built on first use.

        Building one loads the TLS context, which is blocking work, so it
        runs in a worker thread rather than on the event loop.
        """
        http = self._http
        if http is None or http.is_closed:
            http = await asyncio.to_thread(self._build_http_client)
            self._http = http
        return http

    def _build_http_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(TOTAL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
        if self._transport is not None:
            return httpx.AsyncClient(timeout=timeout, transport=self._transport)
        if self._proxy:
            return httpx.AsyncClient(timeout=timeout, proxy=self._proxy, trust_env=False)
        if self._local:
            # Same as the provider's own client: no env proxy for a local endpoint.
            return httpx.AsyncClient(timeout=timeout, trust_env=False)
        return httpx.AsyncClient(timeout=timeout)

    async def _fetch(self) -> bool:
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if self._etag and self._models is not None:
            headers["If-None-Match"] = self._etag
        client = await self._http_client()
        # One overall deadline on top of httpx's per-phase timeouts.
        async with asyncio.timeout(TOTAL_TIMEOUT_S):
            async with client.stream("GET", self._url, headers=headers) as response:
                status = response.status_code
                if status == 304:
                    if self._models is None:
                        logger.warning("Gateway model list: 304 with nothing cached")
                        return False
                    self._checked_at = self._now()
                    return True
                if status != 200:
                    logger.warning("Gateway model list fetch failed: HTTP {}", status)
                    return False
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        logger.warning("Gateway model list fetch failed: body too large")
                        return False
                etag = response.headers.get("ETag")
        try:
            payload = json.loads(bytes(body))
        except (ValueError, RecursionError):
            logger.warning("Gateway model list fetch failed: body is not JSON")
            return False
        models = sanitize_models(payload)
        if models is None:
            logger.warning("Gateway model list fetch failed: unexpected body shape")
            return False
        self._store(models, etag)
        return True

    def _store(self, models: list[dict[str, Any]], etag: str | None) -> None:
        self._models = tuple(models)
        self._by_id = {entry["id"]: entry for entry in models}
        folded: dict[str, dict[str, Any] | None] = {}
        for entry in models:
            key = cast(str, entry["id"]).casefold()
            # An id that folds onto two entries is ambiguous: match neither.
            folded[key] = None if key in folded else entry
        self._by_folded_id = folded
        if isinstance(etag, str) and etag and len(etag) <= ETAG_MAX_BYTES and etag.isprintable():
            self._etag = etag
        else:
            self._etag = None
        self._checked_at = self._now()

    def _now(self) -> datetime:
        return self._wall_clock().astimezone(timezone.utc).replace(microsecond=0)


# ---------------------------------------------------------------------------
# Shared instances
# ---------------------------------------------------------------------------

_REGISTRY: OrderedDict[tuple[str, str, str], GatewayModelsClient] = OrderedDict()
_CLOSING: set[asyncio.Task[None]] = set()


def _close_soon(client: GatewayModelsClient) -> None:
    """Close an evicted client's HTTP client without blocking the caller."""
    if client.http_client_closed:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(client.aclose())
        except Exception:
            pass
        return
    task = loop.create_task(client.aclose())
    _CLOSING.add(task)
    task.add_done_callback(_CLOSING.discard)


def _register(key: tuple[str, str, str], client: GatewayModelsClient) -> None:
    """Mark ``client`` most recently used, evicting (and closing) the oldest."""
    current = _REGISTRY.get(key)
    if current is client:
        _REGISTRY.move_to_end(key)
        return
    if current is not None:
        _close_soon(current)
    _REGISTRY[key] = client
    _REGISTRY.move_to_end(key)
    while len(_REGISTRY) > REGISTRY_MAX_CLIENTS:
        _old_key, evicted = _REGISTRY.popitem(last=False)
        _close_soon(evicted)


def gateway_models_client(
    base_url: str | None,
    api_key: str | None,
    *,
    proxy: str | None = None,
    local: bool = False,
) -> GatewayModelsClient | None:
    """The shared client for one gateway and key, or None without a base URL."""
    if not base_url:
        return None
    key_hash = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()
    registry_key = (base_url.rstrip("/"), key_hash, proxy or "")
    client = _REGISTRY.get(registry_key)
    if client is None:
        client = GatewayModelsClient(base_url, api_key, proxy=proxy, local=local)
        client._registry_key = registry_key
    _register(registry_key, client)
    return client


async def close_gateway_models_clients() -> None:
    """Close the HTTP client of every shared client (runtime shutdown)."""
    for client in list(_REGISTRY.values()):
        try:
            await client.aclose()
        except Exception as exc:
            logger.warning("Gateway model list client close failed: {}", type(exc).__name__)
    if _CLOSING:
        await asyncio.gather(*list(_CLOSING), return_exceptions=True)


def reset_gateway_models_registry() -> None:
    """Forget every shared client (tests)."""
    _REGISTRY.clear()


def find_gateway_models(provider: object, *, _depth: int = 0) -> GatewayModelsClient | None:
    """The model-list client of ``provider``, looking through wrappers.

    None when the provider (or the primary it wraps) does not have the
    ``inferenceGateway`` flag on.
    """
    if provider is None or _depth > 4:
        return None
    client = getattr(provider, "gateway_models", None)
    if isinstance(client, GatewayModelsClient):
        return client
    return find_gateway_models(getattr(provider, "_primary", None), _depth=_depth + 1)


async def run_gateway_models_refresher(
    resolve: Callable[[], GatewayModelsClient | None],
    *,
    interval_s: float = REFRESH_INTERVAL_S,
) -> None:
    """Keep the active gateway's list warm so turns can read it from cache.

    Runs until cancelled. ``resolve`` is called every cycle because the
    active provider can change on a config reload. Errors never escape. On
    the way out it closes the HTTP clients of every shared client.
    """
    last: GatewayModelsClient | None = None
    try:
        while True:
            try:
                client = resolve()
                if client is not None:
                    last = client
                    await client.get()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Gateway model list refresh failed: {}", type(exc).__name__)
            await asyncio.sleep(interval_s)
    finally:
        if last is not None:
            await last.aclose()
        await close_gateway_models_clients()
