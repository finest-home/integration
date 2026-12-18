"""The home's side of the Finest Remote tunnel protocol, version 1.

The home dials out to the tunnel server at every Finest site and keeps a few
idle links there; a phone that connects to the home's remote name is joined to
one of them (PROTOCOL.md in the tunnel server's source). Per site, this module:

- keeps ``warm`` links waiting (``HELLO 1 <token>``, then ``READY``), over
  TLS to the site's dial name with normal certificate checks;
- answers the server's ``PING`` and sends its own after 25 s of silence, and
  drops a link that has heard nothing for 75 s;
- on ``OPEN <address>`` answers ``OK``, hands the link to the inner TLS server
  (tls_server.py) and dials a replacement at once;
- backs off per site with full jitter (1 to 2 s first, doubling to 60 s),
  waits at least 5 minutes after ``DENY service``, at least 30 s after
  ``DENY limit``, and stops after ``DENY auth`` until the home token changes.

Sites are independent: one draining or unreachable does not touch the others.
The list of sites comes from the Finest service; nothing here names one.

No Home Assistant imports: the manager (manager.py) supplies the token, the
inner TLS context and the application, and tests drive this module against a
fake server.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .tls_server import InnerTlsTransport, presented_peer

_LOGGER = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MAX_LINE = 1024

_HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,512}$")

# Why a site is not dialling (TunnelSite.hold).
HOLD_AUTH = "auth"
HOLD_SERVICE = "service"
HOLD_STOPPED = "stopped"


@dataclass(frozen=True)
class Timing:
    """Seconds. The defaults are PROTOCOL.md's; tests shorten them."""

    #: How long the server may take to answer HELLO (it asks the Finest service).
    answer_timeout: float = 20.0
    #: TCP connect plus the outer TLS handshake.
    dial_timeout: float = 15.0
    ping_interval: float = 25.0
    dead_after: float = 75.0
    #: Granularity of the keepalive check.
    tick: float = 5.0
    #: A link READY this long resets the backoff.
    reset_after: float = 60.0
    backoff_first: float = 2.0
    backoff_max: float = 60.0
    backoff_floor: float = 1.0
    limit_min: float = 30.0
    service_hold: float = 300.0
    #: Inner TLS handshake (the phone's).
    handshake_timeout: float = 10.0


def parse_server(raw: Any) -> tuple[str, int] | None:
    """``host:port`` as the Finest service lists a site; None if it is not one."""
    text = str(raw or "").strip().lower()
    host, sep, port = text.rpartition(":")
    if not sep or not port.isdigit():
        return None
    number = int(port)
    if not 0 < number < 65536 or not _HOST_RE.match(host):
        return None
    return host, number


def valid_token(token: Any) -> bool:
    return isinstance(token, str) and bool(_TOKEN_RE.match(token))


def backoff_delay(failures: int, timing: Timing, rng: random.Random) -> float:
    """Full jitter under a ceiling that starts at ``backoff_first`` and doubles."""
    if failures <= 0:
        return 0.0
    ceiling = min(timing.backoff_max, timing.backoff_first * 2 ** (failures - 1))
    return max(timing.backoff_floor, rng.uniform(0, ceiling))


class TunnelLink(asyncio.Protocol):
    """One link to a site: waits for a phone, then carries that phone."""

    def __init__(self, site: TunnelSite) -> None:
        self._site: TunnelSite | None = site
        self._loop = site.loop
        self.transport: asyncio.Transport | None = None
        #: hello -> ready -> stream; closed at the end
        self.state = "hello"
        self.ready_at: float | None = None
        #: ("deny" | "close", reason) when the server said why
        self.ended_by: tuple[str, str] | None = None
        self._buf = bytearray()
        self._tls: InnerTlsTransport | None = None
        self._door: str | None = None
        self._started = self._loop.time()
        self._last_recv = self._started
        self._last_sent = self._started
        self._timer: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------- transport

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        peer = transport.get_extra_info("peername")
        if isinstance(peer, (tuple, list)) and peer:
            self._door = str(peer[0])
        site = self._site
        if site is None or not site.accepting:
            transport.close()
            return
        site._link_connected(self)
        self._send(f"HELLO {PROTOCOL_VERSION} {site.token}\n".encode("ascii"))
        self._schedule_tick()

    def data_received(self, data: bytes) -> None:
        if self._tls is not None:
            self._tls.feed(data)
            return
        if self.state == "closed":
            return
        self._last_recv = self._loop.time()
        self._buf += data
        while self.state in ("hello", "ready"):
            end = self._buf.find(b"\n")
            if end < 0:
                if len(self._buf) >= MAX_LINE:
                    self._protocol_error("a line from the server was too long")
                return
            if end + 1 > MAX_LINE:
                self._protocol_error("a line from the server was too long")
                return
            line = bytes(self._buf[:end])
            del self._buf[: end + 1]
            self._on_line(line)
        if self.state == "stream":
            # Whatever came after the OPEN line is the phone's ClientHello.
            rest, self._buf = bytes(self._buf), bytearray()
            if rest and self._tls is not None:
                self._tls.feed(rest)

    def eof_received(self) -> bool | None:
        if self._tls is not None:
            self._tls.link_eof()
        # The outer link is TLS: asyncio closes it on EOF whatever this says.
        return None

    def connection_lost(self, exc: Exception | None) -> None:
        self._cancel_timer()
        tls, self._tls = self._tls, None
        if tls is not None:
            tls.link_lost(exc)
        previous = self.state
        self.state = "closed"
        site, self._site = self._site, None
        if site is not None:
            site._link_lost(self, previous, exc)
        self.transport = None
        self._buf = bytearray()

    def pause_writing(self) -> None:
        if self._tls is not None:
            self._tls.link_pause_writing()

    def resume_writing(self) -> None:
        if self._tls is not None:
            self._tls.link_resume_writing()

    # -------------------------------------------------------------- protocol

    def _send(self, line: bytes) -> None:
        transport = self.transport
        if transport is not None and not transport.is_closing():
            transport.write(line)
            self._last_sent = self._loop.time()

    def _close(self) -> None:
        transport = self.transport
        if transport is not None and not transport.is_closing():
            transport.close()

    def abort(self) -> None:
        transport = self.transport
        if transport is not None:
            transport.abort()

    def _protocol_error(self, why: str) -> None:
        site = self._site
        if site is not None:
            site._note_error(why)
        if self.state != "stream":
            self.state = "closed"  # read nothing more from this link
        self.abort()

    def _on_line(self, line: bytes) -> None:
        try:
            text = line.decode("ascii")
        except UnicodeDecodeError:
            text = ""
        word, _, arg = text.partition(" ")
        site = self._site
        if site is None:
            return
        if self.state == "hello":
            if text == "READY":
                self.state = "ready"
                self.ready_at = self._loop.time()
                site._link_ready(self)
            elif word == "DENY":
                self.ended_by = ("deny", arg)
                self.state = "closed"
                site._link_ended(self, "deny", arg)
                self._close()
            else:
                self._protocol_error("the server did not answer HELLO as expected")
            return
        # Waiting for a phone.
        if text == "PING":
            self._send(b"PONG\n")
        elif text == "PONG":
            pass
        elif word == "OPEN":
            self._open(arg)
        elif word == "CLOSE":
            self.ended_by = ("close", arg)
            self.state = "closed"
            site._link_ended(self, "close", arg)
            self._close()
        # Anything else is ignored, so later servers can add lines (4.3).

    def _open(self, address: str) -> None:
        site = self._site
        if site is None:
            return
        peer = presented_peer(address, self._door)
        if peer is None:
            self._protocol_error("the server sent OPEN without a valid address")
            return
        self.state = "stream"
        self._cancel_timer()
        site._link_opened(self)
        endpoint = site.stream_endpoint()
        transport = self.transport
        if endpoint is None or transport is None:
            # Not able to serve (no certificate, Home Assistant stopping):
            # closing rather than answering lets the server try another link.
            self._close()
            return
        ctx, app_factory = endpoint
        # OK and the TLS takeover with nothing awaited in between; the bytes
        # that follow (possibly already in this read) go straight to TLS.
        self._send(b"OK\n")
        self._tls = InnerTlsTransport(
            self._loop,
            transport,
            ctx,
            app_factory,
            (peer, 0),
            handshake_timeout=site.timing.handshake_timeout,
        )

    # ------------------------------------------------------------- keepalive

    def _schedule_tick(self) -> None:
        site = self._site
        if site is None:
            return
        self._timer = self._loop.call_later(site.timing.tick, self._tick)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _tick(self) -> None:
        self._timer = None
        site = self._site
        if site is None or self.state not in ("hello", "ready"):
            return
        now = self._loop.time()
        timing = site.timing
        if self.state == "hello":
            if now - self._started > timing.answer_timeout:
                site._note_error("the server did not answer in time")
                self.abort()
                return
        else:
            if now - self._last_recv > timing.dead_after:
                site._note_error("the server went silent")
                self.abort()
                return
            if now - self._last_sent >= timing.ping_interval:
                self._send(b"PING\n")
        self._schedule_tick()


Endpoint = tuple[ssl.SSLContext, Callable[[], asyncio.Protocol]]


class TunnelSite:
    """The links to one site's tunnel server."""

    def __init__(
        self,
        server: str,
        *,
        token: str,
        warm: int,
        endpoint: Callable[[], Endpoint | None],
        outer_ssl: ssl.SSLContext | None = None,
        timing: Timing | None = None,
        on_change: Callable[[], None] | None = None,
        rng: random.Random | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        parsed = parse_server(server)
        if parsed is None:
            raise ValueError(f"not a tunnel server: {server!r}")
        self.server = f"{parsed[0]}:{parsed[1]}"
        self.host, self.port = parsed
        self.loop = loop or asyncio.get_running_loop()
        self.token = token
        self.warm = max(1, int(warm))
        self.timing = timing or Timing()
        self._endpoint = endpoint
        self._outer_ssl = outer_ssl
        self._on_change = on_change
        self._rng = rng or random.Random()
        self._hello: set[TunnelLink] = set()
        self._idle: set[TunnelLink] = set()
        self._streams: set[TunnelLink] = set()
        self._dialing = 0
        self.failures = 0
        self._next_attempt = 0.0
        self.hold: str | None = None
        self._hold_until = 0.0
        self._held_token: str | None = None
        self.last_error: str | None = None
        self.last_reason: str | None = None
        self.connected_since: float | None = None  # wall clock
        #: The last link that said HELLO was answered READY and nothing has
        #: failed or been refused here since: a replacement being dialled
        #: keeps the site connected (``connected``).
        self._hello_ok = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._dials: set[asyncio.Task] = set()
        self._stopped = False

    # ------------------------------------------------------------- lifecycle

    @property
    def accepting(self) -> bool:
        return not self._stopped

    @property
    def connected(self) -> bool:
        """This home is connected to the site: a link is waiting for a phone,
        or a phone is being carried, or a replacement is being dialled after
        a successful HELLO (each phone takes one waiting link and the home
        dials another, so "no link waiting" alone is not a lost site). A
        site that refused the home (``hold``) counts only while a link still
        waits there."""
        if self._stopped:
            return False
        if self._idle:
            return True
        if self.hold is not None:
            return False
        if self._streams:
            return True
        return self._hello_ok and (
            self._dialing > 0 or bool(self._hello) or self._next_attempt <= self.loop.time()
        )

    @property
    def trying(self) -> bool:
        """Still dialling or able to: not stopped, and not refused (DENY
        auth, service, version or protocol)."""
        return not self._stopped and self.hold is None

    def start(self) -> None:
        if self._task is None and not self._stopped:
            self._task = self.loop.create_task(self._pump(), name=f"finest remote {self.host}")

    async def async_stop(self, *, streams: bool = True) -> None:
        """Stop dialling and close the waiting links; streams too unless asked
        not to (Home Assistant's own shutdown closes those)."""
        self._stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
        for dial in list(self._dials):
            dial.cancel()
        for link in list(self._hello | self._idle):
            link._close()
        if streams:
            for link in list(self._streams):
                link.abort()
        if task is not None:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def set_token(self, token: str) -> None:
        if token == self.token:
            return
        self.token = token
        if self.hold == HOLD_AUTH and token != self._held_token:
            self.hold = None
            self._held_token = None
            self.failures = 0
            self._next_attempt = 0.0
        self._wake.set()

    def set_warm(self, warm: int) -> None:
        self.warm = max(1, int(warm))
        self._wake.set()

    def resume_service(self) -> None:
        """The Finest service says remote access is on: stop waiting out a
        ``DENY service``."""
        if self.hold == HOLD_SERVICE:
            self.hold = None
            self._hold_until = 0.0
            self._wake.set()

    def stream_endpoint(self) -> Endpoint | None:
        if self._stopped:
            return None
        try:
            return self._endpoint()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: no endpoint for a phone", exc_info=True)
            return None

    # ------------------------------------------------------------------ pump

    async def _pump(self) -> None:
        while not self._stopped:
            self._wake.clear()
            now = self.loop.time()
            wait: float | None = None
            if self.hold in (HOLD_AUTH, HOLD_STOPPED):
                wait = None
            elif self.hold == HOLD_SERVICE and self._hold_until > now:
                wait = self._hold_until - now
            else:
                if self.hold == HOLD_SERVICE:
                    self.hold = None
                need = self.warm - len(self._idle) - len(self._hello) - self._dialing
                if need > 0 and self._next_attempt > now:
                    wait = self._next_attempt - now
                elif need > 0:
                    for _ in range(need):
                        self._dial()
                    continue
            try:
                if wait is None:
                    await self._wake.wait()
                else:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
            except TimeoutError:
                pass

    def _dial(self) -> None:
        self._dialing += 1
        task = self.loop.create_task(self._dial_once())
        self._dials.add(task)
        task.add_done_callback(self._dials.discard)

    async def _dial_once(self) -> None:
        try:
            await asyncio.wait_for(
                self.loop.create_connection(
                    lambda: TunnelLink(self),
                    self.host,
                    self.port,
                    ssl=self._outer_ssl if self._outer_ssl is not None else ssl.create_default_context(),
                    server_hostname=self.host,
                    ssl_handshake_timeout=self.timing.dial_timeout,
                ),
                timeout=self.timing.dial_timeout + 5,
            )
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError) as err:
            if not self._stopped:
                self._fail(f"could not connect: {err}")
        except Exception as err:  # noqa: BLE001
            if not self._stopped:
                _LOGGER.debug("Finest Remote: dial to %s failed", self.host, exc_info=True)
                self._fail(f"could not connect: {err}")
        finally:
            self._dialing -= 1
            self._wake.set()

    # ------------------------------------------------------------ link events

    def _note_error(self, why: str) -> None:
        self.last_error = why
        _LOGGER.debug("Finest Remote: %s: %s", self.host, why)

    def _fail(self, why: str | None, *, at_least: float = 0.0) -> None:
        self.failures += 1
        self._hello_ok = False
        delay = max(at_least, backoff_delay(self.failures, self.timing, self._rng))
        self._next_attempt = self.loop.time() + delay
        if why:
            self.last_error = why
        _LOGGER.debug(
            "Finest Remote: %s: %s; next try in %.1f s", self.host, why, delay
        )
        self._changed()

    def _link_connected(self, link: TunnelLink) -> None:
        self._hello.add(link)

    def _link_ready(self, link: TunnelLink) -> None:
        self._hello.discard(link)
        self._idle.add(link)
        self._hello_ok = True
        self.last_error = None
        self.last_reason = None
        if self.connected_since is None:
            self.connected_since = time.time()
        self.loop.call_later(self.timing.reset_after, self._maybe_reset, link)
        self._changed()

    def _maybe_reset(self, link: TunnelLink) -> None:
        if link.state in ("ready", "stream"):
            self.failures = 0

    def _link_opened(self, link: TunnelLink) -> None:
        self._idle.discard(link)
        self._streams.add(link)
        self._wake.set()  # the replacement, now
        self._changed()

    def _link_ended(self, link: TunnelLink, how: str, reason: str) -> None:
        """The server said DENY or CLOSE, and why."""
        self._hello.discard(link)
        self._idle.discard(link)
        self.last_reason = reason
        if self._stopped:
            return
        if reason != "replaced":
            self._hello_ok = False
        if reason == "replaced":
            pass  # it was a spare
        elif reason == "auth":
            self.hold = HOLD_AUTH
            self._held_token = self.token
            self.last_error = "the Finest service did not accept this home's connection code"
            _LOGGER.warning(
                "Finest Remote: %s did not accept this home's connection code; "
                "not trying again until the code changes", self.host,
            )
        elif reason == "service":
            self.hold = HOLD_SERVICE
            self._hold_until = self.loop.time() + self.timing.service_hold + self._rng.uniform(
                0, self.timing.service_hold / 10
            )
            self.last_error = "remote access is not enabled for this home"
        elif reason in ("version", "protocol"):
            self.hold = HOLD_STOPPED
            self.last_error = f"the tunnel server refused this home ({reason})"
            _LOGGER.error(
                "Finest Remote: %s refused this home (%s); not trying again until "
                "Home Assistant restarts or Finest Remote is switched off and on",
                self.host, reason,
            )
        elif reason == "limit":
            self._fail("too many connections from this address", at_least=self.timing.limit_min)
        elif reason == "draining":
            self._fail("this Finest site is being taken out of service")
        else:  # unavailable, and any reason this version does not know
            self._fail(f"the tunnel server is not available ({reason or 'no reason'})")
        self._wake.set()
        self._changed()

    def _link_lost(self, link: TunnelLink, state: str, exc: Exception | None) -> None:
        was_hello = link in self._hello
        was_idle = link in self._idle
        self._hello.discard(link)
        self._idle.discard(link)
        self._streams.discard(link)
        if self._stopped:
            return
        if link.ended_by is None:
            if was_hello:
                self._fail(self.last_error or "the server closed the connection before answering")
            elif was_idle:
                ready_for = self.loop.time() - (link.ready_at or 0.0)
                if ready_for < self.timing.reset_after:
                    self._fail(self.last_error or "the server closed a waiting connection")
        if not self._idle and self.connected_since is not None:
            self.connected_since = None
        self._wake.set()
        self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Finest Remote: change callback failed", exc_info=True)

    # ---------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        now = self.loop.time()
        retry_at: float | None = None
        if self.hold == HOLD_SERVICE and self._hold_until > now:
            retry_at = time.time() + (self._hold_until - now)
        elif self.hold is None and self._next_attempt > now:
            retry_at = time.time() + (self._next_attempt - now)
        if self._stopped:
            state = "stopped"
        elif self.connected:
            state = "connected"
        elif self.hold == HOLD_AUTH:
            state = "refused"
        elif self.hold == HOLD_SERVICE:
            state = "not_enabled"
        elif self.hold == HOLD_STOPPED:
            state = "error"
        elif self.last_reason == "draining":
            state = "draining"
        elif retry_at is not None:
            state = "waiting"
        else:
            state = "connecting"
        return {
            "server": self.server,
            "state": state,
            "ready": len(self._idle),
            "streams": len(self._streams),
            "retry_at": _iso(retry_at),
            "connected_since": _iso(self.connected_since),
            "last_error": self.last_error,
            "last_reason": self.last_reason,
        }


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
