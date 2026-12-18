"""Per-person device limits, enforced by Home Assistant itself.

A *limited member* is a resident or guest whose invite does not have
"Everything" (``permissions_mode: scoped``). Their Home Assistant user lives
in a group of their own, ``Finest: <name>`` (``ha_groups.py``), and in no
other: it reads every entity (the app keeps drawing the map, weather, sensors
and cameras) and controls only their allowlist -- kinds of device, single
devices, rooms, and a household scene whose every device they may control.
Home Assistant enforces that on everything they do, as themselves: the app's
own ``call_service``, Home Assistant's app, a script or scene they start, and
Assist. Their name is in the logbook. Members with "Everything", owners and
co-owners are in ``system-users``.

After every write Finest asks Home Assistant what the member may now do
(``ha_groups.async_verify_member``). If the write raises or the answer is
wrong, the member goes to Home Assistant's ``system-read-only`` instead
(never more access than before), the failure is recorded for the panel's
People tab (:func:`groups_problem`) and logged.

Rules this module keeps:

* A Home Assistant administrator's groups are never changed (an adopted login
  can be one). Only the app limits them, and the panel says so.
* Paused, revoked and expired members go to ``system-read-only`` (their
  Finest group is dropped): Home Assistant's own permission check never reads
  ``is_active``, so a member whose access ended kept controlling devices
  through any session or webhook left over (VARIANTS-2/4). Resuming,
  restoring or extending re-applies the right group. Owners and co-owners
  are never moved this way.
* Finest moves a member *up* from ``system-read-only`` (to their own group or
  to ``system-users``) only when the owner just changed them, when they are an
  owner or co-owner, or when Finest itself put them there (``MARKER_KEY`` on
  their row; the 1.6.8 development builds set it too, so those members move
  to their own group at the first start). A user an administrator made read-only
  by hand stays read-only at the startup reconcile. A member in a Finest group
  is Finest's to move.
* Finest's groups go when they are no longer needed: the member is deleted,
  gets Everything, or becomes an owner or co-owner, and at the startup
  reconcile any ``finest-`` group without a member row or without a user.
  :func:`async_release_all` undoes everything when the integration is removed.

See ``docs/roles-and-authorization.md`` and SEC-20 in
``docs/security-model.md``.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import time
from typing import Any

from . import config_storage as fcfg
from . import ha_groups
from . import owner_resident_storage as ors
from . import scene_bootstrap
from .session_storage import (
    _guest_slot_is_expired,
    _persist_config_store,
    _read_guest_settings_for_username,
    _username_is_configured_owner_or_co_owner,
)
from .ws_auth import (
    _co_owner_person_ids_from_data,
    _co_owner_usernames_from_data,
    _find_slot_storage_key_for_session,
    _get_ha_user_for_username,
    _get_user_entry,
    _main_owner_person_ids,
    _owner_usernames_from_data,
    _resolved_person_entity_id_for_storage_row,
    _username_matches_configured_owner_lists,
)
from .ws_common import _norm_username, _session_identity_candidates

try:  # Home Assistant's own ids; the literals are the fallback for tests.
    from homeassistant.auth.const import (
        GROUP_ID_ADMIN,
        GROUP_ID_READ_ONLY,
        GROUP_ID_USER,
    )
except Exception:  # noqa: BLE001
    GROUP_ID_ADMIN = "system-admin"
    GROUP_ID_USER = "system-users"
    GROUP_ID_READ_ONLY = "system-read-only"

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

#: On a member's config-store row: the group Finest last put this user in
#: (their ``finest-`` group, or ``system-read-only`` after a fail-safe), so it
#: may move them on again.
MARKER_KEY = "ha_group_set_by_finest"

#: ``hass.data[DOMAIN]`` key: storage key -> why Home Assistant refused.
_FAILURES_KEY = "member_group_failures"

#: The panel's warning while any member is read-only because of a failure.
GROUPS_PROBLEM_TEXT = (
    "Home Assistant didn't accept Finest's per-person limits, so limited members "
    "are read-only until this is fixed. Update Finest."
)

# What async_apply_member_group did.
STATUS_SET_LIMITED = "set_limited"
STATUS_SET_USERS = "set_users"
STATUS_READ_ONLY_FALLBACK = "read_only_fallback"
STATUS_UNCHANGED = "unchanged"
STATUS_HA_ADMIN = "ha_admin"
STATUS_INACTIVE = "inactive"
STATUS_SET_INACTIVE = "set_inactive_read_only"
STATUS_NO_USER = "no_user"
STATUS_SYSTEM_USER = "system_user"
STATUS_KEPT_READ_ONLY = "kept_read_only"
STATUS_FAILED = "failed"
STATUS_NO_SLOT = "no_slot"

CHANGED_STATUSES = frozenset(
    {STATUS_SET_LIMITED, STATUS_SET_USERS, STATUS_READ_ONLY_FALLBACK, STATUS_SET_INACTIVE}
)

_STATUS_LOG = {
    STATUS_SET_LIMITED: "their own Finest group (limited to chosen devices)",
    STATUS_SET_USERS: "Users (controls every device)",
    STATUS_READ_ONLY_FALLBACK: "Read Only (Home Assistant refused their Finest group)",
    STATUS_SET_INACTIVE: "Read Only (their access is paused, ended or expired)",
}

#: A domain no allowlist names, for the "may not control" probe.
_PROBE_DOMAIN = "finest_probe"


# --- who is limited ---------------------------------------------------------


def slot_is_limited(slot: dict[str, Any] | None) -> bool:
    """A slot without "Everything" (``permissions_mode`` other than ``all``)."""
    if not isinstance(slot, dict):
        return False
    return str(slot.get("permissions_mode") or "all") != "all"


def slot_is_inactive(slot: dict[str, Any] | None, *, now_ts: float | None = None) -> bool:
    if not isinstance(slot, dict):
        return False
    if bool(slot.get("revoked")) or bool(slot.get("account_on_hold")):
        return True
    return _guest_slot_is_expired(time.time() if now_ts is None else now_ts, slot)


def wants_own_group(slot: dict[str, Any] | None, *, privileged: bool) -> bool:
    """A limited member gets their own group; everyone else ``system-users``."""
    return not privileged and slot_is_limited(slot)


def user_group_ids(user) -> list[str]:
    out: list[str] = []
    for group in getattr(user, "groups", None) or []:
        gid = str(getattr(group, "id", group) or "").strip()
        if gid and gid not in out:
            out.append(gid)
    return out


def user_is_ha_admin(user) -> bool:
    """A Home Assistant administrator (or the instance owner)."""
    if user is None:
        return False
    if bool(getattr(user, "is_owner", False)) or bool(getattr(user, "is_admin", False)):
        return True
    return GROUP_ID_ADMIN in user_group_ids(user)


def ha_group_label(user) -> str:
    """``admin`` / ``finest`` / ``read_only`` / ``users`` / ``none`` for the panel."""
    if user is None:
        return "none"
    if user_is_ha_admin(user):
        return "admin"
    groups = user_group_ids(user)
    if any(ha_groups.is_finest_group_id(g) for g in groups):
        return "finest"
    if GROUP_ID_READ_ONLY in groups and GROUP_ID_USER not in groups:
        return "read_only"
    if GROUP_ID_USER in groups:
        return "users"
    return "none"


def ha_group_name(user) -> str:
    """The name Home Assistant shows for the user's group ("Finest: Jelena")."""
    names = [
        str(getattr(g, "name", "") or getattr(g, "id", "") or "")
        for g in getattr(user, "groups", None) or []
    ]
    return ", ".join(n for n in names if n)


# --- what went wrong, for the panel ------------------------------------------


def _failures(hass) -> dict[str, str]:
    root = hass.data.setdefault(DOMAIN, {}) if isinstance(getattr(hass, "data", None), dict) else {}
    return root.setdefault(_FAILURES_KEY, {})


def record_failure(hass, storage_key: str, error: str) -> None:
    _failures(hass)[_norm_username(storage_key) or storage_key] = str(error)[:300]


def clear_failure(hass, storage_key: str) -> None:
    _failures(hass).pop(_norm_username(storage_key) or storage_key, None)


def groups_problem(hass) -> dict[str, Any] | None:
    """``{"message", "members", "errors"}`` while any member fell back to Read Only."""
    failures = dict(_failures(hass))
    if not failures:
        return None
    return {
        "message": GROUPS_PROBLEM_TEXT,
        "members": sorted(failures),
        "errors": failures,
    }


# --- the member's policy, and checking Home Assistant took it ----------------


def _state_entity_ids(hass, domain: str | None = None) -> list[str]:
    states = getattr(hass, "states", None)
    try:
        ids = states.async_entity_ids(domain) if domain else states.async_entity_ids()
    except Exception:  # noqa: BLE001 - fakes and odd cores: fall back to async_all
        try:
            ids = [s.entity_id for s in states.async_all(domain)]
        except Exception:  # noqa: BLE001
            ids = []
    return sorted(str(e).strip().lower() for e in ids or [] if str(e or "").strip())


def member_policy(hass, slot: dict[str, Any] | None) -> dict[str, Any]:
    """The member's group policy: read everything, control their allowlist.

    A household scene the member was not given by name goes in too when
    every device it sets is theirs (:func:`member_may_control`), so starting
    it works as it does in the app.
    """
    slot = slot if isinstance(slot, dict) else {}
    domains = [str(d) for d in slot.get("allowed_domains") or []]
    entity_ids = [str(e) for e in slot.get("allowed_entity_ids") or []]
    if "scene" not in {d.strip().lower() for d in domains}:
        for scene_id in _state_entity_ids(hass, "scene"):
            if scene_id in entity_ids:
                continue
            if member_may_control(hass, slot, scene_id):
                entity_ids.append(scene_id)
    return ha_groups.build_policy(
        domains=domains,
        entity_ids=entity_ids,
        area_ids=[str(a) for a in slot.get("allowed_area_ids") or []],
    )


def probe_entities(hass, slot, policy: dict[str, Any]) -> tuple[str | None, str]:
    """One entity the member may control (or None) and one they may not.

    Real entities first, judged by Finest's own checker, so the verify step
    also proves Finest and Home Assistant agree; made-up ids when the home has
    none.
    """
    allowed: str | None = None
    denied: str | None = None
    for eid in _state_entity_ids(hass):
        if member_may_control(hass, slot, eid):
            allowed = allowed or eid
        else:
            denied = denied or eid
        if allowed and denied:
            break
    rules = policy.get("entities") or {}
    domains = sorted((rules.get("domains") or {}).keys())
    if allowed is None:
        listed = sorted((rules.get("entity_ids") or {}).keys())
        if listed:
            allowed = listed[0]
        elif domains:
            allowed = f"{domains[0]}.{_PROBE_DOMAIN}"
    if denied is None:
        probe_domain = _PROBE_DOMAIN
        while probe_domain in domains:
            probe_domain += "_x"
        denied = f"{probe_domain}.not_allowed"
    return allowed, denied


# --- applying it to one user ---------------------------------------------------


async def _fail_safe(hass, user, group_id: str, storage_key: str, exc: BaseException) -> str:
    """Home Assistant did not take the member's group: Read Only instead."""
    label = getattr(user, "name", "") or getattr(user, "id", "")
    record_failure(hass, storage_key, f"{type(exc).__name__}: {exc}")
    _LOGGER.error(
        "Finest: Home Assistant did not accept the per-person limits for %s (%s), "
        "so they are read-only until this is fixed. Update Finest.",
        label,
        exc,
    )
    try:
        await hass.auth.async_update_user(user, group_ids=[GROUP_ID_READ_ONLY])
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not make %s read-only either", label)
        return STATUS_FAILED
    try:
        await ha_groups.async_remove_group(hass, group_id)
    except Exception:  # noqa: BLE001 - the group is empty now; the reconcile retries
        _LOGGER.debug("Finest: could not remove %s after the fail-safe", group_id, exc_info=True)
    return STATUS_READ_ONLY_FALLBACK


async def async_apply_member_group(
    hass,
    user,
    slot: dict[str, Any] | None,
    *,
    privileged: bool,
    allow_upgrade: bool,
    storage_key: str = "",
    display_name: str = "",
) -> str:
    """Put ``user`` in the group its slot and role call for. Idempotent."""
    if user is None:
        return STATUS_NO_USER
    if bool(getattr(user, "system_generated", False)):
        return STATUS_SYSTEM_USER
    if user_is_ha_admin(user):
        return STATUS_HA_ADMIN
    key = _norm_username(storage_key or (slot or {}).get("username") or getattr(user, "name", ""))
    current = user_group_ids(user)
    if slot_is_inactive(slot):
        if privileged:
            return STATUS_INACTIVE
        if current == [GROUP_ID_READ_ONLY]:
            return STATUS_INACTIVE
        try:
            await hass.auth.async_update_user(user, group_ids=[GROUP_ID_READ_ONLY])
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Finest: could not make %s read-only after their access ended",
                getattr(user, "name", ""),
            )
            return STATUS_FAILED
        for gid in current:
            if ha_groups.is_finest_group_id(gid):
                await _remove_group_quietly(hass, gid)
        return STATUS_SET_INACTIVE
    in_finest_group = any(ha_groups.is_finest_group_id(g) for g in current)
    hand_set_read_only = (
        GROUP_ID_READ_ONLY in current and not in_finest_group and not allow_upgrade
    )

    if not wants_own_group(slot, privileged=privileged):
        own = ha_groups.group_id_for(key) if key else ""
        if current == [GROUP_ID_USER]:
            if own and ha_groups.get_group(hass, own) is not None:
                await _remove_group_quietly(hass, own)
            return STATUS_UNCHANGED
        if hand_set_read_only:
            return STATUS_KEPT_READ_ONLY
        try:
            await hass.auth.async_update_user(user, group_ids=[GROUP_ID_USER])
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not move %s to Users", getattr(user, "name", ""))
            return STATUS_FAILED
        for gid in [g for g in current if ha_groups.is_finest_group_id(g)] + ([own] if own else []):
            await _remove_group_quietly(hass, gid)
        clear_failure(hass, key)
        return STATUS_SET_USERS

    if hand_set_read_only:
        return STATUS_KEPT_READ_ONLY
    group_id = ""
    try:
        # Inside the fail-safe: a key the id cannot be made from must leave
        # the member read-only, not in the group they were created in (SEC-57).
        group_id = ha_groups.group_id_for(key)
        name = ha_groups.group_name_for(display_name, key)
        policy = member_policy(hass, slot)
        _group, changed = await ha_groups.async_upsert_group(hass, group_id, name, policy)
        moved = current != [group_id]
        if moved:
            await hass.auth.async_update_user(user, group_ids=[group_id])
        allowed, denied = probe_entities(hass, slot, policy)
        await ha_groups.async_verify_member(
            hass,
            str(user.id),
            group_id,
            policy,
            allowed_probe=allowed,
            denied_probe=denied,
        )
    except Exception as exc:  # noqa: BLE001 - any surprise: fail safe
        return await _fail_safe(hass, user, group_id, key, exc)
    clear_failure(hass, key)
    for gid in current:
        if gid != group_id and ha_groups.is_finest_group_id(gid):
            await _remove_group_quietly(hass, gid)
    return STATUS_SET_LIMITED if (changed or moved) else STATUS_UNCHANGED


async def _remove_group_quietly(hass, group_id: str) -> None:
    try:
        await ha_groups.async_remove_group(hass, group_id)
    except Exception:  # noqa: BLE001 - the startup reconcile tries again
        _LOGGER.warning("Finest: could not remove the Home Assistant group %s", group_id, exc_info=True)


# --- applying it to stored members -------------------------------------------


def slot_row_is_privileged(hass, data: dict, storage_key: str, person_id: str) -> bool:
    """Owner or co-owner, by person id or by login name."""
    pid = str(person_id or "").strip().lower()
    if pid.startswith("person."):
        owner_ids = {str(p).strip().lower() for p in _main_owner_person_ids(data, hass=hass)}
        co_ids = {
            str(p).strip().lower() for p in _co_owner_person_ids_from_data(data, hass=hass)
        }
        if pid in owner_ids or pid in co_ids:
            return True
    return _username_is_configured_owner_or_co_owner(data, hass, storage_key)


async def _ha_user_for_slot(hass, person_id: str, username: str):
    """The Home Assistant user behind a row: its login first, then its person.

    The one lookup for "which user is this row" (``__init__``'s
    ``_get_ha_user_for_guest_slot`` wraps it and raises instead of ``None``).
    """
    if username:
        try:
            return await _get_ha_user_for_username(hass, username)
        except Exception:  # noqa: BLE001
            pass
    try:
        state = hass.states.get(person_id) if person_id else None
        user_id = str(((state.attributes or {}) if state else {}).get("user_id") or "").strip()
        if user_id:
            return await hass.auth.async_get_user(user_id)
    except Exception:  # noqa: BLE001
        pass
    return None


def _slot_person_id(hass, data: dict, storage_key: str, entry: dict) -> str:
    pid = _resolved_person_entity_id_for_storage_row(hass, data, storage_key, entry)
    return pid if pid.startswith("person.") else f"person.{storage_key}"


def _display_name(hass, slot: dict, person_id: str, storage_key: str) -> str:
    name = str((slot or {}).get("display_name") or "").strip()
    if name:
        return name
    try:
        state = hass.states.get(person_id) if person_id else None
        name = str(((state.attributes or {}) if state else {}).get("friendly_name") or "").strip()
    except Exception:  # noqa: BLE001
        name = ""
    return name or storage_key


async def async_sync_member_group(
    hass,
    data: dict,
    storage_key: str,
    *,
    explicit: bool,
    user=None,
    persist: bool = True,
) -> str:
    """Apply the right Home Assistant group to one stored member.

    ``explicit`` is True right after the owner changed this member (invite,
    Change access, adopt, give access back): their choice may move a user up
    from read-only. The startup reconcile passes False.
    """
    sk = _norm_username(storage_key)
    entry = _get_user_entry(data, sk) if sk else None
    if not isinstance(entry, dict):
        return STATUS_NO_SLOT
    person_id = _slot_person_id(hass, data, sk, entry)
    slot = _read_guest_settings_for_username(data, sk, person_id, hass=hass)
    if user is None:
        user = await _ha_user_for_slot(hass, person_id, str(slot.get("username") or sk))
    privileged = slot_row_is_privileged(hass, data, sk, person_id)
    if privileged and slot_is_inactive(slot) and not _row_is_main_owner(
        hass, data, sk, person_id
    ):
        # A co-owner who is paused or ended is read-only like anyone else; the
        # owner cannot be paused (SEC-75).
        privileged = False
    marked = bool(entry.get(MARKER_KEY))
    status = await async_apply_member_group(
        hass,
        user,
        slot,
        privileged=privileged,
        # Owners and co-owners always control everything.
        allow_upgrade=explicit or marked or privileged,
        storage_key=sk,
        display_name=_display_name(hass, slot, person_id, sk),
    )
    want_marker: str | None = entry.get(MARKER_KEY)
    if status == STATUS_SET_LIMITED or (
        status == STATUS_UNCHANGED and wants_own_group(slot, privileged=privileged)
    ):
        want_marker = ha_groups.group_id_for(sk)
    elif status in (STATUS_READ_ONLY_FALLBACK, STATUS_SET_INACTIVE):
        # Finest put them there, so resuming or the startup reconcile may move
        # them up again.
        want_marker = GROUP_ID_READ_ONLY
    elif status == STATUS_SET_USERS or (
        status == STATUS_UNCHANGED and not wants_own_group(slot, privileged=privileged)
    ):
        want_marker = None
    dirty = want_marker != entry.get(MARKER_KEY)
    if dirty:
        if want_marker:
            entry[MARKER_KEY] = want_marker
        else:
            entry.pop(MARKER_KEY, None)
    if status in CHANGED_STATUSES:
        _LOGGER.info("Finest: %s is now in Home Assistant's %s", sk, _STATUS_LOG[status])
    if dirty:
        data[sk] = entry
        if persist:
            await _persist_config_store(hass, data)
    return status


def _member_rows(data: dict):
    for key in sorted(k for k in list(data.keys()) if isinstance(k, str)):
        entry = data.get(key)
        if not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        yield key, entry


async def async_remove_member_group(hass, storage_key: str) -> bool:
    """Drop a member's Finest group (they were deleted). Never raises."""
    sk = _norm_username(storage_key)
    if not sk:
        return False
    clear_failure(hass, sk)
    try:
        return await ha_groups.async_remove_group(hass, ha_groups.group_id_for(sk))
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Finest: could not remove the Home Assistant group of %s", sk, exc_info=True)
        return False


async def async_remove_orphan_groups(hass, data: dict) -> list[str]:
    """Remove ``finest-`` groups with no member row, or with nobody in them."""
    rows = {ha_groups.group_id_for(_norm_username(k)) for k, _ in _member_rows(data)}
    removed: list[str] = []
    for group in ha_groups.finest_groups(hass):
        if group["id"] in rows and group["user_ids"]:
            continue
        try:
            if await ha_groups.async_remove_group(hass, group["id"]):
                removed.append(group["id"])
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Finest: could not remove the unused group %s", group["id"], exc_info=True)
    return removed


async def async_reconcile_member_groups(hass, data: dict, *, reason: str) -> dict[str, str]:
    """Apply the right group to every stored member, clean up; log what changed."""
    results: dict[str, str] = {}
    dirty = False
    for key, entry in _member_rows(data):
        before = entry.get(MARKER_KEY)
        status = await async_sync_member_group(
            hass, data, key, explicit=False, persist=False
        )
        results[_norm_username(key)] = status
        if (data.get(key) or {}).get(MARKER_KEY) != before:
            dirty = True
    # A failure is only current while that member is still on the fallback.
    for key in list(_failures(hass)):
        if results.get(key) not in (STATUS_READ_ONLY_FALLBACK, STATUS_FAILED):
            clear_failure(hass, key)
    removed = await async_remove_orphan_groups(hass, data)
    changed = {k: v for k, v in results.items() if v in CHANGED_STATUSES}
    if changed or removed:
        _LOGGER.info(
            "Finest: checked who may control devices (%s): %s%s",
            reason,
            ", ".join(f"{k} -> {_STATUS_LOG[v]}" for k, v in sorted(changed.items())) or "no moves",
            f"; removed unused groups {', '.join(removed)}" if removed else "",
        )
        # Nobody pressed anything: say it where the owner looks.
        from . import ha_changes  # noqa: PLC0415

        ha_changes.log_entry(
            hass,
            "Finest updated Home Assistant groups: "
            + (
                ", ".join(f"{k} is now in {_STATUS_LOG[v]}" for k, v in sorted(changed.items()))
                or "nobody moved"
            )
            + (f"; removed unused groups {', '.join(removed)}" if removed else ""),
        )
    else:
        _LOGGER.debug("Finest: member groups already right (%s)", reason)
    if dirty:
        await _persist_config_store(hass, data)
    return results


async def async_release_all(hass, data: dict | None) -> dict[str, Any]:
    """Undo Finest's groups: the integration is being removed.

    Everyone in a Finest group, and everyone Finest made read-only, goes back
    to ``system-users`` (Finest no longer manages them, and a stranded
    read-only household account is a support call); then every ``finest-``
    group is deleted. Markers are cleared so a later re-install starts clean.
    """
    moved: list[str] = []
    marked_user_ids: set[str] = set()
    rows = list(_member_rows(data)) if isinstance(data, dict) else []
    for key, entry in rows:
        if entry.get(MARKER_KEY) != GROUP_ID_READ_ONLY:
            continue
        person_id = _slot_person_id(hass, data, key, entry)
        user = await _ha_user_for_slot(hass, person_id, key)
        if user is not None and user_group_ids(user) == [GROUP_ID_READ_ONLY]:
            marked_user_ids.add(str(user.id))
    try:
        users = await hass.auth.async_get_users()
    except Exception:  # noqa: BLE001
        users = []
    for user in users or []:
        groups = user_group_ids(user)
        if user_is_ha_admin(user) or bool(getattr(user, "system_generated", False)):
            continue
        if any(ha_groups.is_finest_group_id(g) for g in groups) or str(user.id) in marked_user_ids:
            try:
                await hass.auth.async_update_user(user, group_ids=[GROUP_ID_USER])
                moved.append(getattr(user, "name", "") or str(user.id))
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Finest: could not move %s back to Users", getattr(user, "name", ""))
    removed: list[str] = []
    for group in ha_groups.finest_groups(hass):
        try:
            if await ha_groups.async_remove_group(hass, group["id"]):
                removed.append(group["id"])
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not remove the Home Assistant group %s", group["id"])
    for _key, entry in rows:
        entry.pop(MARKER_KEY, None)
    _failures(hass).clear()
    _LOGGER.info(
        "Finest was removed: moved %s back to Users; removed groups %s",
        ", ".join(sorted(moved)) or "nobody",
        ", ".join(removed) or "none",
    )
    return {"moved": moved, "removed": removed}


# --- which devices a limited member may control ----------------------------


def entity_area_id(hass, entity_id: str) -> str | None:
    """The room that counts for an entity's allowlist: its **device's** area.

    This is Home Assistant's own rule for ``area_ids`` in a group policy
    (``homeassistant.auth.permissions.entities._lookup_area``): an entity
    without a device is in no room, and an entity's own area override is
    ignored. Finest decides the same way, so the app, the scheduled toggles
    and Home Assistant agree.

    Home Assistant 2026.11 added child devices, which inherit their parent's
    area when they have none, and ``_lookup_area`` now asks
    ``device_registry.async_get_effective_area_id``. Use that same function
    where it exists so the two cannot drift; older releases have no child
    devices, so the device's own area is the whole rule there.
    """
    from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    eid = str(entity_id or "").strip().lower()
    if not eid:
        return None
    entry = er.async_get(hass).async_get(eid)
    if entry is None:
        return None
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is None:
            return None
        effective = getattr(dr, "async_get_effective_area_id", None)
        if effective is not None:
            return effective(hass, device) or None
        return device.area_id or None
    return None


def slot_allows_entity(hass, slot: dict[str, Any] | None, entity_id: str) -> bool:
    """The allowlist, rooms included. ``None`` slot fails closed."""
    return scene_bootstrap.slot_allows_entity_id(
        slot,
        entity_id,
        fail_closed_without_slot=True,
        area_id_of=lambda eid: entity_area_id(hass, eid),
    )


def scene_member_entity_ids(hass, scene_entity_id: str) -> list[str]:
    state = hass.states.get(scene_entity_id)
    raw = ((state.attributes or {}) if state else {}).get("entity_id") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(e).strip().lower() for e in raw if str(e or "").strip()]


def member_may_control(hass, slot: dict[str, Any] | None, entity_id: str) -> bool:
    """Control check for one entity, as the group policy and scheduled toggles see it.

    A scene the member was not given by name is still theirs to start when
    every device it sets is: the app shows household scenes to everyone, and a
    scene is only a shortcut for setting those devices.
    """
    eid = str(entity_id or "").strip().lower()
    if slot_allows_entity(hass, slot, eid):
        return True
    if eid.startswith("scene."):
        members = scene_member_entity_ids(hass, eid)
        return bool(members) and all(
            slot_allows_entity(hass, slot, member) for member in members
        )
    return False


@dataclass(slots=True)
class MemberScope:
    """What a signed-in session may control, as Finest sees it."""

    limited: bool
    reason: str  # owner | ha_admin | everything | not_a_member | limited | no_user
    storage_key: str = ""
    slot: dict[str, Any] | None = None
    inactive: bool = False

    def may_control(self, hass, entity_id: str) -> bool:
        if self.inactive:
            return False
        if not self.limited:
            return True
        return member_may_control(hass, self.slot, entity_id)

    def holds_by_name(self, entity_id: str) -> bool:
        """Like :meth:`may_control`, but a limited member only by the single
        device itself: not by its kind or room. For a doorbell's door, where
        giving every binary sensor must not hand out every door."""
        if self.inactive:
            return False
        if not self.limited:
            return True
        eid = str(entity_id or "").strip().lower()
        return eid in {
            str(e).strip().lower()
            for e in ((self.slot or {}).get("allowed_entity_ids") or [])
            if str(e or "").strip()
        }


def _session_is_owner_or_co_owner(hass, data: dict, user, person_id: str) -> bool:
    pid = str(person_id or "").strip().lower()
    if pid.startswith("person."):
        if pid in {str(p).strip().lower() for p in _main_owner_person_ids(data, hass=hass)}:
            return True
        if pid in {
            str(p).strip().lower() for p in _co_owner_person_ids_from_data(data, hass=hass)
        }:
            return True
    return _username_matches_configured_owner_lists(
        _session_identity_candidates(user),
        _owner_usernames_from_data(data, hass=hass),
        _co_owner_usernames_from_data(data, hass=hass),
    )


def _row_is_main_owner(hass, data: dict, storage_key: str, person_id: str) -> bool:
    """Whether a row is the home's owner (not a co-owner)."""
    sk = _norm_username(storage_key)
    if sk in {_norm_username(u) for u in _owner_usernames_from_data(data, hass=hass)}:
        return True
    pid = str(person_id or "").strip().lower()
    return pid.startswith("person.") and pid in {
        str(p).strip().lower() for p in _main_owner_person_ids(data, hass=hass)
    }


def session_is_held_co_owner(hass, data: dict, user) -> bool:
    """A co-owner whose access is paused or ended: no owner authority (SEC-75).

    Pausing ends Finest's sessions and leaves the login; through any other
    session they kept every owner command, lifting their own pause included.
    """
    storage_key = _find_slot_storage_key_for_session(hass, data, user)
    entry = _get_user_entry(data, storage_key) if storage_key else None
    if not isinstance(entry, dict) or not slot_is_inactive(entry):
        return False
    return not _row_is_main_owner(
        hass, data, storage_key, _slot_person_id(hass, data, storage_key, entry)
    )


def session_scope(hass, data: dict, user) -> MemberScope:
    """Who this session is, for device control. Identity from the session only."""
    if user is None:
        return MemberScope(limited=True, reason="no_user", inactive=True)
    if user_is_ha_admin(user):
        return MemberScope(limited=False, reason="ha_admin")
    storage_key = _find_slot_storage_key_for_session(hass, data, user)
    entry = _get_user_entry(data, storage_key) if storage_key else None
    person_id = (
        _slot_person_id(hass, data, storage_key, entry) if isinstance(entry, dict) else ""
    )
    if _session_is_owner_or_co_owner(
        hass, data, user, person_id
    ) and not session_is_held_co_owner(hass, data, user):
        return MemberScope(limited=False, reason="owner", storage_key=storage_key)
    if not isinstance(entry, dict):
        # Not a Finest member: whatever Home Assistant allows this user.
        return MemberScope(limited=False, reason="not_a_member")
    slot = _read_guest_settings_for_username(data, storage_key, person_id, hass=hass)
    if not slot_is_limited(slot):
        return MemberScope(
            limited=False,
            reason="everything",
            storage_key=storage_key,
            slot=slot,
            inactive=slot_is_inactive(slot),
        )
    return MemberScope(
        limited=True,
        reason="limited",
        storage_key=storage_key,
        slot=slot,
        inactive=slot_is_inactive(slot),
    )


async def async_session_may_control(
    hass, user, entity_id: str, *, by_name_only: bool = False
) -> bool:
    """Whether this session's user may control ``entity_id``, by both rules.

    For an action Finest runs itself on a member's behalf (the doorbell's
    unlock, a timer): Home Assistant never checks those against the member,
    because the call carries no user. So both answers are asked here: Home
    Assistant's own (``user.permissions``, which also covers a member an
    administrator made read-only and Finest's fail-safe), and Finest's
    allowlist and paused/expired state (:func:`session_scope`). A Home
    Assistant administrator passes the first; Finest does not limit one either.
    ``by_name_only`` asks Finest's side with :meth:`MemberScope.holds_by_name`.
    Identity comes from the session only.
    """
    eid = str(entity_id or "").strip().lower()
    if user is None or not eid or "." not in eid:
        return False
    if not getattr(user, "is_active", False):
        return False
    if not user_is_ha_admin(user):
        try:
            from homeassistant.auth.permissions.const import (  # noqa: PLC0415
                POLICY_CONTROL,
            )

            if not user.permissions.check_entity(eid, POLICY_CONTROL):
                return False
        except Exception:  # noqa: BLE001 - no answer is no
            return False
    from .ws_auth import _load_config_store  # noqa: PLC0415

    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - a broken store must deny, not crash
        _LOGGER.exception(
            "Finest: could not read the household settings, so %s is refused", eid
        )
        return False
    scope = session_scope(hass, data, user)
    if by_name_only:
        return scope.holds_by_name(eid)
    return scope.may_control(hass, eid)
