"""Finest's own Home Assistant groups: one per member limited to chosen devices.

A limited member (a resident or guest without "Everything") is put in a group
of their own, id ``finest-<storage key>``, name ``Finest: <display name>``,
whose policy reads every entity and controls only their allowlist::

    {"entities": {"all": {"read": True},
                  "domains": {"light": True},
                  "entity_ids": {"switch.kettle": True},
                  "area_ids": {"kitchen": True}}}

Home Assistant then enforces it on every call the member makes, as
themselves: the WebSocket API, ``homeassistant.turn_on``, scripts and scenes
they start, and Assist (which calls one entity at a time with their context).

How Home Assistant reads that policy (``homeassistant.auth.permissions``):
``compile_policy`` tries ``entity_ids``, ``device_ids``, ``area_ids``,
``domains``, then ``all``, and the first lookup with an opinion wins. A listed
entity, domain or area answers ``True`` for every key; anything else falls
through to ``all``, which answers ``True`` for ``read`` and nothing (deny) for
``control`` and ``edit``. A category set to plain ``True`` would allow
*everything*, so :func:`build_policy` only ever writes per-key dicts and
leaves an empty category out. ``area_ids`` matches an entity by its
**device's** area only (``_lookup_area``); Finest's own checker
(``member_access.entity_area_id``) uses the same rule.

Home Assistant has no public API for creating groups, so this module is the
one place that writes to its auth store directly. What it relies on
(Home Assistant 2026.8):

* ``hass.auth._store`` -- the ``AuthStore``; ``._groups`` (``dict[id, Group]``)
  and ``._users`` (``dict[id, User]``), and ``._async_schedule_save()``, which
  saves both on its usual delay (``_data_to_save`` writes a non-system group's
  ``policy``).
* ``homeassistant.auth.models.Group(name, policy, id, system_generated)``.
* ``User.permissions`` and ``User.is_admin`` are cached properties; changing a
  group's policy in place does not reset them, so every member of the group
  gets ``User.invalidate_cache()``. Moving a user between groups goes through
  the public ``hass.auth.async_update_user(user, group_ids=[...])``, whose
  ``groups`` setter invalidates the cache itself.
* ``AuthStore.async_load`` looks up every saved ``group_ids`` entry and
  fails on an unknown one, so a group is only ever removed once no user is in
  it (:func:`async_remove_group` moves stragglers to Read Only first).

Every write is checked afterwards (``member_access`` asks the member's live
``user.permissions``); anything unexpected raises :class:`GroupWriteError`,
and the caller falls back to Home Assistant's Read Only group -- never more
access than before. See SEC-20 in ``docs/security-model.md``.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

GROUP_ID_PREFIX = "finest-"
GROUP_NAME_PREFIX = "Finest: "

try:  # Home Assistant's own ids; the literals are the fallback for tests.
    from homeassistant.auth.const import GROUP_ID_READ_ONLY
except Exception:  # noqa: BLE001
    GROUP_ID_READ_ONLY = "system-read-only"


class GroupWriteError(Exception):
    """Home Assistant's auth store did not take a Finest group change."""


# --- names and policy ---------------------------------------------------------


def group_id_for(storage_key: str) -> str:
    """``finest-<storage key>``: stable for the member's whole life, and one
    group per member.

    The id used to be the key with every run of characters outside
    ``[a-z0-9_.-]`` turned into ``-``: ``ana maria`` and ``ana-maria`` shared
    one group, so the second member's device list overwrote the first's, and a
    key with no ASCII letter or digit (``марко``, an adopted login) raised
    here, outside the fail-safe, and left a limited member in the group they
    were created in, with control of everything (SEC-57). A key already in
    that alphabet keeps its id; any other gets a hash of the whole key after a
    ``~``, which no plain key contains (``config_storage.user_dir_name`` does
    the same for folders).
    """
    key = str(storage_key or "").strip().lower()
    if not key:
        raise ValueError("A member needs a storage key for a group.")
    slug = re.sub(r"[^a-z0-9_.-]+", "-", key).strip("-")
    if slug == key:
        return f"{GROUP_ID_PREFIX}{slug}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{GROUP_ID_PREFIX}{slug or 'member'}~{digest}"


def group_name_for(display_name: str, storage_key: str = "") -> str:
    name = str(display_name or "").strip() or str(storage_key or "").strip() or "member"
    return f"{GROUP_NAME_PREFIX}{name}"


def is_finest_group_id(group_id: Any) -> bool:
    return isinstance(group_id, str) and group_id.startswith(GROUP_ID_PREFIX)


def _clean(values) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        value = str(raw or "").strip().lower()
        if value and value not in out:
            out.append(value)
    return sorted(out)


def build_policy(
    *,
    domains=(),
    entity_ids=(),
    area_ids=(),
) -> dict[str, Any]:
    """Read everything; control and edit only what is listed."""
    entities: dict[str, Any] = {"all": {"read": True}}
    for key, values in (
        ("entity_ids", [e for e in _clean(entity_ids) if "." in e]),
        ("area_ids", _clean(area_ids)),
        ("domains", _clean(domains)),
    ):
        if values:
            entities[key] = {value: True for value in values}
    return {"entities": entities}


def validate_policy(policy: dict[str, Any]) -> None:
    """Home Assistant's own schema, plus "no category is a blanket True"."""
    from homeassistant.auth.permissions import POLICY_SCHEMA  # noqa: PLC0415

    try:
        POLICY_SCHEMA(policy)
    except Exception as exc:  # noqa: BLE001
        raise GroupWriteError(f"Home Assistant rejects the policy: {exc}") from exc
    entities = policy.get("entities")
    if not isinstance(entities, dict):
        raise GroupWriteError("The policy has no entity rules.")
    for key, value in entities.items():
        if key == "all":
            if value != {"read": True}:
                raise GroupWriteError("The policy must only read everything.")
        elif not isinstance(value, dict) or any(v is not True for v in value.values()):
            raise GroupWriteError(f"The policy's {key} must list single items.")


# --- the auth store -----------------------------------------------------------


def _auth_store(hass):
    store = getattr(getattr(hass, "auth", None), "_store", None)
    groups = getattr(store, "_groups", None)
    users = getattr(store, "_users", None)
    save = getattr(store, "_async_schedule_save", None)
    if not isinstance(groups, dict) or not isinstance(users, dict) or not callable(save):
        raise GroupWriteError(
            "Home Assistant's user store is not the shape Finest knows "
            "(hass.auth._store._groups / _users / _async_schedule_save)."
        )
    return store


def _user_is_in(user, group_id: str) -> bool:
    return any(getattr(g, "id", None) == group_id for g in getattr(user, "groups", None) or [])


def _invalidate_members(store, group_id: str) -> None:
    for user in list(store._users.values()):
        if _user_is_in(user, group_id):
            invalidate = getattr(user, "invalidate_cache", None)
            if not callable(invalidate):
                raise GroupWriteError("Home Assistant users have no invalidate_cache().")
            invalidate()


async def async_upsert_group(
    hass, group_id: str, name: str, policy: dict[str, Any]
) -> tuple[Any, bool]:
    """Create or update a Finest group. Returns ``(group, changed)``."""
    if not is_finest_group_id(group_id):
        raise GroupWriteError(f"{group_id} is not a Finest group.")
    validate_policy(policy)
    store = _auth_store(hass)
    group = store._groups.get(group_id)
    if group is None:
        from homeassistant.auth import models  # noqa: PLC0415

        group = models.Group(
            name=name, policy=policy, id=group_id, system_generated=False
        )
        store._groups[group_id] = group
        store._async_schedule_save()
        return group, True
    if bool(getattr(group, "system_generated", False)):
        raise GroupWriteError(f"{group_id} belongs to Home Assistant.")
    if group.name == name and group.policy == policy:
        return group, False
    # In place: users hold this very object in ``user.groups``.
    group.name = name
    group.policy = policy
    _invalidate_members(store, group_id)
    store._async_schedule_save()
    return group, True


async def async_remove_group(hass, group_id: str) -> bool:
    """Delete a Finest group. Anyone still in it goes to Read Only first.

    Home Assistant cannot load a user whose group is gone, and Read Only is
    never more access than a Finest group gives.
    """
    if not is_finest_group_id(group_id):
        return False
    store = _auth_store(hass)
    if group_id not in store._groups:
        return False
    for user in list(store._users.values()):
        if not _user_is_in(user, group_id):
            continue
        keep = [
            str(g.id)
            for g in user.groups
            if getattr(g, "id", None) != group_id
        ]
        await hass.auth.async_update_user(user, group_ids=keep or [GROUP_ID_READ_ONLY])
        _LOGGER.warning(
            "Finest: %s was still in %s when it was removed, so they are in "
            "Home Assistant's %s now",
            getattr(user, "name", "") or getattr(user, "id", ""),
            group_id,
            "remaining groups" if keep else "Read Only group",
        )
    if any(_user_is_in(u, group_id) for u in store._users.values()):
        raise GroupWriteError(f"Someone is still in {group_id}.")
    del store._groups[group_id]
    store._async_schedule_save()
    return True


def finest_groups(hass) -> list[dict[str, Any]]:
    """Every group Finest made in Home Assistant, with who is in it.

    For the panel (the "Changes in Home Assistant" list) and the clean-ups.
    An unreadable store answers an empty list.
    """
    try:
        store = _auth_store(hass)
    except GroupWriteError:
        return []
    out: list[dict[str, Any]] = []
    for group_id, group in sorted(store._groups.items()):
        if not is_finest_group_id(group_id):
            continue
        out.append(
            {
                "id": group_id,
                "name": getattr(group, "name", "") or "",
                "policy": getattr(group, "policy", None),
                "user_ids": sorted(
                    str(u.id) for u in store._users.values() if _user_is_in(u, group_id)
                ),
            }
        )
    return out


def get_group(hass, group_id: str):
    try:
        return _auth_store(hass)._groups.get(group_id)
    except GroupWriteError:
        return None


# --- checking what Home Assistant now enforces ----------------------------------


async def async_verify_member(
    hass,
    user_id: str,
    group_id: str,
    policy: dict[str, Any],
    *,
    allowed_probe: str | None,
    denied_probe: str,
) -> None:
    """Ask Home Assistant itself what the member may do now; raise if wrong.

    Loads the user again and checks their live ``permissions``: in exactly
    ``group_id``, not an administrator, can read and cannot control
    ``denied_probe``, and can control ``allowed_probe``. Without an allowed
    probe (an allowlist of rooms with nothing in them) the stored group's
    policy must be the one written.
    """
    from homeassistant.auth.permissions.const import (  # noqa: PLC0415
        POLICY_CONTROL,
        POLICY_READ,
    )

    user = await hass.auth.async_get_user(user_id)
    if user is None:
        raise GroupWriteError("The member's Home Assistant user is gone.")
    group_ids = [str(getattr(g, "id", "")) for g in getattr(user, "groups", None) or []]
    if group_ids != [group_id]:
        raise GroupWriteError(f"The member is in {group_ids}, not [{group_id}].")
    if bool(getattr(user, "is_admin", False)):
        raise GroupWriteError("The member is an administrator.")
    perms = user.permissions
    if not perms.check_entity(denied_probe, POLICY_READ):
        raise GroupWriteError(f"The member cannot see {denied_probe}.")
    if perms.check_entity(denied_probe, POLICY_CONTROL):
        raise GroupWriteError(f"The member could control {denied_probe}.")
    if allowed_probe is not None:
        if not perms.check_entity(allowed_probe, POLICY_CONTROL):
            raise GroupWriteError(f"The member cannot control {allowed_probe}.")
        return
    group = get_group(hass, group_id)
    if group is None or getattr(group, "policy", None) != policy:
        raise GroupWriteError("The stored group does not carry the policy Finest wrote.")
