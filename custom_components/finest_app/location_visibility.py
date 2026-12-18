"""Whose primary location device a member's app may be told about.

Phones unlink their own ``device_tracker`` from ``person.device_trackers``
right after registering (so a wall tablet or a second install never moves a
person). The account *primary location device* (``primaryLocationDevice`` on
the member's row or slot) is then the only link between a person and the
phone that reports for them, so another member's map can draw that person
only if it is told their primary.

Owners always get every primary from ``finest_app/get_primary_location_device``.
Everyone else got only their own until ``people_primary_locations``; with it,
the app passes ``include_visible_people`` and gets the primaries of the people
it may show, under the same rules as its people map:

- the home's resident location sharing is on;
- the person has turned live location sharing on
  (``share_self_live_location``; off until they do, since 1.7.6);
- a guest sees only the people in their ``people_shown_on_map`` (or
  ``__all__``); residents and HA-native members see the household.

The app still applies its own listing filters on top. Pure functions, no Home
Assistant imports, so the rules are unit-tested without HA.
"""

from __future__ import annotations

from collections.abc import Mapping

PEOPLE_SHOWN_ALL = "__all__"


def _norm(pid: object) -> str:
    return str(pid or "").strip().lower()


def visible_people_primary_map(
    *,
    caller_person_id: str,
    primaries: Mapping[str, str],
    live_sharing_enabled: Mapping[str, bool],
    home_sharing_enabled: bool,
    caller_is_guest: bool,
    people_shown_on_map: object,
) -> dict[str, str]:
    """``person.* → primary`` the caller may see, always including themselves.

    [live_sharing_enabled] holds each person's resolved live-sharing flag
    (absent means off: sharing is off until the person turns it on). The
    caller's own entry is returned even when empty, the same shape the
    owner-less reply always had.
    """
    me = _norm(caller_person_id)
    out: dict[str, str] = {}
    if me.startswith("person."):
        out[me] = next(
            (_norm(v) for k, v in primaries.items() if _norm(k) == me and _norm(v)),
            "",
        )
    if not home_sharing_enabled:
        return out

    shown: set[str] = set()
    if isinstance(people_shown_on_map, (list, tuple, set)):
        shown = {_norm(p) for p in people_shown_on_map if _norm(p)}
    guest_sees_all = PEOPLE_SHOWN_ALL in shown

    lowered_live = {_norm(k): bool(v) for k, v in live_sharing_enabled.items()}
    for key, value in primaries.items():
        pid = _norm(key)
        tracker = _norm(value)
        if not pid.startswith("person.") or pid == me or not tracker:
            continue
        if not (
            tracker.startswith("device_tracker.") or tracker.startswith("sensor.")
        ):
            continue
        if not lowered_live.get(pid, False):
            continue
        if caller_is_guest and not guest_sees_all and pid not in shown:
            continue
        out[pid] = tracker
    return out
