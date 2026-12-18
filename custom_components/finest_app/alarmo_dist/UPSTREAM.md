# Vendored Alarmo

`alarmo/` is a pinned copy of the [Alarmo](https://github.com/nielsfaber/alarmo)
custom integration (Apache-2.0), the alarm engine behind the Finest alarm
feature. It ships inside the `finest_integration` release tree because the
appliance has no HACS and the release pipeline installs exactly one component
tree; `alarm_engine.py` plants this copy into `custom_components/alarmo` on the
appliance (see `docs/alarm.md`).

| | |
|---|---|
| Upstream | https://github.com/nielsfaber/alarmo |
| Version | 1.10.20 |
| Commit | 183f4e9b8f3e1d8a99b66ad641de28bce86fb645 |
| Archive sha256 | 814a40f063ed30b5b0b3419692e06d10965c371685ed2586ee23529ae69491aa (`tool/vendor_alarmo.py 1.10.20 <sha256>`) |
| Vendored from | `custom_components/alarmo/` (full tree, including `frontend/`) |

## Finest patches

The copy is **not** pristine. On the appliance every household member holds a
real HA token and can reach HA directly on the LAN, and stock Alarmo's HTTP
mutation views (`/api/alarmo/config|area|sensors|users|automations|sensor_groups`)
and websocket read commands require only *authentication*, not admin — a guest
could reconfigure or read the alarm behind the app's back. `websockets.py`
therefore carries a patch gating every view and command on `user.is_admin`
(the sidebar panel is upstream admin-only already). The app never talks to
these surfaces; it goes through the role-gated `finest_app/alarm_*` commands
in `ws_alarm.py`.

`alarm_control_panel.py` carries a second patch: with every arm mode disabled,
upstream computes `max([])` in the trigger callback and raises, so an
always-on (environmental) sensor could never trip the alarm — exactly the
home that added only smoke/leak sensors and never enabled an arm mode. The
guard treats an empty list as "no bound", the same as a configured 0.

`__init__.py` carries a third: upstream's `register_events()` listened for
`mobile_app_notification_action` and disarmed with the code skipped (or
force-armed over open sensors) on an `ALARMO_*` action. Home Assistant lets
any Mobile App registration fire that event through its webhook, which needs
no token, so every household member could disarm without the PIN. Finest
sends no such actions; the call and the method are removed (Alarmo's own
actionable notifications do nothing here).

`alarm_control_panel.py` carries a fourth, in `_validate_code`: the bcrypt check is wrapped in
the guard at `hass.data["finest_app_alarm_code_guard"]` (Finest's `alarm_code_guard.py`),
asked before the check (`begin`, which refuses while that caller is locked out or has 5 wrong
codes and checks in flight) and told the outcome after it (`finish`). Upstream had no limit, so
the household PIN could be walked through the panel's services.

And a fifth, on the trigger services: the panels no longer advertise
`AlarmControlPanelEntityFeature.TRIGGER`, so Home Assistant refuses
`alarm_control_panel.alarm_trigger` (it set the alarm off with no code, from
any state, for anyone allowed to control the panel; Alarmo's own sensor path
calls `async_trigger` directly), and `alarmo.skip_delay` is refused for a
signed-in user who is not a Home Assistant administrator: during an entry delay
it triggers at once, and during an exit delay it arms at once, which with a door
open fails and leaves the alarm disarmed. The handler is `async` for that check.

A sixth, in the area panel's `async_added_to_hass`: upstream came up disarmed
when Home Assistant had no saved state for the panel, which is every reload and
every new area name (Alarmo drops the registry entry, and its state goes with
it). It now falls back to the last state Finest saw for that area
(`hass.data["finest_app_alarm_last_states"]`, written by
`alarm_engine.async_keep_arm_state`). Both that path and upstream's own restore
of "arming" also set `_revert_state` to disarmed first: without it an arm that
failed at the end of the delay left the panel "arming" for good.

Alarmo's license text is vendored next to this file as `LICENSE`, and every
patched file starts with a "Modified by Finest" notice, as Apache-2.0 section 4
requires; `tool/vendor_alarmo.py` re-adds the notice on every re-vendor.

Every patched region is marked with a `FINEST PATCH` comment.
`tests/test_alarmo_vendor.py` fails if the markers disappear, so an unpatched
re-vendor cannot slip through.

## Re-vendoring procedure

One command — `tool/vendor_alarmo.py <version>` downloads the tag, applies the
six patches as executable transforms (each anchored and count-verified;
it fails loudly rather than vendor an unpatched copy), and replaces `alarmo/`.
Then:

1. Update the version, commit and archive sha256 in this file, and the version and
   release-notes link on docs.finest.rs/panel/home#finests-alarmo-or-your-own,
   which also lists the six patches: change that list too when a patch is added
   or dropped.
2. Run `pytest tests -q` — `test_alarmo_vendor.py` re-checks the markers and
   the manifest.
3. Commit the tree and ship as a normal integration release; `alarm_engine.py`
   replants on the appliance when its content hash differs and requests the HA
   restart.

Nothing pulls or patches at build time: the vendored tree is committed repo
content, and the release pipeline just zips it. This is deliberate — the
pull+patch happens exactly once per version bump, on a workstation, where its
failure modes are visible.
