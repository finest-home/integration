"""Finest app ↔ integration capability negotiation.

Capability string ids must stay in sync with ``app/lib/finest_capabilities.dart``.
"""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .build_fingerprint import integration_version

# Introduced in 1.1.18 — keep ids stable once shipped.
#
# Advertised only while some app build gates on the id. Retired 2026-11-29
# because no app build ever checked them: integration_updates, owner_qr,
# invite_qr, translation_catalog, automation_wizard, scene_configs,
# scheduled_toggles, automation_notifications, household_dashboard_template,
# dashboard_sync, person_access, stats_reporting, home_endpoints,
# allowlist_availability, config_backup_diff, device_grouped_allowlist.
# ``capabilities`` stays: the app reads a home without it as out of date.
# transfer_ownership went with its command (2026-11-29): a home's owner is
# not handed over.
CAPABILITY_CAPABILITIES = "capabilities"
CAPABILITY_ENTITY_LABELS = "entity_labels"
CAPABILITY_ENTITY_PHOTOS = "entity_photos"
CAPABILITY_DASHBOARD_BACKUPS = "dashboard_backups"
CAPABILITY_LAN_SSIDS = "lan_ssids"
# Provider-neutral voice: the global switch and get_voice_status. The older
# gemini_live_voice id is no longer advertised -- Gemini voice was removed, and
# its absence is how the app knows not to offer it.
CAPABILITY_VOICE_ASSISTANT = "voice_assistant"
# Slot administration that does not need a healthy person <-> HA user link:
# purging a Finest row whose person or account is already gone, and attaching a
# slot to an HA login the appliance did not create.
CAPABILITY_SLOT_ADMIN = "slot_admin"
# Scheduled toggles that know lock, not just the turn_on / turn_off domains
# plus covers. Gated because an integration without it answers a scheduled lock
# with lock.turn_off, which does not exist.
CAPABILITY_SCHEDULED_TOGGLE_DOMAINS = "scheduled_toggle_domains"
# Household-owned settings on Finest-authored automations: the schedule a
# doorbell opens on, how many times a day, whether a ring notifies. Gated
# because an app without an integration that has these commands would render an
# empty settings block inside the enable sheet with nothing to explain it.
CAPABILITY_SYSTEM_AUTOMATION_SETTINGS = "system_automation_settings"
# The live doorbell surface: subscribe to rings, answer one, arm "let the next
# visitor in". Separate from system_automation_settings because an app can
# usefully have the settings panel without the drawer.
CAPABILITY_DOORBELL_LIVE = "doorbell_live"
# The appliance accepts (and requires) a ring id when unlocking a ring that has
# already lapsed. Gated because an older appliance's confirm command rejects the
# extra key outright, and because an app that cannot send one must know to keep
# to the narrower behaviour rather than believing a late unlock worked.
CAPABILITY_DOORBELL_RING_ID = "doorbell_ring_id"
# Opening the door from the app with nobody at it, and the household settings
# schema that describes itself in sections with a master switch. One capability
# because they ship together and an app gets both or neither.
CAPABILITY_DOORBELL_OPEN_ANYTIME = "doorbell_open_anytime"
# Arming "let the next visitor in" for a length of time the household picks,
# rather than the configured default. Gated because an older appliance rejects
# the whole arm command over the unknown field.
CAPABILITY_DOORBELL_ARM_MINUTES = "doorbell_arm_minutes"
# Arming "let the next visitor in" with no deadline (arm_doorbell's
# until_used). Gated because an older appliance rejects the whole arm command
# over the unknown field, and because the app must not offer a choice the
# appliance would quietly turn into its shortest arm.
CAPABILITY_DOORBELL_ARM_UNTIL_USED = "doorbell_arm_until_used"
# The finest_app/alarm_* family: owner-configurable alarm sensors, arm-mode
# delays, and the household PIN, proxied onto the vendored Alarmo engine.
# Gated because an appliance without the engine (or the commands) has no alarm
# to configure -- the app must hide the whole surface, not render a form whose
# every save errors.
CAPABILITY_ALARM_CONFIG = "alarm_config"
# Per-sensor tuning on alarm_set_sensor: allow-open-initially, the entry-delay
# and delay-on overrides, trigger-when-unavailable. Gated because an older
# appliance's schema rejects the whole command over any unknown field -- the
# app must neither send these keys nor draw their rows without it.
CAPABILITY_ALARM_SENSOR_TUNING = "alarm_sensor_tuning"
# finest_app/get|set_member_permissions: the owner's per-member switches for
# privileged controls (skip-next-arm, calendar, voice, ...).
# Gated because the surface is meaningless against an appliance that neither
# stores nor enforces the map.
CAPABILITY_MEMBER_PERMISSIONS = "member_permissions"
# register_push_token accepts supports_data_only_push: an Android build that
# renders data-only FCM pushes itself declares so per device, and the sender
# then omits FCM's notification block. Gated because an older schema rejects
# the whole registration over the unknown field -- losing push entirely.
CAPABILITY_PUSH_DATA_ONLY = "push_data_only"
# The presence suite: the household occupancy sensor, the four presence
# definitions, finest_app/alarm_skip_next, and the skip_next_arm flag in the
# alarm overview. Gated because an older appliance rejects the command and
# never sends the flag -- the app must not draw the row.
CAPABILITY_ALARM_PRESENCE = "alarm_presence"
# finest_app/alarm_set_responses + the overview's responses block: owner
# rules mapping a trip cause to safe physical responses (leak -> close the
# valve). Gated because an older appliance rejects the command and never
# executes a rule -- the app must not draw the section.
CAPABILITY_ALARM_RESPONSES = "alarm_responses"
# finest_app/register_snapshot_device_key: enrols the phone's notification
# service extension to fetch a push's signed snapshot URL, which this
# integration then refuses without an enrolled device key (snapshot_access).
# Gated because an older appliance rejects the command -- and sends unsigned
# paths the extension fetches with the app's token, as before.
CAPABILITY_SNAPSHOT_DEVICE_KEY = "snapshot_device_key"
# finest_app/get_doorbell_history: rings and door openings (who, when) for
# the doorbell sheet's History page. Gated because an older appliance rejects
# the command -- the app must not draw the page.
CAPABILITY_DOORBELL_HISTORY = "doorbell_history"
# finest_app/device_statement and finest_app/link_statement: the home signs
# statements with its own key so the app can register as a device of this
# home and the owner can claim it on the Finest account service. Gated
# because an older appliance has no key and rejects the commands.
CAPABILITY_HOME_IDENTITY = "home_identity"
# register_push_token accepts push_public_key and push_key_id, and every
# remote push leaves through the relay sealed to that key (finest-push v1).
# Gated because an older schema rejects the whole registration over the
# unknown fields, and an older appliance sends plaintext pushes directly.
CAPABILITY_PUSH_RELAY_E2E = "push_relay_e2e"
# finest_app/subscribe_entitlement_changes: the home forwards
# finest_app_entitlement_changed ({"reason": ...}) when the push relay first
# refuses a phone because the home or the phone is locked (refund, chargeback,
# failed attestation, any locked standing), and open apps
# fetch their entitlement again at once. Gated because an older appliance
# rejects the command; those apps keep to their own refresh schedule.
CAPABILITY_ENTITLEMENT_EVENTS = "entitlement_events"
# finest_app/subscribe_voice_settings: finest_app_voice_settings_updated for
# every signed-in user. Home Assistant's own subscribe_events refuses
# non-admin users that event, so without this command a resident's app only
# learns that voice was switched on or off at its next reconnect. Gated
# because an older appliance rejects the command; the app then keeps its
# reconnect-time refresh and must not fall back to subscribe_events, which
# only logs a refusal.
CAPABILITY_VOICE_SETTINGS_EVENTS = "voice_settings_events"
# finest_app/refresh_cloud_services (cloud_services.py): asks the account
# service which Nestfi services this home has, now, and switches the
# matching features on or off. The app sends it after a purchase; without the
# capability the home picks a purchase up at its next 15-minute check.
CAPABILITY_CLOUD_SERVICES = "cloud_services"
# The family calendar (docs/family-calendar.md): finest_app/calendar_list,
# calendar_save, calendar_delete, calendar_split, subscribe_calendar,
# calendar_get_settings and calendar_export_ics; the calendar.view /
# calendar.edit member permissions; the silent family_calendar_changed push;
# and the calendar.finest_family entity where the owner lets Home Assistant
# show it. Gated because an older appliance has none of it: the app then
# keeps the calendar hidden in release builds.
CAPABILITY_FAMILY_CALENDAR = "family_calendar"
# finest_app/create_or_prepare_guest_invite accepts feature_permissions
# (owner only), so the invite flow can set what a new member may do — the
# family calendar's Hidden / See only / Can edit — before they first sign in.
# Gated because an older appliance rejects the whole invite over the unknown
# field; the app then sets permissions afterwards, from the member's page.
CAPABILITY_INVITE_FEATURE_PERMISSIONS = "invite_feature_permissions"
# Voice is given per person: the ``voice`` member permission (permissions.py;
# owners and co-owners always have it, residents and guests only when an
# owner allows it, off for new invites, kept by everyone who existed at the
# update). finest_app/get_voice_status answers the caller's own status, with
# allowed_for_you and the reason not_allowed_for_you; the invite,
# upsert_person_access and set_member_permissions take {"voice": bool}; and
# finest_app_voice_settings_updated also fires when someone's voice changes.
# Without it the app shows no voice switch for a member and decides the
# microphone from the home's switch alone, as before.
CAPABILITY_VOICE_PERMISSION = "voice_permission"
# Family calendar alerts kept on the event (docs/family-calendar.md):
# alert_minutes (everyone) and person_alerts (one per person.*) on every
# calendar event, finest_app/calendar_set_alert, and can_set_alerts_for_others
# / person in calendar_get_settings. Owners and co-owners set any alert;
# everyone else only their own. Gated because an older appliance drops the
# fields; the app then keeps alerts on each phone, as before.
CAPABILITY_FAMILY_CALENDAR_ALERTS = "family_calendar_alerts"
# finest_app/get_primary_location_device accepts include_visible_people: a
# member who is not an owner also gets the primary location devices of the
# people their map may show (location_visibility.py). Phones unlink their own
# tracker from person.device_trackers, so without a person's primary another
# member's map has no way to find their phone. Gated because an older
# appliance rejects the unknown field; the app then asks without it, and only
# owners (who always get everyone's) see the household.
CAPABILITY_PEOPLE_PRIMARY_LOCATIONS = "people_primary_locations"
# finest_app/camera_overview, camera_events, camera_recordings and
# camera_media_url (camera_recordings.py): UniFi Protect events, counters,
# recorded spans and signed clip/frame paths. Without it the app shows live
# camera views only (no detections, timeline or Events screen).
CAPABILITY_CAMERA_RECORDINGS = "camera_recordings"
# Clips that play while they download (camera_clip_stream.py): the views
# /api/finest/camera_clip/... and /api/finest/camera_clip_event/... serve a
# Protect export index first with byte ranges, and camera_media_url takes the
# optional "stream" to sign the first. Gated because an older appliance has no
# such views and rejects the unknown field; the app then plays from Home
# Assistant's own video views, downloading each clip whole first.
CAPABILITY_CAMERA_CLIP_STREAM = "camera_clip_stream"
# finest_app/camera_clip_status (camera_clip_stream.py): how far Home
# Assistant is with a clip one of the views above was asked for (Protect
# preparing it, then bytes of total), so the app's loader moves while the
# phone has nothing yet. Gated because an older appliance has no such command;
# the app then estimates that wait from earlier clips.
CAPABILITY_CAMERA_CLIP_STATUS = "camera_clip_status"
# finest_app/get_setup_devices and set_devices_shown (ws_setup.py): the app's
# first-run setup picks which devices the household sees, room by room.
CAPABILITY_SETUP_DEVICES = "setup_devices"
# finest_app/upsert_automation_config waits for the reloaded automation to
# register, pins a new one at automation.<config id>, files it under the
# optional category_name, and answers with the real entity_id and
# category_assigned. Gated because an older appliance rejects the whole save
# over the unknown field; the app then polls for the entity and assigns the
# category itself (app#33).
CAPABILITY_AUTOMATION_SAVE_PLACES_ENTITY = "automation_save_places_entity"
# The passkey begin endpoints take binding "host-v1" and the host the app
# reached, refuse a host that is not one of this home's addresses
# (host_not_recognized), echo it, and verify the assertion against
# SHA-256(challenge || host) (passkey_host_binding.py). Sign-in happens
# before get_capabilities can be asked, so the app learns it from the echo;
# the id is listed so the contract is written down on both sides.
CAPABILITY_PASSKEY_HOST_BINDING = "passkey_host_binding"
# Doors are devices: a member opens a doorbell's door when their device list
# has the door (the doorbell's ringing sensor, by name) or the lock it opens
# (ws_system_automations._doorbell_unlock_allowed); doorbell.unlock is retired.
# The app then lists doors under Doors in the device picker and reads the
# slide's visibility from the device list. Without it the door is the old
# per-person switch and the app keeps the doorbell sensor among Sensors.
CAPABILITY_DOOR_ACCESS = "door_access"

# alarm_set_config takes ``current_code`` / ``forgot_code`` and asks for one of
# them when a PIN exists and is changed, removed or relaxed (ws_alarm.py).
CAPABILITY_ALARM_PIN_CURRENT_CODE = "alarm_pin_current_code"

# list_people_access and upsert_person_access answer with ``access_revision``;
# upsert_person_access takes it back with ``extend_access`` and refuses a save
# made on an older one (``access_changed``).
CAPABILITY_ACCESS_REVISION = "access_revision"

# get_config and save_config answer with ``dashboard_revision``; save_config
# takes ``base_dashboard_revision`` and keeps the stored layout
# (``layoutStaleRejected``) when it has changed since.
CAPABILITY_DASHBOARD_REVISION = "dashboard_revision"

# Finest Remote (remote_tunnel/): get_home_endpoints answers the own home's
# e- address as effective.remote_url with resolution.remote_source
# "finest_proxy" while the owner has chosen Finest Remote or Finest Direct and
# it works (the same answer in both), and the app
# may replace a remote URL it already has with exactly that address
# (COMPATIBILITY.md, "Finest Remote"). get_remote_tunnel / set_remote_tunnel /
# set_remote_tunnel_ha_url are the owner's, for the Finest panel.
CAPABILITY_REMOTE_TUNNEL = "remote_tunnel"

_ALL_CAPABILITIES: tuple[str, ...] = (
    CAPABILITY_CAPABILITIES,
    CAPABILITY_ENTITY_LABELS,
    CAPABILITY_ENTITY_PHOTOS,
    CAPABILITY_DASHBOARD_BACKUPS,
    CAPABILITY_LAN_SSIDS,
    CAPABILITY_VOICE_ASSISTANT,
    CAPABILITY_SLOT_ADMIN,
    CAPABILITY_SCHEDULED_TOGGLE_DOMAINS,
    CAPABILITY_SYSTEM_AUTOMATION_SETTINGS,
    CAPABILITY_DOORBELL_LIVE,
    CAPABILITY_DOORBELL_RING_ID,
    CAPABILITY_DOORBELL_OPEN_ANYTIME,
    CAPABILITY_DOORBELL_ARM_MINUTES,
    CAPABILITY_DOORBELL_ARM_UNTIL_USED,
    CAPABILITY_ALARM_CONFIG,
    CAPABILITY_ALARM_SENSOR_TUNING,
    CAPABILITY_MEMBER_PERMISSIONS,
    CAPABILITY_PUSH_DATA_ONLY,
    CAPABILITY_ALARM_PRESENCE,
    CAPABILITY_ALARM_RESPONSES,
    CAPABILITY_SNAPSHOT_DEVICE_KEY,
    CAPABILITY_DOORBELL_HISTORY,
    CAPABILITY_HOME_IDENTITY,
    CAPABILITY_PUSH_RELAY_E2E,
    CAPABILITY_ENTITLEMENT_EVENTS,
    CAPABILITY_VOICE_SETTINGS_EVENTS,
    CAPABILITY_CLOUD_SERVICES,
    CAPABILITY_FAMILY_CALENDAR,
    CAPABILITY_INVITE_FEATURE_PERMISSIONS,
    CAPABILITY_VOICE_PERMISSION,
    CAPABILITY_FAMILY_CALENDAR_ALERTS,
    CAPABILITY_PEOPLE_PRIMARY_LOCATIONS,
    CAPABILITY_CAMERA_RECORDINGS,
    CAPABILITY_CAMERA_CLIP_STREAM,
    CAPABILITY_CAMERA_CLIP_STATUS,
    CAPABILITY_SETUP_DEVICES,
    CAPABILITY_AUTOMATION_SAVE_PLACES_ENTITY,
    CAPABILITY_PASSKEY_HOST_BINDING,
    CAPABILITY_DOOR_ACCESS,
    CAPABILITY_ALARM_PIN_CURRENT_CODE,
    CAPABILITY_ACCESS_REVISION,
    CAPABILITY_DASHBOARD_REVISION,
    CAPABILITY_REMOTE_TUNNEL,
)


def build_capabilities_payload() -> dict[str, object]:
    return {
        "integration_version": integration_version(),
        "capabilities": list(_ALL_CAPABILITIES),
        "min_app_version": "",
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_capabilities",
    }
)
@websocket_api.async_response
async def ws_get_capabilities(hass, connection, msg):
    connection.send_result(msg["id"], build_capabilities_payload())


def register_websocket_commands(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get_capabilities)
