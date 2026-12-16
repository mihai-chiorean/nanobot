"""Network security utilities — SSRF protection and internal URL detection."""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections.abc import Iterable
from contextlib import suppress
from contextvars import ContextVar
from typing import cast
from urllib.parse import urlparse
from urllib.request import getproxies, proxy_bypass

import httpcore
import httpx

_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),    # carrier-grade NAT
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),   # link-local / cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),      # multicast v4
    ipaddress.ip_network("240.0.0.0/4"),      # reserved v4 (includes 255.255.255.255)
    ipaddress.ip_network("::/96"),            # unspecified, loopback ::1, deprecated IPv4-compatible
    ipaddress.ip_network("::ffff:0:0:0/96"),  # SIIT IPv4-translated (RFC 2765)
    ipaddress.ip_network("64:ff9b::/96"),     # NAT64 well-known prefix (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),   # NAT64 local-use prefix (RFC 8215)
    ipaddress.ip_network("2001::/32"),        # Teredo (RFC 4380)
    ipaddress.ip_network("2002::/16"),        # 6to4 (RFC 3056)
    ipaddress.ip_network("fc00::/7"),         # unique local
    ipaddress.ip_network("fe80::/10"),        # link-local v6
    ipaddress.ip_network("fec0::/10"),        # deprecated site-local v6
    ipaddress.ip_network("ff00::/8"),         # multicast v6
]

# IPv4/IPv6 loopback only. When ``allow_loopback=True`` is passed through
# (or ``configure_loopback_exception(True)`` has been called), these
# ranges are treated as public. Cloud-metadata (169.254.0.0/16) stays
# blocked either way — the SSRF guard is scope-reduced, not disabled.
_LOOPBACK_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
]

_URL_RE = re.compile(r"https?://[^\s\"'`;|<>]+", re.IGNORECASE)
_URL_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_NUMERIC_IP_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
# Prefix of the rejection reason used when a hostname does not resolve.
# Kept as a constant because the exec guard keys off it to tell an
# unreachable-name refusal apart from a private-network refusal.
_UNRESOLVABLE_REASON_PREFIX = "Cannot resolve hostname:"
_allowed_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
# Module-level default for ``allow_loopback``. Ziggy's config flips this to
# True at boot via :func:`configure_loopback_exception`; nanobot proper
# leaves it False. Per-call ``allow_loopback=`` arguments take precedence.
_loopback_allowed_default: bool = False


def is_loopback_host(host: str) -> bool:
    """Return whether a bind target is explicitly limited to loopback."""
    normalized = host.strip().rstrip(".").lower()
    if normalized == "localhost":
        return True
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    with suppress(ValueError):
        return ipaddress.ip_address(normalized).is_loopback
    return False


def configure_ssrf_whitelist(cidrs: list[str]) -> None:
    """Allow specific CIDR ranges to bypass SSRF blocking (e.g. Tailscale's 100.64.0.0/10)."""
    global _allowed_networks
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for cidr in cidrs:
        with suppress(ValueError):
            nets.append(ipaddress.ip_network(cidr, strict=False))
    _allowed_networks = nets


def configure_loopback_exception(allow: bool) -> None:
    """Ziggy-local (fork, MIT-203): set the module-level ``allow_loopback`` default.

    Called by the config loader at boot from ``tools.exec.allow_loopback``.
    When ``True``, ``127.0.0.0/8`` and ``::1/128`` stop being treated as
    internal for SSRF purposes. Every other private range — and crucially
    the cloud metadata service at 169.254.169.254 — stays blocked.

    Upstream's own narrow loopback allowance (a literal-loopback-host check
    gated on the WebUI full-access scope) is unchanged; this only supplies
    the default when a caller passes ``allow_loopback=None``.
    """
    global _loopback_allowed_default
    _loopback_allowed_default = bool(allow)


def _normalize_addr(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Normalize transition addresses to the IPv4 address they map to.

    ``::ffff:127.0.0.1`` is semantically identical to ``127.0.0.1`` but
    Python's ipaddress treats it as an IPv6Address that matches neither
    ``127.0.0.0/8`` nor ``::1/128``.  Converting it to IPv4 ensures
    blocklist/allowlist checks work correctly.

    The same applies inside the transition ranges themselves: an address
    such as ``64:ff9b::169.254.169.254`` (NAT64) or ``::0.2.0.2``
    (deprecated IPv4-compatible) names an IPv4 host through a translation
    prefix, so it is checked against the IPv4 rules too.  Prefix bits are
    zero beyond the embedded IPv4 address for the prefixes upstream covers
    (NAT64, SIIT, IPv4-compatible, 6to4); Teredo embeds its IPv4 hosts in
    the last two 32-bit words but is blocked as a whole range instead.

    ``::1`` sits inside ``::/96`` but is not a transition address, so it is
    left alone — the loopback allowance depends on ``is_loopback``.
    """
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        if addr.is_loopback or addr.is_unspecified:
            return addr
        if addr in ipaddress.ip_network("::/96"):
            return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if addr in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if addr in ipaddress.ip_network("64:ff9b:1::/48"):
            return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if addr in ipaddress.ip_network("2002::/16"):
            # 6to4 (RFC 3056): the 32 bits after the 2002::/16 prefix are
            # the encapsulated IPv4 address.
            return ipaddress.IPv4Address((int(addr) >> 80) & 0xFFFFFFFF)
    return addr


def _is_private(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    normalized = _normalize_addr(addr)
    if _allowed_networks and any(normalized in net for net in _allowed_networks):
        return False
    if normalized.is_multicast or normalized.is_reserved:
        return True
    return any(normalized in net for net in _BLOCKED_NETWORKS)


def _is_non_canonical_ip_literal(hostname: str) -> bool:
    """Return True for non-canonical IP literals rejected by ipaddress.ip_address()."""
    if not hostname or ":" in hostname:
        return True
    try:
        socket.inet_aton(hostname)
        return True
    except OSError:
        pass
    labels = hostname.split(".")
    if any(not label for label in labels):
        return True
    return all(_NUMERIC_IP_LABEL_RE.fullmatch(label) is not None for label in labels) or labels[-1].isdigit()


def resolve_url_target(
    url: str,
    *,
    allow_loopback: bool | None = None,
    trust_remote_dns: bool = False,
) -> tuple[bool, str, tuple[str, ...]]:
    """Validate a URL is safe to fetch: scheme, hostname, and resolved IPs.

    ``allow_loopback`` is intentionally narrow: it only permits literal
    loopback hosts (localhost, 127.0.0.0/8, ::1) when every resolved address is
    loopback. It does not allow RFC1918, link-local, metadata, or public DNS
    names that happen to resolve to loopback.

    ``trust_remote_dns`` accepts ordinary hostnames unavailable to local DNS.
    This is only safe when a user-configured trusted proxy owns final DNS
    resolution and network egress. Localhost names and private/internal IP
    literals remain blocked. A hostname that *looks like* a numeric IP
    literal but in a non-canonical encoding (``0177.0.0.1``, ``2130706433``,
    ``0x7f000001``) is rejected instead of delegated: libc would resolve it
    to the encoded IPv4 address, bypassing the checks below.

    Returns (ok, error_message, resolved_ips).  When ok is True,
    resolved_ips contains the public IPs that were validated for this URL, or
    is empty when an unresolved hostname is delegated to a trusted proxy.
    """
    # urlparse silently strips some control characters.
    if _URL_CONTROL_RE.search(url):
        return False, "Invalid URL: control characters are not allowed", ()

    effective_loopback = _loopback_allowed_default if allow_loopback is None else allow_loopback
    try:
        p = urlparse(url)
    except Exception as e:
        return False, str(e), ()

    if p.scheme not in ("http", "https"):
        return False, f"Only http/https allowed, got '{p.scheme or 'none'}'", ()
    if not p.netloc:
        return False, "Missing domain", ()

    hostname = p.hostname
    if not hostname:
        return False, "Missing hostname", ()
    if any(char.isspace() for char in hostname):
        return False, "Invalid hostname: whitespace is not allowed", ()

    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror:
        if not trust_remote_dns:
            return False, f"{_UNRESOLVABLE_REASON_PREFIX} {hostname}", ()

        normalized_hostname = hostname.rstrip(".").lower()
        if normalized_hostname == "localhost" or normalized_hostname.endswith(".localhost"):
            return False, f"Blocked local/internal hostname: {hostname}", ()

        try:
            literal_addr = ipaddress.ip_address(normalized_hostname)
        except ValueError:
            if _is_non_canonical_ip_literal(normalized_hostname):
                return False, f"Blocked non-canonical IP address literal: {hostname}", ()
            return True, "", ()
        if _is_private(literal_addr):
            return False, f"Blocked private/internal address: {literal_addr}", ()
        return True, "", (str(_normalize_addr(literal_addr)),)

    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except (ValueError, IndexError, TypeError):
            continue
        addrs.append(addr)
    if not addrs:
        return False, f"{_UNRESOLVABLE_REASON_PREFIX} {hostname}", ()
    if effective_loopback and _is_allowed_loopback_target(hostname, addrs):
        return True, "", tuple(dict.fromkeys(str(_normalize_addr(addr)) for addr in addrs))
    for addr in addrs:
        if _is_private(addr):
            return False, f"Blocked: {hostname} resolves to private/internal address {addr}", ()

    return True, "", tuple(dict.fromkeys(str(_normalize_addr(addr)) for addr in addrs))


def validate_url_target(url: str, *, allow_loopback: bool | None = None) -> tuple[bool, str]:
    """Validate a URL is safe to fetch: scheme, hostname, and resolved IPs."""
    ok, error, _ = resolve_url_target(url, allow_loopback=allow_loopback)
    return ok, error


def env_proxy_applies_to_url(url: str) -> bool:
    """Return True when process proxy settings would proxy this URL."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False

    proxies = getproxies()
    proxy_url = proxies.get(parsed.scheme) or proxies.get("all")
    if not proxy_url:
        return False

    host = parsed.hostname
    if parsed.port is not None:
        host = f"[{host}]:{parsed.port}" if ":" in host else f"{host}:{parsed.port}"
    return not proxy_bypass(host)


def httpx_env_proxy_mounts() -> dict[str, httpx.AsyncBaseTransport | None]:
    """Build HTTPX proxy mounts while leaving direct routes to the base transport."""
    proxies = getproxies()
    mounts: dict[str, httpx.AsyncBaseTransport | None] = {}
    for scheme in ("http", "https", "all"):
        proxy_url = proxies.get(scheme)
        if proxy_url:
            if "://" not in proxy_url:
                proxy_url = f"http://{proxy_url}"
            mounts[f"{scheme}://"] = httpx.AsyncHTTPTransport(proxy=httpx.Proxy(proxy_url))

    if not mounts:
        return {}

    no_proxy = proxies.get("no", "")
    if no_proxy == "*":
        return {}
    for entry in no_proxy.split(","):
        pattern = _no_proxy_mount_pattern(entry.strip())
        if pattern:
            mounts[pattern] = None
    return mounts


def _no_proxy_mount_pattern(hostname: str) -> str | None:
    if not hostname:
        return None
    if "://" in hostname:
        return hostname

    unbracketed = hostname.strip("[]")
    with suppress(ValueError):
        addr = ipaddress.ip_address(unbracketed)
        return f"all://[{addr}]" if addr.version == 6 else f"all://{addr}"

    if hostname.lower() == "localhost":
        return "all://localhost"
    return f"all://*{hostname}"


class UnsafeURLRequestError(httpx.RequestError):
    """Raised when an outgoing request is rejected by URL safety validation."""


URLOrigin = tuple[str, str, int]


def url_origin(url: str) -> URLOrigin | None:
    """Return ``(scheme, host, port)`` for an http(s) URL, with the default port filled in."""
    try:
        parts = urlparse(url)
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").rstrip(".").lower()
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, port or (443 if scheme == "https" else 80)


def is_loopback_origin(origin: URLOrigin | None) -> bool:
    """True when the origin's host is a literal loopback host (not a DNS name)."""
    return origin is not None and is_loopback_host(origin[1])


# The host of the request being sent and the addresses validated for it.
# ``PinnedDNSAsyncTransport`` sets it for one request; ``_ValidatedAddressBackend``
# reads it where the TCP connection is opened. A context variable belongs to the
# task that set it, so concurrent requests cannot see each other's addresses.
_validated_addresses: ContextVar[tuple[str, tuple[str, ...]] | None] = ContextVar(
    "nanobot_validated_addresses", default=None
)


class _ValidatedAddressBackend(httpcore.AsyncNetworkBackend):
    """Open TCP connections only to the addresses validated for the current request.

    httpcore asks its network backend for a connection to a host name, and the
    stock backend resolves that name itself. That second lookup, after the one
    the URL was validated with, is the DNS rebinding window. This backend does
    not resolve anything: it connects to the validated addresses and refuses
    when there are none for the host it is asked for.

    Only the TCP connection is made here. httpcore then starts TLS on the
    returned stream with the host name, so SNI and the certificate check are
    unchanged, and so is the Host header.
    """

    def __init__(self, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        # The cast is for the type checker only: httpcore also declares a stub
        # AnyIOBackend for installs without anyio, which httpx always brings.
        self._backend = backend or cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        validated = _validated_addresses.get()
        addresses = validated[1] if validated is not None and validated[0] == host else ()
        if not addresses:
            raise httpcore.ConnectError(f"No validated address to connect to for {host}")

        # The addresses are tried in resolver order and share the connect timeout.
        deadline = None if timeout is None else time.monotonic() + timeout
        error: Exception = httpcore.ConnectTimeout(f"Timed out connecting to {host}")
        for index, address in enumerate(addresses):
            share = None
            if deadline is not None:
                share = (deadline - time.monotonic()) / (len(addresses) - index)
                if share <= 0:
                    break
            try:
                return await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=share,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not reachable through a pinned transport")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _ValidatedAddressTransport(httpx.AsyncHTTPTransport):
    """httpx's HTTP transport over a connection pool that uses ``_ValidatedAddressBackend``.

    httpx has no parameter for the network backend, so the pool it built is
    replaced with one that has the same settings and the backend. If a future
    httpx keeps its pool somewhere else, this fails here instead of sending
    requests through a pool that resolves host names again.
    """

    def __init__(self, network_backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        ssl_context = httpx.create_ssl_context()
        super().__init__(verify=ssl_context)
        if not isinstance(getattr(self, "_pool", None), httpcore.AsyncConnectionPool):
            raise RuntimeError("Unsupported httpx version: cannot pin connection addresses")
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)  # httpx defaults
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_ValidatedAddressBackend(network_backend),
        )


class PinnedDNSAsyncTransport(httpx.AsyncBaseTransport):
    """HTTPX transport that connects each request to the IPs validated for its URL.

    The URL's host is resolved and checked once per request. The connection is
    then made to those addresses, without a second lookup, so it does not
    matter what the resolver answers afterwards. Nothing process-wide is
    changed for this and nothing is locked: a request does not wait for any
    other request.

    A pooled connection is reused only for the host name it was opened for,
    and only after that request's own validation has passed.

    ``inner`` replaces the transport that sends the validated request. It is
    for tests: only the default transport pins the connection address.

    Ziggy-local (MIT-1405): ``loopback_origins`` lets an operator-configured
    endpoint (an MCP server URL or its token URL) on a literal loopback host be
    reached at exactly that scheme/host/port. Every other request through the
    transport, including a redirect to another loopback port, keeps the full
    SSRF policy. The process-wide loopback default is not consulted or changed.
    """

    def __init__(
        self,
        *,
        allow_loopback: bool = False,
        loopback_origins: Iterable[URLOrigin] = (),
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allow_loopback = allow_loopback
        self._loopback_origins = frozenset(
            origin for origin in loopback_origins if is_loopback_origin(origin)
        )
        self._inner = inner or _ValidatedAddressTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        allow_loopback = self._allow_loopback or (
            bool(self._loopback_origins) and url_origin(url) in self._loopback_origins
        )
        ok, error, resolved_ips = resolve_url_target(url, allow_loopback=allow_loopback)
        if not ok:
            raise UnsafeURLRequestError(error, request=request)
        token = _validated_addresses.set((request.url.raw_host.decode("ascii"), resolved_ips))
        try:
            return await self._inner.handle_async_request(request)
        finally:
            _validated_addresses.reset(token)

    async def aclose(self) -> None:
        await self._inner.aclose()


def validate_resolved_url(url: str, *, allow_loopback: bool | None = None) -> tuple[bool, str]:
    """Validate an already-fetched URL (e.g. after redirect). Only checks the IP, skips DNS."""
    effective_loopback = _loopback_allowed_default if allow_loopback is None else allow_loopback
    try:
        p = urlparse(url)
    except Exception:
        return True, ""

    hostname = p.hostname
    if not hostname:
        return True, ""

    try:
        addr = ipaddress.ip_address(hostname)
        # Ziggy-local (fork): use the same narrow gate as resolve_url_target --
        # a literal loopback host whose every address is loopback. Passing the
        # flag straight into _is_private would accept a public URL that 302s to
        # 127.0.0.1, which is precisely the rebinding case upstream hardened
        # against on the forward path.
        if effective_loopback and _is_allowed_loopback_target(hostname, [addr]):
            return True, ""
        if _is_private(addr):
            return False, f"Redirect target is a private address: {addr}"
    except ValueError:
        # hostname is a domain name, resolve it
        try:
            infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror:
            return True, ""
        resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for info in infos:
            try:
                resolved.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue
        if effective_loopback and _is_allowed_loopback_target(hostname, resolved):
            return True, ""
        for addr in resolved:
            if _is_private(addr):
                return False, f"Redirect target {hostname} resolves to private address {addr}"

    return True, ""


def find_internal_url(
    command: str,
    *,
    allow_loopback: bool | None = None,
) -> tuple[str, str] | None:
    """Return ``(url, reason)`` for the first URL in *command* that fails validation.

    Returns ``None`` when every URL in the command is an acceptable public
    target.  Callers should prefer this over :func:`contains_internal_url`:
    a bare boolean forces the guard to emit a generic message, which leaves
    the model unable to tell *which* URL of a compound command was refused
    or *why*.  Same defect, and same fix, as the filesystem-path guard in
    797a7bfc.
    """
    for m in _URL_RE.finditer(command):
        url = m.group(0)
        ok, error = validate_url_target(url, allow_loopback=allow_loopback)
        if not ok:
            return url, error
    return None


def is_unresolvable_reason(reason: str) -> bool:
    """Return whether a rejection reason is "the name does not resolve".

    This is deliberately distinguished from a private/internal target.  A
    hostname that does not resolve is still refused (the guard is
    fail-closed, which is what defeats split-horizon and rebinding tricks),
    but it is *not* evidence of an attempt to reach a private network -- it
    is usually a typo or an invented domain.  Reporting it as an SSRF
    boundary tells the caller to stop trying entirely, when the useful
    advice is "that host does not exist, use a real endpoint".
    """
    return reason.strip().lower().startswith(_UNRESOLVABLE_REASON_PREFIX.lower())


def contains_internal_url(command: str, *, allow_loopback: bool | None = None) -> bool:
    """Return True if the command string contains a URL targeting an internal/private address.

    Ziggy-local (fork): ``allow_loopback=None`` defers to the module default
    set by :func:`configure_loopback_exception`. Explicit True/False wins.

    Retained for callers that only need the boolean; :func:`find_internal_url`
    additionally reports which URL was rejected and why.
    """
    return find_internal_url(command, allow_loopback=allow_loopback) is not None


def _is_allowed_loopback_target(
    hostname: str,
    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> bool:
    if not addrs or not all(_normalize_addr(addr).is_loopback for addr in addrs):
        return False
    normalized = hostname.rstrip(".").lower()
    if normalized == "localhost":
        return True
    with suppress(ValueError):
        return ipaddress.ip_address(hostname).is_loopback
    return False
