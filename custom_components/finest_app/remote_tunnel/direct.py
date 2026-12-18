"""Finest Direct on an own home: Home Assistant answers its Finest address itself.

An own home has no Finest add-on to answer on port 443, and many own homes
cannot run add-ons at all (Container, Core). So while the owner has chosen
Finest Direct, the integration opens a TLS listener of its own inside Home
Assistant (:class:`DirectListener`), on a port the owner picks (8443 by
default); the owner forwards the router's external port 443 to it. Finest's
name, ``e-<core>.ui.nestfi.rs``, is an A record at the home's public address
(backend-api, ``?mode=direct``).

Each connection is served exactly as a phone that came through the tunnel
is (tls_server.py): the same :class:`InnerTlsTransport` over the TCP
connection, the same certificate in ``.storage/finest_proxy``, TLS 1.3 only,
ALPN ``http/1.1``, a 10 s handshake, and Home Assistant's own application
(``hass.http.runner.server``) created only once the handshake is done. The
client address Home Assistant sees is the real address of the TCP
connection; nothing here reads ``X-Forwarded-For``.

A port open to the internet is a new attack surface, so the listener limits
what one source, and everyone together, can hold (``Limits``): connections
over a limit are cut at once, before any TLS work, and a handshake that does
not finish in 10 s is cut too. Home Assistant's own web server keeps its own
limits for requests (aiohttp's keep-alive and header limits).
"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import os
import ssl
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .tls_server import HANDSHAKE_TIMEOUT, InnerTlsTransport, parse_address

_LOGGER = logging.getLogger(__name__)

#: The port Finest Direct listens on unless the owner picks another. The
#: router forwards its external port 443 here.
DEFAULT_PORT = 8443
PORT_MAX = 65535
#: The lowest port a process without privileges may open on most systems.
UNPRIVILEGED_PORT_MIN = 1024
#: Listen on every IPv4 interface. Finest's name has an A record only, so an
#: IPv6 socket would be an open port that no Finest address leads to.
DEFAULT_BIND = "0.0.0.0"  # noqa: S104 - all interfaces is the point
#: Queued connections the kernel keeps before Home Assistant accepts them.
BACKLOG = 128

Endpoint = tuple[ssl.SSLContext, Callable[[], asyncio.Protocol]]


@dataclass(frozen=True)
class Limits:
    """How much the internet may hold of this port at once."""

    #: Open connections, everyone together. A phone opens a handful.
    connections: int = 256
    #: Open connections from one address (a household on mobile data may
    #: share one with strangers behind the carrier's NAT).
    per_source: int = 32
    #: TLS handshakes in progress, everyone together, and from one address.
    handshakes: int = 64
    handshakes_per_source: int = 8
    #: Seconds a client has to finish its handshake (as through the tunnel).
    handshake_timeout: float = HANDSHAKE_TIMEOUT


class ListenError(Exception):
    """The port could not be opened: ``code`` (``port_in_use``,
    ``port_not_allowed``, ``listen_failed``) and a sentence for the owner."""

    def __init__(self, code: str, message: str, port: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.port = port


def lowest_port() -> int:
    """The lowest port this process can open (blocking: reads /proc).

    1 when it runs as root (Home Assistant OS runs Home Assistant as root),
    the kernel's ``ip_unprivileged_port_start`` on Linux, else 1024."""
    try:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return 1
    except Exception:  # noqa: BLE001
        pass
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/sys/net/ipv4/ip_unprivileged_port_start", encoding="ascii") as fh:
                value = int(fh.read().strip())
            return max(1, min(UNPRIVILEGED_PORT_MIN, value))
        except (OSError, ValueError):
            pass
    return UNPRIVILEGED_PORT_MIN


def valid_bind(value: Any) -> str:
    """An IP address literal to listen on, or the default (every IPv4
    interface). Never a name."""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_BIND
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return DEFAULT_BIND


def _listen_error(err: OSError, port: int) -> ListenError:
    if err.errno == errno.EADDRINUSE:
        return ListenError(
            "port_in_use",
            f"Port {port} is already used by another program on this machine.",
            port,
        )
    if err.errno in (errno.EACCES, errno.EPERM):
        return ListenError(
            "port_not_allowed",
            f"Home Assistant is not allowed to open port {port} on this machine.",
            port,
        )
    return ListenError(
        "listen_failed", f"Port {port} could not be opened ({err.strerror or err}).", port
    )


class DirectConnection(asyncio.Protocol):
    """One client of the Finest Direct port: the TCP connection is the link
    an :class:`InnerTlsTransport` runs over, as a tunnel link is."""

    def __init__(self, listener: DirectListener) -> None:
        self._listener: DirectListener | None = listener
        self.transport: asyncio.Transport | None = None
        self.source = ""
        self.tls: InnerTlsTransport | None = None
        #: Counted as a handshake in progress (released when it is done).
        self.handshaking = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        listener = self._listener
        peer = transport.get_extra_info("peername")
        host = peer[0] if isinstance(peer, (tuple, list)) and peer else ""
        port = peer[1] if isinstance(peer, (tuple, list)) and len(peer) > 1 else 0
        addr = parse_address(host)
        self.source = str(addr) if addr is not None else str(host or "")
        if listener is None or not listener.admit(self):
            transport.abort()  # before any TLS work: the cheapest refusal
            return
        endpoint = listener.endpoint()
        if endpoint is None:
            transport.abort()
            return
        ctx, app_factory = endpoint
        self.tls = InnerTlsTransport(
            listener.loop,
            transport,  # type: ignore[arg-type]
            ctx,
            app_factory,
            (self.source, int(port or 0)),
            handshake_timeout=listener.limits.handshake_timeout,
        )

    def data_received(self, data: bytes) -> None:
        tls = self.tls
        if tls is None:
            return
        tls.feed(data)
        if self.handshaking and tls.handshaken and self._listener is not None:
            self._listener.handshake_done(self)

    def eof_received(self) -> bool | None:
        if self.tls is not None:
            self.tls.link_eof()
        # The TLS layer closes the connection itself when it is done.
        return True

    def connection_lost(self, exc: Exception | None) -> None:
        tls, self.tls = self.tls, None
        if tls is not None:
            tls.link_lost(exc)
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.release(self)
        self.transport = None

    def pause_writing(self) -> None:
        if self.tls is not None:
            self.tls.link_pause_writing()

    def resume_writing(self) -> None:
        if self.tls is not None:
            self.tls.link_resume_writing()


class DirectListener:
    """The Finest Direct port: open while Finest Direct is chosen, else closed.

    ``endpoint()`` answers the TLS context and Home Assistant's application
    for each new connection (so a renewed certificate is used from the next
    connection on), or None to refuse it."""

    def __init__(
        self,
        *,
        endpoint: Callable[[], Endpoint | None],
        limits: Limits | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.loop = loop or asyncio.get_running_loop()
        self._endpoint = endpoint
        self.limits = limits or Limits()
        self.port = 0
        self.host = ""
        self._server: asyncio.base_events.Server | None = None
        self._conns: set[DirectConnection] = set()
        self._per_source: dict[str, int] = {}
        self._handshakes = 0
        self._handshakes_per_source: dict[str, int] = {}
        #: Connections cut because a limit was reached, since it opened.
        self.refused = 0
        self._refusal_logged = 0.0

    @property
    def listening(self) -> bool:
        return self._server is not None and self._server.is_serving()

    @property
    def connections(self) -> int:
        return len(self._conns)

    async def async_start(self, host: str, port: int) -> None:
        """Opens the port; raises ListenError when it cannot."""
        try:
            self._server = await self.loop.create_server(
                lambda: DirectConnection(self),
                host=host,
                port=port,
                reuse_address=True,
                backlog=BACKLOG,
                start_serving=True,
            )
        except OSError as err:
            raise _listen_error(err, port) from err
        self.host, self.port = host, port

    async def async_stop(self, *, streams: bool = True) -> None:
        """Closes the port. ``streams``: cut the connections too (switching
        away, unloading); at Home Assistant's shutdown its web server closes
        them itself."""
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        if streams:
            for conn in list(self._conns):
                transport = conn.transport
                if transport is not None:
                    transport.abort()
            try:
                async with asyncio.timeout(5):
                    await server.wait_closed()
            except (TimeoutError, asyncio.TimeoutError):
                _LOGGER.debug("Finest Direct: connections still closing")

    def endpoint(self) -> Endpoint | None:
        if self._server is None:
            return None
        try:
            return self._endpoint()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest Direct: no endpoint for a connection")
            return None

    # ------------------------------------------------------------ the limits

    def admit(self, conn: DirectConnection) -> bool:
        limits = self.limits
        source = conn.source
        if (
            len(self._conns) >= limits.connections
            or self._per_source.get(source, 0) >= limits.per_source
            or self._handshakes >= limits.handshakes
            or self._handshakes_per_source.get(source, 0) >= limits.handshakes_per_source
        ):
            self.refused += 1
            now = self.loop.time()
            if now - self._refusal_logged > 60:
                self._refusal_logged = now
                _LOGGER.warning(
                    "Finest Direct: too many connections at once (from %s or in all); "
                    "new ones are refused until some close",
                    source or "an unknown address",
                )
            return False
        self._conns.add(conn)
        self._per_source[source] = self._per_source.get(source, 0) + 1
        self._handshakes += 1
        self._handshakes_per_source[source] = self._handshakes_per_source.get(source, 0) + 1
        conn.handshaking = True
        return True

    def handshake_done(self, conn: DirectConnection) -> None:
        if not conn.handshaking:
            return
        conn.handshaking = False
        self._handshakes = max(0, self._handshakes - 1)
        _decrement(self._handshakes_per_source, conn.source)

    def release(self, conn: DirectConnection) -> None:
        if conn not in self._conns:
            return
        self.handshake_done(conn)
        self._conns.discard(conn)
        _decrement(self._per_source, conn.source)


def _decrement(counts: dict[str, int], key: str) -> None:
    left = counts.get(key, 0) - 1
    if left > 0:
        counts[key] = left
    else:
        counts.pop(key, None)


async def async_self_check(host: str, port: int, server_name: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Whether this machine's own Finest Direct port answers TLS with the
    certificate for ``server_name``: ``{"ok", "detail"}``. From inside the
    home only: it says nothing about the router's port forward."""
    target = "127.0.0.1" if host in ("", DEFAULT_BIND) else host
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the name is compared below
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols(["http/1.1"])
    writer = None
    try:
        async with asyncio.timeout(timeout):
            _reader, writer = await asyncio.open_connection(
                target, port, ssl=ctx, server_hostname=server_name
            )
            sslobj = writer.get_extra_info("ssl_object")
            der = sslobj.getpeercert(binary_form=True) if sslobj is not None else None
    except (OSError, ssl.SSLError, TimeoutError, asyncio.TimeoutError) as err:
        return {"ok": False, "detail": str(err) or type(err).__name__}
    finally:
        if writer is not None:
            writer.close()
    try:
        from cryptography import x509  # noqa: PLC0415

        cert = x509.load_der_x509_certificate(der or b"")
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        names = {n.lower() for n in san.value.get_values_for_type(x509.DNSName)}
    except Exception:  # noqa: BLE001
        return {"ok": False, "detail": "the certificate could not be read"}
    if server_name.lower() not in names:
        return {"ok": False, "detail": "another certificate answered"}
    return {"ok": True, "detail": None}
