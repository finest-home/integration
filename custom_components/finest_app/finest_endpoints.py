"""Where the Finest account service and the push relay live.

Production values. A home may carry overrides in its identity store (for a
staging backend); there is no UI for them on purpose.
"""

from __future__ import annotations

DEFAULT_API_URL = "https://api.finest.rs"
DEFAULT_RELAY_URL = "https://relay.finest.rs"


def clean_url(value: str | None, default: str) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    return cleaned or default
