"""Server-side parity with app entity label resolution and contextual tile names."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

try:
    from . import device_nomenclature as dn
except ImportError:  # pragma: no cover - direct test module load
    import device_nomenclature as dn

K_DASHBOARD_UNASSIGNED_AREA_ID = "_unassigned"
K_DEFAULT_CUSTOM_SECTION_ID = "_custom_default"
DASHBOARD_TABS = (0, 1, 3)
KNOWN_LOCALES = ("en", "sr")
SORT_MODES = ("room", "device", "custom")

BUNDLED_ROOM_NAME_EN_TO_SR: dict[str, str] = {
    "Living Room": "Dnevna soba",
    "Kitchen": "Kuhinja",
    "Bedroom": "Spavaća soba",
    "Master Bedroom": "Glavna spavaća soba",
    "Bathroom": "Kupatilo",
    "Hallway": "Hodnik",
    "Garage": "Garaža",
    "Office": "Kancelarija",
    "Work Room": "Radna soba",
    "Dining Room": "Trpezarija",
    "Kids Room": "Dečija soba",
    "Kid's Room": "Dečija soba",
    "Guest Room": "Soba za goste",
    "Laundry": "Ostava za veš",
    "Basement": "Podrum",
    "Attic": "Tavan",
    "Garden": "Bašta",
    "Balcony": "Balkon",
    "Exterior": "Spolja",
    "Entrance": "Ulaz",
    "Stairs": "Stepenice",
}

# Matches app lib/l10n homeAreaOther.
HOME_AREA_OTHER_BY_LOCALE: dict[str, str] = {
    "en": "Other",
    "sr": "Ostalo",
}

# Matches app _entityTypePrettyName / entityDomain* l10n keys.
_ENTITY_DOMAIN_LABEL_EN: dict[str, str] = {
    "light": "Lights",
    "switch": "Switches",
    "cover": "Shutters",
    "sensor": "Sensors",
    "binary_sensor": "Binary sensors",
    "climate": "Climate",
    "fan": "Fans",
    "media_player": "Media players",
    "camera": "Cameras",
    "lock": "Locks",
    "automation": "Automations",
    "script": "Scripts",
    "person": "People",
    "input_boolean": "Toggles",
    "input_number": "Numbers",
    "input_select": "Selectors",
    "vacuum": "Vacuums",
    "water_heater": "Water Heaters",
    "humidifier": "Humidifiers",
    "alarm_control_panel": "Alarm Control Panel",
    "scene": "Scenes",
    "_security": "Security",
    "_power": "Power",
}

_ENTITY_DOMAIN_LABEL_SR: dict[str, str] = {
    "light": "Rasveta",
    "switch": "Prekidači",
    "cover": "Roletne",
    "sensor": "Senzori",
    "binary_sensor": "Binarni senzori",
    "climate": "Klimatizacija",
    "fan": "Ventilatori",
    "media_player": "Medija plejeri",
    "camera": "Kamere",
    "lock": "Brave",
    "automation": "Automatizacije",
    "script": "Skripte",
    "person": "Ljudi",
    "input_boolean": "Prekidači",
    "input_number": "Brojevi",
    "input_select": "Birači",
    "vacuum": "Usisivači",
    "water_heater": "Bojleri",
    "humidifier": "Ovlaživači",
    "alarm_control_panel": "Alarmna kontrolna tabla",
    "scene": "Scene",
    "_security": "Bezbednost",
    "_power": "Struja",
}

_ROLE_LABEL_EN: dict[str, dict[str, str]] = {
    "cover": {"_": "Shutter"},
    "light": {"_": "Light"},
    "switch": {"_": "Switch"},
    "fan": {"_": "Fan"},
    "climate": {"_": "Climate"},
    "media_player": {"_": "Media"},
    "camera": {"_": "Camera"},
    "lock": {"_": "Lock"},
    "vacuum": {"_": "Vacuum"},
    "humidifier": {"_": "Humidifier"},
    "water_heater": {"_": "Water heater"},
    "alarm_control_panel": {"_": "Alarm"},
    "person": {"_": "Person"},
    "script": {"_": "Script"},
    "sensor": {
        "_": "Sensor",
        "temperature": "Temperature",
        "humidity": "Humidity",
        "dew_point": "Dew point",
        "absolute_humidity": "Absolute humidity",
        "aqi": "Air quality",
        "co2": "Carbon dioxide",
        "carbon_dioxide": "Carbon dioxide",
        "pm1": "PM1",
        "pm25": "PM2.5",
        "pm10": "PM10",
        "volatile_organic_compounds": "VOC",
        "volatile_organic_compounds_parts": "VOC",
        "nitrogen_dioxide": "Nitrogen dioxide",
        "ozone": "Ozone",
        "pressure": "Pressure",
        "atmospheric_pressure": "Pressure",
        "illuminance": "Illuminance",
        "wind_speed": "Wind speed",
        "wind_direction": "Wind direction",
        "precipitation": "Precipitation",
        "precipitation_intensity": "Precipitation rate",
    },
    "binary_sensor": {
        "_": "Sensor",
        "door": "Door",
        "window": "Window",
        "motion": "Motion",
        "moisture": "Moisture",
    },
}

_ROLE_LABEL_SR: dict[str, dict[str, str]] = {
    "cover": {"_": "Roletna"},
    "light": {"_": "Svetlo"},
    "switch": {"_": "Prekidač"},
    "fan": {"_": "Ventilator"},
    "climate": {"_": "Klimatizacija"},
    "media_player": {"_": "Medija"},
    "camera": {"_": "Kamera"},
    "lock": {"_": "Brava"},
    "vacuum": {"_": "Usisivač"},
    "humidifier": {"_": "Ovlaživač"},
    "water_heater": {"_": "Bojler"},
    "alarm_control_panel": {"_": "Alarm"},
    "person": {"_": "Osoba"},
    "script": {"_": "Skripta"},
    "sensor": {
        "_": "Senzor",
        "temperature": "Temperatura",
        "humidity": "Vlažnost",
        "dew_point": "Tačka rose",
        "absolute_humidity": "Apsolutna vlažnost",
        "aqi": "Kvalitet vazduha",
        "co2": "Ugljen-dioksid",
        "carbon_dioxide": "Ugljen-dioksid",
        "pm1": "PM1",
        "pm25": "PM2.5",
        "pm10": "PM10",
        "volatile_organic_compounds": "VOC",
        "volatile_organic_compounds_parts": "VOC",
        "nitrogen_dioxide": "Azot-dioksid",
        "ozone": "Ozon",
        "pressure": "Pritisak",
        "atmospheric_pressure": "Pritisak",
        "illuminance": "Osvetljenost",
        "wind_speed": "Brzina vetra",
        "wind_direction": "Smer vetra",
        "precipitation": "Padavine",
        "precipitation_intensity": "Intenzitet padavina",
    },
    "binary_sensor": {
        "_": "Senzor",
        "door": "Vrata",
        "window": "Prozor",
        "motion": "Pokret",
        "moisture": "Vlaga",
    },
}


class DashboardTileNameSortMode(str, Enum):
    ROOM = "room"
    DEVICE = "device"
    CUSTOM = "custom"


class DashboardTileNameSectionKind(str, Enum):
    ROOM = "room"
    DEVICE_TYPE = "deviceType"
    SECURITY = "security"
    CUSTOM_SECTION = "customSection"
    FLAT = "flat"


# Virtual device-sort section ids. Match Dart dashboard_device_sort_classifier.
K_DASHBOARD_SECURITY_SECTION_ID = "_security"
K_DASHBOARD_POWER_SECTION_ID = "_power"

_SECURITY_BINARY_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset(
    {
        "door",
        "window",
        "opening",
        "garage_door",
        "motion",
        "presence",
        "occupancy",
        "smoke",
        "gas",
        "moisture",
        "vibration",
        "co",
        "carbon_monoxide",
        "tamper",
    }
)

_SECURITY_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset({"co", "carbon_monoxide"})

_POWER_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset(
    {
        "power",
        "energy",
        "energy_storage",
        "current",
        "voltage",
        "power_factor",
        "reactive_power",
        "apparent_power",
    }
)

_POWER_BINARY_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset({"power", "plug"})

_POWER_ENTITY_ID_KEYWORD_TOKENS: frozenset[str] = frozenset(
    {
        "load",
        "plug",
        "power",
        "energy",
        "watt",
        "watts",
        "kw",
        "kwh",
        "voltage",
        "volt",
        "volts",
        "current",
        "amp",
        "amps",
        "amperage",
        "va",
        "vah",
    }
)

_POWER_FRIENDLY_KEYWORD_TOKENS: frozenset[str] = frozenset({"plug"})

_CLIMATE_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset(
    {
        "temperature",
        "humidity",
        "dew_point",
        "absolute_humidity",
        "aqi",
        "pm1",
        "pm25",
        "pm10",
        "co2",
        "carbon_dioxide",
        "volatile_organic_compounds",
        "volatile_organic_compounds_parts",
        "nitrogen_dioxide",
        "nitrogen_monoxide",
        "nitrous_oxide",
        "sulphur_dioxide",
        "ozone",
        "pressure",
        "atmospheric_pressure",
        "illuminance",
        "wind_speed",
        "wind_direction",
        "precipitation",
        "precipitation_intensity",
    }
)


def _normalized_device_class(device_class: str | None) -> str | None:
    if not device_class:
        return None
    dc = device_class.strip().lower()
    return dc or None


def _entity_id_has_power_keyword(entity_id: str) -> bool:
    tail = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
    tokens = [t for t in re.split(r"[^a-z0-9]+", tail.lower()) if t]
    return any(t in _POWER_ENTITY_ID_KEYWORD_TOKENS for t in tokens)


def _friendly_name_has_power_keyword(friendly_name: str | None) -> bool:
    if not friendly_name:
        return False
    tokens = [t for t in re.split(r"[^a-z0-9]+", friendly_name.strip().lower()) if t]
    return any(t in _POWER_FRIENDLY_KEYWORD_TOKENS for t in tokens)


def is_dashboard_security_entity(entity_id: str, device_class: str | None) -> bool:
    if entity_id.startswith("alarm_control_panel."):
        return True
    if entity_id.startswith("lock."):
        return True
    dc = _normalized_device_class(device_class)
    if dc is None:
        return False
    if entity_id.startswith("binary_sensor."):
        return dc in _SECURITY_BINARY_SENSOR_DEVICE_CLASSES
    if entity_id.startswith("sensor."):
        return dc in _SECURITY_SENSOR_DEVICE_CLASSES
    return False


def is_dashboard_power_entity(
    entity_id: str, device_class: str | None, friendly_name: str | None = None
) -> bool:
    dc = _normalized_device_class(device_class)
    if entity_id.startswith("sensor."):
        if dc is not None and dc in _POWER_SENSOR_DEVICE_CLASSES:
            return True
        return _entity_id_has_power_keyword(entity_id)
    if entity_id.startswith("binary_sensor."):
        if dc is not None and dc in _POWER_BINARY_SENSOR_DEVICE_CLASSES:
            return True
        return _entity_id_has_power_keyword(entity_id)
    if entity_id.startswith("switch."):
        return _entity_id_has_power_keyword(entity_id) or _friendly_name_has_power_keyword(
            friendly_name
        )
    return False


def is_dashboard_climate_entity(entity_id: str, device_class: str | None) -> bool:
    if entity_id.startswith("climate."):
        return True
    dc = _normalized_device_class(device_class)
    if dc is None:
        return False
    if entity_id.startswith("sensor."):
        return dc in _CLIMATE_SENSOR_DEVICE_CLASSES
    return False


def is_dashboard_climate_rain_entity(
    entity_id: str, device_class: str | None
) -> bool:
    dc = _normalized_device_class(device_class)
    if dc in {"precipitation", "precipitation_intensity"}:
        return True
    tail = entity_id.split(".", 1)[-1].lower() if "." in entity_id else entity_id.lower()
    rain_tokens = {
        "rain",
        "rainy",
        "rainfall",
        "rainwater",
        "precipitation",
        "precip",
        "kisa",
        "kiša",
        "padavine",
        "padavina",
    }
    return any(token in rain_tokens for token in re.split(r"[^a-z0-9]+", tail))


def device_sort_section_key_for_entity(
    entity_id: str, device_class: str | None, friendly_name: str | None = None
) -> str:
    """Mirror Dart `deviceSortSectionKeyForEntity` priority chain."""
    if is_dashboard_security_entity(entity_id, device_class):
        return K_DASHBOARD_SECURITY_SECTION_ID
    if is_dashboard_power_entity(entity_id, device_class, friendly_name):
        return K_DASHBOARD_POWER_SECTION_ID
    if is_dashboard_climate_entity(entity_id, device_class):
        return "climate"
    return entity_id.split(".", 1)[0] if "." in entity_id else entity_id


@dataclass
class ContextualTileName:
    primary: str
    secondary: str | None = None

    @property
    def inline(self) -> str:
        s = (self.secondary or "").strip()
        if not s:
            return self.primary
        return f"{self.primary} · {s}"


def _normalize_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _fold_for_compare(s: str) -> str:
    return _normalize_spaces(s).lower()


def _tokenize(s: str) -> list[str]:
    t = _normalize_spaces(s)
    if not t:
        return []
    return t.split()


def strip_area_phrase(full_name: str, area_title: str) -> str | None:
    full = _normalize_spaces(full_name)
    area = _normalize_spaces(area_title)
    if not full or not area:
        return None

    full_fold = _fold_for_compare(full)
    area_fold = _fold_for_compare(area)
    if full_fold == area_fold:
        return ""

    seps = [" - ", " – ", " — ", " · ", " "]
    for sep in seps:
        prefix = f"{area}{sep}"
        if full_fold.startswith(_fold_for_compare(prefix)):
            return _normalize_spaces(full[len(prefix) :])
        suffix = f"{sep}{area}"
        if full_fold.endswith(_fold_for_compare(suffix)):
            return _normalize_spaces(full[: -len(suffix)])

    if full_fold.startswith(area_fold):
        rest = full[len(area) :].strip()
        rest = re.sub(r"^[-·\s]+", "", rest)
        return _normalize_spaces(rest)
    if full_fold.endswith(area_fold):
        rest = full[: -len(area)].strip()
        rest = re.sub(r"[-·\s]+$", "", rest)
        return _normalize_spaces(rest)

    full_tokens = _tokenize(full)
    area_tokens = _tokenize(area)
    if not area_tokens or len(full_tokens) < len(area_tokens):
        return None

    def tokens_equal(a: list[str], b: list[str]) -> bool:
        if len(a) != len(b):
            return False
        return all(_fold_for_compare(x) == _fold_for_compare(y) for x, y in zip(a, b))

    if tokens_equal(full_tokens[: len(area_tokens)], area_tokens):
        return _normalize_spaces(" ".join(full_tokens[len(area_tokens) :]))
    if tokens_equal(full_tokens[-len(area_tokens) :], area_tokens):
        return _normalize_spaces(" ".join(full_tokens[: -len(area_tokens)]))
    return None


def _primary_locale_tag(locale_tag: str) -> str:
    raw = str(locale_tag or "en").strip().lower().replace("_", "-")
    primary = raw.split("-", 1)[0].strip()
    return primary if primary in KNOWN_LOCALES else "en"


def bundled_room_name_for_locale(*, locale_tag: str, ha_area_name: str) -> str | None:
    if _primary_locale_tag(locale_tag) != "sr":
        return None
    name = ha_area_name.strip()
    if not name:
        return None
    return BUNDLED_ROOM_NAME_EN_TO_SR.get(name)


def home_area_display_title(
    area_key: str,
    locale_tag: str,
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> str:
    """Match app HomeScreen._homeAreaDisplayTitle."""
    tag = _primary_locale_tag(locale_tag)
    ak = str(area_key or "").strip()
    overrides = (
        home_area_name_overrides if isinstance(home_area_name_overrides, dict) else {}
    )
    names = area_friendly_by_id if isinstance(area_friendly_by_id, dict) else {}

    if ak == K_DASHBOARD_UNASSIGNED_AREA_ID:
        return HOME_AREA_OTHER_BY_LOCALE.get(tag, HOME_AREA_OTHER_BY_LOCALE["en"])

    override = overrides.get(ak)
    if override is not None and str(override).strip():
        return str(override).strip()

    ha_name = str(names.get(ak) or "").strip()
    if ha_name:
        bundled = bundled_room_name_for_locale(locale_tag=tag, ha_area_name=ha_name)
        if bundled:
            return bundled
        return ha_name

    return ak


def raw_registry_area_name_for_key(
    area_key: str, area_friendly_by_id: dict[str, str] | None
) -> str | None:
    """Match app _rawRegistryAreaNameForEntityId (English HA registry name only)."""
    ak = str(area_key or "").strip()
    if not ak or ak == K_DASHBOARD_UNASSIGNED_AREA_ID:
        return None
    ha = str((area_friendly_by_id or {}).get(ak) or "").strip()
    return ha or None


def entity_domain_section_title(domain: str, locale_tag: str) -> str:
    """Match app _entityTypePrettyName for device-sort section headers."""
    dom = str(domain or "").strip().lower()
    if not dom:
        return ""
    table = (
        _ENTITY_DOMAIN_LABEL_SR
        if _primary_locale_tag(locale_tag) == "sr"
        else _ENTITY_DOMAIN_LABEL_EN
    )
    if dom in table:
        return table[dom]
    return f"{dom[0].upper()}{dom[1:].replace('_', ' ')}"


def resolve_area_key_for_custom_section(
    sec: dict[str, Any],
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> str | None:
    """When a custom section represents an HA area, return its area id."""
    sid = str(sec.get("id") or "").strip()
    names = area_friendly_by_id if isinstance(area_friendly_by_id, dict) else {}
    overrides = (
        home_area_name_overrides if isinstance(home_area_name_overrides, dict) else {}
    )
    if sid and sid in names:
        return sid
    title = str(sec.get("title") or "").strip()
    if not title:
        return None
    fold = _fold_for_compare(title)
    for ak in names:
        for loc in KNOWN_LOCALES:
            if fold == _fold_for_compare(
                home_area_display_title(
                    ak,
                    loc,
                    home_area_name_overrides=overrides,
                    area_friendly_by_id=names,
                )
            ):
                return ak
        override = overrides.get(ak)
        if override and fold == _fold_for_compare(str(override)):
            return ak
    return None


def section_title_for_catalog_section(
    sec: dict[str, Any],
    locale_tag: str,
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> str | None:
    kind = str(sec.get("kind") or "")
    if kind == "room":
        return home_area_display_title(
            str(sec.get("id") or ""),
            locale_tag,
            home_area_name_overrides=home_area_name_overrides,
            area_friendly_by_id=area_friendly_by_id,
        )
    if kind == "device":
        return entity_domain_section_title(str(sec.get("id") or ""), locale_tag)
    area_key = resolve_area_key_for_custom_section(
        sec,
        home_area_name_overrides=home_area_name_overrides,
        area_friendly_by_id=area_friendly_by_id,
    )
    if area_key:
        return home_area_display_title(
            area_key,
            locale_tag,
            home_area_name_overrides=home_area_name_overrides,
            area_friendly_by_id=area_friendly_by_id,
        )
    title = sec.get("title")
    if title is None:
        return None
    t = str(title).strip()
    return t or None


def ordered_area_titles_for_strip(
    *,
    area_display_title: str | None,
    raw_registry_area_name: str | None = None,
) -> list[str]:
    out: list[str] = []
    aliases: list[str] = []

    def add_primary(s: str | None) -> None:
        t = (s or "").strip()
        if not t:
            return
        if not any(_fold_for_compare(x) == _fold_for_compare(t) for x in out):
            out.append(t)

    def add_alias(s: str | None) -> None:
        t = (s or "").strip()
        if not t:
            return
        if any(_fold_for_compare(x) == _fold_for_compare(t) for x in out):
            return
        if any(_fold_for_compare(x) == _fold_for_compare(t) for x in aliases):
            return
        aliases.append(t)

    add_primary(area_display_title)
    add_primary(raw_registry_area_name)

    for en, sr in BUNDLED_ROOM_NAME_EN_TO_SR.items():
        if area_display_title and _fold_for_compare(en) == _fold_for_compare(area_display_title):
            add_alias(sr)
        if area_display_title and _fold_for_compare(sr) == _fold_for_compare(area_display_title):
            add_alias(en)
        if raw_registry_area_name and _fold_for_compare(en) == _fold_for_compare(
            raw_registry_area_name
        ):
            add_alias(sr)
        if raw_registry_area_name and _fold_for_compare(sr) == _fold_for_compare(
            raw_registry_area_name
        ):
            add_alias(en)

    out.extend(aliases)
    return out


def _role_label_from_table(
    table: dict[str, dict[str, str]], domain: str, device_class: str | None
) -> str:
    dc = (device_class or "").strip().lower()
    by_domain = table.get(domain)
    if by_domain:
        if dc:
            specific = by_domain.get(dc)
            if specific:
                return specific
        generic = by_domain.get("_")
        if generic:
            return generic
    if domain:
        return f"{domain[0].upper()}{domain[1:].replace('_', ' ')}"
    return ""


def is_generic_role_token(token: str, *, domain: str, device_class: str | None = None) -> bool:
    fold = _fold_for_compare(token)
    if not fold:
        return False
    for table in (_ROLE_LABEL_EN, _ROLE_LABEL_SR):
        by_domain = table.get(domain)
        if not by_domain:
            continue
        for label in by_domain.values():
            if _fold_for_compare(label) == fold:
                return True
    return False


def is_bundled_role_word(word: str) -> bool:
    fold = _fold_for_compare(word)
    if not fold:
        return False
    for table in (_ROLE_LABEL_EN, _ROLE_LABEL_SR):
        for by_domain in table.values():
            for label in by_domain.values():
                if _fold_for_compare(label) == fold:
                    return True
    return False


def _should_reject_misleading_area_strip(
    *,
    full_name: str,
    area: str,
    remainder: str,
    domain: str,
    device_class: str | None = None,
) -> bool:
    full_tokens = _tokenize(full_name)
    area_tokens = _tokenize(area)
    if len(full_tokens) != 2 or len(area_tokens) != 1:
        return False
    if _fold_for_compare(full_tokens[0]) != _fold_for_compare(area):
        return False
    if not is_bundled_role_word(full_tokens[0]):
        return False
    return is_generic_role_token(remainder, domain=domain, device_class=device_class)


def prefer_localized_role_over_algorithmic(
    *,
    algorithmic: str,
    role_label: str,
    locale_tag: str,
    domain: str,
    device_class: str | None = None,
    user_configured_label: bool = False,
) -> str:
    a = _normalize_spaces(algorithmic)
    if user_configured_label:
        return a if a else role_label
    if not a:
        return role_label
    if len(_tokenize(a)) > 1:
        return a
    if is_generic_role_token(a, domain=domain, device_class=device_class):
        return role_label
    tag = locale_tag.strip().lower()
    if tag == "sr" or tag.startswith("sr"):
        if domain == "switch" and len(_tokenize(a)) == 1:
            fold = _fold_for_compare(a)
            if fold == "plug":
                return "Utičnica"
        if domain == "light" and len(_tokenize(a)) == 1:
            fold = _fold_for_compare(a)
            if fold in {"strip", "traka"}:
                return "Traka"
        en_role = _role_label_from_table(_ROLE_LABEL_EN, domain, device_class)
        if en_role and _fold_for_compare(a) == _fold_for_compare(en_role):
            return role_label
    return a


def role_label_for_entity(
    *, entity_id: str, locale_tag: str, device_class: str | None = None
) -> str:
    domain = entity_id.split(".", 1)[0].lower() if "." in entity_id else ""
    dc = (device_class or "").strip().lower()
    is_sr = locale_tag.strip().lower().startswith("sr")

    if domain == "binary_sensor" and dc == "presence":
        return "Prisustvo" if is_sr else "Presence"

    if domain == "sensor":
        if dc == "precipitation":
            return "Kiša" if is_sr else "Rain"
        if dc == "precipitation_intensity":
            return "Intenzitet padavina" if is_sr else "Rain rate"

    table = _ROLE_LABEL_SR if is_sr else _ROLE_LABEL_EN
    by_domain = table.get(domain)
    if by_domain is not None:
        if dc:
            specific = by_domain.get(dc)
            if specific:
                return specific

    if is_dashboard_climate_rain_entity(entity_id, device_class):
        return "Kiša" if is_sr else "Rain"

    if by_domain is not None:
        generic = by_domain.get("_")
        if generic:
            return generic
    if domain:
        return f"{domain[0].upper()}{domain[1:].replace('_', ' ')}"
    return entity_id


def suffix_from_entity_id(entity_id: str) -> str | None:
    tail = entity_id.split(".", 1)[-1] if "." in entity_id else entity_id
    parts = [p.strip() for p in tail.split("_") if p.strip()]
    if len(parts) <= 1:
        return None
    last = parts[-1].lower()
    hints = {
        "left": "Left",
        "right": "Right",
        "main": "Main",
        "bedroom": "Bedroom",
        "kitchen": "Kitchen",
        "hall": "Hall",
        "1": "1",
        "2": "2",
        "3": "3",
    }
    if last in hints:
        return hints[last]
    if re.match(r"^\d+$", last):
        return last
    word = parts[-1]
    if len(word) <= 12:
        return f"{word[0].upper()}{word[1:]}"
    return None


def _strip_role_from_domain_words(remainder: str, role_label: str) -> str:
    if len(_tokenize(remainder)) > 1:
        return remainder
    r = _fold_for_compare(remainder)
    role = _fold_for_compare(role_label)
    if r == role:
        return _normalize_spaces(remainder)
    if r.endswith(f" {role}"):
        return _normalize_spaces(remainder[: -len(role_label)])
    if r.startswith(f"{role} "):
        return _normalize_spaces(remainder[len(role_label) :])
    return remainder


def _drop_trailing_bundled_role_compound(remainder: str, role_label: str) -> str:
    tokens = _tokenize(remainder)
    if len(tokens) != 2:
        return remainder
    if not is_bundled_role_word(tokens[1]):
        return remainder
    if _fold_for_compare(tokens[0]) == _fold_for_compare(role_label) or is_bundled_role_word(
        tokens[0]
    ):
        return tokens[0]
    return remainder


def _strip_device_nomenclature_phrase(
    remainder: str,
    device_nomenclature_prefix: str | None,
    registry_entity_role_name: str | None = None,
) -> str:
    prefix = _normalize_spaces(device_nomenclature_prefix or "")
    value = _normalize_spaces(remainder)
    if not prefix or not value:
        return value
    registry_role = _normalize_spaces(registry_entity_role_name or "")
    if registry_role and _fold_for_compare(value) == _fold_for_compare(registry_role):
        return value
    value_fold = _fold_for_compare(value)
    prefix_fold = _fold_for_compare(prefix)
    if value_fold == prefix_fold:
        return ""
    if not value_fold.startswith(f"{prefix_fold} "):
        return value
    return _normalize_spaces(value[len(prefix) :])


def _localized_climate_entity_role(remainder: str, locale_tag: str) -> str | None:
    is_sr = locale_tag.strip().lower().startswith("sr")
    fold = _fold_for_compare(remainder)
    if fold in {"ac", "klima"}:
        return "Klima" if is_sr else "AC"
    if fold in {"air conditioner", "air conditioning"}:
        return "Klima" if is_sr else "Air Conditioner"
    if fold in {"thermostat", "termostat"}:
        return "Termostat" if is_sr else "Thermostat"
    return None


def _is_rain_role_label(role_label: str) -> bool:
    fold = _fold_for_compare(role_label)
    return fold in {
        "rain",
        "kisa",
        "kiša",
        "precipitation",
        "padavine",
        "rain rate",
        "precipitation rate",
        "intenzitet padavina",
    }


def _strip_rain_device_nomenclature(remainder: str) -> str:
    tokens = _tokenize(remainder)
    if not tokens:
        return remainder
    rain_tokens = {
        "rain",
        "rainy",
        "rainfall",
        "rainwater",
        "precipitation",
        "precip",
        "kisa",
        "kiša",
        "padavine",
        "padavina",
    }
    filler_tokens = {"sensor", "senzor"}
    kept: list[str] = []
    saw_rain = False
    for token in tokens:
        if _fold_for_compare(token) in rain_tokens:
            saw_rain = True
            continue
        kept.append(token)
    if not saw_rain:
        return remainder
    cleaned = [token for token in kept if _fold_for_compare(token) not in filler_tokens]
    if not cleaned:
        return remainder
    return _normalize_spaces(" ".join(cleaned))


def _is_rain_metric_compound(value: str) -> bool:
    rainish = {
        "rain",
        "rainy",
        "rainfall",
        "rainwater",
        "precipitation",
        "precip",
        "kisa",
        "kiša",
        "padavine",
        "padavina",
        "sensor",
        "senzor",
    }
    tokens = _tokenize(value)
    if not tokens:
        return True
    return all(_fold_for_compare(token) in rainish for token in tokens)


def _short_climate_metric_role_for_distinguisher(role: str) -> str:
    fold = _fold_for_compare(role)
    if fold in {"temperature", "temperatura"}:
        return "Temp"
    if fold == "humidity":
        return "Hum"
    if fold in {"vlažnost", "vlaznost"}:
        return "Vlaž"
    return role


def _climate_metric_trailing_folds(role_label: str) -> set[str]:
    r = _fold_for_compare(role_label)
    out = {r}
    if r in {"temp", "temperature", "temperatura"}:
        out.update({"temp", "temperature", "temperatura"})
    if r in {"hum", "humidity", "vlažnost", "vlaznost"}:
        out.update({"hum", "humidity", "humid", "vlažnost", "vlaznost"})
    if r in {"illum", "illuminance", "osvetljenost", "lux"}:
        out.update(
            {"illum", "illuminance", "lux", "light", "brightness", "osvetljenost"}
        )
    if r in {"co2"}:
        out.update({"co2", "carbon", "dioxide", "ugljen", "dioksid"})
    if r in {"rain", "kisa", "kiša", "precipitation"}:
        out.update(
            {
                "rain",
                "rainwater",
                "rainfall",
                "precipitation",
                "precip",
                "kisa",
                "kiša",
                "padavine",
                "padavina",
            }
        )
    return out


def _pretty_object_id_token(token: str) -> str:
    t = token.strip()
    if not t:
        return t
    if re.match(r"^p\d+$", t, flags=re.IGNORECASE):
        return t.upper()
    if re.match(r"^\d+$", t):
        return t
    return f"{t[0].upper()}{t[1:].lower()}"


def _climate_distinguisher_from_entity_id(
    *,
    entity_id: str | None,
    role_label: str,
    area_candidates: list[str] | None = None,
) -> str | None:
    if not entity_id or not entity_id.strip():
        return None
    eid = entity_id.strip().lower()
    if "." not in eid:
        return None
    tokens = [t for t in eid.split(".")[-1].split("_") if t]
    if not tokens:
        return None
    metric_folds = _climate_metric_trailing_folds(role_label)
    fillers = {"sensor", "senzor", "climate", "klima"}
    while tokens and (
        tokens[-1] in metric_folds or tokens[-1] in fillers
    ):
        tokens.pop()
    if not tokens:
        return None
    for area in area_candidates or []:
        area_tokens = [
            t
            for t in re.split(r"[^a-z0-9]+", area.lower())
            if t
        ]
        if not area_tokens or len(tokens) < len(area_tokens):
            continue
        if tokens[: len(area_tokens)] == area_tokens:
            tokens = tokens[len(area_tokens) :]
            break
    if not tokens:
        return None
    if len(tokens) == 1:
        return _pretty_object_id_token(tokens[0])
    if len(tokens) == 2 and re.match(r"^p\d+$", tokens[-1], flags=re.IGNORECASE):
        return _pretty_object_id_token(tokens[-1])
    return None


def _climate_metric_label_with_optional_distinguisher(
    *, role: str, distinguisher: str | None
) -> str:
    d = (distinguisher or "").strip()
    if not d:
        return role
    short_role = _short_climate_metric_role_for_distinguisher(role)
    return f"{d} {short_role}"


def _compose_climate_metric_with_distinguisher(*, value: str, role: str) -> str | None:
    tokens = _tokenize(value)
    if not tokens:
        return role
    metric_folds = _climate_metric_trailing_folds(role)
    metric_start = len(tokens)
    while metric_start > 0 and _fold_for_compare(tokens[metric_start - 1]) in metric_folds:
        metric_start -= 1
    if metric_start == len(tokens):
        if _equals_fold(value, role):
            return role
        return None
    if metric_start == 0:
        return role
    distinguisher = _normalize_spaces(" ".join(tokens[:metric_start]))
    if not distinguisher:
        return role
    short_role = _short_climate_metric_role_for_distinguisher(role)
    return f"{distinguisher} {short_role}"


def _is_verbose_climate_metric_alias(value: str, role_label: str) -> bool:
    fold = _fold_for_compare(value)
    role_fold = _fold_for_compare(role_label)
    if fold == role_fold:
        return True
    aliases = {
        "temperature": {"temp", "temperature", "temperatura"},
        "temperatura": {"temp", "temperature", "temperatura"},
        "humidity": {"hum", "humidity", "humid", "vlažnost", "vlaznost"},
        "illuminance": {"illum", "illuminance", "lux", "light", "brightness", "osvetljenost"},
    }
    for key, values in aliases.items():
        if role_fold == key and fold in values:
            return True
    return False


def _is_legacy_illuminance_name(value: str) -> bool:
    fold = _fold_for_compare(value)
    return fold in {"light", "light sensor", "brightness", "lux"}


def _normalize_entity_role_label(
    role: str,
    role_label: str,
    *,
    domain: str | None = None,
    device_class: str | None = None,
    entity_id: str | None = None,
    device_nomenclature_prefix: str | None = None,
    registry_entity_role_name: str | None = None,
    area_candidates: list[str] | None = None,
) -> str:
    r = _normalize_spaces(role)
    domain_norm = (domain or "").strip().lower()
    if domain_norm in {"sensor", "binary_sensor", "switch", "light"}:
        r = _strip_device_nomenclature_phrase(
            r,
            device_nomenclature_prefix,
            registry_entity_role_name,
        )
    if not r:
        preferred = _normalize_spaces(role_label)
        return preferred if preferred else role_label
    if domain_norm == "sensor" and (
        _is_climate_metric_sensor_device_class(device_class)
        or _is_rain_role_label(role_label)
    ):
        r = _climate_metric_from_stripped(
            stripped=r,
            role_label=role_label,
            entity_id=entity_id,
            device_nomenclature_prefix=device_nomenclature_prefix,
            registry_entity_role_name=registry_entity_role_name,
            area_candidates=area_candidates or [],
        )
    r = _strip_role_from_domain_words(r, role_label)
    r = _drop_trailing_bundled_role_compound(r, role_label)
    return r


def _role_from_full_name(
    *,
    full_name: str,
    area_candidates: list[str],
    role_label: str,
    locale_tag: str,
    domain: str,
    device_class: str | None = None,
    entity_id: str | None = None,
    device_nomenclature_prefix: str | None = None,
    registry_entity_role_name: str | None = None,
    user_configured_label: bool = False,
) -> str:
    full = _normalize_spaces(full_name)
    for area in area_candidates:
        stripped = strip_area_phrase(full, area)
        if stripped is None:
            continue
        role = _normalize_spaces(stripped)
        if _should_reject_misleading_area_strip(
            full_name=full,
            area=area,
            remainder=role,
            domain=domain,
            device_class=device_class,
        ):
            continue
        if not user_configured_label:
            role = _strip_device_nomenclature_phrase(
                role,
                device_nomenclature_prefix,
                registry_entity_role_name,
            )
            if not role:
                role = role_label
        if domain == "climate":
            localized = _localized_climate_entity_role(role, locale_tag)
            if localized is not None:
                return localized
        if not user_configured_label:
            role = _normalize_entity_role_label(
                role,
                role_label,
                domain=domain,
                device_class=device_class,
                entity_id=entity_id,
                device_nomenclature_prefix=device_nomenclature_prefix,
                registry_entity_role_name=registry_entity_role_name,
                area_candidates=area_candidates,
            )
            if domain == "switch":
                role = _localized_switch_words(role, locale_tag)
        if role and _fold_for_compare(role) != _fold_for_compare(area):
            return prefer_localized_role_over_algorithmic(
                algorithmic=role,
                role_label=role_label,
                locale_tag=locale_tag,
                domain=domain,
                device_class=device_class,
                user_configured_label=user_configured_label,
            )
    if user_configured_label:
        for area in area_candidates:
            stripped = strip_area_phrase(full, area)
            if stripped is None:
                continue
            role = _normalize_spaces(stripped)
            if role and _fold_for_compare(role) != _fold_for_compare(area):
                return role
        return full
    if domain == "sensor" and (
        _is_climate_metric_sensor_device_class(device_class)
        or _is_rain_role_label(role_label)
    ):
        return _climate_metric_from_stripped(
            stripped=full,
            role_label=role_label,
            entity_id=entity_id,
            device_nomenclature_prefix=device_nomenclature_prefix,
            registry_entity_role_name=registry_entity_role_name,
            area_candidates=area_candidates,
        )
    return full


def _equals_fold(a: str, b: str) -> bool:
    return _fold_for_compare(a) == _fold_for_compare(b)


def is_redundant_area_label(
    label: str,
    *,
    section_title: str | None = None,
    area_candidates: list[str] | None = None,
) -> bool:
    """Match app isRedundantAreaLabel — avoid repeating area in tile disambiguation."""
    t = (label or "").strip()
    if not t:
        return True
    section = (section_title or "").strip()
    if section and _equals_fold(t, section):
        return True
    fold_t = _fold_for_compare(t)
    for area in area_candidates or []:
        a = str(area or "").strip()
        if not a:
            continue
        af = _fold_for_compare(a)
        if fold_t == af:
            return True
        if fold_t.endswith(f" · {af}") or fold_t.endswith(f" {af}"):
            return True
        if fold_t.startswith(f"{af} · ") or fold_t.startswith(f"{af} "):
            return True
    return False


def _section_title_contains_token(token: str, section_title: str) -> bool:
    return any(
        _equals_fold(tok, token) for tok in _tokenize(section_title)
    )


def _primary_when_matches_section_title(
    *,
    entity_id: str,
    full_name: str,
    role_label: str,
    area_candidates: list[str],
    section_title: str,
) -> str:
    """Match app _primaryWhenMatchesSectionTitle when primary repeats the section area."""
    suffix = suffix_from_entity_id(entity_id) or ""
    if (
        suffix
        and not _section_title_contains_token(suffix, section_title)
        and not is_redundant_area_label(
            suffix,
            section_title=section_title,
            area_candidates=area_candidates,
        )
    ):
        return suffix
    from_full = _disambiguate_suffix(
        base="",
        entity_id=entity_id,
        full_name=full_name,
        role_label=role_label,
        area_candidates=area_candidates,
    )
    if (
        from_full
        and not is_redundant_area_label(
            from_full,
            section_title=section_title,
            area_candidates=area_candidates,
        )
        and not _section_title_contains_token(from_full, section_title)
    ):
        return from_full
    return role_label


def _custom_flat_should_show_area_secondary(
    *,
    full_name: str,
    primary: str,
    role_label: str,
    area_candidates: list[str],
    area_part: str,
    locale_tag: str,
    domain: str,
    section_title: str | None = None,
    device_class: str | None = None,
    user_configured_label: bool = False,
) -> bool:
    """Match app _customFlatShouldShowAreaSecondary."""
    if user_configured_label or not area_part.strip():
        return False
    other_candidates = [
        c
        for c in area_candidates
        if c and not _equals_fold(c, area_part)
    ]
    if is_redundant_area_label(
        area_part,
        section_title=section_title,
        area_candidates=other_candidates,
    ):
        return False
    if is_redundant_area_label(
        primary,
        section_title=section_title,
        area_candidates=area_candidates + [area_part],
    ):
        return False
    if _equals_fold(area_part, primary):
        return False
    if _equals_fold(primary, role_label) or is_bundled_role_word(primary):
        return True
    for area in area_candidates:
        stripped = strip_area_phrase(full_name, area)
        if stripped is None:
            continue
        remainder = _normalize_spaces(stripped)
        if not remainder or _equals_fold(remainder, area):
            continue
        if len(_tokenize(remainder)) != 1:
            continue
        remainder = _strip_role_from_domain_words(remainder, role_label)
        if not remainder:
            continue
        resolved = prefer_localized_role_over_algorithmic(
            algorithmic=remainder,
            role_label=role_label,
            locale_tag=locale_tag,
            domain=domain,
            device_class=device_class,
            user_configured_label=user_configured_label,
        )
        if _equals_fold(resolved, primary):
            return True
    return False


def _suffix_duplicates_section(suffix: str, section_title: str | None) -> bool:
    return is_redundant_area_label(suffix, section_title=section_title)


def _is_single_word_device_sort_disambiguator(token: str) -> bool:
    fold = _fold_for_compare(token)
    if not fold:
        return False
    if fold in {
        "left",
        "right",
        "up",
        "down",
        "levo",
        "desno",
        "gore",
        "dole",
        "main",
        "bedroom",
        "kitchen",
        "hall",
        "1",
        "2",
        "3",
    }:
        return True
    return bool(re.match(r"^\d+$", fold))


def _localized_direction_token(token: str, locale_tag: str) -> str:
    fold = _fold_for_compare(token)
    if not fold:
        return token
    is_sr = locale_tag.strip().lower().startswith("sr")
    if not is_sr:
        return token
    to_sr = {
        "left": "Levo",
        "right": "Desno",
        "up": "Gore",
        "down": "Dole",
        "levo": "Levo",
        "desno": "Desno",
        "gore": "Gore",
        "dole": "Dole",
    }
    return to_sr.get(fold, token)


def _localized_directional_words(value: str, locale_tag: str) -> str:
    tokens = _tokenize(value)
    if not tokens:
        return value
    return _normalize_spaces(
        " ".join(_localized_direction_token(t, locale_tag) for t in tokens)
    )


def _localized_switch_token(token: str, locale_tag: str) -> str:
    fold = _fold_for_compare(token)
    if not fold:
        return token
    is_sr = locale_tag.strip().lower().startswith("sr")
    if not is_sr:
        return token
    if fold == "plug":
        return "Utičnica"
    return token


def _localized_switch_words(value: str, locale_tag: str) -> str:
    tokens = _tokenize(value)
    if not tokens:
        return value
    return _normalize_spaces(" ".join(_localized_switch_token(t, locale_tag) for t in tokens))


def _is_light_strip_like_token(token: str) -> bool:
    fold = _fold_for_compare(token)
    return fold in {"strip", "traka"}


def _device_sort_remainder_is_generic_entity(
    *,
    remainder: str,
    role_label: str,
    domain: str,
    device_class: str | None = None,
) -> bool:
    normalized = _normalize_entity_role_label(remainder, role_label)
    if not normalized:
        return True
    if _equals_fold(normalized, role_label):
        return True
    if is_generic_role_token(normalized, domain=domain, device_class=device_class):
        return True
    tokens = _tokenize(normalized)
    if len(tokens) == 1:
        if is_bundled_role_word(tokens[0]):
            return True
        if _is_single_word_device_sort_disambiguator(tokens[0]):
            return True
    if len(tokens) >= 2 and is_bundled_role_word(tokens[0]):
        return True
    return False


_SECURITY_AREA_ONLY_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"motion", "presence", "occupancy"}
)
_SECURITY_AREA_ONLY_TAIL_TOKENS: frozenset[str] = frozenset(
    {"motion", "presence", "occupancy", "pokret", "prisustvo", "zauzece"}
)

_SECURITY_AREA_PLUS_ROLE_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"door", "window", "opening", "garage_door"}
)


def _is_climate_metric_sensor_device_class(device_class: str | None) -> bool:
    dc = _normalized_device_class(device_class)
    if dc is None:
        return False
    return dc in _CLIMATE_SENSOR_DEVICE_CLASSES


def _climate_metric_from_stripped(
    *,
    stripped: str,
    role_label: str,
    entity_id: str | None = None,
    device_nomenclature_prefix: str | None = None,
    registry_entity_role_name: str | None = None,
    area_candidates: list[str] | None = None,
) -> str:
    value = _normalize_spaces(stripped)
    role = _normalize_spaces(role_label)
    value = _strip_device_nomenclature_phrase(
        value,
        device_nomenclature_prefix,
        registry_entity_role_name,
    )
    if not value:
        return _climate_metric_label_with_optional_distinguisher(
            role=role,
            distinguisher=_climate_distinguisher_from_entity_id(
                entity_id=entity_id,
                role_label=role,
                area_candidates=area_candidates,
            ),
        )
    if not _is_rain_role_label(role):
        value = _strip_rain_device_nomenclature(value)
    ignore = {"climate", "klima", "sensor", "senzor"}
    kept = [token for token in _tokenize(value) if _fold_for_compare(token) not in ignore]
    value = _normalize_spaces(" ".join(kept))
    if not value:
        return _climate_metric_label_with_optional_distinguisher(
            role=role,
            distinguisher=_climate_distinguisher_from_entity_id(
                entity_id=entity_id,
                role_label=role,
                area_candidates=area_candidates,
            ),
        )
    if _is_legacy_illuminance_name(value) and role:
        return role
    if _is_rain_role_label(role) and _is_rain_metric_compound(value):
        return role
    composed = _compose_climate_metric_with_distinguisher(value=value, role=role)
    if composed is not None:
        if _equals_fold(composed, role):
            from_id = _climate_distinguisher_from_entity_id(
                entity_id=entity_id,
                role_label=role,
                area_candidates=area_candidates,
            )
            return _climate_metric_label_with_optional_distinguisher(
                role=role,
                distinguisher=from_id,
            )
        return composed
    if _is_verbose_climate_metric_alias(value, role) and role:
        return role
    if (
        role
        and len(_tokenize(role)) > len(_tokenize(value))
        and _fold_for_compare(role).startswith(_fold_for_compare(value))
    ):
        return role
    return value


def _cover_generic_primary(*, normalized_remainder: str, area_part: str) -> str:
    tokens = _tokenize(normalized_remainder)
    if not tokens:
        return area_part
    if len(tokens) == 1:
        return area_part
    if is_bundled_role_word(tokens[0]):
        tail = _normalize_spaces(" ".join(tokens[1:]))
        if not tail:
            return area_part
        return f"{area_part} {tail}"
    return area_part


def _security_normalize_role_tail(full: str, role_label: str) -> str:
    tokens = _tokenize(full)
    if not tokens:
        return full
    while len(tokens) >= 2:
        last = tokens[-1]
        prev = tokens[-2]
        if not is_bundled_role_word(last) or not is_bundled_role_word(prev):
            break
        if _fold_for_compare(last) != _fold_for_compare(prev):
            break
        tokens.pop()
    return _normalize_spaces(" ".join(tokens))


def _security_area_only_from_full_fallback(full: str, role_label: str) -> str:
    normalized = _security_normalize_role_tail(full, role_label)
    tokens = _tokenize(normalized)
    if not tokens:
        return normalized
    while tokens:
        last = tokens[-1]
        last_fold = _fold_for_compare(last)
        is_role_tail = (
            last_fold == _fold_for_compare(role_label)
            or is_bundled_role_word(last)
            or last_fold in _SECURITY_AREA_ONLY_TAIL_TOKENS
        )
        if not is_role_tail:
            break
        tokens.pop()
    candidate = _normalize_spaces(" ".join(tokens))
    if candidate:
        return candidate
    return normalized


def _security_can_safely_override_user_label(*, full: str, candidate: str) -> bool:
    if _equals_fold(full, candidate):
        return False
    full_tokens = _tokenize(full)
    candidate_tokens = _tokenize(candidate)
    if not full_tokens or not candidate_tokens:
        return False
    if len(candidate_tokens) >= len(full_tokens):
        return False
    for i, token in enumerate(candidate_tokens):
        if _fold_for_compare(token) != _fold_for_compare(full_tokens[i]):
            return False
    for token in full_tokens[len(candidate_tokens) :]:
        folded = _fold_for_compare(token)
        if (
            not is_bundled_role_word(token)
            and folded not in _SECURITY_AREA_ONLY_TAIL_TOKENS
        ):
            return False
    return True


def _security_section_primary(
    *,
    full: str,
    area_part: str,
    area_candidates: list[str],
    role_label: str,
    device_class: str | None = None,
) -> str:
    """Mirror Dart `_securitySectionPrimary`."""
    if not full:
        if area_part and role_label:
            return f"{area_part} {role_label}"
        return role_label if role_label else area_part
    dc = _normalized_device_class(device_class)
    if not area_part:
        if dc is not None and dc in _SECURITY_AREA_ONLY_DEVICE_CLASSES:
            return _security_area_only_from_full_fallback(full, role_label)
        if dc is not None and dc in _SECURITY_AREA_PLUS_ROLE_DEVICE_CLASSES:
            return _security_normalize_role_tail(full, role_label)
        return full
    for candidate in [area_part, *area_candidates]:
        c = (candidate or "").strip()
        if not c:
            continue
        if strip_area_phrase(full, c) is not None:
            if dc is not None and dc in _SECURITY_AREA_ONLY_DEVICE_CLASSES:
                return area_part
            if dc is not None and dc in _SECURITY_AREA_PLUS_ROLE_DEVICE_CLASSES:
                return f"{area_part} {role_label}"
            return full
    if _equals_fold(full, area_part):
        return area_part
    if dc is not None and dc in _SECURITY_AREA_ONLY_DEVICE_CLASSES:
        return area_part
    if dc is not None and dc in _SECURITY_AREA_PLUS_ROLE_DEVICE_CLASSES:
        return f"{area_part} {role_label}"
    return f"{area_part} {full}"


def _device_sort_primary_when_area_set(
    *,
    full: str,
    area_part: str,
    area_candidates: list[str],
    role_label: str,
    domain: str,
    locale_tag: str,
    device_class: str | None = None,
) -> str:
    stripped: str | None = None
    for candidate in [area_part, *area_candidates]:
        c = (candidate or "").strip()
        if not c:
            continue
        s = strip_area_phrase(full, c)
        if s is not None and s.strip() and not _equals_fold(s, c):
            stripped = _normalize_spaces(s)
            break

    if domain == "sensor" and _is_climate_metric_sensor_device_class(device_class):
        metric = _climate_metric_from_stripped(
            stripped=stripped or "",
            role_label=role_label,
        )
        if metric:
            return f"{area_part} {metric}"
        if not _equals_fold(role_label, "Sensor") and not _equals_fold(
            role_label, "Senzor"
        ):
            return f"{area_part} {role_label}"
        if full and not _equals_fold(full, area_part):
            return f"{area_part} {full}"
        return area_part

    if domain == "light" and stripped:
        normalized = _normalize_entity_role_label(stripped, role_label)
        tokens = _tokenize(normalized)
        if not tokens:
            return area_part
        if len(tokens) == 1:
            single = tokens[0]
            if (
                is_bundled_role_word(single)
                or _equals_fold(single, role_label)
                or is_generic_role_token(single, domain=domain, device_class=device_class)
                or _is_light_strip_like_token(single)
            ):
                return area_part
            return f"{area_part} {_localized_direction_token(single, locale_tag)}"
        if is_bundled_role_word(tokens[0]):
            tail = _normalize_spaces(" ".join(tokens[1:]))
            if not tail:
                return area_part
            if len(_tokenize(tail)) == 1 and _is_light_strip_like_token(tail):
                return area_part
            return f"{area_part} {_localized_directional_words(tail, locale_tag)}"
        return f"{area_part} {_localized_directional_words(normalized, locale_tag)}"

    if domain == "cover" and stripped:
        normalized = _normalize_entity_role_label(stripped, role_label)
        if _device_sort_remainder_is_generic_entity(
            remainder=normalized,
            role_label=role_label,
            domain=domain,
            device_class=device_class,
        ):
            return _cover_generic_primary(
                normalized_remainder=normalized,
                area_part=area_part,
            )

    if stripped:
        normalized = _normalize_entity_role_label(stripped, role_label)
        if _device_sort_remainder_is_generic_entity(
            remainder=normalized,
            role_label=role_label,
            domain=domain,
            device_class=device_class,
        ):
            if domain == "climate" and (
                not normalized
                or _equals_fold(normalized, role_label)
                or is_generic_role_token(
                    normalized, domain=domain, device_class=device_class
                )
            ):
                return area_part
            if normalized:
                return normalized
        else:
            if normalized:
                localized = (
                    _localized_switch_words(normalized, locale_tag)
                    if domain == "switch"
                    else normalized
                )
                return f"{area_part} {localized}"
            return area_part
    if full and not _equals_fold(full, area_part):
        return f"{area_part} {full}"
    return area_part


def _disambiguate_suffix(
    *,
    base: str,
    entity_id: str,
    full_name: str,
    role_label: str,
    area_candidates: list[str],
) -> str:
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
    suffix = _normalize_entity_role_label(base.strip(), role_label)
    if not suffix:
        suffix = _role_from_full_name(
            full_name=full_name,
            area_candidates=area_candidates,
            role_label=role_label,
            locale_tag="en",
            domain=domain,
        )
        if suffix and is_generic_role_token(suffix, domain=domain):
            suffix = ""
    if not suffix:
        suffix = suffix_from_entity_id(entity_id) or ""
    if not suffix:
        suffix = role_label
    return suffix


def _device_sort_disambiguation_suffix(
    *,
    full_name: str,
    area: str,
    area_candidates: list[str],
    entity_id: str,
    role_label: str,
) -> str:
    full = _normalize_spaces(full_name)
    stripped = strip_area_phrase(full, area)
    if stripped is None and area_candidates:
        stripped = strip_area_phrase(full, area_candidates[0])
    if stripped is not None and stripped.strip():
        return _disambiguate_suffix(
            base=stripped,
            entity_id=entity_id,
            full_name=full,
            role_label=role_label,
            area_candidates=area_candidates,
        )
    if full and not _equals_fold(full, area):
        return full
    return _disambiguate_suffix(
        base="",
        entity_id=entity_id,
        full_name=full,
        role_label=role_label,
        area_candidates=area_candidates,
    )


def contextual_dashboard_tile_name(
    *,
    full_name: str,
    entity_id: str,
    sort_mode: DashboardTileNameSortMode,
    section_kind: DashboardTileNameSectionKind,
    section_title: str | None,
    area_display_title: str | None,
    raw_registry_area_name: str | None = None,
    domain: str,
    role_label: str,
    locale_tag: str,
    peer_primary_by_entity_id: dict[str, str] | None = None,
    device_class: str | None = None,
    device_nomenclature_prefix: str | None = None,
    registry_entity_role_name: str | None = None,
    user_configured_label: bool = False,
) -> ContextualTileName:
    peers = peer_primary_by_entity_id or {}
    full = _normalize_spaces(full_name)
    if not full:
        return ContextualTileName(primary=role_label)

    area_candidates = ordered_area_titles_for_strip(
        area_display_title=area_display_title,
        raw_registry_area_name=raw_registry_area_name,
    )
    domain_norm = domain.strip().lower()
    area_part = (
        area_display_title.strip()
        if area_display_title and area_display_title.strip()
        else (area_candidates[0] if area_candidates else "")
    )

    if sort_mode == DashboardTileNameSortMode.ROOM:
        role = _role_from_full_name(
            full_name=full,
            area_candidates=area_candidates or [section_title or ""],
            role_label=role_label,
            locale_tag=locale_tag,
            domain=domain_norm,
            device_class=device_class,
            entity_id=entity_id,
            device_nomenclature_prefix=device_nomenclature_prefix,
            registry_entity_role_name=registry_entity_role_name,
            user_configured_label=user_configured_label,
        )
        primary = role if role else role_label
        peer_primary = peers.get(entity_id)
        if peer_primary:
            primary = peer_primary
        return ContextualTileName(primary=primary)

    if sort_mode == DashboardTileNameSortMode.DEVICE:
        if user_configured_label:
            if section_kind == DashboardTileNameSectionKind.SECURITY:
                security_candidate = _security_section_primary(
                    full=full,
                    area_part=area_part,
                    area_candidates=area_candidates,
                    role_label=role_label,
                    device_class=device_class,
                )
                if _security_can_safely_override_user_label(
                    full=full,
                    candidate=security_candidate,
                ):
                    peer_primary = peers.get(entity_id)
                    if peer_primary:
                        return ContextualTileName(primary=peer_primary)
                    return ContextualTileName(primary=security_candidate)
            primary = full if full else role_label
            return ContextualTileName(primary=primary)
        if section_kind == DashboardTileNameSectionKind.SECURITY:
            primary = _security_section_primary(
                full=full,
                area_part=area_part,
                area_candidates=area_candidates,
                role_label=role_label,
                device_class=device_class,
            )
            peer_primary = peers.get(entity_id)
            if peer_primary:
                return ContextualTileName(primary=peer_primary)
            return ContextualTileName(primary=primary)
        primary = area_part if area_part else full
        if area_part:
            primary = _device_sort_primary_when_area_set(
                full=full,
                area_part=area_part,
                area_candidates=area_candidates,
                role_label=role_label,
                domain=domain_norm,
                locale_tag=locale_tag,
                device_class=device_class,
            )
        peer_primary = peers.get(entity_id)
        if peer_primary:
            return ContextualTileName(primary=peer_primary)
        if not area_part:
            return ContextualTileName(primary=full if full else role_label)
        return ContextualTileName(primary=primary)

    if (
        sort_mode == DashboardTileNameSortMode.CUSTOM
        and section_kind == DashboardTileNameSectionKind.CUSTOM_SECTION
        and section_title
        and section_title.strip()
    ):
        section = section_title.strip()
        candidates = area_candidates if area_candidates else [section]
        role = _role_from_full_name(
            full_name=full,
            area_candidates=candidates,
            role_label=role_label,
            locale_tag=locale_tag,
            domain=domain_norm,
            device_class=device_class,
            entity_id=entity_id,
            device_nomenclature_prefix=device_nomenclature_prefix,
            registry_entity_role_name=registry_entity_role_name,
            user_configured_label=user_configured_label,
        )
        primary = role if role else role_label
        if is_redundant_area_label(
            primary,
            section_title=section,
            area_candidates=candidates,
        ):
            primary = _primary_when_matches_section_title(
                entity_id=entity_id,
                full_name=full,
                role_label=role_label,
                area_candidates=candidates,
                section_title=section,
            )
        peer_primary = peers.get(entity_id)
        if peer_primary:
            primary = peer_primary
        return ContextualTileName(primary=primary)

    role = _role_from_full_name(
        full_name=full,
        area_candidates=area_candidates,
        role_label=role_label,
        locale_tag=locale_tag,
        domain=domain_norm,
        device_class=device_class,
        entity_id=entity_id,
        device_nomenclature_prefix=device_nomenclature_prefix,
        registry_entity_role_name=registry_entity_role_name,
        user_configured_label=user_configured_label,
    )
    primary = role if role else role_label
    peer_primary = peers.get(entity_id)
    if peer_primary:
        primary = peer_primary
    candidates = area_candidates if area_candidates else ([area_part] if area_part else [])
    if _custom_flat_should_show_area_secondary(
        full_name=full,
        primary=primary,
        role_label=role_label,
        area_candidates=candidates,
        area_part=area_part,
        locale_tag=locale_tag,
        domain=domain_norm,
        section_title=section_title,
        device_class=device_class,
        user_configured_label=user_configured_label,
    ):
        return ContextualTileName(primary=primary, secondary=area_part)
    return ContextualTileName(primary=primary)


def compute_section_primary_labels(
    *,
    entity_ids: list[str],
    full_name_by_entity_id: dict[str, str],
    area_title_by_entity_id: dict[str, str | None],
    sort_mode: DashboardTileNameSortMode,
    section_kind: DashboardTileNameSectionKind,
    section_title: str | None,
    locale_tag: str,
    role_label_for: Any,
    raw_area_name_for: Any | None = None,
    device_class_for: Any | None = None,
    device_nomenclature_prefix_for: Any | None = None,
    registry_entity_role_name_for: Any | None = None,
    user_configured_label_for: Any | None = None,
) -> dict[str, str]:
    out: dict[str, str] = {}
    for eid in entity_ids:
        full = full_name_by_entity_id.get(eid, "")
        area = area_title_by_entity_id.get(eid)
        role = role_label_for(eid)
        name = contextual_dashboard_tile_name(
            full_name=full,
            entity_id=eid,
            sort_mode=sort_mode,
            section_kind=section_kind,
            section_title=section_title,
            area_display_title=area,
            raw_registry_area_name=raw_area_name_for(eid) if raw_area_name_for else None,
            domain=eid.split(".", 1)[0] if "." in eid else "",
            role_label=role,
            locale_tag=locale_tag,
            device_class=device_class_for(eid) if device_class_for else None,
            device_nomenclature_prefix=device_nomenclature_prefix_for(eid)
            if device_nomenclature_prefix_for
            else None,
            registry_entity_role_name=registry_entity_role_name_for(eid)
            if registry_entity_role_name_for
            else None,
            user_configured_label=user_configured_label_for(eid)
            if user_configured_label_for
            else False,
        )
        out[eid] = name.inline

    if sort_mode == DashboardTileNameSortMode.DEVICE:
        is_security_section = section_kind == DashboardTileNameSectionKind.SECURITY
        by_area: dict[str, list[str]] = {}
        for eid, val in out.items():
            by_area.setdefault(_fold_for_compare(val), []).append(eid)
        for group in by_area.values():
            if len(group) <= 1:
                continue
            for eid in group:
                if user_configured_label_for and user_configured_label_for(eid):
                    continue
                if is_security_section:
                    # Security tiles keep their full friendly name; only fall
                    # back to an entity-id suffix when two tiles fold to the
                    # exact same primary.
                    suffix = suffix_from_entity_id(eid) or ""
                    if (
                        suffix
                        and not _equals_fold(suffix, out.get(eid, ""))
                        and not _suffix_duplicates_section(suffix, section_title)
                    ):
                        out[eid] = f"{out[eid]} · {suffix}"
                    continue
                full = full_name_by_entity_id.get(eid, "")
                area = str(area_title_by_entity_id.get(eid) or "").strip()
                if not area:
                    suffix = suffix_from_entity_id(eid) or ""
                    if (
                        suffix
                        and not _equals_fold(suffix, out.get(eid, ""))
                        and not _suffix_duplicates_section(suffix, section_title)
                    ):
                        out[eid] = f"{out[eid]} · {suffix}"
                    continue
                candidates = ordered_area_titles_for_strip(
                    area_display_title=area,
                    raw_registry_area_name=raw_area_name_for(eid)
                    if raw_area_name_for
                    else None,
                )
                suffix = _device_sort_disambiguation_suffix(
                    full_name=full,
                    area=area,
                    area_candidates=candidates,
                    entity_id=eid,
                    role_label=role_label_for(eid),
                )
                if suffix and not is_redundant_area_label(
                    suffix,
                    section_title=section_title,
                    area_candidates=candidates + [area],
                ):
                    out[eid] = f"{area} · {suffix}"
        return out

    if sort_mode == DashboardTileNameSortMode.ROOM or (
        sort_mode == DashboardTileNameSortMode.CUSTOM
        and section_kind == DashboardTileNameSectionKind.CUSTOM_SECTION
    ):
        by_primary: dict[str, list[str]] = {}
        for eid, val in out.items():
            by_primary.setdefault(_fold_for_compare(val), []).append(eid)
        for group in by_primary.values():
            if len(group) <= 1:
                continue
            for eid in group:
                full = full_name_by_entity_id.get(eid, "")
                area = area_title_by_entity_id.get(eid)
                candidates = ordered_area_titles_for_strip(
                    area_display_title=area or section_title,
                    raw_registry_area_name=raw_area_name_for(eid)
                    if raw_area_name_for
                    else None,
                )
                domain = eid.split(".", 1)[0] if "." in eid else ""
                extra = suffix_from_entity_id(eid) or ""
                if not extra:
                    extra = _role_from_full_name(
                        full_name=full,
                        area_candidates=candidates,
                        role_label=role_label_for(eid),
                        locale_tag=locale_tag,
                        domain=domain,
                        user_configured_label=user_configured_label_for(eid)
                        if user_configured_label_for
                        else False,
                    )
                if (
                    extra
                    and not _equals_fold(extra, out[eid])
                    and not is_redundant_area_label(
                        extra,
                        section_title=section_title,
                        area_candidates=candidates,
                    )
                    and not is_redundant_area_label(
                        out[eid],
                        section_title=section_title,
                        area_candidates=candidates
                        + ([str(area)] if area else []),
                    )
                ):
                    out[eid] = f"{out[eid]} · {extra}"
    return out


def _tag_fallback_order(tag: str):
    yield tag
    if tag == "en":
        for t in ("en-US", "en_GB", "en-GB", "en_US"):
            yield t
    elif tag == "sr":
        for t in ("sr-RS", "sr_RS"):
            yield t


def resolved_name(
    *,
    entity_id: str,
    locale_tag: str,
    labels_by_entity: dict[str, dict[str, str]],
    ha_friendly_or_default: str,
) -> str:
    by_id = labels_by_entity.get(entity_id) or {}
    for t in _tag_fallback_order(locale_tag):
        v = (by_id.get(t) or "").strip()
        if v:
            return v
    for t in _tag_fallback_order(locale_tag):
        for key, val in by_id.items():
            if key.split("-", 1)[0].split("_", 1)[0] == t and (val or "").strip():
                return val.strip()
    ha = (ha_friendly_or_default or "").strip()
    if ha:
        return ha
    tail = entity_id.split(".", 1)[-1] if "." in entity_id else entity_id
    return tail.replace("_", " ")


def user_label_for_locale(
    *,
    entity_id: str,
    locale_tag: str,
    labels_by_entity: dict[str, dict[str, str]],
) -> str | None:
    by_id = labels_by_entity.get(entity_id) or {}
    for t in _tag_fallback_order(locale_tag):
        v = (by_id.get(t) or "").strip()
        if v:
            return v
    return None


def has_user_configured_label_for_locale(
    *,
    entity_id: str,
    locale_tag: str,
    labels_by_entity: dict[str, dict[str, str]],
    ha_friendly_or_default: str,
) -> bool:
    user = user_label_for_locale(
        entity_id=entity_id,
        locale_tag=locale_tag,
        labels_by_entity=labels_by_entity,
    )
    if user is None:
        return False
    ha = (ha_friendly_or_default or "").strip()
    if not ha:
        return True
    return _fold_for_compare(user) != _fold_for_compare(ha)


def dashboard_sort_mode_from_string(name: str | None) -> DashboardTileNameSortMode:
    n = (name or "").lower()
    if n == "device":
        return DashboardTileNameSortMode.DEVICE
    if n == "custom":
        return DashboardTileNameSortMode.CUSTOM
    return DashboardTileNameSortMode.ROOM


def _entity_id_excluded_from_labels(entity_id: str) -> bool:
    if not entity_id or "." not in entity_id or entity_id.startswith("shortcut:"):
        return True
    for prefix in ("group.", "zone.", "sun."):
        if entity_id.startswith(prefix):
            return True
    return False


def extract_dashboard_entity_ids(tab_entities: dict) -> list[str]:
    """Entity ids on dashboard tabs 0, 1, 3 (deduped, stable order)."""
    seen: set[str] = set()
    out: list[str] = []
    for tab in DASHBOARD_TABS:
        raw_list = tab_entities.get(str(tab)) if isinstance(tab_entities, dict) else None
        if not isinstance(raw_list, list):
            continue
        for entry in raw_list:
            eid = ""
            if isinstance(entry, str):
                eid = entry.strip()
            elif isinstance(entry, dict):
                eid = str(entry.get("entityId") or entry.get("entity_id") or "").strip()
            if not eid or eid in seen or _entity_id_excluded_from_labels(eid):
                continue
            seen.add(eid)
            out.append(eid)
    return out


def merge_translation_catalog_entity_ids(
    tab_entities: dict,
    related_allowlist: list[str] | None = None,
) -> list[str]:
    """Dashboard tab entities plus selected related-entity allowlist (deduped, stable order)."""
    out = extract_dashboard_entity_ids(tab_entities)
    seen = set(out)
    for raw in related_allowlist or []:
        eid = str(raw or "").strip().lower()
        if not eid or eid in seen or _entity_id_excluded_from_labels(eid):
            continue
        seen.add(eid)
        out.append(eid)
    return out


def _parse_tab_item(entry: Any) -> dict[str, Any]:
    if isinstance(entry, str):
        return {"entityId": entry.strip(), "areaId": None, "customSectionId": None}
    if isinstance(entry, dict):
        return {
            "entityId": str(entry.get("entityId") or entry.get("entity_id") or "").strip(),
            "areaId": str(entry.get("areaId") or entry.get("area_id") or "").strip() or None,
            "customSectionId": str(
                entry.get("customSectionId") or entry.get("custom_section_id") or ""
            ).strip()
            or None,
        }
    return {"entityId": "", "areaId": None, "customSectionId": None}


def pick_canonical_layout_slot(merged_config: dict) -> dict:
    """Best perDevice slot for shared dashboard layout."""
    pd = merged_config.get("perDevice")
    if not isinstance(pd, dict):
        return {}

    def score_slot(slot: dict) -> tuple[int, int]:
        te = slot.get("tabEntities") if isinstance(slot.get("tabEntities"), dict) else {}
        n = len(extract_dashboard_entity_ids(te))
        gid = str(slot.get("dashboardSyncGroupId") or "").strip()
        sync_bonus = 1 if gid else 0
        return (n, sync_bonus)

    best: dict = {}
    best_score = (-1, -1)
    for slot in pd.values():
        if not isinstance(slot, dict):
            continue
        sc = score_slot(slot)
        if sc > best_score:
            best_score = sc
            best = slot
    if best:
        return best

    for key in ("tabEntities", "homeAreaOrder", "dashboardSortMode"):
        if key in merged_config:
            return merged_config
    return {}


def merge_layout_into_config(merged_config: dict, layout_slot: dict) -> dict:
    """Overlay layout keys from device slot onto a copy of merged config."""
    out = copy.deepcopy(merged_config)
    for k in (
        "themeIndex",
        "homeAreaOrder",
        "homeAreaIcons",
        "deviceTypeOrder",
        "dashboardSortMode",
        "topBadgeEntityIds",
        "topBadgeConfigs",
        "mapCombineNearbyPins",
        "tabEntities",
        "customSectionOrder",
        "customSectionTitles",
        "customSectionIcons",
        "camerasCustomSectionOrder",
        "camerasCustomSectionTitles",
        "camerasCustomSectionIcons",
        "dashboardSyncGroupId",
    ):
        if k in layout_slot:
            out[k] = copy.deepcopy(layout_slot[k])
    return out


def build_preview_by_sort_and_locale(
    *,
    entity_ids: list[str],
    labels_by_entity: dict[str, dict[str, str]],
    entity_meta: dict[str, dict[str, Any]],
    layout: dict,
    section_assignments: dict[str, dict[str, Any]],
    area_friendly_by_id: dict[str, str] | None = None,
) -> dict[str, dict[str, dict[str, str]]]:
    """entity_id -> sort_mode -> locale -> inline preview."""
    home_area_overrides = layout.get("homeAreaNameOverrides") or {}
    if not isinstance(home_area_overrides, dict):
        home_area_overrides = {}
    area_names = area_friendly_by_id if isinstance(area_friendly_by_id, dict) else {}

    def ha_friendly(eid: str) -> str:
        return str(entity_meta.get(eid, {}).get("ha_friendly_name") or "")

    known_area_ids = set(area_names.keys()) if area_names else None

    def area_key(eid: str) -> str:
        return resolve_area_key_for_entity(
            eid,
            entity_meta=entity_meta,
            section_assignments=section_assignments,
            known_area_ids=known_area_ids,
        )

    def raw_area_name(eid: str) -> str | None:
        return raw_registry_area_name_for_key(area_key(eid), area_names)

    def area_display(eid: str, locale_tag: str) -> str | None:
        ak = area_key(eid)
        if ak == K_DASHBOARD_UNASSIGNED_AREA_ID:
            return None
        title = home_area_display_title(
            ak,
            locale_tag,
            home_area_name_overrides=home_area_overrides,
            area_friendly_by_id=area_names,
        )
        return title or None

    def full_name(eid: str, locale_tag: str) -> str:
        return resolved_name(
            entity_id=eid,
            locale_tag=locale_tag,
            labels_by_entity=labels_by_entity,
            ha_friendly_or_default=ha_friendly(eid),
        )

    def user_configured(eid: str, locale_tag: str) -> bool:
        return has_user_configured_label_for_locale(
            entity_id=eid,
            locale_tag=locale_tag,
            labels_by_entity=labels_by_entity,
            ha_friendly_or_default=ha_friendly(eid),
        )

    out: dict[str, dict[str, dict[str, str]]] = {eid: {} for eid in entity_ids}

    for sort_name in SORT_MODES:
        sort_mode = dashboard_sort_mode_from_string(sort_name)
        for locale_tag in KNOWN_LOCALES:
            sections = build_catalog_sections(
                entity_ids=entity_ids,
                layout=layout,
                entity_meta=entity_meta,
                labels_by_entity=labels_by_entity,
                section_assignments=section_assignments,
                group_by_sort=sort_name,
                area_friendly_by_id=area_names,
            )
            peer_cache: dict[tuple[str, str, str], dict[str, str]] = {}

            for sec in sections:
                sec_entity_ids = [e["entity_id"] for e in sec.get("entities", [])]
                if not sec_entity_ids:
                    continue
                section_kind = catalog_section_kind_for_preview(
                    sec,
                    home_area_name_overrides=home_area_overrides,
                    area_friendly_by_id=area_names,
                )

                full_by = {eid: full_name(eid, locale_tag) for eid in sec_entity_ids}
                area_by = {eid: area_display(eid, locale_tag) for eid in sec_entity_ids}
                sec_title = section_title_for_catalog_section(
                    sec,
                    locale_tag,
                    home_area_name_overrides=home_area_overrides,
                    area_friendly_by_id=area_names,
                )
                cache_key = (sort_name, locale_tag, sec.get("id", ""))
                if cache_key not in peer_cache:
                    peer_cache[cache_key] = compute_section_primary_labels(
                        entity_ids=sec_entity_ids,
                        full_name_by_entity_id=full_by,
                        area_title_by_entity_id=area_by,
                        sort_mode=sort_mode,
                        section_kind=section_kind,
                        section_title=sec_title,
                        locale_tag=locale_tag,
                        role_label_for=lambda eid: role_label_for_entity(
                            entity_id=eid,
                            locale_tag=locale_tag,
                            device_class=entity_meta.get(eid, {}).get("device_class"),
                        ),
                        raw_area_name_for=lambda eid: raw_area_name(eid),
                        device_class_for=lambda eid: entity_meta.get(eid, {}).get(
                            "device_class"
                        ),
                        device_nomenclature_prefix_for=lambda eid: entity_meta.get(
                            eid, {}
                        ).get("device_nomenclature_prefix"),
                        registry_entity_role_name_for=lambda eid: entity_meta.get(
                            eid, {}
                        ).get("registry_entity_role_name"),
                        user_configured_label_for=lambda eid: user_configured(
                            eid, locale_tag
                        ),
                    )

                peers = peer_cache[cache_key]
                for eid in sec_entity_ids:
                    meta = entity_meta.get(eid, {})
                    domain = str(meta.get("domain") or (eid.split(".", 1)[0] if "." in eid else ""))
                    tile = contextual_dashboard_tile_name(
                        full_name=full_by[eid],
                        entity_id=eid,
                        sort_mode=sort_mode,
                        section_kind=section_kind,
                        section_title=sec_title,
                        area_display_title=area_by.get(eid),
                        raw_registry_area_name=raw_area_name(eid),
                        domain=domain,
                        role_label=role_label_for_entity(
                            entity_id=eid,
                            locale_tag=locale_tag,
                            device_class=meta.get("device_class"),
                        ),
                        locale_tag=locale_tag,
                        peer_primary_by_entity_id=peers,
                        device_class=meta.get("device_class"),
                        device_nomenclature_prefix=meta.get(
                            "device_nomenclature_prefix"
                        ),
                        registry_entity_role_name=meta.get("registry_entity_role_name"),
                        user_configured_label=user_configured(eid, locale_tag),
                    )
                    out[eid].setdefault(sort_name, {})[locale_tag] = tile.inline

    return out


def collect_area_keys_for_catalog(
    *,
    layout: dict,
    entity_ids: list[str],
    entity_meta: dict[str, dict[str, Any]],
    section_assignments: dict[str, dict[str, Any]],
) -> set[str]:
    keys: set[str] = set()
    ho = layout.get("homeAreaOrder")
    if isinstance(ho, list):
        for raw in ho:
            k = str(raw or "").strip()
            if k:
                keys.add(k)
    for eid in entity_ids:
        item = section_assignments.get(eid) or {}
        for candidate in (
            item.get("area_key"),
            item.get("areaId"),
            entity_meta.get(eid, {}).get("area_id"),
        ):
            k = str(candidate or "").strip()
            if k:
                keys.add(k)
    return keys


def build_catalog_sections(
    *,
    entity_ids: list[str],
    layout: dict,
    entity_meta: dict[str, dict[str, Any]],
    labels_by_entity: dict[str, dict[str, str]],
    section_assignments: dict[str, dict[str, Any]],
    group_by_sort: str,
    area_friendly_by_id: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Group entities for display; group_by_sort selects section ordering style."""
    tab_entities = layout.get("tabEntities") if isinstance(layout.get("tabEntities"), dict) else {}
    item_by_eid = build_dashboard_item_by_entity_id(entity_ids, tab_entities)

    home_area_overrides = layout.get("homeAreaNameOverrides") or {}
    if not isinstance(home_area_overrides, dict):
        home_area_overrides = {}
    area_names = area_friendly_by_id if isinstance(area_friendly_by_id, dict) else {}

    known_area_ids = set(area_names.keys()) if area_names else None

    def area_key_for(eid: str) -> str:
        return dashboard_area_key_for_entity(
            eid,
            item_by_eid=item_by_eid,
            section_assignments=section_assignments,
            known_area_ids=known_area_ids,
        )

    def registry_area_name(ak: str) -> str:
        return str(raw_registry_area_name_for_key(ak, area_names) or "").strip()

    def section_title_for_area(ak: str, locale_tag: str = "en") -> str:
        return home_area_display_title(
            ak,
            locale_tag,
            home_area_name_overrides=home_area_overrides,
            area_friendly_by_id=area_names,
        )

    if group_by_sort == "device":
        order = layout.get("deviceTypeOrder")
        if not isinstance(order, list):
            order = []
        keys_seen: dict[str, list[str]] = {}
        for eid in entity_ids:
            meta = entity_meta.get(eid, {})
            dc = meta.get("device_class")
            key = device_sort_section_key_for_entity(eid, dc, meta.get("full_name"))
            keys_seen.setdefault(key, []).append(eid)
        ordered_keys = [k for k in order if k in keys_seen]
        for k in keys_seen:
            if k not in ordered_keys:
                ordered_keys.append(k)
        sections = []
        for key in ordered_keys:
            title_en = entity_domain_section_title(key, "en")
            title_sr = entity_domain_section_title(key, "sr")
            sections.append(
                {
                    "id": key,
                    "kind": "device",
                    "title": title_en,
                    "title_by_locale": {"en": title_en, "sr": title_sr},
                    "entities": [
                        _entity_row(eid, labels_by_entity, entity_meta)
                        for eid in keys_seen[key]
                    ],
                }
            )
        return sections

    if group_by_sort == "custom":
        custom_order, custom_titles, has_explicit_sections = merged_custom_layout_fields(
            layout
        )
        if not has_explicit_sections:
            title = custom_section_display_title(
                K_DEFAULT_CUSTOM_SECTION_ID,
                custom_titles,
                home_area_name_overrides=home_area_overrides,
                area_friendly_by_id=area_names,
            )
            return [
                {
                    "id": K_DEFAULT_CUSTOM_SECTION_ID,
                    "kind": "custom",
                    "title": title,
                    "title_by_locale": {"en": title or "", "sr": title or ""},
                    "entities": [
                        _entity_row(eid, labels_by_entity, entity_meta)
                        for eid in entity_ids
                    ],
                }
            ]

        by_section: dict[str, list[str]] = {}
        for eid in entity_ids:
            sid = effective_custom_section_id(item_by_eid.get(eid))
            by_section.setdefault(sid, []).append(eid)

        ordered_ids = ordered_custom_section_ids(
            custom_order=custom_order,
            custom_titles=custom_titles,
            entity_ids=entity_ids,
            item_by_eid=item_by_eid,
        )
        for sid in by_section:
            if sid not in ordered_ids:
                ordered_ids.append(sid)

        sections: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for sid in ordered_ids:
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            area_entities = by_section.get(sid, [])
            if not area_entities:
                continue
            title = custom_section_display_title(
                sid,
                custom_titles,
                home_area_name_overrides=home_area_overrides,
                area_friendly_by_id=area_names,
            )
            sections.append(
                {
                    "id": sid,
                    "kind": "custom",
                    "title": title,
                    "title_by_locale": {"en": title or "", "sr": title or ""},
                    "entities": [
                        _entity_row(eid, labels_by_entity, entity_meta)
                        for eid in area_entities
                    ],
                }
            )
        return merge_catalog_sections_by_display_title(sections, kinds=("custom",))

    # room (default) — group like app _homeItemsForAreaKey / _orderedHomeSectionIds
    by_area: dict[str, list[str]] = {}
    for eid in entity_ids:
        by_area.setdefault(area_key_for(eid), []).append(eid)
    ordered_areas = ordered_home_section_ids(
        layout=layout,
        entity_ids=entity_ids,
        item_by_eid=item_by_eid,
        known_area_ids=known_area_ids,
    )
    sections: list[dict[str, Any]] = []
    for ak in ordered_areas:
        area_entities = by_area.get(ak, [])
        if not area_entities:
            continue
        reg_name = registry_area_name(ak)
        sections.append(
            {
                "id": ak,
                "kind": "room",
                "area_registry_name": reg_name,
                "title": section_title_for_area(ak, "en"),
                "title_by_locale": {
                    "en": section_title_for_area(ak, "en"),
                    "sr": section_title_for_area(ak, "sr"),
                },
                "entities": [
                    _entity_row(eid, labels_by_entity, entity_meta)
                    for eid in area_entities
                ],
            }
        )
    return merge_catalog_sections_by_display_title(sections, kinds=("room",))


def _entity_row(
    entity_id: str,
    labels_by_entity: dict[str, dict[str, str]],
    entity_meta: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    row_labels = labels_by_entity.get(entity_id) or {}
    return {
        "entity_id": entity_id,
        "ha_friendly_name": entity_meta.get(entity_id, {}).get("ha_friendly_name", ""),
        "labels": {
            "en": row_labels.get("en", ""),
            "sr": row_labels.get("sr", ""),
        },
    }


def enrich_entity_labels(
    entity_ids: list[str], raw_labels: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for eid in entity_ids:
        row = raw_labels.get(eid) or {}
        out[eid] = {"en": row.get("en", ""), "sr": row.get("sr", "")}
    return out


def dashboard_area_key_for_entity(
    entity_id: str,
    *,
    item_by_eid: dict[str, dict] | None = None,
    section_assignments: dict[str, dict[str, Any]] | None = None,
    known_area_ids: set[str] | None = None,
) -> str:
    """Match app _areaKeyForItem — room sections group by dashboard layout areaId."""
    parsed = (item_by_eid or {}).get(entity_id) or (section_assignments or {}).get(
        entity_id
    ) or {}
    aid = str(parsed.get("areaId") or "").strip()
    ak = aid if aid else K_DASHBOARD_UNASSIGNED_AREA_ID
    if (
        ak != K_DASHBOARD_UNASSIGNED_AREA_ID
        and known_area_ids
        and ak not in known_area_ids
    ):
        return K_DASHBOARD_UNASSIGNED_AREA_ID
    return ak


def home_tab_needs_other_section(
    entity_ids: list[str],
    item_by_eid: dict[str, dict],
    known_area_ids: set[str] | None,
) -> bool:
    """Match app _homeNeedsOtherSection for dashboard-tab entities."""
    for eid in entity_ids:
        if (
            dashboard_area_key_for_entity(
                eid,
                item_by_eid=item_by_eid,
                known_area_ids=known_area_ids,
            )
            == K_DASHBOARD_UNASSIGNED_AREA_ID
        ):
            return True
    return False


def ordered_home_section_ids(
    *,
    layout: dict,
    entity_ids: list[str],
    item_by_eid: dict[str, dict],
    known_area_ids: set[str] | None,
) -> list[str]:
    """Match app _orderedHomeSectionIds (dashboard areaId, not registry)."""
    id_set = set(known_area_ids) if known_area_ids else set()
    order = layout.get("homeAreaOrder")
    if not isinstance(order, list):
        order = []

    def entity_ids_for_area(ak: str) -> list[str]:
        return [
            eid
            for eid in entity_ids
            if dashboard_area_key_for_entity(
                eid,
                item_by_eid=item_by_eid,
                known_area_ids=known_area_ids,
            )
            == ak
        ]

    out: list[str] = []
    seen: set[str] = set()

    if id_set:
        for raw in order:
            ak = str(raw or "").strip()
            if not ak or ak == K_DASHBOARD_UNASSIGNED_AREA_ID:
                continue
            if ak not in id_set:
                continue
            if entity_ids_for_area(ak) and ak not in seen:
                seen.add(ak)
                out.append(ak)
        missing = sorted(
            (ak for ak in id_set if ak not in seen and entity_ids_for_area(ak)),
            key=lambda x: str(x).lower(),
        )
        for ak in missing:
            seen.add(ak)
            out.append(ak)
    else:
        for eid in entity_ids:
            ak = dashboard_area_key_for_entity(
                eid, item_by_eid=item_by_eid, known_area_ids=None
            )
            if ak not in seen and entity_ids_for_area(ak):
                seen.add(ak)
                out.append(ak)

    if home_tab_needs_other_section(entity_ids, item_by_eid, known_area_ids):
        if K_DASHBOARD_UNASSIGNED_AREA_ID not in seen:
            out.append(K_DASHBOARD_UNASSIGNED_AREA_ID)
    return out


def build_dashboard_item_by_entity_id(
    entity_ids: list[str],
    tab_entities: dict,
) -> dict[str, dict[str, Any]]:
    """Prefer Home tab (1) layout fields over Cameras (0) / tab 3 when entity is on multiple tabs."""
    want = set(entity_ids)
    out: dict[str, dict[str, Any]] = {}
    for tab in (1, 0, 3):
        raw_list = tab_entities.get(str(tab)) if isinstance(tab_entities, dict) else None
        if not isinstance(raw_list, list):
            continue
        for entry in raw_list:
            parsed = _parse_tab_item(entry)
            eid = parsed.get("entityId") or ""
            if eid and eid in want and eid not in out:
                out[eid] = parsed
    return out


def effective_custom_section_id(parsed: dict[str, Any] | None) -> str:
    """Match app _effectiveCustomSectionId."""
    if not parsed:
        return K_DEFAULT_CUSTOM_SECTION_ID
    raw = parsed.get("customSectionId")
    if raw is None:
        return K_DEFAULT_CUSTOM_SECTION_ID
    sid = str(raw).strip()
    return sid if sid else K_DEFAULT_CUSTOM_SECTION_ID


def merged_custom_layout_fields(
    layout: dict,
) -> tuple[list[str], dict[str, str], bool]:
    """Merge Home + Cameras custom section order/titles. Third value: any explicit sections."""
    order: list[str] = []
    titles: dict[str, str] = {}
    seen: set[str] = set()
    has_sections = False

    for order_key, titles_key in (
        ("customSectionOrder", "customSectionTitles"),
        ("camerasCustomSectionOrder", "camerasCustomSectionTitles"),
    ):
        raw_order = layout.get(order_key)
        if isinstance(raw_order, list) and raw_order:
            has_sections = True
            for raw in raw_order:
                sid = str(raw or "").strip()
                if sid and sid not in seen:
                    seen.add(sid)
                    order.append(sid)
        raw_titles = layout.get(titles_key)
        if isinstance(raw_titles, dict):
            for k, v in raw_titles.items():
                titles[str(k)] = str(v)

    return order, titles, has_sections


def custom_section_display_title(
    section_id: str,
    custom_titles: dict[str, str],
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> str | None:
    """Match app _customSectionDisplayTitle (en; panel uses this for section headers)."""
    sid = str(section_id or "").strip()
    titles = custom_titles if isinstance(custom_titles, dict) else {}
    if sid == K_DEFAULT_CUSTOM_SECTION_ID:
        t = str(titles.get(sid) or "").strip()
        return t or "Unsorted"
    t = str(titles.get(sid) or "").strip()
    if t:
        return t
    if sid in (area_friendly_by_id or {}):
        return home_area_display_title(
            sid,
            "en",
            home_area_name_overrides=home_area_name_overrides,
            area_friendly_by_id=area_friendly_by_id,
        )
    return sid or None


def custom_section_title_matches_known_area(
    title: str | None,
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
    section_id: str | None = None,
) -> bool:
    """Match app _customSectionTitleMatchesKnownArea."""
    if resolve_area_key_for_custom_section(
        {"id": section_id or "", "title": title},
        home_area_name_overrides=home_area_name_overrides,
        area_friendly_by_id=area_friendly_by_id,
    ):
        return True
    t = str(title or "").strip()
    if not t:
        return False
    fold = _fold_for_compare(t)
    for loc in KNOWN_LOCALES:
        if fold == _fold_for_compare(HOME_AREA_OTHER_BY_LOCALE.get(loc, "")):
            return True
    return False


def ordered_custom_section_ids(
    *,
    custom_order: list[str],
    custom_titles: dict[str, str],
    entity_ids: list[str],
    item_by_eid: dict[str, dict[str, Any]],
) -> list[str]:
    """Match app _orderedCustomSectionIds / _mergeCustomSectionOrderWithItems."""
    from_items = {
        effective_custom_section_id(item_by_eid.get(eid)) for eid in entity_ids
    }
    order = [str(x).strip() for x in custom_order if str(x).strip()]
    titles = custom_titles if isinstance(custom_titles, dict) else {}

    pruned: list[str] = []
    for sid in order:
        if sid == K_DEFAULT_CUSTOM_SECTION_ID:
            pruned.append(sid)
            continue
        if sid in from_items:
            pruned.append(sid)
            continue
        if str(titles.get(sid) or "").strip():
            pruned.append(sid)

    seen = set(pruned)
    for sid in sorted(from_items, key=lambda x: (x == K_DEFAULT_CUSTOM_SECTION_ID, x.lower())):
        if sid == K_DEFAULT_CUSTOM_SECTION_ID:
            continue
        if sid not in seen:
            pruned.append(sid)
            seen.add(sid)
    return pruned


def catalog_section_kind_for_preview(
    sec: dict[str, Any],
    *,
    home_area_name_overrides: dict[str, str] | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> DashboardTileNameSectionKind:
    kind = str(sec.get("kind") or "")
    if kind == "room":
        return DashboardTileNameSectionKind.ROOM
    if kind == "device":
        if str(sec.get("id") or "") == K_DASHBOARD_SECURITY_SECTION_ID:
            return DashboardTileNameSectionKind.SECURITY
        return DashboardTileNameSectionKind.DEVICE_TYPE
    if kind == "custom":
        title = sec.get("title")
        if not title or not str(title).strip():
            return DashboardTileNameSectionKind.FLAT
        if custom_section_title_matches_known_area(
            str(title),
            home_area_name_overrides=home_area_name_overrides,
            area_friendly_by_id=area_friendly_by_id,
            section_id=str(sec.get("id") or ""),
        ):
            return DashboardTileNameSectionKind.CUSTOM_SECTION
        return DashboardTileNameSectionKind.FLAT
    return DashboardTileNameSectionKind.FLAT


def merge_catalog_sections_by_display_title(
    sections: list[dict[str, Any]],
    *,
    kinds: tuple[str, ...] = ("room", "custom"),
) -> list[dict[str, Any]]:
    """Collapse duplicate section headers (same display title, different ids)."""
    merged: list[dict[str, Any]] = []
    index_by_fold: dict[str, int] = {}

    for sec in sections:
        if str(sec.get("kind") or "") not in kinds:
            merged.append(sec)
            continue
        title = str(sec.get("title") or "").strip()
        fold = _fold_for_compare(title) if title else f"__id:{sec.get('id')}"
        if fold not in index_by_fold:
            index_by_fold[fold] = len(merged)
            merged.append(sec)
            continue
        target = merged[index_by_fold[fold]]
        seen_eids = {e.get("entity_id") for e in target.get("entities", [])}
        for ent in sec.get("entities", []):
            eid = ent.get("entity_id")
            if eid and eid not in seen_eids:
                target.setdefault("entities", []).append(ent)
                seen_eids.add(eid)
        reg = str(sec.get("area_registry_name") or "").strip()
        if reg and not str(target.get("area_registry_name") or "").strip():
            target["area_registry_name"] = reg
    return merged


def resolve_area_key_for_entity(
    entity_id: str,
    *,
    entity_meta: dict[str, dict[str, Any]],
    section_assignments: dict[str, dict[str, Any]] | None = None,
    item_by_eid: dict[str, dict] | None = None,
    known_area_ids: set[str] | None = None,
) -> str:
    """Match app _areaKeyForEntityId (registry before dashboard) for tile area labels."""
    eid = str(entity_id or "").strip()
    meta_aid = str((entity_meta.get(eid) or {}).get("area_id") or "").strip()
    parsed = (item_by_eid or {}).get(eid) or (section_assignments or {}).get(eid) or {}
    dash_aid = str(parsed.get("areaId") or "").strip()
    ak = meta_aid or dash_aid or K_DASHBOARD_UNASSIGNED_AREA_ID
    if (
        ak != K_DASHBOARD_UNASSIGNED_AREA_ID
        and known_area_ids
        and ak not in known_area_ids
    ):
        return K_DASHBOARD_UNASSIGNED_AREA_ID
    return ak


def build_section_assignments(
    entity_ids: list[str],
    tab_entities: dict,
    entity_meta: dict[str, dict[str, Any]],
    known_area_ids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Map entity_id -> {area_key, areaId, customSectionId}."""
    item_by_eid = build_dashboard_item_by_entity_id(entity_ids, tab_entities)

    out: dict[str, dict[str, Any]] = {}
    for eid in entity_ids:
        parsed = item_by_eid.get(eid) or {}
        area_key = resolve_area_key_for_entity(
            eid,
            entity_meta=entity_meta,
            item_by_eid=item_by_eid,
            known_area_ids=known_area_ids,
        )
        out[eid] = {
            "area_key": area_key,
            "areaId": parsed.get("areaId"),
            "customSectionId": parsed.get("customSectionId"),
        }
    return out


def build_entity_translation_patches(
    *,
    entity_ids: list[str],
    labels_by_entity: dict[str, dict[str, str]],
    layout: dict,
    entity_meta: dict[str, dict[str, Any]],
    area_friendly_by_id: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-entity label + tile preview data (for panel patches after save or live preview)."""
    want = [eid for eid in entity_ids if eid]
    if not want:
        return {}
    labels = enrich_entity_labels(want, labels_by_entity)
    tab_entities = layout.get("tabEntities") if isinstance(layout.get("tabEntities"), dict) else {}
    section_assignments = build_section_assignments(want, tab_entities, entity_meta)
    previews = build_preview_by_sort_and_locale(
        entity_ids=want,
        labels_by_entity=labels,
        entity_meta=entity_meta,
        layout=layout,
        section_assignments=section_assignments,
        area_friendly_by_id=area_friendly_by_id,
    )
    out: dict[str, dict[str, Any]] = {}
    for eid in want:
        ha = str(entity_meta.get(eid, {}).get("ha_friendly_name") or "")
        out[eid] = {
            "labels": dict(labels.get(eid, {"en": "", "sr": ""})),
            "resolved_full_by_locale": {
                loc: resolved_name(
                    entity_id=eid,
                    locale_tag=loc,
                    labels_by_entity=labels,
                    ha_friendly_or_default=ha,
                )
                for loc in KNOWN_LOCALES
            },
            "preview_by_sort_and_locale": previews.get(eid, {}),
            "has_custom_label": {
                loc: has_user_configured_label_for_locale(
                    entity_id=eid,
                    locale_tag=loc,
                    labels_by_entity=labels,
                    ha_friendly_or_default=ha,
                )
                for loc in KNOWN_LOCALES
            },
        }
    return out


def build_translation_catalog_payload(
    *,
    layout: dict,
    entity_ids: list[str],
    labels_by_entity: dict[str, dict[str, str]],
    entity_meta: dict[str, dict[str, Any]],
    group_by_sort: str | None = None,
    area_friendly_by_id: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Full catalog response for panel (sections + per-entity previews)."""
    labels = enrich_entity_labels(entity_ids, labels_by_entity)
    tab_entities = layout.get("tabEntities") if isinstance(layout.get("tabEntities"), dict) else {}
    section_assignments = build_section_assignments(entity_ids, tab_entities, entity_meta)

    previews = build_preview_by_sort_and_locale(
        entity_ids=entity_ids,
        labels_by_entity=labels,
        entity_meta=entity_meta,
        layout=layout,
        section_assignments=section_assignments,
        area_friendly_by_id=area_friendly_by_id,
    )

    sort_for_sections = group_by_sort or str(layout.get("dashboardSortMode") or "room")
    if sort_for_sections not in SORT_MODES:
        sort_for_sections = "room"

    sections = build_catalog_sections(
        entity_ids=entity_ids,
        layout=layout,
        entity_meta=entity_meta,
        labels_by_entity=labels,
        section_assignments=section_assignments,
        group_by_sort=sort_for_sections,
        area_friendly_by_id=area_friendly_by_id,
    )

    for sec in sections:
        enriched_entities = []
        for ent in sec.get("entities", []):
            eid = ent["entity_id"]
            ha = str(entity_meta.get(eid, {}).get("ha_friendly_name") or "")
            resolved_full = {
                loc: resolved_name(
                    entity_id=eid,
                    locale_tag=loc,
                    labels_by_entity=labels,
                    ha_friendly_or_default=ha,
                )
                for loc in KNOWN_LOCALES
            }
            ent = {
                **ent,
                "labels": dict(labels.get(eid, {"en": "", "sr": ""})),
                "resolved_full_by_locale": resolved_full,
                "preview_by_sort_and_locale": previews.get(eid, {}),
                "has_custom_label": {
                    loc: has_user_configured_label_for_locale(
                        entity_id=eid,
                        locale_tag=loc,
                        labels_by_entity=labels,
                        ha_friendly_or_default=ha,
                    )
                    for loc in KNOWN_LOCALES
                },
            }
            enriched_entities.append(ent)
        sec["entities"] = enriched_entities

    return {
        "dashboard_sort_mode": str(layout.get("dashboardSortMode") or "room"),
        "group_by_sort": sort_for_sections,
        "locales": list(KNOWN_LOCALES),
        "sort_modes": list(SORT_MODES),
        "entity_count": len(entity_ids),
        "sections": sections,
        "can_edit_labels": True,
    }
