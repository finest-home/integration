"""Remote access from Finest on one home: the owner's choice of Off, Finest
Direct or Finest Remote, the address, the certificate, the links to every
site and the Finest Direct port, kept in step.

Nothing is asked or opened until the owner chooses (Off by default on an own
home, ``set_remote_tunnel``), and only after Home Assistant has started
(``hass.http.runner`` is None before). Two kinds of home, the same three
choices (``remote_mode``: ``off``, ``direct``, ``proxy``):

- **An own home**, only while the Finest service lists ``remote`` for it
  (cloud_services.py; the subscription is called Finest Connect). Its address
  is a core of its own (``proxy_core``) and an ``e-`` certificate issued for
  it here (cert.py ``ProxyCertificate``), the same in both Finest modes.
  Finest Remote (``proxy``) dials Finest's tunnel; Finest Direct (``direct``)
  has the Finest service point the name at the home's public address and
  opens a TLS port inside Home Assistant (direct.py) that the owner forwards
  port 443 to. Off: Finest provides nothing; the owner's own remote access
  is what the app is answered.
- **A Finest installation** (install_mode.py), which has remote access by
  contract, so no ``remote`` is needed. Its address stays its own
  ``e-<access_core>``: Finest Remote asks the Finest service for proxy mode
  (``?mode=proxy``, the name then leads to the tunnel instead of the home's
  public address), Finest Direct for direct mode (``?mode=direct``; the
  Traefik add-on answers there, nothing is opened here), and the mode says
  what the name leads to. Finest Direct is refused while the home has no
  public IPv4 (400 ``invalid_wan_ip``): the mode stays and the card says why
  (``direct_refused``). Off (``?mode=off``) is the owner's word that Finest
  provides no remote access: in effect here at once, told to Finest until it
  confirms (see "Off" below). The inner TLS uses the installation's own
  e-/i-/t- certificate (cert.py ``InstallationCertificate``), loaded again
  when it renews. The Traefik add-on keeps serving the LAN name.

State is one key in the integration's global config, ``finest_proxy``: the
tunnel switch (``proxy_enabled``), the owner's choice (``remote_mode``), an
own home's remote core (``proxy_core``), the last list of sites with how
many links to keep at each, and the Finest Direct port. It never writes
``access_core``: that names an installation's addresses, and an own home with
one would read as an installation (install_mode.py). An installation's core
is its ``access_core``, read and never changed here.

Every 15 minutes while Finest Remote or an own home's Finest Direct is on it
asks the Finest service (``GET /api/v1/nestfi/access``) for the core and the
sites (Finest Direct: so the name follows the home's public address). An
answer that fails changes nothing: a running tunnel or port keeps running.
What stops them: the owner's choice, the service list losing ``remote``, the
integration unloading, and the tunnel servers themselves (PROTOCOL.md 4.7).
Off keeps the core and the certificate, so the same address comes back.

Home Assistant's own external URL is left alone on an own home unless the
owner asks for the Finest address there too (``async_set_ha_url``); Off puts
the old one back if Home Assistant still has the Finest address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started

from .. import cert_manager
from .. import cloud_services as fservices
from .. import config_storage as fcfg
from .. import install_mode as finstall
from .. import nestfi_access as nestfi
from .. import stats_settings as fstats
from .cert import CHECK_INTERVAL, InstallationCertificate, ProxyCertificate, remote_name
from .client import Timing, TunnelSite, parse_server
from .direct import (
    DEFAULT_PORT as DIRECT_DEFAULT_PORT,
    PORT_MAX as DIRECT_PORT_MAX,
    DirectListener,
    Limits as DirectLimits,
    ListenError,
    async_self_check,
    lowest_port,
    valid_bind,
)

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
DATA_KEY = "remote_tunnel"

#: Global config key: {"proxy_enabled", "proxy_core", "servers", "warm"} and,
#: while the owner has Home Assistant's own remote URL set to the Finest
#: address, "previous_external_url" (what it was before; "" for not set).
CONF_FINEST_PROXY = "finest_proxy"
CONF_PROXY_ENABLED = "proxy_enabled"
CONF_PROXY_CORE = "proxy_core"
CONF_PREVIOUS_EXTERNAL_URL = "previous_external_url"
#: An installation only: the access_core its switch was turned on for.
CONF_INSTALLATION_CORE = "installation_core"
#: The remote mode the owner chose (``off``, ``direct``, ``proxy``), only
#: where the three choices are offered (``RemoteTunnel.modes_offered``).
#: Absent: as before the choice existed (``proxy_enabled`` says proxy or
#: direct), so a home that never touched it sends and answers what it did.
CONF_REMOTE_MODE = "remote_mode"
#: ``off`` while Finest has not confirmed Off yet (it is in effect here).
CONF_MODE_PENDING = "remote_mode_pending"
CONF_MODE_PENDING_SINCE = "remote_mode_pending_since"
#: The mode before Off, to go back to if Finest cannot do Off at all.
CONF_MODE_BEFORE = "remote_mode_before"
#: An own home's Finest Direct: the port Home Assistant listens on (absent:
#: 8443), the address it binds (absent: every IPv4 interface; an IP literal,
#: for a test instance), and the public address Finest last pointed the name
#: at.
CONF_DIRECT_PORT = "direct_port"
CONF_DIRECT_BIND = "direct_bind"
CONF_DIRECT_WAN_IP = "direct_wan_ip"

HA_URL_USE = "use"
HA_URL_RESTORE = "restore"

DEFAULT_WARM = 2
MAX_WARM = 4  # the server keeps at most 4 waiting per home and site
MAX_SITES = 16
POLL_INTERVAL = timedelta(minutes=15)
#: Seconds Finest Remote stays "served" after the last site stopped counting
#: as connected (client.TunnelSite.connected), before the endpoints answer,
#: the card and the log say it is not. Long enough for one quick redial: the
#: first retry after a failure waits 1 to 2 s (client.Timing.backoff_first),
#: and a TLS dial with HELLO/READY takes about a second; short enough that a
#: real outage shows within seconds. Switching off, losing the service, or
#: every site refusing the home is shown at once.
SERVING_SETTLE = 5.0

#: An installation's remote mode as the Finest service names it.
MODE_PROXY = "proxy"
MODE_DIRECT = "direct"
#: Finest provides no remote access for the home; the owner's own (Home
#: Assistant Link, their own domain, Tailscale) keeps working.
MODE_OFF = "off"
REMOTE_MODES = (MODE_OFF, MODE_DIRECT, MODE_PROXY)

#: How long a refusal that disables a choice is believed (503 for proxy, 400
#: ``invalid_wan_ip`` for direct); after it the owner may try again.
REFUSAL_MEMORY = timedelta(hours=1)
#: Off not confirmed yet: asked again after 1, 2, 4 … minutes, at most every
#: POLL_INTERVAL.
OFF_RETRY_FIRST = 60.0

#: The Finest service's wait between changes of mode (429
#: ``mode_change_cooldown``, and ``mode_change`` in its answers). A wait
#: is believed for at most an hour, whatever the answer says, so a broken or
#: hostile answer cannot hold a choice back for long; an answer that names
#: no usable time waits the Finest service's default, five minutes.
MODE_CHANGE_COOLDOWN = "mode_change_cooldown"
MODE_CHANGE_MAX_WAIT = timedelta(hours=1)
MODE_CHANGE_DEFAULT_WAIT = timedelta(minutes=5)

#: A Finest remote name (``e-<core>.ui.nestfi.rs``), any core.
_FINEST_REMOTE_HOST = re.compile(r"^e-[a-z0-9]+\.ui\.nestfi\.rs$")


def is_finest_remote_url(url: Any) -> bool:
    """Whether ``url`` is a Finest ``e-`` address (this home's or an old core's)."""
    text = _url(url)
    if not text:
        return False
    try:
        host = (urlsplit(text if "://" in text else f"//{text}").hostname or "").lower()
    except ValueError:
        return False
    return bool(_FINEST_REMOTE_HOST.match(host.rstrip(".")))

#: Shared address space for carrier-grade NAT (RFC 6598).
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def public_address_problem(addresses) -> str | None:
    """Why none of ``addresses`` is a public IPv4 this home could be reached
    at: ``cgnat`` (100.64.0.0/10, the provider's shared address), ``private``
    (behind another router), ``none`` (nothing known); None when one is."""
    parsed = []
    for raw in addresses or ():
        try:
            parsed.append(ipaddress.ip_address(str(raw or "").strip()))
        except ValueError:
            continue
    if any(ip.version == 4 and ip.is_global for ip in parsed):
        return None
    if any(ip.version == 4 and ip in _CGNAT for ip in parsed):
        return "cgnat"
    if any(ip.is_private for ip in parsed):
        return "private"
    return "none"


def parse_access(body: Any) -> dict[str, Any] | None:
    """The proxy-mode part of a ``nestfi/access`` answer, or None if it is not one.

    ``{core, servers, warm, acme_path}``; servers are ``host:port`` strings
    as the Finest service lists them, de-duplicated, invalid ones dropped."""
    if not isinstance(body, dict) or body.get("mode") != "proxy":
        return None
    core = nestfi.normalize_core(body.get("core"))
    if not core:
        return None
    tunnel = body.get("tunnel") if isinstance(body.get("tunnel"), dict) else {}
    servers: list[str] = []
    for raw in tunnel.get("servers") or []:
        parsed = parse_server(raw)
        if parsed is None:
            continue
        text = f"{parsed[0]}:{parsed[1]}"
        if text not in servers:
            servers.append(text)
    try:
        warm = int(tunnel.get("warm") or DEFAULT_WARM)
    except (TypeError, ValueError):
        warm = DEFAULT_WARM
    acme = body.get("acme") if isinstance(body.get("acme"), dict) else {}
    return {
        "core": core,
        "servers": servers[:MAX_SITES],
        "warm": min(MAX_WARM, max(1, warm)),
        "acme_path": str(acme.get("path") or "") or cert_manager.DEFAULT_ACME_PATH,
    }


def remote_url(core: str) -> str:
    name = remote_name(core)
    return f"https://{name}" if name else ""


def _parse_time(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _positive_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def is_cooldown_refusal(result: dict[str, Any]) -> bool:
    """A ``nestfi/access`` answer refusing a change of mode for now."""
    return not result.get("ok") and str(result.get("error") or "") == MODE_CHANGE_COOLDOWN


def cooldown_retry_at(result: dict[str, Any], now: datetime) -> datetime:
    """When a change refused with ``mode_change_cooldown`` may be made.

    The body's ``retry_at`` first, then ``Retry-After`` (the header, then
    the body's ``retryAfterSeconds``), else five minutes; never more than an
    hour ahead. A ``retry_at`` that is not after now is not believed."""
    latest = now + MODE_CHANGE_MAX_WAIT
    when = _parse_time(result.get("retry_at"))
    if when is not None and when > now:
        return min(when, latest)
    for key in ("retry_after", "retry_after_seconds"):
        seconds = _positive_seconds(result.get(key))
        if seconds is not None:
            return min(now + timedelta(seconds=seconds), latest)
    return now + MODE_CHANGE_DEFAULT_WAIT


def mode_change_from_answer(
    body: dict[str, Any], now: datetime
) -> tuple[datetime | None, int | None] | None:
    """``(next_change_at, cooldown_seconds)`` from a successful answer's
    ``mode_change``, or None when it has none (a Finest service without the
    wait). ``next_change_at`` is the earliest time backend-api takes a
    change to direct or proxy, null when it takes one now (no wait, never
    changed, or already past): None then and once it has passed, never more
    than an hour ahead. It is not always ``changed_at`` plus the wait, so
    nothing is worked out from those. ``cooldown_seconds`` None unless 1 to
    3600."""
    block = body.get("mode_change") if isinstance(body, dict) else None
    if not isinstance(block, dict):
        return None
    raw = block.get("cooldown_seconds")
    cooldown = (
        int(raw)
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 < raw <= MODE_CHANGE_MAX_WAIT.total_seconds()
        else None
    )
    when = _parse_time(block.get("next_change_at"))
    if when is not None:
        when = None if when <= now else min(when, now + MODE_CHANGE_MAX_WAIT)
    return when, cooldown


def _local_time(when: datetime) -> str:
    """A time of day in Home Assistant's time zone, as the owner reads it."""
    try:
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        return dt_util.as_local(when).strftime("%H:%M")
    except Exception:  # noqa: BLE001
        return when.strftime("%H:%M UTC")


def _url(value: Any) -> str:
    """A URL as Home Assistant's settings compare it (no surrounding space,
    no trailing slash)."""
    return str(value or "").strip().rstrip("/")


class RemoteSwitchError(Exception):
    """An installation's switch was refused by the Finest service and stays
    as it was: ``code`` and a sentence for the owner, and for ``cooldown``
    ``retry_at``, when the change may be made (ISO 8601 UTC)."""

    def __init__(self, code: str, message: str, *, retry_at: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_at = retry_at


NO_PUBLIC_ADDRESS = (
    "This home has no public internet address, so the app cannot reach it directly. "
    "Finest Remote stays on and remains the way the app reaches this home until it has one."
)
OFF_PENDING = "Off; Finest will be told as soon as it can be reached."
OFF_NOT_AVAILABLE = (
    "Finest cannot switch off its remote access for this home yet. Nothing was changed."
)

#: Why a choice cannot be made now (status ``remote_modes``).
REASON_NO_PUBLIC_ADDRESS = "no_public_address"
REASON_NOT_AVAILABLE = "not_available"
#: An own home without Finest Connect (the ``remote`` service), or before the
#: Finest service has said whether it has it.
REASON_NOT_INCLUDED = "not_included"
REASON_CHECKING = "checking"
#: The mode was changed a moment ago and the Finest service waits before the
#: next change (``mode_change.next_change_at``). Never Off.
REASON_COOLDOWN = "cooldown"
#: ``access_error`` and state: Finest Remote is chosen here and the check was
#: refused for the wait (Finest still holds the mode before it).
ACCESS_COOLDOWN = "cooldown"

#: The owner's choices as the owner reads them.
MODE_WORDS = {MODE_OFF: "Off", MODE_DIRECT: "Finest Direct", MODE_PROXY: "Finest Remote"}

#: Finest Direct on an own home, seen from inside the home: Finest cannot
#: test the port forward from here (hairpin NAT makes a test from the LAN
#: say nothing). Said while the Finest service has not checked it from
#: outside (``async_probe``): before the first check, when its check is
#: unavailable, and with a Finest server from before the check (404).
DIRECT_NOT_CHECKED = "Finest can't check this from here: open the app on mobile data to confirm."

#: Finest's outside check of Finest Direct (``POST /api/v1/nestfi/probe``):
#: at most this many in a sliding hour from this home, what one Finest server
#: allows, so the home never asks more often than any server would answer.
PROBES_PER_HOUR = 6
PROBE_WINDOW = 3600.0
#: Waited after a 429 that names no Retry-After.
PROBE_DEFAULT_WAIT = 600.0


class HomeAssistantUrlError(Exception):
    """``set_remote_tunnel_ha_url`` refused: ``code`` and a sentence for the owner."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RemoteTunnel:
    """Finest Remote's runtime for one home (``hass.data[DOMAIN]["remote_tunnel"]``)."""

    def __init__(
        self,
        hass,
        *,
        timing: Timing | None = None,
        outer_ssl=None,
        certificate: ProxyCertificate | None = None,
        installation_certificate: InstallationCertificate | None = None,
        direct_limits: DirectLimits | None = None,
    ) -> None:
        self.hass = hass
        self._enabled = False
        #: The core an installation's switch was turned on for (stored as
        #: ``installation_core``): the switch counts only for that core, so a
        #: state restored from another home, or a core replaced on the
        #: Installer tab, never switches an installation's name on its own.
        self._installation_core = ""
        self._proxy_core = ""
        self.servers: list[str] = []
        self.warm = DEFAULT_WARM
        self.acme_path = cert_manager.DEFAULT_ACME_PATH
        self.sites: dict[str, TunnelSite] = {}
        self.inner_ctx = None
        self.ctx_core = ""
        self._proxy_cert = certificate or ProxyCertificate(hass)
        self._installation_cert = installation_certificate or InstallationCertificate(hass)
        self._ctx_kind: str | None = None
        #: An installation whose switch-off the Finest service refused for
        #: want of a public address: {"reason": "no_public_address", "at": iso}.
        self.direct_refused: dict[str, str] | None = None
        #: An installation's addresses as last read for the card (WAN IPv4
        #: Finest stored, the relay's public address), see
        #: async_refresh_public_address.
        self._known_addresses: list[str] = []
        #: The owner's choice where three are offered ("" = never chosen),
        #: Off waiting for Finest's confirmation, and the mode before Off.
        self._mode = ""
        self._mode_pending: str | None = None
        self._mode_pending_since: str | None = None
        self._mode_before = ""
        #: A sentence for the card about the last change of mode (Off not
        #: confirmed yet, or Finest cannot do Off), else None.
        self.mode_message: str | None = None
        #: Refusals that disable a choice for REFUSAL_MEMORY: mode -> (reason, when).
        self._refused: dict[str, tuple[str, datetime]] = {}
        self._off_attempts = 0
        self._off_timer = None
        #: The Finest service's wait between changes of mode, from its last
        #: answer that spoke of it (``mode_change``, or a 429
        #: ``mode_change_cooldown``): when the next change may be made, and
        #: how long each change makes the next one wait. In memory only;
        #: never said by a Finest service without the wait.
        self._mode_change_known = False
        self._next_change_at: datetime | None = None
        self._cooldown_seconds: int | None = None
        self._cooldown_timer = None
        self.access_error: str | None = None
        self.access_message: str | None = None
        self.access_checked_at: str | None = None
        self.has_token = True
        #: Home Assistant's own external URL before the owner chose the Finest
        #: address for it ("" = it was not set); None = nothing remembered.
        self.previous_external_url: str | None = None
        self._timing = timing
        self._outer_ssl = outer_ssl
        self._lock = asyncio.Lock()
        self._started = False
        self._stopping = False
        self._unloaded = False
        self._unsubs: list = []
        self._stop_unsub = None
        self._cert_task: asyncio.Task | None = None
        self._cert_timer = None
        self._last_serving = False
        #: Finest Remote's settle (SERVING_SETTLE): whether a site was last
        #: seen connected, when the last one stopped counting (monotonic),
        #: and the timer that says "not served" once the settle is over.
        self.serving_settle = SERVING_SETTLE
        self._clock = time.monotonic
        self._links_seen = False
        self._links_lost_at: float | None = None
        self._settle_timer: asyncio.TimerHandle | None = None
        self._rng = random.Random()
        #: An own home's Finest Direct port (direct.py): the owner's port, the
        #: address it binds, the listener while it is open, why it could not
        #: be opened, and what Finest and this machine last said about it.
        self.direct_port = DIRECT_DEFAULT_PORT
        self.direct_bind = valid_bind(None)
        self.direct_limits = direct_limits or DirectLimits()
        self._listener: DirectListener | None = None
        self.listen_error: ListenError | None = None
        self.direct_wan_ip = ""
        self.lan_address = ""
        self.lowest_port = 1024
        self.self_check: dict[str, Any] | None = None
        self._last_check = 0.0
        #: Finest's last outside check of Finest Direct (own home or
        #: installation, ``async_probe``): reachable, stage, detail,
        #: checked_at, address, and ``at`` (monotonic); None = not checked.
        #: In memory only: after a restart it reads as not checked.
        self.reach: dict[str, Any] | None = None
        #: The last check was not made (this home's or Finest's limit): the
        #: result shown is the one before.
        self.reach_limited = False
        self._probe_times: list[float] = []
        self._probe_not_before = 0.0
        self._probing = False
        #: Chosen Finest Direct before the port could open (no certificate
        #: yet): check once it opens.
        self._probe_after_open = False

    # ------------------------------------------------------------------ setup

    async def async_setup(self) -> None:
        await self._async_load()
        hass = self.hass
        try:
            self.lowest_port = await hass.async_add_executor_job(lowest_port)
        except Exception:  # noqa: BLE001
            self.lowest_port = 1024
        self._unsubs.append(
            async_dispatcher_connect(hass, fservices.SIGNAL_CLOUD_SERVICES, self._on_services)
        )
        self._unsubs.append(async_track_time_interval(hass, self._on_poll, POLL_INTERVAL))
        self._unsubs.append(async_track_time_interval(hass, self._on_cert_check, CHECK_INTERVAL))
        self._unsubs.append(
            async_dispatcher_connect(
                hass, cert_manager.SIGNAL_CERTIFICATE_RENEWED, self._on_installation_renewed
            )
        )
        self._stop_unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_stop)
        self._unsubs.append(async_at_started(hass, self._on_started))

    async def async_unload(self) -> None:
        self._unloaded = True
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass
        self._unsubs.clear()
        if self._stop_unsub is not None:
            try:
                self._stop_unsub()
            except Exception:  # noqa: BLE001
                pass
            self._stop_unsub = None
        self._cancel_cert_timer()
        self._cancel_off_timer()
        self._cancel_cooldown_timer()
        self._cancel_settle_timer()
        await self._stop_sites(streams=True)
        await self._close_listener(streams=True)

    async def _async_load(self) -> None:
        store = fcfg.get_store(self.hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
        raw = await store.async_load()
        block = fcfg.get_global_entry(raw if isinstance(raw, dict) else {}).get(CONF_FINEST_PROXY)
        if not isinstance(block, dict):
            return
        self._enabled = block.get(CONF_PROXY_ENABLED) is True
        self._proxy_core = nestfi.normalize_core(block.get(CONF_PROXY_CORE))
        self._installation_core = nestfi.normalize_core(block.get(CONF_INSTALLATION_CORE))
        mode = block.get(CONF_REMOTE_MODE)
        self._mode = mode if mode in REMOTE_MODES else ""
        self._mode_pending = MODE_OFF if (
            self._mode == MODE_OFF and block.get(CONF_MODE_PENDING) == MODE_OFF
        ) else None
        since = block.get(CONF_MODE_PENDING_SINCE)
        self._mode_pending_since = since if self._mode_pending and isinstance(since, str) else None
        before = block.get(CONF_MODE_BEFORE)
        self._mode_before = before if before in (MODE_DIRECT, MODE_PROXY) else ""
        if self._mode_pending:
            self.mode_message = OFF_PENDING
        servers = []
        for raw_server in block.get("servers") or []:
            parsed = parse_server(raw_server)
            if parsed is not None:
                servers.append(f"{parsed[0]}:{parsed[1]}")
        self.servers = servers[:MAX_SITES]
        try:
            self.warm = min(MAX_WARM, max(1, int(block.get("warm") or DEFAULT_WARM)))
        except (TypeError, ValueError):
            self.warm = DEFAULT_WARM
        previous = block.get(CONF_PREVIOUS_EXTERNAL_URL)
        self.previous_external_url = _url(previous) if isinstance(previous, str) else None
        try:
            port = int(block.get(CONF_DIRECT_PORT) or DIRECT_DEFAULT_PORT)
        except (TypeError, ValueError):
            port = DIRECT_DEFAULT_PORT
        self.direct_port = port if 0 < port <= DIRECT_PORT_MAX else DIRECT_DEFAULT_PORT
        self.direct_bind = valid_bind(block.get(CONF_DIRECT_BIND))
        self.direct_wan_ip = nestfi.normalize_public_ipv4(block.get(CONF_DIRECT_WAN_IP)) or ""

    async def _async_save(self) -> None:
        block = {
            CONF_PROXY_ENABLED: self.enabled,
            # An installation's core is its access_core, never stored here.
            CONF_PROXY_CORE: self._proxy_core,
            "servers": list(self.servers),
            "warm": self.warm,
        }
        if self.previous_external_url is not None:
            block[CONF_PREVIOUS_EXTERNAL_URL] = self.previous_external_url
        if self._installation_core:
            block[CONF_INSTALLATION_CORE] = self._installation_core
        if self._mode:
            block[CONF_REMOTE_MODE] = self._mode
        if self._mode_pending:
            block[CONF_MODE_PENDING] = self._mode_pending
            block[CONF_MODE_PENDING_SINCE] = self._mode_pending_since or _now_iso()
        if self._mode_before:
            block[CONF_MODE_BEFORE] = self._mode_before
        if self.direct_port != DIRECT_DEFAULT_PORT:
            block[CONF_DIRECT_PORT] = self.direct_port
        if self.direct_bind != valid_bind(None):
            block[CONF_DIRECT_BIND] = self.direct_bind
        if self.direct_wan_ip:
            block[CONF_DIRECT_WAN_IP] = self.direct_wan_ip
        await fcfg.edit_global(
            self.hass, DOMAIN, lambda entry: entry.update({CONF_FINEST_PROXY: block})
        )

    # ---------------------------------------------------------------- queries

    @property
    def enabled(self) -> bool:
        """The owner's switch. On an installation only for the core it was
        switched on for (``installation_core``)."""
        if not self._enabled:
            return False
        if self.installation():
            return bool(self._installation_core) and self._installation_core == self.core
        return True

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)
        if self._enabled and self.installation():
            self._installation_core = self.core

    def own_home(self) -> bool:
        return not finstall.is_appliance(self.hass)

    def installation(self) -> bool:
        return finstall.is_appliance(self.hass)

    def entitled(self) -> bool | None:
        """Whether the Finest service lists ``remote`` for this home; None
        until it has answered once. An installation has it by contract (as
        backend-api's RemoteServiceGuard), whatever the list says."""
        if self.installation():
            return True
        if fservices.current(self.hass) is None:
            return None
        return fservices.has_service(self.hass, fservices.REMOTE)

    @property
    def core(self) -> str:
        """The core of the address: an own home's ``proxy_core``, an
        installation's own ``access_core`` (entry options, never changed here)."""
        if self.installation():
            return nestfi.normalize_core(
                nestfi.entry_options(self.hass).get(nestfi.CONF_ACCESS_CORE)
            )
        return self._proxy_core

    @core.setter
    def core(self, value: str) -> None:
        self._proxy_core = nestfi.normalize_core(value)

    @property
    def cert(self):
        """The certificate the inner TLS uses: an installation's own, or the
        ``e-`` one issued for an own home."""
        return self._installation_cert if self.installation() else self._proxy_cert

    def _cert_kind(self) -> str:
        return "installation" if self.installation() else "own"

    @property
    def address(self) -> str:
        return remote_url(self.core)

    def proxy_mode(self) -> bool:
        """An installation whose name leads to the tunnel: the owner's switch
        is on (and the Finest service took it, or it would be off)."""
        return self.installation() and self.enabled

    def own_direct(self) -> bool:
        """An own home whose owner chose Finest Direct: Home Assistant opens
        the Finest Direct port itself (direct.py)."""
        return self._mode == MODE_DIRECT and self.own_home()

    def finest_active(self) -> bool:
        """Finest provides this home's remote access through Finest's tunnel,
        or (own home) through the port opened here: the certificate is kept
        renewed and the Finest service asked every 15 minutes."""
        return self.enabled or self.own_direct()

    # The three choices (Off, Finest Direct, Finest Remote). Every home is
    # offered them: an installation since it chose between Direct and Through
    # Finest, an own home since Finest Direct opens a port of its own here.
    # This is the one condition to change if a kind of home must go back to
    # a switch.
    def modes_offered(self) -> bool:
        """Whether this home chooses among Off, Finest Direct and Finest Remote."""
        return True

    def remote_mode(self) -> str | None:
        """``off``, ``direct`` or ``proxy`` where the choice is offered, else
        None. On an installation Off counts, like the switch, only for the
        core it was chosen for; an installation that never chose is
        ``direct`` (or ``proxy`` if it was switched on before the choice
        existed). An own home that never chose is ``proxy`` while its old
        switch is on, else ``off``."""
        if not self.modes_offered():
            return None
        if self.own_home():
            if self._mode == MODE_DIRECT:
                return MODE_DIRECT
            return MODE_PROXY if self.enabled else MODE_OFF
        if self._mode == MODE_OFF and self._installation_core == self.core:
            return MODE_OFF
        return MODE_PROXY if self.enabled else MODE_DIRECT

    def remote_off(self) -> bool:
        """Off where the choice is offered: Finest provides no remote access."""
        return self.remote_mode() == MODE_OFF

    def _known_public_problem(self) -> str | None:
        stored = str(nestfi.entry_options(self.hass).get(nestfi.CONF_WAN_IP) or "").strip()
        return public_address_problem([a for a in [stored, *self._known_addresses] if a])

    def _recent_refusal(self, mode: str) -> str | None:
        refused = self._refused.get(mode)
        if refused is None:
            return None
        reason, when = refused
        if datetime.now(timezone.utc) - when > REFUSAL_MEMORY:
            self._refused.pop(mode, None)
            return None
        return reason

    def mode_reason(self, mode: str) -> str | None:
        """Why ``mode`` cannot be chosen now, or None. Off always can. Direct
        not without a public IPv4 (an installation's knowledge, or Finest's
        refusal in the last hour); proxy not after Finest said it is not
        available (503, in the last hour). An own home needs Finest Connect
        (``remote``) for either; ``checking`` until Finest has said."""
        if mode != MODE_OFF and self.own_home():
            entitled = self.entitled()
            if entitled is None:
                return REASON_CHECKING
            if entitled is not True:
                return REASON_NOT_INCLUDED
        if mode == MODE_DIRECT:
            if self.installation() and self._known_public_problem() is not None:
                return REASON_NO_PUBLIC_ADDRESS
            reason = self._recent_refusal(MODE_DIRECT)
        elif mode == MODE_PROXY:
            reason = self._recent_refusal(MODE_PROXY)
        else:
            return None
        if reason is None and mode != self.remote_mode() and self.next_change_at() is not None:
            # Changed a moment ago: the Finest service waits before the
            # next change. Asking for the mode it is in never waits.
            return REASON_COOLDOWN
        return reason

    def next_change_at(self) -> datetime | None:
        """When the Finest service takes the next change of mode, while it
        waits; None when it does not (or never said: an older Finest)."""
        when = self._next_change_at
        if when is not None and when <= datetime.now(timezone.utc):
            self._next_change_at = None
            return None
        return when

    def mode_change_status(self) -> dict[str, Any] | None:
        """``{next_change_at, cooldown_seconds}`` for the card, or None while
        the Finest service has never spoken of a wait between changes."""
        if not self._mode_change_known:
            return None
        when = self.next_change_at()
        return {
            "next_change_at": _iso_ceil(when) if when else None,
            "cooldown_seconds": self._cooldown_seconds,
        }

    def _note_mode_change(self, result: dict[str, Any]) -> None:
        """What a ``nestfi/access`` answer says about the wait between
        changes of mode: a successful answer's ``mode_change``, or a refusal
        that names it. The latest answer that says something is believed."""
        now = datetime.now(timezone.utc)
        if result.get("ok"):
            parsed = mode_change_from_answer(result, now)
            if parsed is None:
                return
            self._mode_change_known = True
            self._next_change_at, cooldown = parsed
            if cooldown is not None:
                self._cooldown_seconds = cooldown
            return
        if is_cooldown_refusal(result):
            self._mode_change_known = True
            self._next_change_at = cooldown_retry_at(result, now)

    def _cooldown_error(self, current: str | None) -> RemoteSwitchError:
        when = self.next_change_at() or (datetime.now(timezone.utc) + MODE_CHANGE_DEFAULT_WAIT)
        stays = MODE_WORDS.get(current or "", MODE_WORDS[MODE_DIRECT])
        return RemoteSwitchError(
            "cooldown",
            f"Remote access was changed a moment ago. You can change it again at "
            f"{_local_time(when)}. Remote access stays {stays}.",
            retry_at=_iso_ceil(when),
        )

    def mode_choices(self) -> dict[str, dict[str, Any]] | None:
        if not self.modes_offered():
            return None
        out = {}
        for mode in REMOTE_MODES:
            reason = self.mode_reason(mode)
            out[mode] = {"possible": reason is None, "reason": reason}
        return out

    def installation_remote_url(self) -> str:
        """The Finest address an installation normally has (``e-<core>``),
        from its options as the rest of the integration reads them."""
        try:
            from ..config_flow import nestfi_options_snapshot  # noqa: PLC0415

            url = _url(nestfi_options_snapshot(nestfi.entry_options(self.hass)).get("remote_url"))
        except Exception:  # noqa: BLE001
            url = ""
        return url or remote_url(self.core)

    def off_remote_url(self) -> dict[str, str]:
        """What the app is given as this home's remote address in Off mode,
        now or once Off is chosen: ``{"url", "source"}`` (``""``/``none``
        when Home Assistant has no address of its own)."""
        try:
            from ..ws_auth import _own_remote_url  # noqa: PLC0415

            external = self.ha_external_url()
            if not self.remote_off() and is_finest_remote_url(external):
                # Choosing Off puts back what it was before Finest set it.
                if self.installation():
                    external = self._external_before_finest()
                elif self.previous_external_url is not None and external == self.address:
                    external = self.previous_external_url
            url, source = _own_remote_url(self.hass, external)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: own remote address not readable", exc_info=True)
            url, source = "", "none"
        return {"url": url, "source": source}

    def public_address(self) -> dict[str, Any] | None:
        """An installation in direct mode that Finest can tell has no public
        IPv4: ``{"problem": "none"|"cgnat"|"private", "address": ...}``,
        for the card to suggest Finest Remote. None otherwise (Off is the
        owner's choice: nothing is suggested then)."""
        if not self.installation() or self.enabled or self.remote_off():
            return None
        stored = str(nestfi.entry_options(self.hass).get(nestfi.CONF_WAN_IP) or "").strip()
        addresses = [a for a in [stored, *self._known_addresses] if a]
        problem = public_address_problem(addresses)
        if problem is None:
            return None
        shown = next((a for a in addresses if a), "")
        return {"problem": problem, "address": shown}

    async def async_refresh_public_address(self) -> None:
        """Reads the relay's public address (the installer may have typed the
        router's) for ``public_address``. Local reads only."""
        if not self.installation():
            self._known_addresses = []
            return
        try:
            from .. import go2rtc_coturn as fwebrtc  # noqa: PLC0415

            settings = await fwebrtc.get_from_global(self.hass)
            external = str((settings or {}).get("external_ip") or "").strip()
        except Exception:  # noqa: BLE001
            external = ""
        self._known_addresses = [external] if external else []

    def ha_external_url(self) -> str:
        """Home Assistant's own external URL (Settings › System › Network), or ""."""
        return _url(getattr(self.hass.config, "external_url", None))

    def ha_external_url_matches(self) -> bool:
        address = self.address
        return bool(address) and self.ha_external_url() == address

    def certificate_valid(self) -> bool:
        days = self.cert.info.get("days_remaining")
        return (
            self.inner_ctx is not None
            and self._ctx_kind in (None, self._cert_kind())
            and self.ctx_core == self.core
            and isinstance(days, int)
            and days >= 0
        )

    @property
    def listening(self) -> bool:
        """An own home's Finest Direct port is open."""
        listener = self._listener
        return listener is not None and listener.listening

    @property
    def serving(self) -> bool:
        """The address works, so the app may be given it. Finest Remote:
        switched on, certificate present, and connected to at least one site
        (client.TunnelSite.connected: a link waiting, a phone carried, or a
        replacement being dialled), or it was within the last
        SERVING_SETTLE seconds and some site is still trying. An own home's
        Finest Direct: certificate present and the port open here (whether
        the router forwards to it cannot be seen from inside; the app tries
        the address before it takes it)."""
        if self._unloaded or not self.core or not self.finest_active():
            return self._links_forget()
        if self.entitled() is not True:
            return self._links_forget()
        if not self.certificate_valid():
            return self._links_forget()
        if self.own_direct():
            return self.listening
        return self._links_up()

    def _links_forget(self) -> bool:
        """Not served, at once: no settle is owed to what came before."""
        self._links_seen = False
        self._links_lost_at = None
        return False

    def _links_up(self) -> bool:
        """Finest Remote's sites, with the settle: a moment with no site
        connected (links all taken by phones, a redial) is not "not served"
        until it has lasted SERVING_SETTLE seconds."""
        sites = list(self.sites.values())
        if any(site.connected for site in sites):
            self._links_seen = True
            self._links_lost_at = None
            return True
        if not any(site.trying for site in sites):
            # No site left, or every one refused this home: nothing to wait for.
            return self._links_forget()
        now = self._clock()
        if self._links_seen:
            self._links_seen = False
            self._links_lost_at = now
        lost = self._links_lost_at
        return lost is not None and now - lost < self.serving_settle

    def _certificate_phase(self) -> str:
        if self.cert.budget_retry_at() is not None:
            return "waiting_for_certificate"
        if self.cert.acme_missing:
            return "certificate_unavailable"
        if int(self.cert.state.get("failures") or 0):
            return "certificate_failed"
        return "issuing_certificate"

    def phase(self) -> str:
        if not self.finest_active():
            return "off"
        if self.entitled() is not True:
            return "not_included"
        if not self._started:
            return "starting"
        if not self.has_token:
            return "not_connected"
        if self.access_error == ACCESS_COOLDOWN and not self.own_direct():
            # Chosen here, but Finest still holds the mode before it and
            # waits before changing it: the address works again once it has.
            return ACCESS_COOLDOWN
        if self.own_direct():
            if not self.core:
                return self.access_error or "starting"
            if not self.certificate_valid():
                return self._certificate_phase()
            if self.listen_error is not None and not self.listening:
                return self.listen_error.code
            return "listening" if self.serving else "starting"
        if not self.core or not self.servers:
            return self.access_error or "starting"
        if not self.certificate_valid():
            return self._certificate_phase()
        if self.serving:
            return "connected"
        return "connecting"

    def direct_status(self) -> dict[str, Any] | None:
        """An own home's Finest Direct port, for the card; None on an
        installation (its add-on answers on 443)."""
        if not self.own_home():
            return None
        error = self.listen_error if not self.listening else None
        listener = self._listener
        ha_port = self._home_assistant_port()
        reach = self.reachability_status() if self.own_direct() else None
        return {
            "port": self.direct_port,
            "default_port": DIRECT_DEFAULT_PORT,
            "port_min": self.lowest_port,
            "port_max": DIRECT_PORT_MAX,
            "home_assistant_port": ha_port,
            "bind": self.direct_bind,
            "listening": self.listening,
            "lan_address": self.lan_address or None,
            "public_address": self.direct_wan_ip or None,
            "error": error.code if error else None,
            "error_message": error.message if error else None,
            "error_port": error.port if error else None,
            # Whether the internet reaches the port: Finest's outside check
            # (async_probe), or not known.
            "reachable": reach["reachable"] if reach else None,
            "reachability": reach["code"] if reach else "not_checked",
            "reachability_checked_at": reach["checked_at"] if reach else None,
            "reachability_message": (
                DIRECT_NOT_CHECKED if not reach or reach["code"] == "not_checked" else None
            ),
            "self_check": dict(self.self_check) if self.self_check and self.own_direct() else None,
            "connections": listener.connections if listener is not None else 0,
            "refused": listener.refused if listener is not None else 0,
            "limits": {
                "connections": self.direct_limits.connections,
                "per_source": self.direct_limits.per_source,
                "handshakes": self.direct_limits.handshakes,
                "handshakes_per_source": self.direct_limits.handshakes_per_source,
                "handshake_timeout": self.direct_limits.handshake_timeout,
            },
        }

    def _home_assistant_port(self) -> int | None:
        http = getattr(self.hass, "http", None)
        port = getattr(http, "server_port", None)
        if not isinstance(port, int):
            api = getattr(self.hass.config, "api", None)
            port = getattr(api, "port", None)
        return port if isinstance(port, int) else None

    def status(self) -> dict[str, Any]:
        cert = self.cert.status()
        sites = []
        for server in self.servers:
            site = self.sites.get(server)
            if site is not None:
                sites.append(site.status())
            else:
                sites.append(
                    {
                        "server": server,
                        "state": "stopped",
                        "ready": 0,
                        "streams": 0,
                        "retry_at": None,
                        "connected_since": None,
                        "last_error": None,
                        "last_reason": None,
                    }
                )
        installation = self.installation()
        mode = self.remote_mode()
        choices = self.mode_choices()
        return {
            "installation": installation,
            # An installation's remote mode: what its name leads to (or off).
            "mode": mode if installation else None,
            # The three choices (modes_offered); None where only the switch is.
            "remote_mode": mode,
            "remote_mode_pending": self._mode_pending if mode == MODE_OFF else None,
            "remote_mode_pending_since": self._mode_pending_since if mode == MODE_OFF and self._mode_pending else None,
            "remote_mode_message": self.mode_message if choices is not None else None,
            "remote_modes": choices,
            "direct_possible": choices[MODE_DIRECT]["possible"] if choices else None,
            "direct_reason": choices[MODE_DIRECT]["reason"] if choices else None,
            "proxy_possible": choices[MODE_PROXY]["possible"] if choices else None,
            "proxy_reason": choices[MODE_PROXY]["reason"] if choices else None,
            # The address the app uses in Off mode (the owner's own, or none).
            "off_remote_url": self.off_remote_url() if choices is not None else None,
            # The Finest service's wait between changes of mode; None from
            # a Finest service without it.
            "mode_change": self.mode_change_status() if choices is not None else None,
            "enabled": self.enabled,
            "entitled": self.entitled(),
            "state": self.phase(),
            "serving": self.serving,
            "address": self.address,
            "sites": sites,
            "certificate": {
                "present": cert["present"],
                "not_after": cert["not_after"],
                "days_remaining": cert["days_remaining"],
                "last_error": cert["last_error"],
            },
            "budget_retry_at": cert["budget_retry_at"],
            "access_error": self.access_error,
            "access_message": self.access_message,
            "ha_external_url": self.ha_external_url(),
            "ha_external_url_matches": self.ha_external_url_matches(),
            "ha_previous_external_url": self.previous_external_url,
            "direct_refused": dict(self.direct_refused)
            if self.direct_refused and installation and mode != MODE_DIRECT
            else None,
            "public_address": self.public_address(),
            # Live camera video away from home needs the relay's public
            # address, which only Direct has.
            "relay_away": (mode == MODE_DIRECT) if installation else None,
            # An own home's Finest Direct port (None on an installation).
            "direct": self.direct_status(),
            # Finest's outside check of Finest Direct, every home; None in
            # Off and Finest Remote.
            "reachability": self.reachability_status(),
        }

    def reachability_status(self) -> dict[str, Any] | None:
        """Whether Finest reached this home's Finest Direct address from the
        internet (``async_probe``): ``code`` is ``not_checked`` or the Finest
        service's detail (``ok``, ``timeout``, ``refused``, ``reset``,
        ``no_route``, ``tls_alert``, ``wrong_certificate``,
        ``expired_certificate``, ``untrusted_certificate``), ``stage`` its
        stage, ``age_seconds`` how long ago, ``limited`` true when the last
        check could not be made and this is the one before. None outside
        Finest Direct."""
        if self.remote_mode() != MODE_DIRECT:
            return None
        reach = self.reach
        if reach is None:
            return {
                "reachable": None, "code": "not_checked", "stage": None, "checked_at": None,
                "address": None, "age_seconds": None, "limited": False,
            }
        return {
            "reachable": reach["reachable"],
            "code": reach["detail"],
            "stage": reach["stage"],
            "checked_at": reach["checked_at"] or None,
            "address": reach["address"] or None,
            "age_seconds": max(0, int(time.monotonic() - reach["at"])),
            "limited": self.reach_limited,
        }

    # ---------------------------------------------------------------- actions

    async def async_set_enabled(self, enabled: bool) -> None:
        """The owner's switch, as panels before the three choices sent it.
        Where the three choices are offered, on is Finest Remote and off is
        Finest Direct on an installation, Off on an own home
        (``async_set_mode``)."""
        if self.modes_offered():
            off = MODE_DIRECT if self.installation() else MODE_OFF
            await self.async_set_mode(MODE_PROXY if enabled else off)
            return
        async with self._lock:
            if self.enabled != enabled:
                self.enabled = enabled
                await self._async_save()
                _LOGGER.info(
                    "Finest Remote switched %s by the owner", "on" if enabled else "off"
                )
            if not enabled:
                self._cancel_cert_timer()
                self.cert.clear_repairs()  # nothing renews while it is off
                await self._stop_sites(streams=True)
                self._log_serving()
                try:
                    await self._restore_ha_url_on_switch_off()
                except Exception:  # noqa: BLE001 - switching off never fails on this
                    _LOGGER.exception(
                        "Finest Remote: could not put Home Assistant's remote URL back"
                    )
                return
        await self.async_reconcile(poll=True)

    async def async_set_mode(self, mode: str) -> None:
        """The owner's choice: ``off``, ``direct`` or ``proxy``. Raises
        RemoteSwitchError, the mode as it was, when it is refused.

        Where the choices are not offered (own homes for now), ``proxy`` is
        the switch on and ``off`` the switch off; ``direct`` is refused."""
        if mode not in REMOTE_MODES:
            raise RemoteSwitchError("invalid_mode", "Unknown remote access choice.")
        if not self.modes_offered():
            if mode == MODE_DIRECT:
                raise RemoteSwitchError(
                    "invalid_mode",
                    "This home's remote access is its own; Finest only offers Finest Remote here.",
                )
            await self.async_set_enabled(mode == MODE_PROXY)
            return
        if self.own_home():
            await self._own_set_mode(mode)
            return
        if mode == MODE_OFF:
            await self._choose_off()
            return
        await self._installation_switch(mode == MODE_PROXY)

    # ------------------------------------------------------------------- Off
    #
    # Off is the owner's word that Finest provides no remote access for this
    # home. It always takes effect here at once: the links stop, so nothing
    # reaches the home through Finest from that moment, the app is answered
    # the home's own remote address (Home Assistant's, never the Finest one,
    # ws_auth._resolve_qr_urls), and Home Assistant's external URL stops
    # being the Finest address. Finest is asked for ``mode=off`` at once and,
    # until it confirms, again after 1, 2, 4 … minutes (at most every 15),
    # so its DNS for the e- name goes too. An older Finest that does not know
    # Off (it ignores the mode, or answers 400 ``invalid_mode``) means Off is
    # not available yet: nothing changes, or, found out while waiting, the
    # home goes back to the mode it had and says so.

    def _off_verdict(self, result: dict[str, Any]) -> str:
        """``confirmed``, ``unsupported`` (an older Finest) or ``pending``."""
        if result.get("ok"):
            return "confirmed" if result.get("mode") == MODE_OFF else "unsupported"
        code = str(result.get("error") or "")
        if code == "invalid_mode" or (result.get("status") == 400 and "mode" in code):
            return "unsupported"
        return "pending"

    async def _choose_off(self) -> None:
        async with self._lock:
            current = self.remote_mode()
            if current == MODE_OFF and not self._mode_pending:
                return
            result = await self._fetch_access(MODE_OFF)
            verdict = self._off_verdict(result)
            if verdict == "unsupported":
                if current == MODE_OFF:
                    revert = await self._revert_off_locked()
                else:
                    revert = None
                _LOGGER.warning("Finest Remote: Finest does not offer Off yet; nothing changed")
                if revert is None:
                    raise RemoteSwitchError("off_unknown_to_finest", OFF_NOT_AVAILABLE)
            else:
                was_proxy = current == MODE_PROXY
                if current != MODE_OFF:
                    self._mode_before = current or MODE_DIRECT
                self._mode = MODE_OFF
                self._enabled = False
                self._installation_core = self.core
                self.direct_refused = None
                if verdict == "confirmed":
                    self._mode_pending = None
                    self._mode_pending_since = None
                    self.mode_message = None
                    self._off_attempts = 0
                    self._cancel_off_timer()
                else:
                    if not self._mode_pending:
                        self._mode_pending_since = _now_iso()
                    self._mode_pending = MODE_OFF
                    self.mode_message = OFF_PENDING
                await self._async_save()
                _LOGGER.info(
                    "Finest Remote: the owner chose Off%s",
                    "" if verdict == "confirmed" else "; Finest is told once it can be reached",
                )
                if was_proxy or self.sites:
                    self._cancel_cert_timer()
                    await self._stop_sites(streams=True)
                    self._log_serving()
                await self._ha_url_for_off()
                if verdict == "pending":
                    self._schedule_off_retry()
                return
        if revert:
            await self._after_revert(revert)
            raise RemoteSwitchError("off_unknown_to_finest", self.mode_message or OFF_NOT_AVAILABLE)

    async def _revert_off_locked(self) -> str:
        """An older Finest found while Off waited: back to the mode before."""
        before = self._mode_before if self._mode_before in (MODE_DIRECT, MODE_PROXY) else MODE_DIRECT
        self._mode = before
        self._mode_pending = None
        self._mode_pending_since = None
        self._mode_before = ""
        self._off_attempts = 0
        self._cancel_off_timer()
        self._enabled = before == MODE_PROXY
        if self._enabled:
            self._installation_core = self.core
        words = MODE_WORDS[before]
        self.mode_message = (
            "Finest cannot switch off its remote access for this home yet, so it is "
            f"back on {words}."
        )
        await self._async_save()
        return before

    async def _after_revert(self, before: str) -> None:
        await self._ha_url_after_off()
        if before == MODE_PROXY:
            await self.async_reconcile(poll=True)

    def _schedule_off_retry(self) -> None:
        self._cancel_off_timer()
        if self._unloaded:
            return
        delay = min(POLL_INTERVAL.total_seconds(), OFF_RETRY_FIRST * (2 ** min(self._off_attempts, 10)))
        self._off_attempts += 1

        @callback
        def _due(_now) -> None:
            self._off_timer = None
            if self._mode_pending == MODE_OFF and not self._unloaded:
                self.hass.async_create_background_task(self.async_confirm_off(), "finest remote off")

        self._off_timer = async_call_later(self.hass, delay + self._rng.uniform(0, 10), _due)

    def _schedule_cooldown_poll(self) -> None:
        """Asks the Finest service again once its wait between changes of
        mode is over (``retry_at`` as bounded, plus a few seconds), once,
        instead of at the next 15-minute check."""
        self._cancel_cooldown_timer()
        when = self.next_change_at()
        if self._unloaded or when is None:
            return
        delay = max(1.0, (when - datetime.now(timezone.utc)).total_seconds())

        @callback
        def _due(_now) -> None:
            self._cooldown_timer = None
            if self.finest_active() and not self._unloaded:
                self._spawn(poll=True)

        self._cooldown_timer = async_call_later(self.hass, delay + self._rng.uniform(1, 5), _due)

    def _cancel_cooldown_timer(self) -> None:
        if self._cooldown_timer is not None:
            self._cooldown_timer()
            self._cooldown_timer = None

    def _cancel_off_timer(self) -> None:
        if self._off_timer is not None:
            self._off_timer()
            self._off_timer = None

    async def async_confirm_off(self) -> None:
        """Asks Finest again for Off while it has not confirmed it."""
        revert = None
        async with self._lock:
            if self._mode_pending != MODE_OFF or not self.remote_off() or self._unloaded:
                return
            result = await self._fetch_access(MODE_OFF)
            own = self.own_home()
            verdict = self._own_off_verdict(result) if own else self._off_verdict(result)
            if own and verdict == "unsupported":
                # Nothing to go back to: Off is the own home's switch off.
                verdict = "confirmed"
            if verdict == "confirmed":
                self._mode_pending = None
                self._mode_pending_since = None
                self.mode_message = None
                self._off_attempts = 0
                await self._async_save()
                _LOGGER.info("Finest Remote: Finest confirmed Off")
                return
            if verdict == "unsupported":
                revert = await self._revert_off_locked()
                _LOGGER.warning("Finest Remote: Finest does not offer Off yet; back on %s", revert)
            else:
                self._schedule_off_retry()
                return
        await self._after_revert(revert)

    # ----------------------------------- Home Assistant's external URL and Off
    #
    # On an installation Finest sets Home Assistant's external URL to the e-
    # address (ws_nestfi.async_apply_nestfi_access, the "Changes to Home
    # Assistant" record ``core_urls`` remembers what it was before). Off: if
    # it still is a Finest address, it gets back what it was before Finest
    # set it, or is cleared; an address the owner set stays. Direct or
    # Finest Remote again: the Finest address, the owner's value remembered
    # in that record so the next Off puts it back.

    def _core_urls_record(self) -> dict[str, Any]:
        try:
            from .. import ha_changes  # noqa: PLC0415

            record = ha_changes.changes(self.hass).get(ha_changes.CHANGE_CORE_URLS)
        except Exception:  # noqa: BLE001
            return {}
        return dict(record) if isinstance(record, dict) else {}

    def _external_before_finest(self) -> str:
        previous = _url(self._core_urls_record().get("previous_external_url"))
        return "" if is_finest_remote_url(previous) else previous

    async def _ha_url_for_off(self) -> None:
        current = self.ha_external_url()
        if not is_finest_remote_url(current):
            return  # the owner's own address (or none) stays
        target = self._external_before_finest()
        try:
            await self.hass.config.async_update(external_url=target or None)
        except Exception:  # noqa: BLE001 - Off never fails on this
            _LOGGER.exception("Finest Remote: Home Assistant did not take its remote URL back")
            return
        try:
            from .. import ha_changes  # noqa: PLC0415

            ha_changes.log_entry(
                self.hass,
                "Remote access from Finest is off, so Finest put Home Assistant's remote URL "
                f"back to {target or '(none)'}; it was the Finest address {current}",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: could not log the change", exc_info=True)

    async def _ha_url_after_off(self) -> None:
        address = self.installation_remote_url()
        current = self.ha_external_url()
        if not address or current == address:
            return
        try:
            await self.hass.config.async_update(external_url=address)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest Remote: Home Assistant did not take the Finest address")
            return
        try:
            from .. import ha_changes  # noqa: PLC0415

            record = self._core_urls_record()
            internal = _url(getattr(self.hass.config, "internal_url", None))
            await ha_changes.async_record_change(
                self.hass,
                ha_changes.CHANGE_CORE_URLS,
                {
                    "internal_url": record.get("internal_url", internal),
                    "external_url": address,
                    "previous_internal_url": record.get("previous_internal_url", internal),
                    "previous_external_url": current,
                },
            )
            ha_changes.log_entry(
                self.hass,
                f"Remote access from Finest is on again, so Finest set Home Assistant's remote URL "
                f"to {address} (was {current or '(none)'}, which comes back if it is switched off)",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: could not record the change", exc_info=True)

    async def _installation_switch(self, enabled: bool) -> None:
        """Choosing Finest Direct or Finest Remote is choosing what the name leads to.

        Finest Remote: ``?mode=proxy``; only an answer in proxy mode takes it
        (503 ``remote_not_available``, 429 and failures leave the mode as it
        was). Direct: ``?mode=direct``; only an answer that is neither proxy
        nor off takes it. Refused for want of a public IPv4 (400
        ``invalid_wan_ip``), the Finest service keeps the mode it had, so
        nothing changes here either and ``direct_refused`` says why. The mode
        always says what the name leads to, as far as this home knows. Out of
        Off, Home Assistant's external URL is the Finest address again."""
        leaving_off = False
        changed_to_proxy = False
        changed_to_direct = False
        async with self._lock:
            current = self.remote_mode()
            target = MODE_PROXY if enabled else MODE_DIRECT
            if current == target:
                pass
            elif enabled:
                result = await self._fetch_access(MODE_PROXY)
                if not result.get("ok"):
                    raise self._refusal(result, target=MODE_PROXY, current=current)
                parsed = parse_access(result)
                if parsed is None:
                    raise RemoteSwitchError(
                        "unexpected_answer",
                        "Finest did not answer with a Finest Remote address. Nothing was changed.",
                    )
                if parsed["core"] != self.core:
                    _LOGGER.error(
                        "Finest Remote: Finest answered with another core than this "
                        "installation's; not switched on"
                    )
                    raise RemoteSwitchError(
                        "core_changed",
                        "Finest answered with another address than this home's. Check the "
                        "remote access on the Installer tab first.",
                    )
                self._take_access(parsed)
                leaving_off = current == MODE_OFF
                self._chosen(MODE_PROXY)
                self.enabled = True
                await self._async_save()
                changed_to_proxy = True
                _LOGGER.info("Finest Remote switched on by the owner (proxy mode)")
            else:
                result = await self._fetch_access(MODE_DIRECT)
                if not result.get("ok") or result.get("mode") in (MODE_PROXY, MODE_OFF):
                    raise self._refusal(result, target=MODE_DIRECT, current=current)
                leaving_off = current == MODE_OFF
                self._chosen(MODE_DIRECT)
                self.enabled = False
                await self._async_save()
                self._remember_wan_ip(result)
                _LOGGER.info("Finest Remote switched off by the owner (direct mode)")
                self._cancel_cert_timer()
                await self._stop_sites(streams=True)
                self._log_serving()
                changed_to_direct = True
        if leaving_off:
            await self._ha_url_after_off()
        if changed_to_proxy:
            await self.async_reconcile()
        if changed_to_direct:
            # The add-on answers on 443: can the internet reach it?
            await self.async_probe()

    def _chosen(self, mode: str) -> None:
        """A mode Finest took: no Off waiting, no refusal remembered for it."""
        self._mode = mode
        self._mode_pending = None
        self._mode_pending_since = None
        self._mode_before = ""
        self._off_attempts = 0
        self._cancel_off_timer()
        self._cancel_cooldown_timer()
        self.mode_message = None
        self.direct_refused = None
        self._refused.pop(mode, None)
        self._clear_reach()

    def _refusal(self, result: dict[str, Any], *, target: str, current: str | None) -> RemoteSwitchError:
        status = result.get("status")
        code = str(result.get("error") or "")
        stays = f"Remote access stays {MODE_WORDS.get(current or '', MODE_WORDS[MODE_DIRECT])}."
        if result.get("ok"):
            return RemoteSwitchError(
                "refused", f"Finest kept this home's address as it was. {stays}"
            )
        if is_cooldown_refusal(result):
            # Changed a moment ago: Finest changed nothing and takes the next
            # change at retry_at (_note_mode_change, bounded). Not a refusal
            # to remember: the choice comes back by itself.
            _LOGGER.info(
                "Remote access from Finest: Finest waits before the next change of mode; "
                "%s refused for now", MODE_WORDS.get(target, target),
            )
            return self._cooldown_error(current)
        if target == MODE_DIRECT and (code == "invalid_wan_ip" or (status == 400 and "wan" in code)):
            self.direct_refused = {"reason": "no_public_address", "at": _now_iso()}
            self._refused[MODE_DIRECT] = (REASON_NO_PUBLIC_ADDRESS, datetime.now(timezone.utc))
            _LOGGER.warning(
                "Finest Remote: this home has no public IPv4, so it cannot be reached directly"
            )
            return RemoteSwitchError(
                "no_public_address",
                NO_PUBLIC_ADDRESS if current == MODE_PROXY else (
                    "This home has no public internet address, so the app cannot reach it "
                    f"directly. {stays}"
                ),
            )
        if status == 403 and self.own_home():
            return RemoteSwitchError(
                "not_included",
                f"Finest Direct and Finest Remote are part of Finest Connect, which this home "
                f"does not have. {stays}",
            )
        if target == MODE_DIRECT and code == "direct_not_available" and self.own_home():
            # A Finest service from before Finest Direct on own homes.
            self._refused[MODE_DIRECT] = (REASON_NOT_AVAILABLE, datetime.now(timezone.utc))
            return RemoteSwitchError(
                "not_available", f"Finest Direct is not available for this home yet. {stays}"
            )
        if status == 429:
            return RemoteSwitchError(
                "try_later",
                f"Finest has changed this home's address too often in the last hour. {stays} "
                "Try again in an hour.",
            )
        if status == 503 or code == "remote_not_available":
            if target == MODE_PROXY:
                self._refused[MODE_PROXY] = (REASON_NOT_AVAILABLE, datetime.now(timezone.utc))
            return RemoteSwitchError(
                "not_available",
                f"{MODE_WORDS[target] if self.own_home() else 'Finest Remote'} is not available yet. {stays}",
            )
        if status == 401 or (status is None and "not connected" in str(result.get("message") or "")):
            return RemoteSwitchError(
                "not_connected", f"This home is not connected to Finest yet. {stays}"
            )
        if status is None:
            return RemoteSwitchError(
                "unreachable", f"Finest could not be reached. {stays} Try again later."
            )
        detail = str(result.get("message") or "") or f"HTTP {status}"
        return RemoteSwitchError("refused", f"Finest did not accept the change ({detail}). {stays}")

    def _remember_wan_ip(self, result: dict[str, Any]) -> None:
        """Back in direct mode the Finest service names the public address
        its records point at; keep it where provisioning does, for the relay."""
        wan = nestfi.normalize_public_ipv4(result.get("wan_ip"))
        if not wan:
            return
        try:
            from ..ws_auth import _update_options_fields  # noqa: PLC0415

            if nestfi.entry_options(self.hass).get(nestfi.CONF_WAN_IP) != wan:
                _update_options_fields(self.hass, {nestfi.CONF_WAN_IP: wan})
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: could not store the public address", exc_info=True)

    # --------------------------------------------------- an own home's choice
    #
    # Off: Finest provides no remote access; the owner's own (Home Assistant
    # Link, their own domain, Tailscale) is what the app is answered, as on
    # every own home before. It takes effect here at once (links stopped,
    # port closed, Home Assistant's external URL back to the owner's) and is
    # told to Finest (``?mode=off``) so the e- name stops resolving; until
    # Finest confirms it is asked again after 1, 2, 4 … minutes. A Finest
    # that does not know Off, or a home without Finest Connect, is not asked
    # again: nothing reaches the home through Finest either way.
    #
    # Finest Direct: ``?mode=direct`` first; only an answer in direct mode
    # takes it (the Finest service points e- at the home's public address,
    # 400 ``invalid_wan_ip`` without one). Then the links stop and the port
    # opens here once the certificate is there. Finest Remote from Finest
    # Direct likewise asks first (``?mode=proxy``), so a refusal never leaves
    # the name pointing at a closed port; from Off it starts at once, as the
    # switch always did, and the 15-minute check asks for proxy mode until
    # Finest answers. The certificate is the same in every mode: a change
    # never issues one.

    async def _own_set_mode(self, mode: str) -> None:
        after = None
        access = None
        async with self._lock:
            current = self.remote_mode()
            if mode == current and not (mode == MODE_OFF and self._mode_pending):
                return
            if mode == MODE_OFF:
                await self._own_off_locked(current)
                return
            if mode == MODE_DIRECT:
                await self._own_direct_locked(current)
                after = "reconcile"
            elif current == MODE_DIRECT:
                await self._own_proxy_from_direct_locked(current)
                after = "reconcile"
            else:
                # From Off it starts at once, as the switch always did. The
                # first ask for proxy mode is made here, before anything
                # changes, so a Finest that waits between changes of mode
                # refuses it cleanly; any other answer is the first check's
                # (_poll_access), and the tunnel starts as before.
                if (
                    self._started and not self._stopping and self.entitled() is True
                    and all(await self._credentials())
                ):
                    access = await self._fetch_access(MODE_PROXY)
                    if is_cooldown_refusal(access):
                        raise self._refusal(access, target=MODE_PROXY, current=current)
                self._chosen(MODE_PROXY)
                self.enabled = True
                await self._async_save()
                _LOGGER.info("Finest Remote chosen by the owner")
                after = "poll"
        if after == "poll":
            await self.async_reconcile(poll=True, access=access)
        elif after:
            await self.async_reconcile()
            if self.own_direct():
                await self.async_self_check()
                # Can the internet reach the port? Now if it is open, else
                # once it opens (the certificate is still on its way).
                if self.listening:
                    await self.async_probe()
                else:
                    self._probe_after_open = True

    async def _own_off_locked(self, current: str | None) -> None:
        verdict = "skipped"
        if self.entitled() is True and self.core:
            result = await self._fetch_access(MODE_OFF)
            verdict = self._own_off_verdict(result)
        self._mode = MODE_OFF
        self._enabled = False
        if verdict == "pending":
            if not self._mode_pending:
                self._mode_pending_since = _now_iso()
            self._mode_pending = MODE_OFF
            self.mode_message = OFF_PENDING
        else:
            self._mode_pending = None
            self._mode_pending_since = None
            self.mode_message = None
            self._off_attempts = 0
            self._cancel_off_timer()
        await self._async_save()
        _LOGGER.info(
            "Remote access from Finest: the owner chose Off%s",
            {
                "pending": "; Finest is told once it can be reached",
                "unsupported": "; this Finest server does not know Off, nothing reaches the home through it",
            }.get(verdict, ""),
        )
        self._cancel_cert_timer()
        self.cert.clear_repairs()  # nothing renews while it is off
        await self._stop_sites(streams=True)
        await self._close_listener(streams=True)
        self.self_check = None
        self._clear_reach()
        self._probe_after_open = False
        self._log_serving()
        try:
            await self._restore_ha_url_on_switch_off()
        except Exception:  # noqa: BLE001 - Off never fails on this
            _LOGGER.exception("Finest Remote: could not put Home Assistant's remote URL back")
        if verdict == "pending":
            self._schedule_off_retry()

    def _own_off_verdict(self, result: dict[str, Any]) -> str:
        """``confirmed``, ``unsupported`` (a Finest that does not know Off, or
        a home it no longer serves: nothing to tell) or ``pending``."""
        if not result.get("ok") and result.get("status") == 403:
            return "unsupported"
        return self._off_verdict(result)

    async def _own_direct_locked(self, current: str | None) -> None:
        result = await self._fetch_access(MODE_DIRECT)
        if not result.get("ok"):
            raise self._refusal(result, target=MODE_DIRECT, current=current)
        if result.get("mode") != MODE_DIRECT:
            # A Finest service that ignores the mode for an own home.
            self._refused[MODE_DIRECT] = (REASON_NOT_AVAILABLE, datetime.now(timezone.utc))
            raise RemoteSwitchError(
                "not_available",
                f"Finest Direct is not available for this home yet. Remote access stays "
                f"{MODE_WORDS.get(current or '', 'Off')}.",
            )
        if not nestfi.normalize_core(result.get("core")):
            raise RemoteSwitchError(
                "unexpected_answer",
                "Finest did not answer with an address for this home. Nothing was changed.",
            )
        self._take_direct(result)
        self._chosen(MODE_DIRECT)
        self._enabled = False
        await self._async_save()
        _LOGGER.info("Finest Direct chosen by the owner")
        await self._stop_sites(streams=True)

    async def _own_proxy_from_direct_locked(self, current: str | None) -> None:
        result = await self._fetch_access(MODE_PROXY)
        if not result.get("ok"):
            raise self._refusal(result, target=MODE_PROXY, current=current)
        parsed = parse_access(result)
        if parsed is None:
            raise RemoteSwitchError(
                "unexpected_answer",
                "Finest did not answer with a Finest Remote address. Remote access stays "
                "Finest Direct.",
            )
        self._take_own_proxy(parsed)
        self._chosen(MODE_PROXY)
        self.enabled = True
        await self._async_save()
        _LOGGER.info("Finest Remote chosen by the owner (was Finest Direct)")
        await self._close_listener(streams=True)
        self.self_check = None

    def _take_direct(self, result: dict[str, Any]) -> bool:
        """Takes an own home's direct-mode answer: the core (a new one means
        a new certificate, as in proxy mode), the ACME path and the public
        address Finest points the name at. True when something changed."""
        core = nestfi.normalize_core(result.get("core"))
        changed = False
        if core and core != self.core:
            if self.core:
                _LOGGER.warning(
                    "Finest Direct: this home's remote address changed; a new certificate "
                    "is requested for it"
                )
            self.core = core
            changed = True
        acme = result.get("acme") if isinstance(result.get("acme"), dict) else {}
        self.acme_path = str(acme.get("path") or "") or cert_manager.DEFAULT_ACME_PATH
        wan = nestfi.normalize_public_ipv4(result.get("wan_ip"))
        if wan and wan != self.direct_wan_ip:
            self.direct_wan_ip = wan
            changed = True
            # A check of the old address says nothing about the new one.
            self._clear_reach()
        self.access_error = None
        self.access_message = None
        self.access_checked_at = _now_iso()
        return changed

    def _take_own_proxy(self, parsed: dict[str, Any]) -> bool:
        changed = (
            parsed["core"] != self.core
            or parsed["servers"] != self.servers
            or parsed["warm"] != self.warm
        )
        if parsed["core"] != self.core and self.core:
            _LOGGER.warning(
                "Finest Remote: this home's remote address changed; a new certificate "
                "is requested for it"
            )
        self.core = parsed["core"]
        self._take_access(parsed)
        return changed

    # ------------------------------------------------- the Finest Direct port

    async def async_set_direct_port(self, port: int) -> None:
        """The port Finest Direct listens on (an own home). Raises
        RemoteSwitchError: ``invalid_port`` outside what this machine allows
        or Home Assistant's own port; ``port_in_use`` (and the like) when the
        port is open now and the new one cannot be opened: the old one stays."""
        if not self.own_home():
            raise RemoteSwitchError(
                "own_home_only", "An installation's add-on answers on port 443; there is no port to choose."
            )
        ha_port = self._home_assistant_port()
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 0
        if not self.lowest_port <= port <= DIRECT_PORT_MAX or port == ha_port:
            raise RemoteSwitchError(
                "invalid_port",
                f"Choose a port from {self.lowest_port} to {DIRECT_PORT_MAX}"
                + (f", other than Home Assistant's own ({ha_port})." if ha_port else "."),
            )
        async with self._lock:
            if port == self.direct_port and (self.listening or not self.own_direct()):
                return
            old = self._listener
            if old is not None and old.listening:
                new = self._new_listener()
                try:
                    await new.async_start(self.direct_bind, port)
                except ListenError as err:
                    raise RemoteSwitchError(
                        err.code,
                        f"{err.message} Choose another port; Finest Direct stays on port "
                        f"{self.direct_port}.",
                    ) from err
                self._listener = new
                self.listen_error = None
                await old.async_stop(streams=True)
                _LOGGER.info("Finest Direct: now listening on port %s", port)
            self.direct_port = port
            await self._async_save()
            self._clear_reach()
        if self.own_direct():
            await self.async_reconcile()
            await self.async_self_check()
            await self.async_probe()

    def _new_listener(self) -> DirectListener:
        return DirectListener(endpoint=self._direct_endpoint, limits=self.direct_limits)

    async def _open_listener(self) -> None:
        listener = self._listener
        if (
            listener is not None
            and listener.listening
            and listener.port == self.direct_port
            and listener.host == self.direct_bind
        ):
            return
        await self._close_listener(streams=True)
        listener = self._new_listener()
        try:
            await listener.async_start(self.direct_bind, self.direct_port)
        except ListenError as err:
            if self.listen_error is None or self.listen_error.code != err.code or self.listen_error.port != err.port:
                _LOGGER.warning("Finest Direct: %s", err.message)
            self.listen_error = err
            return
        self._listener = listener
        self.listen_error = None
        _LOGGER.info("Finest Direct: listening on port %s for %s", self.direct_port, self.address)

    async def _close_listener(self, *, streams: bool) -> None:
        listener, self._listener = self._listener, None
        self.listen_error = None
        if listener is not None:
            await listener.async_stop(streams=streams)
            _LOGGER.info("Finest Direct: port %s closed", listener.port)

    def _direct_endpoint(self):
        """What a Finest Direct connection is served with, or None to refuse it."""
        if self._stopping or self._unloaded or not self.own_direct():
            return None
        if self.entitled() is not True:
            return None
        if self.inner_ctx is None or self.ctx_core != self.core:
            return None
        runner = getattr(getattr(self.hass, "http", None), "runner", None)
        if runner is None:
            return None
        return self.inner_ctx, runner.server

    async def async_self_check(self) -> dict[str, Any] | None:
        """Whether this machine answers on the Finest Direct port with the
        home's certificate (from inside: it says nothing about the router)."""
        if not self.own_direct() or not self.listening:
            self.self_check = None
            return None
        result = await async_self_check(
            self.direct_bind, self.direct_port, remote_name(self.core)
        )
        result["at"] = _now_iso()
        self.self_check = result
        return result

    async def async_refresh_lan_address(self) -> None:
        """This machine's address on the home network, for the port forward
        the card asks for. Local reads only."""
        if not self.own_home():
            return
        address = ""
        try:
            from homeassistant.components import network  # noqa: PLC0415

            address = str(await network.async_get_source_ip(self.hass) or "")
        except Exception:  # noqa: BLE001
            address = ""
        if not address:
            api = getattr(self.hass.config, "api", None)
            address = str(getattr(api, "local_ip", "") or "")
        self.lan_address = address

    async def async_check(self) -> None:
        """Check again from the card: an own home in a Finest mode asks the
        Finest service now (at most once a minute) and, in Finest Direct,
        knocks on its own port; every home in Finest Direct then has Finest
        check it from outside (``async_probe``, within its limits)."""
        if self.installation():
            if self.remote_mode() == MODE_DIRECT:
                await self.async_probe()
            return
        if not self.finest_active():
            return
        now = time.monotonic()
        if now - self._last_check >= 60:
            self._last_check = now
            await self.async_reconcile(poll=True)
        if self.own_direct():
            await self.async_self_check()
            await self.async_probe()

    # ------------------------------------------- Finest's outside check
    #
    # From inside the home nothing can tell whether the internet reaches it
    # (hairpin NAT). The Finest service can: on request of this home it
    # connects to the public address Finest points the home's name at, port
    # 443, and checks the TLS handshake for the name (backend-api
    # ``POST /api/v1/nestfi/probe``; it takes nothing from the request).
    # Asked after a switch to Finest Direct, after a port change and on
    # Check again, never on a status read, at most PROBES_PER_HOUR an hour
    # and never before a Retry-After has passed. A Finest server without
    # the check (404), or one that cannot check now (503), leaves it not
    # checked; a refusal for asking too often keeps the last result.

    def _clear_reach(self) -> None:
        self.reach = None
        self.reach_limited = False

    def _probe_allowed(self, now: float) -> bool:
        self._probe_times = [t for t in self._probe_times if now - t < PROBE_WINDOW]
        return now >= self._probe_not_before and len(self._probe_times) < PROBES_PER_HOUR

    async def async_probe(self) -> None:
        """Has the Finest service check this home's Finest Direct address
        from outside, and keeps the answer for the card (``reachability``)."""
        if self._unloaded or self.remote_mode() != MODE_DIRECT or self._probing:
            return
        if self.own_home() and (not self.listening or self.entitled() is not True):
            return  # nothing here to reach yet
        now = time.monotonic()
        if not self._probe_allowed(now):
            self.reach_limited = self.reach is not None
            return
        self._probing = True
        self._probe_times.append(now)
        try:
            result = await self._fetch_probe()
        except Exception:  # noqa: BLE001 - a check never breaks the card
            _LOGGER.debug("Finest Direct: the outside check failed", exc_info=True)
            result = {"ok": False}
        finally:
            self._probing = False
        if self._unloaded or self.remote_mode() != MODE_DIRECT:
            return  # changed meanwhile: the answer is about a mode left
        if result.get("ok"):
            self.reach = {
                "reachable": result.get("reachable") is True,
                "stage": result.get("stage"),
                "detail": result.get("detail"),
                "checked_at": str(result.get("checked_at") or "") or _now_iso(),
                "address": str(result.get("address") or ""),
                "at": time.monotonic(),
            }
            self.reach_limited = False
            _LOGGER.info(
                "Finest Direct: Finest %s this home from the internet (%s)",
                "reached" if self.reach["reachable"] else "could not reach",
                self.reach["detail"],
            )
            return
        if result.get("status") == 429:
            wait = result.get("retry_after")
            self._probe_not_before = time.monotonic() + (
                float(wait) if isinstance(wait, (int, float)) and wait > 0 else PROBE_DEFAULT_WAIT
            )
            self.reach_limited = self.reach is not None
            return
        # 404 (a Finest server from before the check), 503 probe_unavailable,
        # 409 (Finest has no Finest Direct address for it), no answer.
        self._clear_reach()

    async def _fetch_probe(self) -> dict[str, Any]:
        from .. import stats_client as fclient  # noqa: PLC0415

        options = fstats.normalize_stats_options(await fstats.get_from_global(self.hass))
        return await fclient.probe_nestfi_direct(self.hass, options)

    # ------------------------------------------- Home Assistant's own remote URL
    #
    # Finest Remote answers the app with its address without touching Home
    # Assistant's settings. The owner may also make it Home Assistant's own
    # external URL (notification links, media and sign-in callbacks of other
    # integrations): set_remote_tunnel_ha_url "use". The URL it replaces is
    # remembered under finest_proxy.previous_external_url until "restore" puts
    # it back, or the owner switches Finest Remote off (the address stops
    # working then). Losing the remote service changes nothing here: the
    # owner's switch is still on, and the address comes back with the service.
    # The internal URL is never touched.

    async def async_set_ha_url(self, action: str) -> None:
        """``use`` or ``restore``; raises HomeAssistantUrlError when refused."""
        async with self._lock:
            if action == HA_URL_USE:
                await self._use_address_in_home_assistant()
            elif action == HA_URL_RESTORE:
                await self._restore_ha_url()
            else:
                raise HomeAssistantUrlError("invalid_action", "Unknown action.")

    async def _use_address_in_home_assistant(self) -> None:
        address = self.address
        if not address or not self.serving:
            raise HomeAssistantUrlError(
                "not_serving",
                (
                    "Finest Direct is not listening yet, so the Finest address would not work. "
                    "Try again once it is."
                    if self.own_direct()
                    else "Finest Remote is not connected, so its address would not work yet. "
                    "Try again once it is connected."
                ),
            )
        current = self.ha_external_url()
        if current == address:
            return
        remember = self.previous_external_url is None
        await self._set_ha_external_url(address)
        if remember:
            self.previous_external_url = current
        await self._async_save()
        _LOGGER.info(
            "Finest Remote: the owner set Home Assistant's remote URL to %s (was %s)",
            address, current or "not set",
        )
        try:
            from .. import ha_changes  # noqa: PLC0415

            await ha_changes.async_record_change(
                self.hass,
                ha_changes.CHANGE_FINEST_REMOTE_URL,
                {
                    "external_url": address,
                    "previous_external_url": self.previous_external_url or "",
                },
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: could not record the change", exc_info=True)

    async def _restore_ha_url(self) -> None:
        previous = self.previous_external_url
        if previous is None:
            raise HomeAssistantUrlError(
                "nothing_to_restore",
                "There is no earlier Home Assistant remote address to put back.",
            )
        await self._set_ha_external_url(previous)
        _LOGGER.info(
            "Finest Remote: the owner put Home Assistant's remote URL back to %s",
            previous or "not set",
        )
        await self._forget_previous_ha_url()

    async def _restore_ha_url_on_switch_off(self) -> None:
        previous = self.previous_external_url
        if previous is None or not self.own_home():
            return  # an installation's URLs are its own (ws_nestfi.py)
        if self.ha_external_url_matches():
            await self._set_ha_external_url(previous)
            from .. import ha_changes  # noqa: PLC0415

            ha_changes.log_entry(
                self.hass,
                "Remote access from Finest was turned off, so Finest put Home Assistant's "
                f"remote URL back to {previous or '(none)'}; the Finest address stops working "
                "while it is off",
            )
        # Otherwise the owner has set another one since: theirs stays.
        await self._forget_previous_ha_url()

    async def _forget_previous_ha_url(self) -> None:
        self.previous_external_url = None
        await self._async_save()
        try:
            from .. import ha_changes  # noqa: PLC0415

            await ha_changes.async_forget_change(
                self.hass, ha_changes.CHANGE_FINEST_REMOTE_URL
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: could not forget the change", exc_info=True)

    async def _set_ha_external_url(self, url: str) -> None:
        try:
            await self.hass.config.async_update(external_url=url or None)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Finest Remote: Home Assistant did not take the remote URL")
            raise HomeAssistantUrlError(
                "update_failed", f"Home Assistant did not accept the change: {err}"
            ) from err

    async def async_reconcile(self, *, poll: bool = False, access: dict[str, Any] | None = None) -> None:
        """Brings links, port and certificate up to date; ``poll`` asks the
        Finest service first, or takes ``access``, an answer just asked for
        (an own home's choice of Finest Remote from Off), instead."""
        async with self._lock:
            try:
                await self._reconcile(poll, access)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Finest Remote: could not bring the tunnel up to date")
        self._log_serving()

    async def _reconcile(self, poll: bool, access: dict[str, Any] | None = None) -> None:
        if self._unloaded:
            return
        kind = self._cert_kind()
        if self._ctx_kind is not None and self._ctx_kind != kind:
            # Own home and installation have different certificates.
            self.inner_ctx, self.ctx_core, self._ctx_kind = None, "", None
        if not self.finest_active() or self.entitled() is not True:
            await self._stop_sites(streams=True)
            await self._close_listener(streams=True)
            return
        if not self._started or self._stopping:
            return
        backend, token = await self._credentials()
        self.has_token = bool(token) and bool(backend)
        if not self.has_token:
            await self._stop_sites(streams=True)
            await self._close_listener(streams=True)
            return
        if self.own_direct():
            await self._reconcile_direct(poll)
            return
        await self._close_listener(streams=True)
        if poll or not self.core or not self.servers:
            await self._poll_access(access)
        if not self.core or not self.servers:
            await self._stop_sites(streams=True)
            return
        if self.inner_ctx is None or self.ctx_core != self.core:
            ctx = await self.cert.async_context(self.core)
            if ctx is not None:
                self.inner_ctx, self.ctx_core, self._ctx_kind = ctx, self.core, kind
        else:
            await self.cert.async_read(self.core)
        self._kick_certificate()
        if self.inner_ctx is None or self.ctx_core != self.core:
            # No certificate yet: a phone could not finish TLS, so do not dial.
            await self._stop_sites(streams=True)
            return
        await self._apply_sites(token)

    async def _ensure_context(self) -> bool:
        """Loads the certificate for the core into the inner TLS context
        when it is not loaded yet; True when one is loaded for the core."""
        kind = self._cert_kind()
        if self.inner_ctx is None or self.ctx_core != self.core:
            ctx = await self.cert.async_context(self.core)
            if ctx is not None:
                self.inner_ctx, self.ctx_core, self._ctx_kind = ctx, self.core, kind
        else:
            await self.cert.async_read(self.core)
        self._kick_certificate()
        return self.inner_ctx is not None and self.ctx_core == self.core

    async def _reconcile_direct(self, poll: bool) -> None:
        """An own home's Finest Direct: no links, the port open once the
        certificate is there."""
        await self._stop_sites(streams=True)
        if poll or not self.core:
            await self._poll_direct()
        if not self.core or not await self._ensure_context():
            await self._close_listener(streams=True)
            return
        was = self._listener
        await self._open_listener()
        if self._listener is not None and self._listener is not was:
            # Newly opened: knock on it once, so the card can say it answers.
            await self.async_self_check()
            if self._probe_after_open:
                # Chosen before the certificate was there: Finest checks it
                # from outside now (not under the lock: it takes seconds).
                self._probe_after_open = False
                self.hass.async_create_background_task(self.async_probe(), "finest direct check")

    async def _poll_direct(self) -> None:
        """Asks the Finest service without a mode (it keeps the stored
        direct mode), so the name follows the home's public address. A failed
        check changes nothing: the port stays open."""
        result = await self._fetch_access()
        self.access_checked_at = _now_iso()
        if not result.get("ok"):
            status = result.get("status")
            code = str(result.get("error") or "")
            if code == "invalid_wan_ip" or (status == 400 and "wan" in code):
                self.access_error = "no_public_address"
            else:
                self.access_error = {
                    503: "not_available",
                    403: "not_included",
                    401: "not_connected",
                    429: "try_later",
                }.get(status, "unreachable")
            self.access_message = str(result.get("message") or "") or None
            _LOGGER.debug("Finest Direct: access answer: %s %s", status, self.access_message)
            return
        if result.get("mode") != MODE_DIRECT or not nestfi.normalize_core(result.get("core")):
            self.access_error = "unexpected_answer"
            self.access_message = "Finest did not answer with this home's Finest Direct address."
            return
        if self._take_direct(result):
            await self._async_save()

    async def _credentials(self) -> tuple[str, str]:
        options = fstats.normalize_stats_options(await fstats.get_from_global(self.hass))
        backend = fstats.effective_stats_backend_url(options.get(fstats.CONF_STATS_BACKEND_URL))
        token = str(options.get(fstats.CONF_STATS_HOME_TOKEN) or "")
        return backend, token

    async def _fetch_access(self, mode: str | None = None) -> dict[str, Any]:
        """``GET /api/v1/nestfi/access``; an installation names the mode it
        wants, an own home sends what it always sent."""
        from .. import stats_client as fclient  # noqa: PLC0415

        options = fstats.normalize_stats_options(await fstats.get_from_global(self.hass))
        # Proxy mode needs no address of the home's own: none is sent.
        if mode is None:
            result = await fclient.fetch_nestfi_access(self.hass, options)
        else:
            result = await fclient.fetch_nestfi_access(self.hass, options, mode=mode)
        if isinstance(result, dict):
            self._note_mode_change(result)
        return result

    def _take_access(self, parsed: dict[str, Any]) -> bool:
        """Takes the sites from a proxy-mode answer; True when they changed."""
        changed = parsed["servers"] != self.servers or parsed["warm"] != self.warm
        self.acme_path = parsed["acme_path"]
        if parsed["servers"]:
            self.servers = parsed["servers"]
        self.warm = parsed["warm"]
        self.access_error = None
        self.access_message = None
        self.access_checked_at = _now_iso()
        return changed

    async def _poll_access(self, result: dict[str, Any] | None = None) -> None:
        installation = self.installation()
        # While switched on an installation keeps asking for proxy mode, so
        # the Finest service follows the switch; so does an own home whose
        # owner chose Finest Remote among the three (Finest may still hold
        # Off or direct mode for it). One switched on before the choice
        # existed sends what it always sent.
        chosen = installation or self._mode == MODE_PROXY
        if result is None:
            result = await self._fetch_access(MODE_PROXY if chosen else None)
        self.access_checked_at = _now_iso()
        if not result.get("ok"):
            status = result.get("status")
            self.access_error = {
                503: "not_available",
                403: "not_included",
                401: "not_connected",
                **({429: "try_later"} if chosen else {}),
            }.get(status, "unreachable")
            if is_cooldown_refusal(result):
                # Finest still holds the mode before this one and waits
                # before changing it (an own home that chose Finest Remote
                # while Finest could not be reached or before Home Assistant
                # had started): the e- name has no records until it takes
                # the change, so ask again as soon as it may, not in 15
                # minutes. The hourly limit (too_many_address_changes) stays
                # try_later.
                self.access_error = ACCESS_COOLDOWN
                self._schedule_cooldown_poll()
            self.access_message = str(result.get("message") or "") or None
            _LOGGER.debug("Finest Remote: access answer: %s %s", status, self.access_message)
            return  # keep what is known: a failed check never stops the tunnel
        parsed = parse_access(result)
        if parsed is None:
            self.access_error = "unexpected_answer"
            self.access_message = "Finest did not answer with a Finest Remote address."
            return
        if installation:
            if parsed["core"] != self.core:
                # The installation's core is changed only on the Installer
                # tab, with the operator's confirmation (ws_nestfi.py).
                self.access_error = "unexpected_answer"
                self.access_message = "Finest answered with another address than this home's."
                return
            if self._take_access(parsed):
                await self._async_save()
            return
        self.access_error = None
        self.access_message = None
        self.acme_path = parsed["acme_path"]
        changed = (
            parsed["core"] != self.core
            or parsed["servers"] != self.servers
            or parsed["warm"] != self.warm
        )
        if parsed["core"] != self.core and self.core:
            _LOGGER.warning(
                "Finest Remote: this home's remote address changed; a new certificate "
                "is requested for it"
            )
        self.core = parsed["core"]
        if parsed["servers"]:
            self.servers = parsed["servers"]
        self.warm = parsed["warm"]
        if changed:
            await self._async_save()

    async def _apply_sites(self, token: str) -> None:
        for server in list(self.sites):
            if server not in self.servers:
                site = self.sites.pop(server)
                await site.async_stop(streams=False)
        for server in self.servers:
            site = self.sites.get(server)
            if site is None:
                try:
                    site = TunnelSite(
                        server,
                        token=token,
                        warm=self.warm,
                        endpoint=self._endpoint,
                        outer_ssl=self._outer_context(),
                        timing=self._timing,
                        on_change=self._log_serving,
                        rng=self._rng,
                    )
                except ValueError:
                    continue
                self.sites[server] = site
                site.start()
            else:
                site.set_token(token)
                site.set_warm(self.warm)

    async def _stop_sites(self, *, streams: bool) -> None:
        sites = list(self.sites.values())
        self.sites.clear()
        self._cancel_settle_timer()
        self._links_forget()
        if sites:
            await asyncio.gather(
                *(site.async_stop(streams=streams) for site in sites),
                return_exceptions=True,
            )

    def _outer_context(self):
        if self._outer_ssl is not None:
            return self._outer_ssl
        from homeassistant.util.ssl import client_context  # noqa: PLC0415

        return client_context()

    def _endpoint(self):
        """What a phone's stream is served with, or None to refuse it."""
        if self._stopping or self._unloaded or not self.enabled:
            return None
        if self.inner_ctx is None or self.ctx_core != self.core:
            return None
        runner = getattr(getattr(self.hass, "http", None), "runner", None)
        if runner is None:
            return None
        return self.inner_ctx, runner.server

    @callback
    def _log_serving(self) -> None:
        """Called on every change at a site and after every reconcile; logs
        a change of ``serving`` once, and comes back when a settle ends."""
        serving = self.serving
        if serving and self._links_lost_at is not None:
            if self._settle_timer is None and not self._unloaded:
                due = self._links_lost_at + self.serving_settle - self._clock()
                self._settle_timer = self.hass.loop.call_later(
                    max(0.0, due) + 0.05, self._settle_over
                )
        else:
            self._cancel_settle_timer()
        if serving != self._last_serving:
            self._last_serving = serving
            if serving and self.own_direct():
                _LOGGER.info("Finest Direct: this home answers at %s on its own port", self.address)
            elif serving:
                _LOGGER.info("Finest Remote: connected; this home answers at %s", self.address)
            else:
                _LOGGER.info("Remote access from Finest: this home's Finest address is not served")

    @callback
    def _settle_over(self) -> None:
        self._settle_timer = None
        if not self._unloaded:
            self._log_serving()

    def _cancel_settle_timer(self) -> None:
        timer, self._settle_timer = self._settle_timer, None
        if timer is not None:
            timer.cancel()

    # ------------------------------------------------------------ certificate

    def _kick_certificate(self) -> None:
        if self._cert_task is not None and not self._cert_task.done():
            return
        self._cert_task = self.hass.async_create_background_task(
            self._cert_run(), "finest remote certificate"
        )

    async def _cert_run(self) -> None:
        core = self.core
        if not core or not self.finest_active() or self._unloaded:
            return
        backend, token = await self._credentials()
        summary = await self.cert.async_maybe_issue(
            core, backend_url=backend, home_token=token, acme_path=self.acme_path
        )
        action = summary.get("action")
        if action == "budget":
            when = self.cert.budget_retry_at()
            if when is not None:
                delay = (when - datetime.now(timezone.utc)).total_seconds()
                self._schedule_cert(max(60.0, delay) + self._rng.uniform(0, 120))
        elif action in ("failed", "backoff"):
            failures = int(self.cert.state.get("failures") or 0)
            since = time.time() - float(self.cert.state.get("last_attempt_ts") or 0)
            remaining = cert_manager.backoff_seconds(max(1, failures)) - since
            self._schedule_cert(max(60.0, remaining) + self._rng.uniform(0, 60))
        if self._unloaded or core != self.core:
            return
        if action == "issued" or self.inner_ctx is None or self.ctx_core != core:
            ctx = await self.cert.async_context(core)
            if ctx is not None:
                # Hot swap: new phones get the new context, streams already
                # running keep theirs.
                self.inner_ctx, self.ctx_core, self._ctx_kind = ctx, core, self._cert_kind()
                await self.async_reconcile()

    def _schedule_cert(self, delay: float) -> None:
        self._cancel_cert_timer()

        @callback
        def _due(_now) -> None:
            self._cert_timer = None
            if self.finest_active() and not self._unloaded:
                self._kick_certificate()

        self._cert_timer = async_call_later(self.hass, delay, _due)

    def _cancel_cert_timer(self) -> None:
        if self._cert_timer is not None:
            self._cert_timer()
            self._cert_timer = None

    # --------------------------------------------------------------- triggers

    def _spawn(self, poll: bool = False) -> None:
        if self._unloaded:
            return
        self.hass.async_create_background_task(
            self.async_reconcile(poll=poll), "finest remote"
        )

    @callback
    def _on_services(self) -> None:
        if fservices.has_service(self.hass, fservices.REMOTE):
            for site in self.sites.values():
                site.resume_service()
        self._spawn(poll=self.finest_active())

    @callback
    def _on_poll(self, _now=None) -> None:
        if self.finest_active():
            self._spawn(poll=True)
        elif self._mode_pending == MODE_OFF and self._off_timer is None and not self._unloaded:
            self.hass.async_create_background_task(self.async_confirm_off(), "finest remote off")

    @callback
    def _on_cert_check(self, _now=None) -> None:
        if self.finest_active() and self.core:
            self._kick_certificate()

    @callback
    def _on_installation_renewed(self) -> None:
        """cert_manager renewed the installation's certificate: load it."""
        if self.enabled and self.installation() and not self._unloaded:
            self._kick_certificate()

    async def _on_started(self, _hass=None) -> None:
        self._started = True
        if self.finest_active():
            self._spawn(poll=True)
        elif self._mode_pending == MODE_OFF and self.remote_off():
            # Off chosen while Finest could not be reached: ask it again now.
            self.hass.async_create_background_task(self.async_confirm_off(), "finest remote off")

    async def _on_stop(self, _event=None) -> None:
        self._stop_unsub = None
        self._stopping = True
        # Home Assistant closes the streams itself as its web server stops.
        await self._stop_sites(streams=False)
        await self._close_listener(streams=False)


def _now_iso() -> str:
    return _iso_z(datetime.now(timezone.utc))


def _iso_z(when: datetime) -> str:
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso_ceil(when: datetime) -> str:
    """A time to wait for, rounded up to the second (never earlier than it is)."""
    return _iso_z(when + timedelta(microseconds=999_999) if when.microsecond else when)
