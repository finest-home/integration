"""Send one notification through the Finest push relay.

The home seals the content to the install's key (push_e2e), keeps the few
plaintext ``aps`` fields iOS needs (push_payload) and posts the envelope with
its home token. The relay checks the device and the plan and forwards it; its
answer is mapped here into something the integration can act on.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import home_identity as fhomeid
from . import push_e2e
from . import push_payload as fpayload
from . import push_session as fpushsession

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
_REQUEST_TIMEOUT_S = 10
#: After a standing rejection (no plan, over the limit) leave the device alone this long.
STANDING_BACKOFF_S = 15 * 60
#: Reasons the relay gives when the device is not entitled to push: the
#: StandingReason list of the account service, which the relay
#: answers with a 403 when the entitlement token would lock the phone.
STANDING_REASONS = frozenset(
    {
        "home_unlinked",
        "no_entitlement",
        "home_over_limit",
        "device_over_limit",
        "device_inactive",
        "attestation_failed",
    }
)
#: Fired on Home Assistant's bus, with {"reason": ...}, when the relay first
#: answers that a phone of this home is locked. Open Finest apps listen
#: (finest_app/subscribe_entitlement_changes) and fetch their entitlement
#: again at once, rather than at their next scheduled refresh.
EVENT_ENTITLEMENT_CHANGED = "finest_app_entitlement_changed"
#: One notification fans out to every phone of the home; a lock seen on several
#: of them within this window is one change, not several.
_ENTITLEMENT_EVENT_COALESCE_S = 60
#: Plain-language text for the repair issue's {reason} placeholder.
_STANDING_REASON_TEXT = {
    "home_unlinked": "this home is not linked to a Finest account",
    "no_entitlement": "the Finest account has no active plan",
    "home_over_limit": "the Finest account has more homes than its plan allows",
    # The package has no phone limit; this is a per-home limit an operator set.
    "device_over_limit": "this home has more phones than Finest allows for it",
    "device_inactive": "a phone is no longer active on the Finest account",
    "attestation_failed": "a phone could not prove it runs the genuine Finest app",
}
#: Reasons whose fix is not "link the home to an account with an active plan"
#: get their own repair text.
_STANDING_TRANSLATION_KEYS = {
    "device_over_limit": "relay_standing_device_over_limit",
    "attestation_failed": "relay_standing_attestation_failed",
}
#: Reasons that mean the relay has never heard of this install.
UNREGISTERED_REASONS = frozenset({"unknown_device", "no_push_token"})
#: Plain words for every answer the relay gives, for the one log line people read.
_REASON_TEXT = {
    **_STANDING_REASON_TEXT,
    "unknown_device": "the phone is not registered with the notification service; it registers again the next time the Finest app opens",
    "no_push_token": "the phone is not registered with the notification service; it registers again the next time the Finest app opens",
    "token_invalidated": "the phone's notification address is no longer valid; it renews the next time the Finest app opens",
    "invalid_home_token": "this home's access to the notification service was refused",
    "relay_unconfigured": "the notification service is not set up for this kind of phone yet",
    "rate_limited_home": "too many notifications were sent from this home in a short time",
    "rate_limited_burst": "too many notifications were sent to this phone in a short time",
    "rate_limited_daily": "this phone received its daily limit of notifications",
    "upstream_error": "Apple or Google did not accept it",
    "unreachable": "the service could not be reached",
}


def reason_text(reason: str, status: int = 0) -> str:
    """Why a notification was not delivered, in words a homeowner can act on."""
    text = _REASON_TEXT.get(reason)
    if text:
        return text
    return f"the service answered {status}" if status else "the answer could not be read"


@dataclass(frozen=True)
class RelayResult:
    delivered: bool
    reason: str = ""
    status: int = 0
    retry_after: int | None = None

    @property
    def unregistered(self) -> bool:
        return self.reason in UNREGISTERED_REASONS

    @property
    def standing(self) -> bool:
        return self.reason in STANDING_REASONS

    @property
    def transient(self) -> bool:
        """The service could not be used just now; the phone and the plan are fine."""
        return self.reason == "unreachable" or self.status >= 500


def available(hass: HomeAssistant) -> bool:
    """The home can push: it is registered and holds a home token."""
    data = hass.data.get(DOMAIN, {}).get("home_identity")
    return fhomeid.is_registered(data) and bool(hass.data.get(DOMAIN, {}).get("home_token"))


def device_ready(row: dict[str, Any] | None) -> bool:
    """The install has reported a key, so the home can seal to it."""
    return isinstance(row, dict) and bool(str(row.get("push_public_key") or "").strip())


def home_status(hass: HomeAssistant) -> dict[str, Any]:
    status = hass.data.get(DOMAIN, {}).get("relay_status")
    return dict(status) if isinstance(status, dict) else {}


def _backoffs(hass: HomeAssistant) -> dict[str, float]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("relay_backoff", {})


def collapse_id_for(data: dict[str, Any] | None, secret: str = "") -> str | None:
    """Replace, not stack: the relay collapses by this id, derived from the tag.

    ``secret`` is the home's own and never sent in the open. Without it the
    relay could try likely tags ("finest_doorbell_front_door") and learn which
    notification a push is (INTU-7).
    """
    if not isinstance(data, dict):
        return None
    tag = data.get("tag")
    if isinstance(tag, str) and tag.strip():
        return hashlib.sha256(f"{secret}\0{tag.strip()}".encode("utf-8")).hexdigest()[:32]
    return None


async def _collapse_secret(hass: HomeAssistant) -> str:
    """The home's picture key scope: it leaves the home only inside sealed pushes."""
    from . import snapshot_access as fsnap  # noqa: PLC0415

    return str((await fsnap.async_push_home_fields(hass)).get(fsnap.PUSH_KEY_SCOPE_KEY) or "")


def _ttl_for(data: dict[str, Any] | None, kind: str, explicit: int | None) -> int:
    if explicit is not None:
        return max(0, min(2_419_200, int(explicit)))
    if isinstance(data, dict):
        raw = data.get("ttl")
        if raw is not None:
            try:
                return max(0, min(2_419_200, int(raw)))
            except (TypeError, ValueError):
                pass
    return fpayload.DEFAULT_TTL_S[kind]


def _urgency_for(data: dict[str, Any] | None, kind: str, explicit: str | None) -> str:
    if explicit in ("high", "normal"):
        return explicit
    if kind == "alert":
        return "high"
    if isinstance(data, dict) and (data.get("force_logout") or data.get("access_invalidated") or data.get("doorbell_resolved")):
        return "high"
    return "normal"


async def _set_row_state(hass: HomeAssistant, row: dict[str, Any], state: str, reason: str) -> None:
    """Remember what the relay last said about this install; persist on change."""
    changed = row.get("relay_state") != state or row.get("relay_reason") != reason
    row["relay_state"] = state
    row["relay_reason"] = reason
    row["relay_at"] = time.time()
    if not changed:
        return
    store = hass.data.get(DOMAIN, {}).get("push_token_store")
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens")
    if store is not None and isinstance(tokens, dict):
        try:
            await store.async_save(tokens)
        except Exception:  # noqa: BLE001 - the state is advisory
            _LOGGER.debug("Finest App: could not persist relay state", exc_info=True)


def _set_home_status(hass: HomeAssistant, reason: str) -> None:
    root = hass.data.setdefault(DOMAIN, {})
    if reason:
        root["relay_status"] = {"reason": reason, "at": time.time()}
    else:
        root.pop("relay_status", None)
    _sync_repair_issue(hass, reason)


def _announce_entitlement_change(hass: HomeAssistant, row: dict[str, Any], reason: str) -> None:
    """Tell open apps the relay locked a phone, once per change.

    ``row`` still holds what the relay said last time, so a retry with the same
    answer (after the backoff, or after a restart, since rows are persisted)
    does not announce it again. Several phones locked by the same push count
    once.
    """
    if row.get("relay_state") == "paused" and row.get("relay_reason") == reason:
        return
    root = hass.data.setdefault(DOMAIN, {})
    last = root.get("entitlement_event")
    now = time.time()
    if (
        isinstance(last, dict)
        and last.get("reason") == reason
        and now - float(last.get("at") or 0) < _ENTITLEMENT_EVENT_COALESCE_S
    ):
        return
    root["entitlement_event"] = {"reason": reason, "at": now}
    try:
        hass.bus.async_fire(EVENT_ENTITLEMENT_CHANGED, {"reason": reason})
    except Exception:  # noqa: BLE001 - the apps also refresh on their own schedule
        _LOGGER.debug("Finest App: could not fire %s", EVENT_ENTITLEMENT_CHANGED, exc_info=True)


def _sync_repair_issue(hass: HomeAssistant, reason: str) -> None:
    """A standing rejection is something the owner must act on, so it is a repair."""
    try:
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - tests without HA
        return
    try:
        if reason in STANDING_REASONS:
            ir.async_create_issue(
                hass, DOMAIN, "relay_standing",
                is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=_STANDING_TRANSLATION_KEYS.get(reason, "relay_standing"),
                translation_placeholders={
                    "reason": _STANDING_REASON_TEXT.get(reason, "the Finest account needs attention")
                },
            )
        elif reason == "invalid_home_token":
            ir.async_create_issue(
                hass, DOMAIN, "relay_home_token",
                is_fixable=False, severity=ir.IssueSeverity.ERROR,
                translation_key="relay_home_token",
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, "relay_standing")
            ir.async_delete_issue(hass, DOMAIN, "relay_home_token")
    except Exception:  # noqa: BLE001 - repairs are best effort
        _LOGGER.debug("Finest App: repair issue update failed", exc_info=True)


async def async_send(
    hass: HomeAssistant,
    row: dict[str, Any],
    title: str,
    body: str,
    data: dict[str, Any] | None,
    *,
    kind: str | None = None,
    urgency: str | None = None,
    ttl: int | None = None,
    collapse_id: str | None = None,
) -> RelayResult:
    install_id = str(row.get("device_id") or "").strip()
    public_key = str(row.get("push_public_key") or "").strip()
    if not install_id or not public_key:
        return RelayResult(False, "no_public_key")
    if fpushsession.session_gone(hass, row):
        # The sign-in that registered this phone has ended: nothing goes to a
        # phone that is logged out, whatever the row's own flag says.
        return RelayResult(False, "signed_out")
    identity = hass.data.get(DOMAIN, {}).get("home_identity")
    token = str(hass.data.get(DOMAIN, {}).get("home_token") or "")
    if not fhomeid.is_registered(identity) or not token:
        return RelayResult(False, "home_unregistered")

    until = _backoffs(hass).get(install_id, 0.0)
    if until > time.time():
        return RelayResult(False, "backoff")

    kind = kind or fpayload.push_kind(data)
    ttl_s = _ttl_for(data, kind, ttl)
    plain = fpayload.build_plaintext(title, body, data, kind=kind, ttl=ttl_s)
    plain = fpayload.fit_to_budget(plain)
    if plain is None:
        _LOGGER.warning(
            "Finest: a notification to phone %s… was too large to send", install_id[:12]
        )
        return RelayResult(False, "payload_too_large")
    try:
        enc = push_e2e.seal(public_key, fpayload.encode(plain))
    except push_e2e.SealError as exc:
        _LOGGER.warning(
            "Finest: could not send a notification to phone %s…, because the "
            "phone's notification setup is not valid",
            install_id[:12],
        )
        _LOGGER.debug("Finest App: push seal failed: %s", exc)
        await _set_row_state(hass, row, "bad_key", str(exc))
        return RelayResult(False, "bad_key")

    envelope: dict[str, Any] = {
        "install": install_id,
        "kind": kind,
        "urgency": _urgency_for(data, kind, urgency),
        "ttl": ttl_s,
        "enc": enc,
    }
    cid = (
        collapse_id
        if collapse_id is not None
        else collapse_id_for(data, await _collapse_secret(hass))
    )
    if cid:
        envelope["collapseId"] = cid
    aps = fpayload.build_public_aps(data, silent=kind == "background", home_id=fhomeid.home_id(identity))
    if aps:
        envelope["aps"] = aps

    url = f"{fhomeid.relay_url(identity)}/v1/push"
    result = await _post(hass, url, token, envelope)
    if not result.delivered and result.status in (502, 503, 0) and kind == "alert" and ttl_s != 1:
        await asyncio.sleep(2)
        result = await _post(hass, url, token, envelope)

    if result.delivered:
        await _set_row_state(hass, row, "ok", "")
        if home_status(hass):
            _set_home_status(hass, "")
        return result
    if result.unregistered:
        await _set_row_state(hass, row, "unregistered", result.reason)
    elif result.reason == "token_invalidated":
        await _set_row_state(hass, row, "token_invalid", result.reason)
    elif result.standing:
        if result.status == 403:
            _announce_entitlement_change(hass, row, result.reason)
        await _set_row_state(hass, row, "paused", result.reason)
        _backoffs(hass)[install_id] = time.time() + STANDING_BACKOFF_S
        _set_home_status(hass, result.reason)
    elif result.status == 401:
        _set_home_status(hass, "invalid_home_token")
        hass.data.get(DOMAIN, {}).pop("home_token_checked", None)
    elif result.status == 429 and result.retry_after:
        _backoffs(hass)[install_id] = time.time() + min(result.retry_after, 3600)
    return result


async def _post(hass: HomeAssistant, url: str, token: str, envelope: dict[str, Any]) -> RelayResult:
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=envelope,
            timeout=_REQUEST_TIMEOUT_S,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001
                body = {}
            if not isinstance(body, dict):
                body = {}
            if resp.status == 200 and body.get("result") == "delivered":
                return RelayResult(True, "", 200)
            reason = str(body.get("reason") or body.get("message") or f"http_{resp.status}")
            retry_after = body.get("retryAfter")
            try:
                retry_after = int(retry_after) if retry_after is not None else None
            except (TypeError, ValueError):
                retry_after = None
            if resp.status == 401:
                reason = "invalid_home_token"
            _LOGGER.log(
                logging.WARNING if resp.status >= 500 else logging.INFO,
                "Finest: the Finest notification service did not deliver a "
                "notification to phone %s…, because %s",
                str(envelope.get("install"))[:12],
                reason_text(reason, resp.status),
            )
            _LOGGER.debug(
                "Finest App: relay rejected push: %s (%s)", reason, resp.status
            )
            return RelayResult(False, reason, resp.status, retry_after)
    except Exception as exc:  # noqa: BLE001 - network errors are a retryable upstream failure
        _LOGGER.warning(
            "Finest: could not reach the Finest notification service. "
            "Notifications are retried automatically"
        )
        _LOGGER.debug("Finest App: relay unreachable: %s", str(exc)[:120])
        return RelayResult(False, "unreachable", 0)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_entitlement_changes",
    }
)
@websocket_api.async_response
async def ws_subscribe_entitlement_changes(hass, connection, msg):
    """Forward EVENT_ENTITLEMENT_CHANGED to any signed-in member.

    Generic subscribe_events refuses custom event types to users who are not
    administrators, and most of a household is not. The event says only that
    the home's standing changed and why, which every member's app shows anyway.
    """

    @websocket_api.callback
    def _forward(event):
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {"event_type": EVENT_ENTITLEMENT_CHANGED, "data": dict(event.data or {})},
            )
        )

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        EVENT_ENTITLEMENT_CHANGED, _forward
    )
    connection.send_result(msg["id"])


def register_websocket_commands(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_subscribe_entitlement_changes)
