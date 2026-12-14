"""``PinnedDNSAsyncTransport``: which address a request may connect to.

A URL is validated by resolving its host and checking every address against
the blocked networks. The request must then connect to one of those addresses
and to nothing else, whatever the resolver answers a moment later (DNS
rebinding) and whatever other requests are in flight.

The transport hands the validated addresses to the code that opens the TCP
connection. Nothing process-wide is changed for that, so requests do not wait
for each other.

Most tests replace the part that opens sockets with ``_FakeNetwork`` and run
the real httpx and httpcore code above it: connection pool, HTTP/1.1, TLS
set-up call. Three tests use real sockets on 127.0.0.1, one of them with TLS.

Host names and addresses are made up. The addresses come from the ranges
reserved for documentation and are never dialed.
"""

from __future__ import annotations

import asyncio
import datetime
import socket
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest

from nanobot.security import network
from nanobot.security.network import PinnedDNSAsyncTransport, UnsafeURLRequestError

ADDRESS_A = "203.0.113.10"
ADDRESS_A2 = "203.0.113.11"
ADDRESS_B = "198.51.100.20"
METADATA = "169.254.169.254"

# No test may hang: a request that waits for another one is a failure.
DEADLINE_SECONDS = 5.0

# What a refusal has to say. An error of the right type is not enough: a name
# that fails to resolve also ends in an error, and must not pass for a refusal.
BLOCKED = "resolves to private/internal address"
NO_VALIDATED_ADDRESS = "No validated address to connect to"


class _Resolver:
    """Stands in for ``socket.getaddrinfo``.

    ``records`` can be changed at any time. ``after_next_lookup`` is applied to
    it right after the next lookup (``None`` removes a name), which is what a
    rebinding DNS server does between the validation and the connection.

    Validation looks a host up without a port. A lookup with a port comes from
    code that is about to connect, and a pinned transport must never make one:
    it is recorded in ``connection_lookups`` and fails the test on the spot.
    Without this, a test that expects a refusal would also pass when the name
    is resolved again and that lookup fails.
    """

    def __init__(self) -> None:
        self.records: dict[str, list[str]] = {}
        self.after_next_lookup: dict[str, list[str] | None] = {}
        self.lookups: list[str] = []
        self.connection_lookups: list[str] = []

    def __call__(self, host: Any, port: Any, *_args: Any, **_kwargs: Any) -> list[Any]:
        name = host.decode("ascii") if isinstance(host, bytes) else str(host)
        if port is not None:
            self.connection_lookups.append(name)
            raise AssertionError(f"{name!r} was resolved again for a connection to port {port}")
        self.lookups.append(name)
        addresses = self.records.get(name)
        for changed, new_addresses in self.after_next_lookup.items():
            if new_addresses is None:
                self.records.pop(changed, None)
            else:
                self.records[changed] = new_addresses
        self.after_next_lookup = {}
        if addresses is None:
            try:
                socket.inet_pton(socket.AF_INET6 if ":" in name else socket.AF_INET, name)
            except OSError:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
            addresses = [name]
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port or 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))
            for address in addresses
        ]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch):
    fake = _Resolver()
    monkeypatch.setattr("nanobot.security.network.socket.getaddrinfo", fake)
    yield fake
    # Whatever else a test asserted: nothing may have resolved a name to connect.
    assert fake.connection_lookups == []


class _FakeStream(httpcore.AsyncNetworkStream):
    """One TCP connection: answers every request written to it."""

    def __init__(self, net: _FakeNetwork, address: str) -> None:
        self._net = net
        self.address = address
        self.request_heads: list[bytes] = []
        self.tls_server_hostname: str | None = None
        self._incoming = b""
        self._outgoing = b""
        self._readable = asyncio.Event()

    @property
    def hosts(self) -> list[str]:
        """The Host header of every request sent on this connection."""
        found: list[str] = []
        for head in self.request_heads:
            for line in head.split(b"\r\n")[1:]:
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"host":
                    found.append(value.strip().decode("ascii"))
        return found

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._incoming += buffer
        while b"\r\n\r\n" in self._incoming:
            head, _, self._incoming = self._incoming.partition(b"\r\n\r\n")
            self.request_heads.append(head)
            self._outgoing += self._net.reply_for(self.address)
            self._readable.set()

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        while not self._outgoing:
            self._readable.clear()
            await self._readable.wait()
        data, self._outgoing = self._outgoing[:max_bytes], self._outgoing[max_bytes:]
        return data

    async def aclose(self) -> None:
        pass

    async def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str) -> Any:
        return None


class _FakeNetwork(httpcore.AsyncNetworkBackend):
    """Opens connections in memory and records the address of each one."""

    def __init__(self) -> None:
        self.dialed: list[str] = []
        self.dial_timeouts: list[float | None] = []
        self.streams: list[_FakeStream] = []
        self.refused: set[str] = set()
        self.unanswered: set[str] = set()
        self.replies: dict[str, bytes] = {}
        self._dial_started: dict[str, asyncio.Event] = {}
        self._dial_gates: dict[str, asyncio.Event] = {}

    def hold_dial(self, address: str) -> Callable[[], None]:
        """Keep a connection to *address* from completing until the returned function is called."""
        gate = self._dial_gates.setdefault(address, asyncio.Event())
        return gate.set

    def dial_started(self, address: str) -> asyncio.Event:
        return self._dial_started.setdefault(address, asyncio.Event())

    def reply_for(self, address: str) -> bytes:
        body = f"served by {address}".encode()
        return self.replies.get(
            address, b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%b" % (len(body), body)
        )

    def streams_to(self, address: str) -> list[_FakeStream]:
        return [stream for stream in self.streams if stream.address == address]

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.dialed.append(host)
        self.dial_timeouts.append(timeout)
        self.dial_started(host).set()
        if host in self._dial_gates:
            await self._dial_gates[host].wait()
        if host in self.unanswered:
            # What a real connection reports once its timeout has passed.
            raise httpcore.ConnectTimeout("timed out")
        if host in self.refused:
            raise httpcore.ConnectError("connection refused")
        stream = _FakeStream(self, host)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise AssertionError("a pinned transport never opens a unix socket")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)


@pytest.fixture
def net() -> _FakeNetwork:
    return _FakeNetwork()


@pytest.fixture
def pinned_client(net: _FakeNetwork):
    """A client over a ``PinnedDNSAsyncTransport`` whose sockets are ``net``."""

    def build(**transport_kwargs: Any) -> httpx.AsyncClient:
        transport = PinnedDNSAsyncTransport(
            inner=network._ValidatedAddressTransport(net), **transport_kwargs
        )
        return httpx.AsyncClient(transport=transport, follow_redirects=True)

    return build


async def _within_deadline(awaitable: Any) -> Any:
    return await asyncio.wait_for(awaitable, DEADLINE_SECONDS)


# ── 1. a request connects only to the address validated for its own host ──


@pytest.mark.asyncio
async def test_request_dials_the_validated_address_and_keeps_the_host_name(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]

    async with pinned_client() as client:
        response = await _within_deadline(client.get("https://a.example.test/page"))

    assert response.text == f"served by {ADDRESS_A}"
    assert net.dialed == [ADDRESS_A]
    (stream,) = net.streams
    # TLS is set up for the host name (SNI and certificate check), not the address.
    assert stream.tls_server_hostname == "a.example.test"
    assert stream.hosts == ["a.example.test"]


@pytest.mark.asyncio
async def test_request_that_starts_while_another_is_connecting_dials_its_own_address(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    resolver.records["b.example.test"] = [ADDRESS_B]
    release_a = net.hold_dial(ADDRESS_A)

    async with pinned_client() as client:
        request_a = asyncio.create_task(client.get("https://a.example.test/"))
        await _within_deadline(net.dial_started(ADDRESS_A).wait())

        # B runs from start to finish while A is still connecting.
        response_b = await _within_deadline(client.get("https://b.example.test/"))
        assert not request_a.done()

        # The resolver changes its mind about both hosts before A connects.
        resolver.records["a.example.test"] = [ADDRESS_B]
        resolver.records["b.example.test"] = [METADATA]
        release_a()
        response_a = await _within_deadline(request_a)

    assert response_a.text == f"served by {ADDRESS_A}"
    assert response_b.text == f"served by {ADDRESS_B}"
    assert net.dialed == [ADDRESS_A, ADDRESS_B]
    assert [stream.hosts for stream in net.streams_to(ADDRESS_A)] == [["a.example.test"]]
    assert [stream.hosts for stream in net.streams_to(ADDRESS_B)] == [["b.example.test"]]


@pytest.mark.asyncio
async def test_overlapping_requests_through_separate_transports_keep_their_own_addresses(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    """Each tool builds its own transport; they still share one process."""
    resolver.records["a.example.test"] = [ADDRESS_A]
    resolver.records["b.example.test"] = [ADDRESS_B]
    release_a = net.hold_dial(ADDRESS_A)
    release_b = net.hold_dial(ADDRESS_B)

    async with pinned_client() as client_a, pinned_client() as client_b:
        request_a = asyncio.create_task(client_a.get("http://a.example.test/"))
        request_b = asyncio.create_task(client_b.get("http://b.example.test/"))
        await _within_deadline(net.dial_started(ADDRESS_A).wait())
        await _within_deadline(net.dial_started(ADDRESS_B).wait())
        # Both are connecting at once; they finish in the opposite order.
        release_b()
        response_b = await _within_deadline(request_b)
        release_a()
        response_a = await _within_deadline(request_a)

    assert response_a.text == f"served by {ADDRESS_A}"
    assert response_b.text == f"served by {ADDRESS_B}"
    assert sorted(net.dialed) == sorted([ADDRESS_A, ADDRESS_B])


@pytest.mark.asyncio
async def test_overlapping_requests_to_one_host_each_dial_the_address_they_validated(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    release_first = net.hold_dial(ADDRESS_A)

    async with pinned_client() as client:
        first = asyncio.create_task(client.get("http://a.example.test/1"))
        await _within_deadline(net.dial_started(ADDRESS_A).wait())

        # The host moves while the first request is still connecting.
        resolver.records["a.example.test"] = [ADDRESS_A2]
        second = await _within_deadline(client.get("http://a.example.test/2"))
        assert not first.done()
        release_first()
        first_response = await _within_deadline(first)

    assert first_response.text == f"served by {ADDRESS_A}"
    assert second.text == f"served by {ADDRESS_A2}"
    assert net.dialed == [ADDRESS_A, ADDRESS_A2]


@pytest.mark.asyncio
async def test_pooled_connection_serves_only_the_host_it_was_opened_for(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    resolver.records["b.example.test"] = [ADDRESS_B]
    # Another name on the same address as A, as on shared hosting.
    resolver.records["shared.example.test"] = [ADDRESS_A]

    async with pinned_client() as client:
        for url in (
            "https://a.example.test/1",
            "https://b.example.test/1",
            "https://shared.example.test/1",
            "https://a.example.test/2",
            "https://b.example.test/2",
        ):
            assert (await _within_deadline(client.get(url))).status_code == 200

    # One connection per host name; the second request to a host reused its own.
    assert net.dialed == [ADDRESS_A, ADDRESS_B, ADDRESS_A]
    assert [stream.hosts for stream in net.streams] == [
        ["a.example.test", "a.example.test"],
        ["b.example.test", "b.example.test"],
        ["shared.example.test"],
    ]
    assert [stream.tls_server_hostname for stream in net.streams] == [
        "a.example.test",
        "b.example.test",
        "shared.example.test",
    ]


@pytest.mark.asyncio
async def test_new_connection_for_the_same_host_uses_that_requests_validated_address(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    closing = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok"
    net.replies[ADDRESS_A] = closing
    net.replies[ADDRESS_A2] = closing

    async with pinned_client() as client:
        await _within_deadline(client.get("http://a.example.test/1"))
        # The server closed the connection, and the host has moved.
        resolver.records["a.example.test"] = [ADDRESS_A2]
        await _within_deadline(client.get("http://a.example.test/2"))
        # Now it points at an internal address.
        resolver.records["a.example.test"] = [METADATA]
        with pytest.raises(UnsafeURLRequestError, match=BLOCKED):
            await _within_deadline(client.get("http://a.example.test/3"))

    assert net.dialed == [ADDRESS_A, ADDRESS_A2]


@pytest.mark.asyncio
async def test_failed_connect_is_retried_only_on_the_other_validated_addresses(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A, ADDRESS_A2]
    net.refused.add(ADDRESS_A)

    async with pinned_client() as client:
        response = await _within_deadline(client.get("http://a.example.test/"))
        assert response.text == f"served by {ADDRESS_A2}"

        net.refused.add(ADDRESS_A2)
        resolver.records["b.example.test"] = [ADDRESS_A, ADDRESS_A2]
        with pytest.raises(httpx.ConnectError, match="connection refused"):
            await _within_deadline(client.get("http://b.example.test/"))

    assert net.dialed == [ADDRESS_A, ADDRESS_A2, ADDRESS_A, ADDRESS_A2]


@pytest.mark.asyncio
async def test_validated_addresses_share_the_connect_timeout(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    """An address that never answers cannot use up the whole connect timeout."""
    resolver.records["a.example.test"] = [ADDRESS_A, ADDRESS_A2]
    net.unanswered.add(ADDRESS_A)

    async with pinned_client() as client:
        response = await _within_deadline(
            client.get("http://a.example.test/", timeout=httpx.Timeout(30.0, connect=8.0))
        )

    assert response.text == f"served by {ADDRESS_A2}"
    assert net.dialed == [ADDRESS_A, ADDRESS_A2]
    first, second = net.dial_timeouts
    # The first of two addresses may take half of the 8 s. The fake network
    # reports its timeout at once, so the second has all of it left.
    assert first == pytest.approx(4.0, abs=0.5)
    assert second == pytest.approx(8.0, abs=0.5)


@pytest.mark.asyncio
async def test_single_validated_address_gets_the_whole_connect_timeout(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]

    async with pinned_client() as client:
        await _within_deadline(
            client.get("http://a.example.test/", timeout=httpx.Timeout(30.0, connect=7.0))
        )
        await _within_deadline(client.get("http://a.example.test/", timeout=None))
        resolver.records["b.example.test"] = [ADDRESS_B]
        await _within_deadline(client.get("http://b.example.test/", timeout=None))

    assert net.dial_timeouts == [pytest.approx(7.0, abs=0.1), None]


@pytest.mark.asyncio
async def test_redirect_to_another_host_is_validated_and_dialed_on_its_own(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    resolver.records["b.example.test"] = [ADDRESS_B]
    net.replies[ADDRESS_A] = (
        b"HTTP/1.1 302 Found\r\nLocation: https://b.example.test/next\r\nContent-Length: 0\r\n\r\n"
    )

    async with pinned_client() as client:
        response = await _within_deadline(client.get("https://a.example.test/start"))

    assert response.text == f"served by {ADDRESS_B}"
    assert net.dialed == [ADDRESS_A, ADDRESS_B]
    assert [stream.hosts for stream in net.streams] == [["a.example.test"], ["b.example.test"]]


@pytest.mark.asyncio
async def test_redirect_to_a_blocked_address_is_refused_before_any_connection(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]
    resolver.records["internal.example.test"] = [METADATA]
    net.replies[ADDRESS_A] = (
        b"HTTP/1.1 302 Found\r\nLocation: http://internal.example.test/latest\r\n"
        b"Content-Length: 0\r\n\r\n"
    )

    async with pinned_client() as client:
        with pytest.raises(UnsafeURLRequestError, match=BLOCKED):
            await _within_deadline(client.get("http://a.example.test/start"))

    assert net.dialed == [ADDRESS_A]


# ── 2. DNS rebinding: the connection uses the validated address ──


@pytest.mark.asyncio
async def test_connection_does_not_ask_the_resolver_again(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["rebind.example.test"] = [ADDRESS_A]
    resolver.after_next_lookup = {"rebind.example.test": [METADATA]}

    async with pinned_client() as client:
        response = await _within_deadline(client.get("http://rebind.example.test/"))

    assert response.text == f"served by {ADDRESS_A}"
    assert net.dialed == [ADDRESS_A]
    assert resolver.lookups == ["rebind.example.test"]


class _LocalServer:
    """A real HTTP/1.1 server on 127.0.0.1. ``/slow`` answers only after ``release()``."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.hosts: list[str] = []
        self.slow_request_received = asyncio.Event()
        self._release = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._tls = tls
        self.port = 0

    def release(self) -> None:
        self._release.set()

    async def __aenter__(self) -> _LocalServer:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._tls)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.release()
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            request_line, *header_lines = head.decode("ascii").split("\r\n")
            for line in header_lines:
                name, _, value = line.partition(":")
                if name.lower() == "host":
                    self.hosts.append(value.strip())
            if " /slow " in request_line:
                self.slow_request_received.set()
                await self._release.wait()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()


@pytest.mark.asyncio
async def test_real_connection_goes_to_the_validated_address_not_to_the_resolver(
    monkeypatch: pytest.MonkeyPatch,
):
    """End to end on real sockets: a host name that only the validation step can resolve.

    The name is validated to 127.0.0.1. After that the resolver knows nothing
    about it, so the request succeeds only if the connection is made to the
    validated address without a second lookup.
    """
    async with _LocalServer() as server:
        # Let a made-up name pass validation with a loopback address.
        monkeypatch.setattr(network, "_allowed_networks", [network.ipaddress.ip_network("127.0.0.0/8")])
        resolver = _Resolver()
        resolver.records["pinned-host.example.test"] = ["127.0.0.1"]
        resolver.after_next_lookup = {"pinned-host.example.test": None}
        monkeypatch.setattr("nanobot.security.network.socket.getaddrinfo", resolver)

        async with httpx.AsyncClient(transport=PinnedDNSAsyncTransport()) as client:
            response = await _within_deadline(
                client.get(f"http://pinned-host.example.test:{server.port}/")
            )

        assert response.text == "ok"
        assert server.hosts == [f"pinned-host.example.test:{server.port}"]
        assert resolver.lookups == ["pinned-host.example.test"]
        assert resolver.connection_lookups == []


def _certificate_for(host: str, directory: Path) -> tuple[Path, ssl.SSLContext]:
    """A throwaway CA and a server certificate for *host*: (CA file, server TLS context)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def certificate(subject: str, key, issuer: str, issuer_key, *extensions) -> x509.Certificate:
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
        )
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        return builder.sign(issuer_key, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = certificate(
        "Test CA",
        ca_key,
        "Test CA",
        ca_key,
        (x509.BasicConstraints(ca=True, path_length=None), True),
        (
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True,
                content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, encipher_only=False, decipher_only=False,
            ),
            True,
        ),
        (x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False),
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server = certificate(
        host,
        server_key,
        "Test CA",
        ca_key,
        (x509.SubjectAlternativeName([x509.DNSName(host)]), False),
        (x509.BasicConstraints(ca=False, path_length=None), True),
        (x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False),
    )

    pem = serialization.Encoding.PEM
    ca_file = directory / "ca.pem"
    ca_file.write_bytes(ca.public_bytes(pem))
    chain_file = directory / "server.pem"
    chain_file.write_bytes(
        server.public_bytes(pem)
        + server_key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain_file)
    return ca_file, context


@pytest.mark.asyncio
async def test_tls_certificate_is_checked_against_the_host_name_not_the_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """The connection goes to the validated address; TLS still authenticates the host name.

    Both names are validated to the same address and reach the same server,
    whose certificate is for one of them. The other must fail the certificate
    check, as it would if the connection had been made by name. The resolver
    forgets each name once it has been validated, so both connections are made
    to the validated address.
    """
    pytest.importorskip("cryptography")
    ca_file, server_tls = _certificate_for("pinned-host.example.test", tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setattr(network, "_allowed_networks", [network.ipaddress.ip_network("127.0.0.0/8")])
    resolver = _Resolver()
    # A failed handshake is expected on the server side; keep it out of the log.
    asyncio.get_running_loop().set_exception_handler(lambda _loop, _context: None)

    async with _LocalServer(tls=server_tls) as server:
        monkeypatch.setattr("nanobot.security.network.socket.getaddrinfo", resolver)
        async with httpx.AsyncClient(transport=PinnedDNSAsyncTransport()) as client:
            resolver.records["pinned-host.example.test"] = ["127.0.0.1"]
            resolver.after_next_lookup = {"pinned-host.example.test": None}
            response = await _within_deadline(
                client.get(f"https://pinned-host.example.test:{server.port}/")
            )
            assert response.text == "ok"

            resolver.records["other-host.example.test"] = ["127.0.0.1"]
            resolver.after_next_lookup = {"other-host.example.test": None}
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                await _within_deadline(client.get(f"https://other-host.example.test:{server.port}/"))

    assert server.hosts == [f"pinned-host.example.test:{server.port}"]
    assert resolver.lookups == ["pinned-host.example.test", "other-host.example.test"]
    assert resolver.connection_lookups == []


# ── 3. blocked networks stay blocked ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.9",
        "192.168.1.10",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ],
)
async def test_host_that_resolves_to_a_blocked_address_is_never_dialed(
    resolver: _Resolver, net: _FakeNetwork, pinned_client, address: str
):
    resolver.records["internal.example.test"] = [address]
    # One blocked address among public ones blocks the host.
    resolver.records["mixed.example.test"] = [ADDRESS_A, address]
    literal = f"[{address}]" if ":" in address else address

    async with pinned_client() as client:
        for url in (
            "http://internal.example.test/",
            "https://mixed.example.test/",
            f"http://{literal}/",
        ):
            with pytest.raises(UnsafeURLRequestError, match=BLOCKED):
                await _within_deadline(client.get(url))

    assert net.dialed == []


@pytest.mark.asyncio
async def test_pooled_connection_is_not_used_once_the_host_resolves_to_a_blocked_address(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    resolver.records["a.example.test"] = [ADDRESS_A]

    async with pinned_client() as client:
        await _within_deadline(client.get("http://a.example.test/1"))
        resolver.records["a.example.test"] = [METADATA]
        with pytest.raises(UnsafeURLRequestError, match=BLOCKED):
            await _within_deadline(client.get("http://a.example.test/2"))

    assert net.dialed == [ADDRESS_A]
    (stream,) = net.streams
    assert len(stream.request_heads) == 1


@pytest.mark.asyncio
async def test_no_connection_is_opened_without_a_validated_address(
    resolver: _Resolver, net: _FakeNetwork
):
    """The part that opens sockets refuses on its own, whoever calls it.

    Each refusal must be the backend's own. The names would resolve, to an
    internal address, so a transport that looked them up instead of refusing
    gets no failed lookup to hide behind; the lookup itself fails the test
    (see ``_Resolver``).
    """
    resolver.records["a.example.test"] = [METADATA]
    resolver.records["b.example.test"] = [METADATA]
    transport = network._ValidatedAddressTransport(net)

    async with httpx.AsyncClient(transport=transport) as client:
        # No validation ran for this request at all.
        with pytest.raises(httpx.ConnectError, match=NO_VALIDATED_ADDRESS):
            await _within_deadline(client.get("http://a.example.test/"))

        # Addresses validated for one host are not used for another.
        token = network._validated_addresses.set(("a.example.test", (ADDRESS_A,)))
        try:
            with pytest.raises(httpx.ConnectError, match=NO_VALIDATED_ADDRESS):
                await _within_deadline(client.get("http://b.example.test/"))
        finally:
            network._validated_addresses.reset(token)

        # Validation that produced no address is not a licence to resolve again.
        token = network._validated_addresses.set(("a.example.test", ()))
        try:
            with pytest.raises(httpx.ConnectError, match=NO_VALIDATED_ADDRESS):
                await _within_deadline(client.get("http://a.example.test/"))
        finally:
            network._validated_addresses.reset(token)

    assert net.dialed == []
    assert resolver.lookups == []


@pytest.mark.asyncio
async def test_loopback_origin_is_reachable_only_at_its_own_port(
    resolver: _Resolver, net: _FakeNetwork, pinned_client
):
    """The operator-configured loopback endpoint keeps working; the exception stays that narrow."""
    origin = ("http", "127.0.0.1", 8765)

    async with pinned_client(loopback_origins=[origin]) as client:
        response = await _within_deadline(client.get("http://127.0.0.1:8765/mcp"))
        assert response.text == "served by 127.0.0.1"
        with pytest.raises(UnsafeURLRequestError, match=BLOCKED):
            await _within_deadline(client.get("http://127.0.0.1:8766/mcp"))

    assert net.dialed == ["127.0.0.1"]


# ── liveness: a request does not wait for another request's response ──


@pytest.mark.asyncio
async def test_unrelated_request_completes_while_another_waits_for_response_headers():
    """A slow single response on one server must not delay a request to another.

    Real sockets, two servers, two transports. Server A has received the request
    and sends nothing until released. The request to server B must finish while
    the request to A is still waiting.
    """
    async with _LocalServer() as server_a, _LocalServer() as server_b:
        async with (
            httpx.AsyncClient(transport=PinnedDNSAsyncTransport(allow_loopback=True)) as client_a,
            httpx.AsyncClient(transport=PinnedDNSAsyncTransport(allow_loopback=True)) as client_b,
        ):
            slow = asyncio.create_task(client_a.get(f"http://127.0.0.1:{server_a.port}/slow"))
            await _within_deadline(server_a.slow_request_received.wait())

            fast = await _within_deadline(client_b.get(f"http://127.0.0.1:{server_b.port}/fast"))

            assert fast.text == "ok"
            assert not slow.done()
            server_a.release()
            assert (await _within_deadline(slow)).text == "ok"
