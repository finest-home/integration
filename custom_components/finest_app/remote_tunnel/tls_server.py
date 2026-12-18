"""The phone's TLS session, ended inside Home Assistant.

When the tunnel server joins a phone to one of the home's waiting links it
sends ``OPEN <address>``; the home answers ``OK`` and from then on the link
carries the phone's own TLS stream, byte for byte (PROTOCOL.md 4.4, 4.5). This
module is the TLS *server* for that stream: :class:`InnerTlsTransport` runs an
``ssl.SSLObject`` over two ``ssl.MemoryBIO`` and presents itself to Home
Assistant's aiohttp server as an ordinary ``asyncio.Transport``.

Why memory BIOs and not ``loop.start_tls``: whatever arrives after the ``OPEN``
line, in the same read or later, is fed straight in (:meth:`feed`), so no byte
of the phone's ClientHello can be lost whatever the server's timing; and it
uses public ``ssl`` and ``asyncio`` interfaces only. The TLS work is the same
pure-Python pumping asyncio's own ``sslproto`` does.

Home Assistant serves the stream with ``hass.http.runner.server`` (aiohttp's
``web.Server``, the protocol factory Home Assistant's own Unix socket site
uses). The handler is created only once the handshake is done.

What Home Assistant sees as the client address is the phone's public address
from ``OPEN``, never the link's (:func:`presented_peer`). A phone address
that Home Assistant counts as local is replaced by the door's public address,
so a phone can never look local through the tunnel: "only at home" users,
Finest's own sign-in limits and Home Assistant's IP bans keep working.
Nothing here reads ``X-Forwarded-For``; that header stays Home Assistant's
own business (its ``use_x_forwarded_for`` and ``trusted_proxies`` settings).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import ssl
from collections.abc import Callable
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: Seconds the phone has to finish its TLS handshake.
HANDSHAKE_TIMEOUT = 10.0
#: Largest read handed to the application at once.
_READ_CHUNK = 256 * 1024

#: What Home Assistant sees when both the phone's address and the door's are
#: local (a home on the same network as a door, with split-horizon DNS):
#: TEST-NET-1 (RFC 5737), which is neither local nor anybody's real address.
NON_LOCAL_STAND_IN = "192.0.2.1"


def _is_local(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Home Assistant's own notion of local, plus what can never be a peer."""
    try:
        from homeassistant.util.network import is_local  # noqa: PLC0415

        local = is_local(addr)
    except Exception:  # noqa: BLE001 - outside Home Assistant (tests of this module)
        local = addr.is_private or addr.is_loopback or addr.is_link_local
    return local or addr.is_loopback or addr.is_unspecified or addr.is_multicast


def parse_address(text: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address as ``OPEN`` carries it (IPv4 dotted, IPv6 text, no port);
    an IPv4-mapped IPv6 address is read as the IPv4 one."""
    try:
        addr = ipaddress.ip_address(str(text or "").strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id:
            return None
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
    return addr


def presented_peer(phone: str, door: str | None) -> str | None:
    """The client address Home Assistant should see for a tunnelled phone.

    The phone's address when it is not local; otherwise the door's public
    address (the address this home's link reached); otherwise a fixed
    non-local stand-in. Never loopback, never local. None when ``phone`` is
    not an address at all (a malformed ``OPEN``).
    """
    addr = parse_address(phone)
    if addr is None:
        return None
    if not _is_local(addr):
        return str(addr)
    door_addr = parse_address(door)
    if door_addr is not None and not _is_local(door_addr):
        return str(door_addr)
    return NON_LOCAL_STAND_IN


def server_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    """The inner TLS server context: TLS 1.3 only, ALPN ``http/1.1``.

    Blocking (reads the files): call it in an executor. aiohttp does not speak
    HTTP/2, and phones offer it, so ALPN pins HTTP/1.1.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


class InnerTlsTransport(asyncio.Transport):
    """TLS server on memory BIOs over a tunnel link, for one phone.

    The link's protocol forwards its events here: :meth:`feed` for bytes,
    :meth:`link_eof`, :meth:`link_lost`, :meth:`link_pause_writing` and
    :meth:`link_resume_writing`. To the application (Home Assistant's request
    handler) this is a plain transport whose peer is the phone.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        link: asyncio.Transport,
        ctx: ssl.SSLContext,
        app_factory: Callable[[], asyncio.Protocol],
        peername: tuple[str, int],
        *,
        handshake_timeout: float = HANDSHAKE_TIMEOUT,
    ) -> None:
        super().__init__()
        self._loop = loop
        self._link: asyncio.Transport | None = link
        self._ctx: ssl.SSLContext | None = ctx
        self._factory: Callable[[], asyncio.Protocol] | None = app_factory
        self._peername = peername
        self._incoming = ssl.MemoryBIO()
        self._outgoing = ssl.MemoryBIO()
        self._sslobj: ssl.SSLObject | None = ctx.wrap_bio(
            self._incoming, self._outgoing, server_side=True
        )
        self._app: asyncio.Protocol | None = None
        self._handshaken = False
        self._closing = False
        self._lost = False
        self._eof = False
        self._reading_paused = False
        self._read_scheduled = False
        self._timer: asyncio.TimerHandle | None = loop.call_later(
            handshake_timeout, self._handshake_timed_out
        )

    # ------------------------------------------------------------ link -> TLS

    @property
    def handshaken(self) -> bool:
        return self._handshaken

    def feed(self, data: bytes) -> None:
        """Bytes from the link: the phone's TLS records."""
        if self._lost or self._closing or self._sslobj is None or not data:
            return
        self._incoming.write(data)
        if not self._handshaken:
            self._do_handshake()
        if self._handshaken:
            self._read_app_data()

    def _do_handshake(self) -> None:
        sslobj = self._sslobj
        if sslobj is None:
            return
        try:
            sslobj.do_handshake()
        except ssl.SSLWantReadError:
            self._flush()
            return
        except (ssl.SSLError, OSError) as err:
            _LOGGER.debug("Finest Remote: a phone's TLS handshake failed: %s", err)
            self._flush()  # the alert, so the phone learns why
            self._fail(close_gracefully=True)
            return
        self._handshaken = True
        self._cancel_timer()
        self._flush()  # Finished and the session tickets
        factory, self._factory = self._factory, None
        if factory is None or self._closing:
            return
        try:
            self._app = factory()
            self._app.connection_made(self)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest Remote: Home Assistant did not take a phone's connection")
            self._fail()

    def _read_app_data(self) -> None:
        self._read_scheduled = False
        while (
            not self._reading_paused
            and not self._lost
            and not self._eof
            and self._sslobj is not None
            and self._app is not None
        ):
            try:
                chunk = self._sslobj.read(_READ_CHUNK)
            except ssl.SSLWantReadError:
                break
            except ssl.SSLZeroReturnError:
                chunk = b""
            except (ssl.SSLError, OSError) as err:
                _LOGGER.debug("Finest Remote: a phone's TLS stream broke: %s", err)
                self._fail()
                break
            if not chunk:
                # SSLObject.read() returns b"" once the phone's close_notify
                # has been read (it does not raise): that is the end.
                self._eof = True
                self._flush()
                keep_open = False
                try:
                    keep_open = bool(self._app.eof_received())
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Finest Remote: eof_received failed", exc_info=True)
                if not keep_open:
                    self.close()
                break
            self._app.data_received(chunk)
        # Post-handshake records (session tickets, key update answers).
        self._flush()

    def _flush(self) -> None:
        if not self._outgoing.pending:
            return
        data = self._outgoing.read()
        link = self._link
        if link is not None and not link.is_closing():
            link.write(data)

    def _handshake_timed_out(self) -> None:
        self._timer = None
        if not self._handshaken:
            _LOGGER.debug("Finest Remote: a phone did not finish its TLS handshake in time")
            self._fail()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _fail(self, *, close_gracefully: bool = False) -> None:
        self._closing = True
        link = self._link
        if link is None:
            return
        if close_gracefully:
            link.close()
        else:
            link.abort()

    # ------------------------------------------------------------ link events

    def link_eof(self) -> None:
        """The link ended without the phone's close_notify."""
        if self._lost:
            return
        if self._app is not None and not self._eof:
            self._eof = True
            keep_open = False
            try:
                keep_open = bool(self._app.eof_received())
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Finest Remote: eof_received failed", exc_info=True)
            if keep_open:
                return
        self.close()

    def link_lost(self, exc: BaseException | None) -> None:
        """The link is gone: tell the application, then let go of everything.

        The link, this transport and the request handler refer to each other;
        dropping the references here lets them go without waiting for the
        cyclic garbage collector."""
        if self._lost:
            return
        self._lost = True
        self._closing = True
        self._cancel_timer()
        app, self._app = self._app, None
        self._factory = None
        self._link = None
        self._sslobj = None
        self._ctx = None
        if app is not None:
            try:
                app.connection_lost(exc if isinstance(exc, Exception) else None)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Finest Remote: connection_lost failed", exc_info=True)

    def link_pause_writing(self) -> None:
        if self._app is not None:
            self._app.pause_writing()

    def link_resume_writing(self) -> None:
        if self._app is not None:
            self._app.resume_writing()

    # -------------------------------------------- asyncio.Transport for the app

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        if name == "peername":
            return self._peername
        if name == "sslcontext":
            return self._ctx if self._ctx is not None else default
        sslobj = self._sslobj
        if name == "ssl_object":
            return sslobj if sslobj is not None else default
        if sslobj is not None and self._handshaken:
            if name == "peercert":
                return sslobj.getpeercert()
            if name == "cipher":
                return sslobj.cipher()
            if name == "compression":
                return sslobj.compression()
        if name == "sockname" and self._link is not None:
            return self._link.get_extra_info("sockname", default)
        # Never the link's socket: it is the connection to the door, not the
        # phone, and aiohttp would set its socket options on it.
        return default

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self._closing or self._lost or self._sslobj is None or not data:
            return
        try:
            self._sslobj.write(data)  # a memory BIO takes everything
        except (ssl.SSLError, OSError) as err:
            _LOGGER.debug("Finest Remote: writing to a phone failed: %s", err)
            self._fail()
            return
        self._flush()

    def writelines(self, list_of_data) -> None:
        self.write(b"".join(bytes(item) for item in list_of_data))

    def can_write_eof(self) -> bool:
        return False

    def write_eof(self) -> None:
        raise NotImplementedError("a TLS stream has no half-close")

    def is_closing(self) -> bool:
        link = self._link
        return self._closing or self._lost or link is None or link.is_closing()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._cancel_timer()
        sslobj = self._sslobj
        if sslobj is not None and self._handshaken and not self._lost:
            try:
                sslobj.unwrap()  # queues close_notify; waits for none
            except (ssl.SSLError, OSError):
                pass
            self._flush()
        link = self._link
        if link is not None:
            link.close()  # flushes what is buffered; link_lost follows

    def abort(self) -> None:
        self._closing = True
        self._cancel_timer()
        link = self._link
        if link is not None:
            link.abort()

    def is_reading(self) -> bool:
        return not self._reading_paused and not self._lost

    def pause_reading(self) -> None:
        if self._reading_paused:
            return
        self._reading_paused = True
        link = self._link
        if link is not None and not link.is_closing():
            link.pause_reading()

    def resume_reading(self) -> None:
        if not self._reading_paused:
            return
        self._reading_paused = False
        link = self._link
        if link is not None and not link.is_closing():
            link.resume_reading()
        if self._handshaken and not self._read_scheduled:
            # Records already in the incoming BIO arrive with no new read.
            self._read_scheduled = True
            self._loop.call_soon(self._read_app_data)

    def get_write_buffer_size(self) -> int:
        link = self._link
        return (link.get_write_buffer_size() if link is not None else 0) + self._outgoing.pending

    def get_write_buffer_limits(self) -> tuple[int, int]:
        link = self._link
        return link.get_write_buffer_limits() if link is not None else (0, 0)

    def set_write_buffer_limits(self, high: int | None = None, low: int | None = None) -> None:
        link = self._link
        if link is not None:
            link.set_write_buffer_limits(high, low)

    @property
    def _sendfile_compatible(self):
        """No ``loop.sendfile`` here: tell aiohttp to copy the file itself.

        aiohttp serves every static file (Home Assistant's frontend, /local,
        the Finest panel) with ``loop.sendfile(transport, ...)`` and falls back
        to reading the file and writing it only on ``NotImplementedError``
        (aiohttp ``web_fileresponse.FileResponse._sendfile``). asyncio reads
        this attribute first; without it the transport counts as unsupported
        and asyncio raises ``RuntimeError``, so the response went out as
        headers with no body. asyncio's own fallback is not usable either: it
        requires its private ``_FlowControlMixin``. Raising here is what makes
        aiohttp take its fallback, which writes through this transport and
        honours its flow control.
        """
        raise NotImplementedError("sendfile is not supported over the inner TLS stream")

    def set_protocol(self, protocol: asyncio.BaseProtocol) -> None:
        self._app = protocol  # type: ignore[assignment]

    def get_protocol(self) -> asyncio.BaseProtocol | None:
        return self._app
