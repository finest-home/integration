from __future__ import annotations

import csv
from io import StringIO

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers import selector

from . import nestfi_access as nestfi
from .owner_setup import async_owner_candidates

DOMAIN = "finest_app"
CONF_LAN_SSIDS = "lan_ssids"
CONF_HOME_LABEL = "home_label"
CONF_OWNER_USERNAMES = "owner_usernames"
CONF_RESIDENT_LOCATION_SHARING_ENABLED = "resident_location_sharing_enabled"
CONF_ACCESS_CORE = nestfi.CONF_ACCESS_CORE
CONF_NESTFI_REMOTE_URL = nestfi.CONF_REMOTE_URL
CONF_NESTFI_LOCAL_URL = nestfi.CONF_LOCAL_URL
CONF_NESTFI_WAN_IP = nestfi.CONF_WAN_IP
CONF_ANDROID_SHA256_CERTS = "android_sha256_certs"
CONF_ANDROID_SHA256_CERTS_TEXT = "android_sha256_certs_text"
CONF_INCLUDE_DEBUG_ANDROID_CERTS = "include_debug_android_certs"
CONF_APPLE_TEAM_ID = "apple_team_id"

DEFAULT_APPLE_TEAM_ID = "LMXRQAWDH2"


def _parse_lan_ssids_text(raw_text: str | None) -> list[str]:
    """Split user input into SSID tokens (CSV rules: commas inside quotes are literal)."""
    text = str(raw_text or "")
    if not text.strip():
        return []
    chunks: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            for fields in csv.reader([line], skipinitialspace=True):
                for field in fields:
                    value = str(field).strip()
                    if value:
                        chunks.append(value)
        except csv.Error:
            chunks.append(line)
    return nestfi.normalize_lan_ssids(chunks)


_LAN_SSID_TEXT_REQUIRES_QUOTE = frozenset(',"\n\r')


def _lan_ssid_is_simple_token(value: str) -> bool:
    """True if we can safely join this SSID with comma-space in the options text field."""
    if not value or value != value.strip():
        return False
    return not any(ch in value for ch in _LAN_SSID_TEXT_REQUIRES_QUOTE)


def _lan_ssids_to_text(values: list[str]) -> str:
    """Round-trip friendly: comma-separated when every SSID is simple; otherwise one CSV-quoted line per SSID."""
    if not values:
        return ""
    if all(_lan_ssid_is_simple_token(v) for v in values):
        return ", ".join(values)
    lines: list[str] = []
    for v in values:
        buf = StringIO()
        writer = csv.writer(
            buf,
            lineterminator="",
            quoting=csv.QUOTE_MINIMAL,
        )
        writer.writerow([v])
        lines.append(buf.getvalue())
    return "\n".join(lines)


def _normalize_usernames(raw_values: list[str] | tuple[str, ...] | None) -> list[str]:
    if not raw_values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        value = str(item or "").strip().lower()
        if not value:
            continue
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _parse_usernames_text(raw_text: str | None) -> list[str]:
    text = str(raw_text or "")
    chunks = []
    for row in text.splitlines():
        chunks.extend(row.split(","))
    return _normalize_usernames(chunks)


def _usernames_to_text(values: list[str]) -> str:
    if not values:
        return ""
    return "\n".join(values)


def _normalize_sha256_certs(raw_text: str | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for line in str(raw_text or "").splitlines():
        value = line.strip().replace(" ", "").upper()
        if not value:
            continue
        # Allow with or without colons
        hex_only = value.replace(":", "")
        if len(hex_only) != 64:
            continue
        try:
            bytes.fromhex(hex_only)
        except ValueError:
            continue
        pretty = ":".join(hex_only[i : i + 2] for i in range(0, 64, 2))
        if pretty in seen:
            continue
        seen.add(pretty)
        out.append(pretty)
    return out


def nestfi_options_snapshot(options: dict | None) -> dict:
    opts = options if isinstance(options, dict) else {}
    core = nestfi.normalize_core(opts.get(CONF_ACCESS_CORE))
    remote = nestfi.normalize_https_url(opts.get(CONF_NESTFI_REMOTE_URL))
    local = nestfi.normalize_https_url(opts.get(CONF_NESTFI_LOCAL_URL))
    if core and (not remote or not local):
        derived_r, derived_l = nestfi.urls_from_core(core)
        remote = remote or derived_r
        local = local or derived_l
    team = str(opts.get(CONF_APPLE_TEAM_ID) or DEFAULT_APPLE_TEAM_ID).strip() or DEFAULT_APPLE_TEAM_ID
    certs = opts.get(CONF_ANDROID_SHA256_CERTS)
    if not isinstance(certs, list):
        certs = _normalize_sha256_certs(opts.get(CONF_ANDROID_SHA256_CERTS_TEXT))
    return {
        "access_core": core,
        "remote_url": remote,
        "local_url": local,
        "wan_ip": nestfi.normalize_public_ipv4(opts.get(CONF_NESTFI_WAN_IP)),
        "rp_id": nestfi.rp_id_from_remote_url(remote) if remote else "",
        "configured": bool(remote and local),
        "apple_team_id": team,
        "android_sha256_certs": list(certs),
        "include_debug_android_certs": bool(
            opts.get(CONF_INCLUDE_DEBUG_ANDROID_CERTS, False)
        ),
        "checklist": nestfi.checklist(
            {
                "access_core": core or "{core}",
                "remote_url": remote,
                "local_url": local,
            }
        ),
    }


class _OwnerSelector(selector.SelectSelector):
    """The owner field: one login, also taken as a list.

    App builds from before a home had one owner post this field as a list (the
    selector was ``multiple`` then). Home Assistant validates an answer against
    the step's schema before the step runs, so a plain single select answered
    those builds 400. A list of strings goes through as it is; the step takes
    one login from it or refuses it with a form error.
    """

    def __call__(self, data):
        if isinstance(data, list):
            return [vol.Schema(str)(value) for value in data]
        return super().__call__(data)


class FinestAppConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Adding Finest: one required question, who owns this home.

    Nothing is assumed: not Home Assistant's owner flag, not the person adding
    the integration. Invites, phones and sign-in all stay blocked until a home
    has an owner (``owner_required``), so the owner is chosen here, before the
    entry exists. Co-owners are added later on the panel's Home tab.
    """

    VERSION = 1

    async def async_step_hassio(self, discovery_info):
        """The Finest add-on installed the integration and says so.

        Supervisor passes the add-on's discovery message, which carries nothing
        Finest needs. It puts Finest under Discovered in Devices & services;
        selecting it asks who owns the home, as adding it by hand does. The
        add-on announces itself on every start, so a home already set up, or
        one where the card was ignored, aborts quietly.
        """
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        # The one Finest of this Home Assistant. Once an entry has this id, a
        # Discovered card still open (async_step_hassio) closes by itself; not
        # raising on progress lets this flow run while that card is open.
        await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
        candidates = await async_owner_candidates(self.hass)
        if not candidates:
            return await self.async_step_no_owner_candidates()
        valid = {row["username"] for row in candidates}
        errors: dict[str, str] = {}
        if user_input is not None:
            # One owner (the owner's rule, 2026-11-29); co-owners come later.
            # A string, or a list from an older app build (_OwnerSelector).
            raw = user_input.get(CONF_OWNER_USERNAMES)
            submitted = _normalize_usernames(raw if isinstance(raw, list) else [raw])
            chosen = [u for u in submitted if u in valid]
            if len(submitted) > 1:
                errors["base"] = "one_owner_only"
            elif len(chosen) == 1:
                return self.async_create_entry(
                    title="Finest",
                    data={},
                    options={CONF_OWNER_USERNAMES: chosen},
                )
            else:
                errors["base"] = "owner_required"
        options = [
            selector.SelectOptionDict(
                value=row["username"],
                label=(
                    row["name"]
                    if row["name"] == row["username"]
                    else f"{row['name']} ({row['username']})"
                ),
            )
            for row in candidates
        ]
        schema = vol.Schema(
            {
                vol.Required(CONF_OWNER_USERNAMES): _OwnerSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        multiple=False,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_no_owner_candidates(self, user_input=None):
        """No Home Assistant user can own the home yet, so setup cannot finish.

        Submitting looks again, so the person can add a user with a password in
        another tab and carry on without starting over.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            if await async_owner_candidates(self.hass):
                return await self.async_step_user()
            errors["base"] = "no_owner_candidates"
        return self.async_show_form(
            step_id="no_owner_candidates",
            data_schema=vol.Schema({}),
            errors=errors,
        )
