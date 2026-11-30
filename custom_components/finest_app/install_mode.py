"""Whether this home is a Finest installation or one the owner set up themselves.

Finest installations (``appliance``) run under a service contract: the installer's
remote access, the private add-on store, integration updates from Finest and full
status reports. Everything else is an own home, most often installed through
HACS, where none of that applies and Finest must not change Home Assistant's own
settings.

Own home is the default. A home is an installation only when the account service
said so (``install_type`` from ``home_identity``), or, for boxes set up before
install types existed, when the installer's remote access is already provisioned
(an ``access_core`` in the entry options). An unregistered home, or one whose
registration failed, is therefore treated as an own home, never as an
installation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import nestfi_access as nestfi

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DOMAIN = "finest_app"

APPLIANCE = "appliance"
OWN_HOME = "customer"  # stored/wire value; the homes are called "own homes"


def _install_type(hass: HomeAssistant) -> str:
    identity = hass.data.get(DOMAIN, {}).get("home_identity")
    if not isinstance(identity, dict):
        return ""
    return str(identity.get("install_type") or "")


def is_appliance(hass: HomeAssistant) -> bool:
    """True only for a Finest installation (see the module docstring)."""
    install_type = _install_type(hass)
    if install_type == APPLIANCE:
        return True
    if install_type:
        return False
    options = nestfi.entry_options(hass, DOMAIN)
    return bool(nestfi.normalize_core(options.get(nestfi.CONF_ACCESS_CORE)))


def mode(hass: HomeAssistant) -> str:
    return APPLIANCE if is_appliance(hass) else OWN_HOME
